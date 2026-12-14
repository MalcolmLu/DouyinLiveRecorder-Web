"""Conservative media checks shared by recording and library workers.

These routines only read media.  A failed or unsupported comparison is never
permission to publish, remove a source, or relax another verification check.
"""
from fractions import Fraction
from contextlib import contextmanager
import hashlib
import heapq
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET


class IntegrityError(ValueError):
    pass


class SourceMissingError(IntegrityError):
    """The queued source disappeared before or during processing."""


def low_priority(processor, command):
    nice = shutil.which('nice') if os.name != 'nt' and getattr(processor, 'LOW_PRIORITY_MEDIA_CHECKS', False) else None
    return [nice, '-n', '10', *command] if nice else command


NULL_MUXER_TIMESTAMP_WARNING = re.compile(
    r'^\[null @ 0x[0-9a-fA-F]+\] Application provided invalid, '
    r'non monotonically increasing dts to muxer in stream \d+: \d+ >= \d+$'
)


def _unexpected_stderr(value, *, allow_null_muxer_timestamp_warnings=False):
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if allow_null_muxer_timestamp_warnings:
        lines = [
            line for line in lines
            if not NULL_MUXER_TIMESTAMP_WARNING.fullmatch(line)
        ]
    return '\n'.join(lines)


def _run(processor, command, *, stdout=subprocess.PIPE, timeout=86400,
         allow_null_muxer_timestamp_warnings=False):
    result = processor.run_process(low_priority(processor, command), stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=subprocess.PIPE, timeout=timeout)
    errors = (result.stderr or b'').decode(errors='replace').strip()
    unexpected = _unexpected_stderr(
        errors,
        allow_null_muxer_timestamp_warnings=allow_null_muxer_timestamp_warnings,
    )
    if result.returncode or unexpected:
        raise IntegrityError(
            f'媒体检查失败 ({result.returncode}): {unexpected[-1200:]}；原文件保留'
        )
    return result.stdout


def streams(processor, path, *, packets=False):
    command = ['ffprobe', '-v', 'error', '-analyzeduration', '60000000',
               '-probesize', '100000000']
    if packets:
        command.append('-count_packets')
    command += ['-show_streams', '-show_format', '-of', 'json', str(path)]
    raw = _run(processor, command, timeout=7200)
    try:
        return json.loads(raw)
    except (KeyError, ValueError, TypeError) as exc:
        raise IntegrityError('无法读取媒体流参数；原文件保留') from exc


def _set_stage(processor, job_id, stage):
    home = processor.state_home()
    home.mkdir(parents=True, exist_ok=True)
    temporary = home / 'verification-state.json.new'
    temporary.write_text(json.dumps({'job_id': job_id, 'stage': stage,
                                    'updated': time.time()}), encoding='utf-8')
    temporary.replace(home / 'verification-state.json')


def _progress(raw):
    data = dict(line.split('=', 1) for line in raw.decode(errors='replace').splitlines() if '=' in line)
    if (data.get('progress') != 'end' or int(data.get('frame', '0')) <= 0 or
            int(data.get('dup_frames', '0')) or int(data.get('drop_frames', '0'))):
        raise IntegrityError('整片解码未完整结束或发生重复/丢帧；原文件保留')
    return int(data['frame'])


def preflight_aac(processor, source, info, job_id):
    """Decode each AAC track before encoding, without changing its timeline on disk."""
    audios = [s for s in info.get('streams', []) if s.get('codec_type') == 'audio']
    checked = []
    for ordinal, stream in enumerate(audios):
        if stream.get('codec_name') != 'aac':
            continue
        _set_stage(processor, job_id, 'source_audio')
        command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-xerror',
                   '-err_detect', 'explode', '-threads', '1', '-i', str(source),
                   '-map', f'0:a:{ordinal}', '-vn', '-af', 'asetpts=N/SR/TB',
                   '-progress', 'pipe:1', '-f', 'null', '-']
        try:
            raw = _run(processor, command)
        except IntegrityError as exc:
            raise IntegrityError(f'源 AAC 音轨 {ordinal + 1} 预检失败：{exc}') from exc
        data = dict(line.split('=', 1) for line in raw.decode(errors='replace').splitlines() if '=' in line)
        try:
            decoded_us = int(data.get('out_time_us', data.get('out_time_ms', '0')))
        except ValueError:
            decoded_us = 0
        if data.get('progress') != 'end' or decoded_us <= 0:
            raise IntegrityError(f'源 AAC 音轨 {ordinal + 1} 未完整解码；原文件保留')
        checked.append(ordinal)
    return checked


def decoded_audio_span(processor, path, job_id, ordinal=0):
    """Strictly decode one AAC track on its natural monotonic sample clock."""
    home = processor.state_home()
    progress = home / f'audio-{ordinal}-decode-progress.txt'
    progress.unlink(missing_ok=True)
    _set_stage(processor, job_id, 'audio_decode')
    command = [
        'ffmpeg', '-nostdin', '-hide_banner', '-v', 'error',
        '-xerror', '-err_detect', 'explode', '-threads', '1',
        '-i', str(path), '-map', f'0:a:{ordinal}', '-vn',
        '-af', 'asetpts=N/SR/TB', '-progress', str(progress),
        '-stats_period', '2', '-f', 'null', '-',
    ]
    try:
        _run(processor, command, stdout=subprocess.DEVNULL)
        data = dict(
            line.split('=', 1)
            for line in progress.read_text(errors='replace').splitlines()
            if '=' in line
        )
    except (IntegrityError, OSError) as exc:
        raise IntegrityError(
            f'音轨 {ordinal + 1} 完整解码失败：{exc}；原文件保留'
        ) from exc
    try:
        decoded_us = int(data.get('out_time_us', data.get('out_time_ms', '0')))
    except ValueError:
        decoded_us = 0
    if (
        data.get('progress') != 'end'
        or decoded_us <= 0
        or int(data.get('drop_frames', '0'))
        or int(data.get('dup_frames', '0'))
    ):
        raise IntegrityError(
            f'音轨 {ordinal + 1} 未完整解码或发生丢帧；原文件保留'
        )
    return {
        'duration_seconds': decoded_us / 1_000_000,
        'out_time_us': decoded_us,
        'progress': 'end',
        'drop_frames': int(data.get('drop_frames', '0')),
        'dup_frames': int(data.get('dup_frames', '0')),
    }


def preflight_live(processor, source, job_id):
    info = streams(processor, source)
    source_streams = info.get('streams', [])
    if len([s for s in source_streams if s.get('codec_type') == 'video']) != 1:
        raise IntegrityError('源文件的视频轨数量不受支持；原文件保留')
    if any(s.get('codec_type') not in ('video', 'audio') for s in source_streams):
        raise IntegrityError('源文件含字幕、附件或其他轨道，当前直播路径无法证明保留；原文件保留')
    preflight_aac(processor, source, info, job_id)
    return info


def inspect_flv_structure(processor, source):
    """Find an incomplete FLV tag without modifying the source."""
    size = Path(source).stat().st_size
    result = {'complete_structure': False, 'truncated': None, 'invalid_previous_size': None,
              'last_timestamp_ms': None, 'parsed_to': None}
    with Path(source).open('rb', buffering=1024 * 1024) as file:
        header = file.read(9)
        if len(header) != 9 or header[:3] != b'FLV':
            raise IntegrityError('FLV 文件头不完整')
        offset = int.from_bytes(header[5:9], 'big')
        if offset < 9 or offset + 4 > size:
            raise IntegrityError('FLV 数据偏移无效')
        file.seek(offset)
        if file.read(4) != b'\x00\x00\x00\x00':
            raise IntegrityError('FLV 首个 previousTagSize 无效')
        position, count = offset + 4, 0
        while position < size:
            file.seek(position)
            raw = file.read(11)
            if len(raw) < 11:
                result['truncated'] = {'position': position, 'available_header_bytes': len(raw)}
                break
            kind, length = raw[0] & 31, int.from_bytes(raw[1:4], 'big')
            timestamp = int.from_bytes(raw[4:7], 'big') + (raw[7] << 24)
            end = position + 11 + length + 4
            if end > size:
                result['truncated'] = {'position': position, 'kind': kind, 'timestamp_ms': timestamp,
                                       'payload_size': length, 'available_after_header': size - position - 11}
                break
            file.seek(position + 11 + length)
            previous = int.from_bytes(file.read(4), 'big')
            if previous != 11 + length:
                result['invalid_previous_size'] = {'position': position, 'expected': 11 + length, 'actual': previous}
                break
            result['last_timestamp_ms'] = timestamp
            position = end
            count += 1
            if count % 10000 == 0:
                processor.checkpoint('verifying')
        result['parsed_to'] = position
        result['complete_structure'] = (position == size and not result['truncated'] and
                                        not result['invalid_previous_size'])
    return result


def classify_avc_packet_difference(processor, source, video, expected_difference, job):
    """Identify a narrow standalone Tencent SEI pattern without changing media."""
    if (video.get('codec_name') != 'h264' or video.get('is_avc') != 'true' or
            not 0 < expected_difference <= 32):
        return None
    if Path(source).suffix.lower() == '.flv':
        return classify_flv_avc_packet_difference(
            processor, source, expected_difference, job
        )
    if Path(source).suffix.lower() not in ('.mp4', '.mov'):
        return None
    try:
        length_size = int(video['nal_length_size'])
    except (KeyError, ValueError, TypeError):
        return None
    if length_size not in (1, 2, 3, 4):
        return None
    scratch = processor.state_home() / 'integrity-tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    command = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_packets',
               '-show_entries', 'packet=pos,size,flags,pts,dts,pts_time,dts_time', '-of', 'xml', str(source)]
    counts = {'packets': 0, 'picture_packets': 0, 'known_sei_packets': 0,
              'other_nonpicture_packets': 0, 'damaged_packets': 0, 'flagged_packets': 0,
              'dts_anomalies': 0, 'examples': {'metadata': [], 'damaged': [], 'other': [], 'dts': []}}
    try:
        with tempfile.TemporaryFile(dir=scratch) as packet_file:
            result = processor.run_process(low_priority(processor, command), stdin=subprocess.DEVNULL, stdout=packet_file,
                                           stderr=subprocess.PIPE, timeout=7200)
            if result.returncode:
                return None
            packet_file.seek(0)
            parent = None
            last_dts = None
            with Path(source).open('rb') as media:
                for event, element in ET.iterparse(packet_file, events=('start', 'end')):
                    if event == 'start' and element.tag == 'packets':
                        parent = element
                    if event != 'end' or element.tag != 'packet':
                        continue
                    counts['packets'] += 1
                    ordinal = counts['packets'] - 1
                    if counts['packets'] % 10000 == 0:
                        processor.checkpoint('verifying')
                    if any(flag in element.attrib.get('flags', '') for flag in ('D', 'C')):
                        counts['flagged_packets'] += 1
                    try:
                        dts = int(element.attrib['dts'])
                        if last_dts is not None and dts <= last_dts:
                            counts['dts_anomalies'] += 1
                            if len(counts['examples']['dts']) < 8:
                                counts['examples']['dts'].append({'index': ordinal, 'dts': dts, 'previous': last_dts})
                        last_dts = dts
                    except (KeyError, ValueError):
                        counts['dts_anomalies'] += 1
                    try:
                        size, position = int(element.attrib['size']), int(element.attrib['pos'])
                        if size <= 0 or size > 64 * 1024 * 1024 or position < 0:
                            raise ValueError('invalid packet position or size')
                        media.seek(position)
                        payload = media.read(size)
                        if len(payload) != size:
                            raise ValueError('short packet')
                        offset, kinds = 0, []
                        while offset < len(payload):
                            if offset + length_size >= len(payload):
                                raise ValueError('short NAL length')
                            length = int.from_bytes(payload[offset:offset + length_size], 'big')
                            start = offset + length_size
                            if length <= 0 or start + length > len(payload) or payload[start] & 128:
                                raise ValueError('invalid NAL')
                            kinds.append(payload[start] & 31)
                            offset = start + length
                        if any(kind in (1, 2, 3, 4, 5, 19, 20, 21) for kind in kinds):
                            counts['picture_packets'] += 1
                        elif (kinds == [6] and len(payload) == length_size + 34 and
                              b'TencentStreamSEI' in payload):
                            counts['known_sei_packets'] += 1
                            if len(counts['examples']['metadata']) < 32:
                                counts['examples']['metadata'].append({'index': ordinal, 'pos': position,
                                    'size': size, 'pts': element.attrib.get('pts'), 'dts': element.attrib.get('dts'),
                                    'pts_time': element.attrib.get('pts_time'), 'dts_time': element.attrib.get('dts_time'),
                                    'sha256': hashlib.sha256(payload).hexdigest()})
                        else:
                            counts['other_nonpicture_packets'] += 1
                            if len(counts['examples']['other']) < 8:
                                counts['examples']['other'].append({'index': ordinal, 'pos': position,
                                    'size': size, 'nal_types': kinds})
                    except (KeyError, OSError, ValueError) as exc:
                        counts['damaged_packets'] += 1
                        if len(counts['examples']['damaged']) < 8:
                            counts['examples']['damaged'].append({'index': ordinal,
                                'pos': element.attrib.get('pos'), 'size': element.attrib.get('size'),
                                'pts_time': element.attrib.get('pts_time'), 'dts_time': element.attrib.get('dts_time'),
                                'reason': str(exc)})
                    element.clear()
                    if parent is not None:
                        parent.clear()
        if not processor.unchanged(source, job):
            return None
        counts['matches_known'] = bool(counts['known_sei_packets'] == expected_difference and
                not counts['damaged_packets'] and not counts['flagged_packets'] and
                not counts['other_nonpicture_packets'] and
                counts['picture_packets'] + counts['known_sei_packets'] == counts['packets'])
        return counts
    except (OSError, ET.ParseError, subprocess.SubprocessError):
        return None
    return None


def classify_flv_avc_packet_difference(
        processor, source, expected_difference, job):
    """Account for FLV's standalone avcC tag without accepting damaged frames."""
    counts = {
        'packets': 0,
        'picture_packets': 0,
        'config_packets': 0,
        'known_sei_packets': 0,
        'other_nonpicture_packets': 0,
        'damaged_packets': 0,
        'timestamp_regressions': 0,
        'complete_structure': False,
        'truncated': None,
        'examples': {'config': [], 'damaged': [], 'other': []},
    }
    previous_timestamp = None
    length_size = None
    try:
        size = Path(source).stat().st_size
        with Path(source).open('rb', buffering=1024 * 1024) as stream:
            header = stream.read(9)
            if len(header) != 9 or header[:3] != b'FLV':
                return None
            offset = int.from_bytes(header[5:9], 'big')
            stream.seek(offset)
            if stream.read(4) != b'\0\0\0\0':
                return None
            position = offset + 4
            while position < size:
                stream.seek(position)
                raw = stream.read(11)
                if len(raw) != 11:
                    counts['truncated'] = {
                        'position': position,
                        'available_header_bytes': len(raw),
                    }
                    break
                kind = raw[0] & 31
                length = int.from_bytes(raw[1:4], 'big')
                timestamp = int.from_bytes(raw[4:7], 'big') + (raw[7] << 24)
                payload = stream.read(length)
                if len(payload) != length:
                    counts['truncated'] = {
                        'position': position,
                        'kind': kind,
                        'timestamp_ms': timestamp,
                        'declared_payload_bytes': length,
                        'available_payload_bytes': len(payload),
                    }
                    break
                previous = stream.read(4)
                if (len(previous) != 4 or
                        int.from_bytes(previous, 'big') != length + 11):
                    return None
                if kind == 9:
                    counts['packets'] += 1
                    if previous_timestamp is not None and timestamp < previous_timestamp:
                        counts['timestamp_regressions'] += 1
                    previous_timestamp = timestamp
                    try:
                        if len(payload) < 2 or payload[0] & 15 != 7:
                            raise ValueError('not an AVC video tag')
                        packet_type = payload[1]
                        if packet_type == 0:
                            counts['config_packets'] += 1
                            if len(payload) < 10:
                                raise ValueError('short avcC configuration')
                            size_byte = payload[9]
                            if size_byte & 0xfc != 0xfc:
                                raise ValueError('invalid NAL length size')
                            length_size = (size_byte & 3) + 1
                            if len(counts['examples']['config']) < 8:
                                counts['examples']['config'].append({
                                    'position': position,
                                    'timestamp_ms': timestamp,
                                    'payload_sha256': hashlib.sha256(payload[5:]).hexdigest(),
                                })
                        elif packet_type == 1:
                            if length_size is None:
                                raise ValueError('media packet precedes avcC')
                            media = payload[5:]
                            cursor = 0
                            types = []
                            while cursor < len(media):
                                if cursor + length_size > len(media):
                                    raise ValueError('short NAL length')
                                nal_size = int.from_bytes(
                                    media[cursor:cursor + length_size], 'big'
                                )
                                start = cursor + length_size
                                if (nal_size <= 0 or start + nal_size > len(media)
                                        or media[start] & 0x80):
                                    raise ValueError('invalid NAL')
                                types.append(media[start] & 31)
                                cursor = start + nal_size
                            if any(kind in (1, 2, 3, 4, 5, 19, 20, 21)
                                   for kind in types):
                                counts['picture_packets'] += 1
                            elif (types == [6] and
                                  b'TencentStreamSEI' in media):
                                counts['known_sei_packets'] += 1
                            else:
                                counts['other_nonpicture_packets'] += 1
                                if len(counts['examples']['other']) < 8:
                                    counts['examples']['other'].append({
                                        'position': position,
                                        'timestamp_ms': timestamp,
                                        'nal_types': types,
                                    })
                        elif packet_type == 2:
                            counts['other_nonpicture_packets'] += 1
                        else:
                            raise ValueError('unknown AVC packet type')
                    except ValueError as error:
                        counts['damaged_packets'] += 1
                        if len(counts['examples']['damaged']) < 8:
                            counts['examples']['damaged'].append({
                                'position': position,
                                'timestamp_ms': timestamp,
                                'reason': str(error),
                            })
                    if counts['packets'] % 10000 == 0:
                        processor.checkpoint('verifying')
                position += 11 + length + 4
            counts['parsed_to'] = position
            counts['complete_structure'] = (
                position == size and counts['truncated'] is None
            )
        if not processor.unchanged(source, job):
            return None
        counts['matches_known'] = bool(
            counts['complete_structure']
            and counts['config_packets'] == expected_difference
            and not counts['known_sei_packets']
            and not counts['other_nonpicture_packets']
            and not counts['damaged_packets']
            and not counts['timestamp_regressions']
            and counts['picture_packets'] + counts['config_packets']
            == counts['packets']
        )
        return counts
    except (OSError, subprocess.SubprocessError):
        return None


def source_video_frames(processor, source, job_id):
    """Count every decodable source frame using a synthetic null-output clock."""
    _set_stage(processor, job_id, 'source_video')
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-xerror',
               '-err_detect', 'explode', '-threads', '1', '-i', str(source),
               '-map', '0:v:0', '-an', '-vf', 'settb=expr=1/1000000,setpts=N',
               '-fps_mode', 'passthrough', '-enc_time_base:v', '1:1000000',
               '-progress', 'pipe:1', '-f', 'null', '-']
    try:
        return _progress(_run(processor, command))
    except IntegrityError as exc:
        raise IntegrityError(f'源视频完整解码失败：{exc}') from exc


def output_decode(processor, output, job_id):
    """Strictly decode the candidate's video and all mapped audio tracks."""
    home = processor.state_home()
    progress = home / 'verification-progress.txt'
    progress.unlink(missing_ok=True)
    _set_stage(processor, job_id, 'output_decode')
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-xerror',
               '-err_detect', 'explode', '-threads', '1', '-i', str(output),
               '-map', '0:v:0', '-map', '0:a?', '-fps_mode', 'passthrough',
               '-enc_time_base:v', 'demux', '-progress', str(progress),
               '-stats_period', '2', '-f', 'null', '-']
    try:
        _run(
            processor,
            command,
            stdout=subprocess.DEVNULL,
            allow_null_muxer_timestamp_warnings=True,
        )
        return _progress(progress.read_bytes())
    except (IntegrityError, OSError) as exc:
        raise IntegrityError(f'成品完整解码失败：{exc}；原文件保留') from exc


def _video_pts_file(processor, path, target):
    command = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_packets',
               '-show_entries', 'packet=pts', '-of', 'xml', str(path)]
    _run(processor, command, stdout=target, timeout=7200)
    target.seek(0)


def _ordered_video_pts(processor, file, timebase):
    """Bound B-frame reordering; fail if the stream exceeds the audit window."""
    parent = None
    pending = []
    previous = None
    count = 0
    try:
        for event, element in ET.iterparse(file, events=('start', 'end')):
            if event == 'start' and element.tag == 'packets':
                parent = element
            if event != 'end' or element.tag != 'packet':
                continue
            try:
                value = int(element.attrib['pts'])
            except (KeyError, ValueError) as exc:
                raise IntegrityError('视频包缺少可核验的 PTS；原文件保留') from exc
            heapq.heappush(pending, value)
            count += 1
            if count % 10000 == 0:
                processor.checkpoint('verifying')
            if len(pending) > 32:
                value = heapq.heappop(pending)
                if previous is not None and value <= previous:
                    raise IntegrityError('视频 PTS 重排序超出校验范围或重复；原文件保留')
                previous = value
                yield value * timebase
            element.clear()
            if parent is not None:
                parent.clear()
        while pending:
            value = heapq.heappop(pending)
            if previous is not None and value <= previous:
                raise IntegrityError('视频 PTS 重复；原文件保留')
            previous = value
            yield value * timebase
    except ET.ParseError as exc:
        raise IntegrityError('视频 PTS 检查结果不完整；原文件保留') from exc


def compare_video_pts(processor, source, output, original_video, candidate_video, job_id):
    try:
        old_tb = Fraction(original_video['time_base'])
        new_tb = Fraction(candidate_video['time_base'])
        if old_tb <= 0 or new_tb <= 0:
            raise ValueError('invalid clock')
    except (KeyError, ValueError, ZeroDivisionError) as exc:
        raise IntegrityError('视频时间基不可核验；原文件保留') from exc
    _set_stage(processor, job_id, 'video_timestamps')
    scratch = processor.state_home() / 'integrity-tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=scratch) as old, tempfile.TemporaryFile(dir=scratch) as new:
        _video_pts_file(processor, source, old)
        _video_pts_file(processor, output, new)
        count, first_old, first_new = 0, None, None
        tolerance = max(old_tb, new_tb) * 2
        for left, right in zip_longest(_ordered_video_pts(processor, old, old_tb),
                                       _ordered_video_pts(processor, new, new_tb)):
            if left is None or right is None:
                raise IntegrityError('视频时间戳数量不一致；原文件保留')
            if first_old is None:
                first_old, first_new = left, right
            if abs((left - first_old) - (right - first_new)) > tolerance:
                raise IntegrityError('视频相对呈现时间戳不一致；原文件保留')
            count += 1
        if not count:
            raise IntegrityError('视频没有可核验的时间戳；原文件保留')
    return {'packets': count, 'relative_pts_checked': True,
            'tolerance_seconds': float(tolerance)}


def _framehash(processor, path, ordinal, codec, target):
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-copyts',
               '-i', str(path), '-map', f'0:a:{ordinal}', '-c', 'copy']
    if codec == 'aac':
        command += ['-bsf:a', 'aac_adtstoasc']
    command += ['-f', 'framehash', '-hash', 'sha256', '-']
    _run(processor, command, stdout=target)
    target.seek(0)


def _video_framehash(processor, path, codec, target):
    if codec == 'h264':
        bitstream_filter = 'h264_mp4toannexb,filter_units=remove_types=7|8'
    elif codec == 'hevc':
        bitstream_filter = 'hevc_mp4toannexb,filter_units=remove_types=32|33|34'
    else:
        raise IntegrityError('该视频编码不支持 TS 对照核验；原文件保留')
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-copyts', '-i', str(path),
               '-map', '0:v:0', '-c', 'copy', '-bsf:v', bitstream_filter,
               '-f', 'framehash', '-hash', 'sha256', '-']
    _run(processor, command, stdout=target)
    target.seek(0)


def _rows(file):
    timebase = None
    for raw in file:
        line = raw.decode('ascii', errors='strict').strip()
        if line.startswith('#tb '):
            match = re.fullmatch(r'#tb\s+0:\s*(\d+)/(\d+)', line)
            if match:
                timebase = Fraction(int(match.group(1)), int(match.group(2)))
        elif line and not line.startswith('#'):
            values = [value.strip() for value in line.split(',')]
            if len(values) < 6 or timebase is None or values[0] != '0':
                raise IntegrityError('音轨校验结果格式不受支持；原文件保留')
            if not re.fullmatch(r'[0-9a-fA-F]{64}', values[5]):
                raise IntegrityError('音轨校验哈希无效；原文件保留')
            try:
                yield (int(values[1]) * timebase, int(values[2]) * timebase,
                       int(values[4]), values[5].lower(), timebase)
            except ValueError as exc:
                raise IntegrityError('音轨时间戳不完整；原文件保留') from exc


def _av_offset(before, after, source_video, output_video, ordinal):
    try:
        old_offset = Fraction(before['start_time']) - Fraction(source_video['start_time'])
        new_offset = Fraction(after['start_time']) - Fraction(output_video['start_time'])
        sample_rate = int(before['sample_rate'])
        clocks = [Fraction(s['time_base']) for s in (before, after, source_video, output_video)]
        tolerance = max(Fraction(1, 20), Fraction(2048, sample_rate)) + 2 * max(clocks)
    except (KeyError, ValueError, TypeError, ZeroDivisionError) as exc:
        raise IntegrityError(f'音轨 {ordinal + 1} 的起始时序不可核验；原文件保留') from exc
    if abs(old_offset - new_offset) > tolerance:
        raise IntegrityError(f'音轨 {ordinal + 1} 与视频的起始时序不一致；原文件保留')
    return new_offset - old_offset, tolerance


def compare_audio(
    processor,
    source,
    output,
    source_streams,
    output_streams,
    job_id,
    *,
    audio_clock_repair=None,
):
    """Compare normalized compressed audio packet payloads and relative PTS."""
    first = [s for s in source_streams if s.get('codec_type') == 'audio']
    second = [s for s in output_streams if s.get('codec_type') == 'audio']
    if len(first) != len(second):
        raise IntegrityError('音轨数量改变；原文件保留')
    source_video = next((s for s in source_streams if s.get('codec_type') == 'video'), None)
    output_video = next((s for s in output_streams if s.get('codec_type') == 'video'), None)
    proofs = []
    for ordinal, (before, after) in enumerate(zip(first, second)):
        for key in ('codec_name', 'sample_rate', 'channels', 'channel_layout'):
            if before.get(key) != after.get(key):
                raise IntegrityError(f'音轨 {ordinal + 1} 参数改变：{key}；原文件保留')
        codec = before.get('codec_name')
        if not codec:
            raise IntegrityError('音轨编码未知；原文件保留')
        repair = audio_clock_repair if ordinal == 0 else None
        if repair:
            if len(first) != 1 or codec != 'aac':
                raise IntegrityError('音轨时间轴修复仅支持单条 AAC 音轨；原文件保留')
            offset_delta = offset_tolerance = None
        else:
            offset_delta, offset_tolerance = _av_offset(
                before, after, source_video, output_video, ordinal
            )
        try:
            sample_rate = int(before['sample_rate'])
            audio_frame_tolerance = (
                Fraction(1024, sample_rate)
                if codec in ('aac', 'aac_latm')
                else Fraction(0)
            )
        except (KeyError, ValueError, TypeError, ZeroDivisionError) as exc:
            raise IntegrityError(
                f'音轨 {ordinal + 1} 的采样时钟不可核验；原文件保留'
            ) from exc
        relative_pts_tolerance = audio_frame_tolerance
        _set_stage(processor, job_id, 'audio_compare')
        scratch = processor.state_home() / 'integrity-tmp'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=scratch) as old, tempfile.TemporaryFile(dir=scratch) as new:
            _framehash(processor, source, ordinal, codec, old)
            _framehash(processor, output, ordinal, codec, new)
            count = 0
            aggregate = hashlib.sha256()
            initial_old = initial_new = None
            max_relative_pts_delta = Fraction(0)
            for left, right in zip_longest(_rows(old), _rows(new)):
                if left is None or right is None or left[2:4] != right[2:4]:
                    raise IntegrityError(f'音轨 {ordinal + 1} 数据包不一致；原文件保留')
                if initial_old is None:
                    initial_old, initial_new = left[1], right[1]
                if repair:
                    expected_pts = count * Fraction(1024, sample_rate)
                    if right[1] != expected_pts:
                        raise IntegrityError(
                            f'音轨 {ordinal + 1} 的修复时间轴不是 1024 样本 CFR；原文件保留'
                        )
                    max_relative_pts_delta = max(
                        max_relative_pts_delta,
                        abs(right[1] - expected_pts),
                    )
                else:
                    relative_pts_delta = abs(
                        (left[1] - initial_old) - (right[1] - initial_new)
                    )
                    max_relative_pts_delta = max(
                        max_relative_pts_delta, relative_pts_delta
                    )
                    relative_pts_tolerance = max(
                        max(left[4], right[4]) * 2,
                        audio_frame_tolerance,
                    )
                    if relative_pts_delta > relative_pts_tolerance:
                        raise IntegrityError(
                            f'音轨 {ordinal + 1} 相对时间戳不一致；原文件保留'
                        )
                aggregate.update(f'{left[2]}:{left[3]}\n'.encode())
                count += 1
            if not count:
                raise IntegrityError(f'音轨 {ordinal + 1} 无数据包；原文件保留')
            if repair:
                announced = int(repair.get('packets') or 0)
                if announced <= 0 or announced != count:
                    raise IntegrityError('音轨 CFR 修复的数据包数不一致；原文件保留')
            proofs.append({'packets': count, 'payload_sha256': aggregate.hexdigest(),
                           'relative_pts_checked': True,
                           'timestamp_mode': (
                               'aac_1024_sample_cfr'
                               if repair else 'relative_packet_clock'
                           ),
                           'timestamp_step_samples': 1024 if repair else None,
                           'av_offset_delta_seconds': (
                               None if offset_delta is None
                               else float(offset_delta)
                           ),
                           'av_offset_tolerance_seconds': (
                               None if offset_tolerance is None
                               else float(offset_tolerance)
                           ),
                           'relative_pts_tolerance_seconds': float(relative_pts_tolerance),
                           'max_relative_pts_delta_seconds': float(max_relative_pts_delta)})
    return proofs


def _compare_unclocked_payload(processor, source, reference, source_streams, reference_streams):
    """Prove TS normalization retained every mapped compressed packet."""
    before_video = [s for s in source_streams if s.get('codec_type') == 'video']
    after_video = [s for s in reference_streams if s.get('codec_type') == 'video']
    before_audio = [s for s in source_streams if s.get('codec_type') == 'audio']
    after_audio = [s for s in reference_streams if s.get('codec_type') == 'audio']
    if len(before_video) != 1 or len(after_video) != 1 or len(before_audio) != len(after_audio):
        raise IntegrityError('TS 对照文件轨道数量不一致；原文件保留')
    for ordinal, (old, new) in enumerate(zip(before_audio, after_audio)):
        _av_offset(old, new, before_video[0], after_video[0], ordinal)
    pairs = [('video', 0, before_video[0], after_video[0])]
    pairs += [('audio', index, old, new) for index, (old, new) in enumerate(zip(before_audio, after_audio))]
    scratch = processor.state_home() / 'integrity-tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    proofs = []
    for kind, index, old_info, new_info in pairs:
        keys = (('codec_name', 'profile', 'width', 'height', 'pix_fmt', 'color_range',
                 'color_space', 'color_transfer', 'color_primaries') if kind == 'video' else
                ('codec_name', 'sample_rate', 'channels', 'channel_layout'))
        if any(old_info.get(key) != new_info.get(key) for key in keys):
            raise IntegrityError(f'TS 对照文件 {kind} 参数不一致；原文件保留')
        with tempfile.TemporaryFile(dir=scratch) as old, tempfile.TemporaryFile(dir=scratch) as new:
            if kind == 'video':
                _video_framehash(processor, source, old_info['codec_name'], old)
                _video_framehash(processor, reference, old_info['codec_name'], new)
            else:
                _framehash(processor, source, index, old_info['codec_name'], old)
                _framehash(processor, reference, index, old_info['codec_name'], new)
            count, digest = 0, hashlib.sha256()
            for left, right in zip_longest(_rows(old), _rows(new)):
                if left is None or right is None or left[2:4] != right[2:4]:
                    raise IntegrityError(f'TS 对照文件 {kind} 数据包不一致；原文件保留')
                digest.update(f'{left[2]}:{left[3]}\n'.encode())
                count += 1
                if count % 10000 == 0:
                    processor.checkpoint('verifying')
            if not count:
                raise IntegrityError(f'TS 对照文件 {kind} 无数据包；原文件保留')
            proofs.append({'kind': kind, 'index': index, 'packets': count,
                           'payload_sha256': digest.hexdigest()})
    return proofs


@contextmanager
def normalized_ts_reference(processor, source, original_info, job_id):
    """Build an isolated stream-copy reference only for TS discontinuities."""
    _set_stage(processor, job_id, 'source_reference')
    scratch = processor.state_home() / 'integrity-tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(scratch).free < Path(source).stat().st_size + 1024**3:
        raise IntegrityError('TS 对照核验的临时空间不足；原文件保留')
    with tempfile.TemporaryDirectory(prefix='ts-reference-', dir=scratch) as directory:
        reference = Path(directory) / 'reference.mp4'
        command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-n', '-threads', '1',
                   '-fflags', '+genpts', '-i', str(source), '-map', '0:v:0', '-map', '0:a?',
                   '-c', 'copy', '-fps_mode', 'passthrough', '-avoid_negative_ts', 'make_zero',
                   '-movflags', '+faststart', str(reference)]
        _run(processor, command, stdout=subprocess.DEVNULL, timeout=7200)
        reference_info = streams(processor, reference, packets=True)
        payloads = _compare_unclocked_payload(processor, source, reference,
                                              original_info.get('streams', []), reference_info.get('streams', []))
        yield reference, reference_info, payloads


def verify_live(processor, job, source, output, *, expected_codec):
    """Fail closed before a live recording is published or its source removed."""
    before = streams(processor, source, packets=True)
    after = streams(processor, output, packets=True)
    originals = before.get('streams', [])
    candidates = after.get('streams', [])
    if any(s.get('codec_type') not in ('video', 'audio') for s in originals):
        raise IntegrityError('源文件含字幕、附件或其他轨道，当前直播路径无法证明保留；原文件保留')
    if any(s.get('codec_type') not in ('video', 'audio') for s in candidates):
        raise IntegrityError('成品含不受支持的额外轨道；原文件保留')
    original_video = [s for s in originals if s.get('codec_type') == 'video']
    candidate_video = [s for s in candidates if s.get('codec_type') == 'video']
    if len(original_video) != 1 or len(candidate_video) != 1:
        raise IntegrityError('视频轨数量不受支持；原文件保留')
    if candidate_video[0].get('codec_name') != expected_codec:
        raise IntegrityError('成品视频编码不匹配；原文件保留')
    for key in ('width', 'height', 'color_space', 'color_transfer', 'color_primaries'):
        if original_video[0].get(key) != candidate_video[0].get(key):
            raise IntegrityError(f'视频参数改变：{key}；原文件保留')
    source_range = original_video[0].get('color_range')
    output_range = candidate_video[0].get('color_range')
    assumed_limited = (source_range in (None, 'unknown', 'unspecified') and output_range == 'tv' and
                       not str(original_video[0].get('pix_fmt', '')).startswith('yuvj'))
    if source_range != output_range and not assumed_limited:
        raise IntegrityError('视频参数改变：color_range；原文件保留')
    old_count = original_video[0].get('nb_read_packets')
    new_count = candidate_video[0].get('nb_read_packets')
    if not old_count or not new_count or int(old_count) <= 0 or int(new_count) <= 0:
        raise IntegrityError('视频包数量不可用；原文件保留')
    if int(old_count) != int(new_count):
        raise IntegrityError(f'视频包数量不一致 ({old_count}/{new_count})；需检查元数据或源画面，原文件保留')
    try:
        original_frames = source_video_frames(processor, source, job['id'])
        reference = None
    except IntegrityError as error:
        if Path(source).suffix.lower() not in ('.ts', '.mts', '.m2ts') or 'corrupt input packet' not in str(error).lower():
            raise
        reference = normalized_ts_reference(processor, source, before, job['id'])
    if reference is None:
        candidate_frames = output_decode(processor, output, job['id'])
        if original_frames != candidate_frames:
            raise IntegrityError(f'视频解码帧数不一致 ({original_frames}/{candidate_frames})；原文件保留')
        video_timing = compare_video_pts(processor, source, output, original_video[0], candidate_video[0], job['id'])
        audio = compare_audio(processor, source, output, originals, candidates, job['id'])
        normalized = None
    else:
        with reference as (ref, reference_info, normalized):
            original_frames = source_video_frames(processor, ref, job['id'])
            candidate_frames = output_decode(processor, output, job['id'])
            if original_frames != candidate_frames:
                raise IntegrityError(f'视频解码帧数不一致 ({original_frames}/{candidate_frames})；原文件保留')
            ref_streams = reference_info.get('streams', [])
            ref_video = next(s for s in ref_streams if s.get('codec_type') == 'video')
            video_timing = compare_video_pts(processor, ref, output, ref_video, candidate_video[0], job['id'])
            audio = compare_audio(processor, ref, output, ref_streams, candidates, job['id'])
    _set_stage(processor, job['id'], 'complete')
    return {'full_source_video_decode': True, 'full_output_decode': True,
            'source_video_frames': original_frames, 'output_video_frames': candidate_frames,
            'video_packet_counts': [int(old_count), int(new_count)],
            'video_timing': video_timing, 'audio_payloads': audio,
            'source_range_assumed_limited': assumed_limited,
            'normalized_ts_payloads': normalized, 'verified_at': time.time()}


def rollback_path(source, identifier):
    return Path(source).with_name('.' + Path(source).name + '.verified-source-' + identifier[:12] + '.rollback')


def _matches_identity(path, identity):
    try:
        item = Path(path).lstat()
        return (stat.S_ISREG(item.st_mode) and isinstance(identity, dict) and
                (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns) ==
                (identity.get('device'), identity.get('inode'), identity.get('size'), identity.get('mtime_ns')))
    except OSError:
        return False


def publish_recording(processor, job, source, destination, temporary, proof):
    """Publish only a verified candidate; preserve an in-place source across crashes."""
    source, destination, temporary = map(Path, (source, destination, temporary))
    rollback = rollback_path(source, job['id'])
    if rollback.exists() or rollback.is_symlink():
        raise IntegrityError('检测到同任务的原片回滚文件，需先检查；原文件保留')
    if not proof.get('full_source_video_decode') or not proof.get('full_output_decode'):
        raise IntegrityError('完整验证证据缺失；原文件保留')
    if not _matches_identity(source, proof.get('source_identity')):
        raise IntegrityError('源文件在验证期间被替换或修改；原文件保留')
    with processor.publication() as db:
        db.execute('CREATE TABLE IF NOT EXISTS transcode_verification('
                   'job_id TEXT PRIMARY KEY, source_size INTEGER NOT NULL, source_mtime INTEGER NOT NULL, '
                   'output_size INTEGER NOT NULL, output_mtime INTEGER NOT NULL, proof TEXT NOT NULL)')
        if (not processor.unchanged(source, job) or not _matches_identity(source, proof.get('source_identity')) or
                processor.opened_by_ffmpeg(source)):
            raise IntegrityError('发布前源文件发生变化或仍被使用；原文件保留')
        if source == destination:
            os.link(source, rollback)
            old = rollback.stat()
            if (old.st_size, old.st_mtime_ns) != (job['size'], job['mtime']) or not _matches_identity(rollback, proof.get('source_identity')):
                raise IntegrityError('原片回滚文件与预期不一致；原文件保留')
            if not processor.unchanged(source, job) or not _matches_identity(source, proof.get('source_identity')):
                raise IntegrityError('源文件在发布时发生变化；原片回滚文件保留')
            os.replace(temporary, destination)
        else:
            # Exclusive creation cannot overwrite a file created concurrently.
            os.link(temporary, destination)
            temporary.unlink()
        processor.sync_directory(destination.parent)
        stat = destination.stat()
        proof['output_identity'] = {'device': stat.st_dev, 'inode': stat.st_ino,
                                    'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
        db.execute('INSERT OR REPLACE INTO transcode_verification '
                   '(job_id,source_size,source_mtime,output_size,output_mtime,proof) VALUES(?,?,?,?,?,?)',
                   (job['id'], job['size'], job['mtime'], stat.st_size, stat.st_mtime_ns,
                    json.dumps(proof, ensure_ascii=False)))
        db.execute("UPDATE jobs SET status='published',output=?,output_size=?,output_mtime=?,updated=? WHERE id=?",
                   (str(destination), stat.st_size, stat.st_mtime_ns, time.time(), job['id']))
    with processor.connect() as db:
        published = dict(db.execute('SELECT * FROM jobs WHERE id=?', (job['id'],)).fetchone())
    return finish_recording(processor, published)


def finish_recording(processor, job):
    """Recover a published recording only when its persisted proof matches."""
    destination = Path(job['output'])
    source = Path(job['source'])
    rollback = rollback_path(source, job['id'])
    with processor.connect() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcode_verification'").fetchone()
        if not exists or not db.execute('SELECT 1 FROM transcode_verification WHERE job_id=?', (job['id'],)).fetchone():
            raise IntegrityError('已发布任务缺少完整核验证据；原文件及候选文件保留')
    # Do not hold the write transaction while ffprobe and queue checkpoints run.
    processor.probe(destination)
    processor.checkpoint('publishing')
    with processor.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        control = db.execute('SELECT mode,priority_job_id FROM queue_control WHERE id=1').fetchone()
        if not control or control['mode'] != 'running':
            return False
        priority = control['priority_job_id']
        if priority and priority != job['id'] and processor.queue_control.priority_status(db, priority) in ('queued', 'running', 'published'):
            return False
        current = db.execute('SELECT status,output,output_size,output_mtime FROM jobs WHERE id=?', (job['id'],)).fetchone()
        if (not current or current['status'] != 'published' or current['output'] != job['output'] or
                (current['output_size'], current['output_mtime']) != (job['output_size'], job['output_mtime'])):
            raise IntegrityError('已发布任务状态发生变化；原文件保留')
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcode_verification'").fetchone()
        row = db.execute('SELECT * FROM transcode_verification WHERE job_id=?', (job['id'],)).fetchone() if exists else None
        if row is None:
            raise IntegrityError('已发布任务缺少完整核验证据；原文件及候选文件保留')
        evidence = json.loads(row['proof'])
        if (not evidence.get('full_source_video_decode') or not evidence.get('full_output_decode') or
                (row['source_size'], row['source_mtime']) != (job['size'], job['mtime']) or
                (row['output_size'], row['output_mtime']) != (job['output_size'], job['output_mtime'])):
            raise IntegrityError('已发布任务的核验证据不匹配；原文件保留')
        output_stat = destination.lstat()
        if (not stat.S_ISREG(output_stat.st_mode) or not _matches_identity(destination, evidence.get('output_identity')) or
                (output_stat.st_size, output_stat.st_mtime_ns) != (row['output_size'], row['output_mtime'])):
            raise IntegrityError('发布后的成品发生变化；原文件保留')
        if source == destination and rollback.exists():
            if not _matches_identity(rollback, evidence.get('source_identity')) or processor.opened_by_ffmpeg(rollback):
                raise IntegrityError('原片回滚文件发生变化或仍被使用；原文件保留')
            rollback.unlink()
            processor.sync_directory(rollback.parent)
        elif job['delete_source'] and source != destination and source.exists():
            if (not processor.unchanged(source, job) or not _matches_identity(source, evidence.get('source_identity')) or
                    processor.opened_by_ffmpeg(source)):
                raise IntegrityError('发布后源文件发生变化或仍被使用；原文件保留')
            source.unlink()
            processor.sync_directory(source.parent)
        db.execute("UPDATE jobs SET status='done',error=NULL,updated=? WHERE id=?",
                   (time.time(), job['id']))
    return True
