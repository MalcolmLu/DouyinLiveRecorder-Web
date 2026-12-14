"""Narrow, source-retaining fallback for mixed-range HEVC recording parts."""
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import merge_integrity as media_integrity
from platform_utils import sync_directory


def _run(processor, command, *, stdout=subprocess.DEVNULL, timeout=7200):
    result = processor.run_process(media_integrity.low_priority(processor, command), stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=subprocess.PIPE, timeout=timeout)
    detail = (result.stderr or b'').decode(errors='replace').strip()
    if result.returncode or detail:
        raise ValueError(f'兼容合并检查失败 ({result.returncode}): {detail[-1200:]}；分 P 保留')
    return result.stdout


def _probe(processor, path):
    command = ['ffprobe', '-v', 'error', '-analyzeduration', '60000000', '-probesize', '100000000',
               '-show_streams', '-show_format', '-show_data_hash', 'sha256', '-of', 'json', str(path)]
    return json.loads(_run(processor, command, stdout=subprocess.PIPE, timeout=180))


def _plan(infos):
    """Accept only same-profile 4:2:0 HEVC with one identical AAC track."""
    videos, audios = [], []
    for info in infos:
        streams = info.get('streams', [])
        video = [s for s in streams if s.get('codec_type') == 'video']
        audio = [s for s in streams if s.get('codec_type') == 'audio']
        if len(streams) != 2 or len(video) != 1 or len(audio) != 1:
            return None
        v, a = video[0], audio[0]
        if (v.get('codec_name') != 'hevc' or v.get('pix_fmt') not in ('yuv420p', 'yuvj420p') or
                v.get('color_range') not in ('tv', 'pc') or a.get('codec_name') != 'aac'):
            return None
        if (v['pix_fmt'] == 'yuvj420p') != (v['color_range'] == 'pc'):
            return None
        videos.append(v); audios.append(a)
    video_keys = ('codec_name', 'profile', 'width', 'height', 'coded_width', 'coded_height',
                  'field_order', 'color_space', 'color_transfer', 'color_primaries')
    audio_keys = ('codec_name', 'profile', 'sample_rate', 'channels', 'channel_layout', 'extradata_hash')
    if any(any(v.get(k) != videos[0].get(k) for k in video_keys) for v in videos[1:]):
        return None
    if any(any(a.get(k) != audios[0].get(k) for k in audio_keys) for a in audios[1:]):
        return None
    if not audios[0].get('extradata_hash'):
        return None
    levels = {video.get('level') for video in videos}
    if len(levels) > 1 and (levels != {120, 123} or videos[0]['level'] != 123):
        return None
    parameters = {video.get('extradata_hash') for video in videos}
    if not all(parameters) or len(parameters) < 2:
        return None
    try:
        clocks = [Fraction(v['time_base']) for v in videos]
        if any(clock <= 0 for clock in clocks):
            return None
        timescale = math.lcm(*(clock.denominator for clock in clocks))
        audio_rate = int(audios[0]['sample_rate'])
        movie_scale = math.lcm(timescale, audio_rate)
        if not (0 < timescale <= 2_000_000_000 and 0 < movie_scale <= 2_000_000_000):
            return None
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    return {'videos': videos, 'audios': audios, 'timescale': timescale,
            'movie_scale': movie_scale, 'audio_rate': audio_rate}


def _framehash(processor, file, kind, target, *, video_codec='hevc', audio_index=0, audio_codec='aac'):
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-copyts', '-i', str(file),
               '-map', '0:v:0' if kind == 'video' else f'0:a:{audio_index}', '-c', 'copy']
    if kind == 'video':
        if video_codec == 'hevc':
            command += ['-bsf:v', 'hevc_mp4toannexb,filter_units=remove_types=32|33|34']
        elif video_codec == 'h264':
            command += ['-bsf:v', 'h264_mp4toannexb,filter_units=remove_types=7|8']
        else:
            raise ValueError('该视频编码暂不支持无损合并核验；分 P 保留')
    elif audio_codec == 'aac':
        command += ['-bsf:a', 'aac_adtstoasc']
    command += ['-f', 'framehash', '-hash', 'sha256', '-']
    _run(processor, command, stdout=target)
    target.seek(0)


def _compare_stream(processor, inputs, output, kind, scratch, *, video_codec='hevc', audio_index=0, audio_codec='aac'):
    """Compare packet payload and per-part relative presentation timestamps."""
    digest = hashlib.sha256()
    starts = []
    count = 0
    max_deviation = Fraction(0)
    max_tolerance = Fraction(0)
    with tempfile.TemporaryFile(dir=scratch) as merged:
        _framehash(processor, output, kind, merged, video_codec=video_codec,
                   audio_index=audio_index, audio_codec=audio_codec)
        actual = iter(media_integrity._rows(merged))
        for part in inputs:
            with tempfile.TemporaryFile(dir=scratch) as original:
                _framehash(processor, part['path'], kind, original, video_codec=video_codec,
                           audio_index=audio_index, audio_codec=audio_codec)
                expected = iter(media_integrity._rows(original))
                first_expected = first_actual = None
                part_count = 0
                for left in expected:
                    right = next(actual, None)
                    if right is None or left[2:4] != right[2:4]:
                        raise ValueError(f'{kind} 第 {count + 1} 个数据包内容不一致 '
                                         f'({left[2:4]}/{None if right is None else right[2:4]})；分 P 保留')
                    if first_expected is None:
                        first_expected, first_actual = left[1], right[1]
                    difference = abs((left[1] - first_expected) - (right[1] - first_actual))
                    # MP4 edit-list clocks can round by up to one millisecond.
                    # Keep the exact measured deviation in the proof.
                    tolerance = max(Fraction(1, 1000), 2 * max(left[4], right[4]))
                    max_deviation = max(max_deviation, difference)
                    max_tolerance = max(max_tolerance, tolerance)
                    if difference > tolerance:
                        raise ValueError(f'{kind} 第 {count + 1} 个包在分 P 内时间戳不一致 '
                                         f'({float(difference):.6f}s，时钟 {left[4]}/{right[4]})；分 P 保留')
                    digest.update(f'{left[2]}:{left[3]}\n'.encode())
                    part_count += 1
                    count += 1
                    if count % 10000 == 0:
                        processor.checkpoint('verifying')
                if not part_count:
                    raise ValueError(f'{kind} 分 P 没有数据包；分 P 保留')
                starts.append((first_expected, first_actual))
        if next(actual, None) is not None:
            raise ValueError(f'{kind} 成品存在多余数据包；分 P 保留')
    return {'packets': count, 'sha256': digest.hexdigest(), 'starts': starts,
            'max_pts_deviation_seconds': float(max_deviation),
            'max_pts_tolerance_seconds': float(max_tolerance)}


def _boundaries(processor, output, remuxed_infos, videos):
    result, offset = [], 0.0
    for index, (info, source_video) in enumerate(zip(remuxed_infos, videos)):
        duration = float(info['format']['duration'])
        begin = max(0, offset - .5)
        end = offset + min(4, duration)
        command = ['ffprobe', '-v', 'error', '-read_intervals', f'{begin:.9f}%{end:.9f}',
                   '-select_streams', 'v:0', '-show_frames', '-show_entries',
                   'frame=best_effort_timestamp_time,pix_fmt,color_range,width,height',
                   '-of', 'json', str(output)]
        frames = json.loads(_run(processor, command, stdout=subprocess.PIPE, timeout=300)).get('frames', [])
        inside = [f for f in frames if offset + .2 < float(f['best_effort_timestamp_time']) <
                  offset + min(3, max(.3, duration - .2))]
        if len(inside) < 3 or any(f.get('color_range') != source_video['color_range'] or
                (f.get('width'), f.get('height')) != (source_video['width'], source_video['height']) for f in inside):
            raise ValueError(f'第 {index + 1} 段的颜色或接缝检查未通过；分 P 保留')
        result.append({'part': index + 1, 'offset': offset, 'color_range': source_video['color_range'],
                       'frames_checked': len(inside)})
        offset += duration
    return result


def encode(processor, job, record, inputs, unchanged, finish):
    destination = Path(record['destination'])
    state = processor.state_home() if hasattr(processor, 'state_home') else processor.HOME
    scratch_root = state / 'integrity-tmp'
    scratch_root.mkdir(parents=True, exist_ok=True)
    infos = [_probe(processor, part['path']) for part in inputs]
    plan = _plan(infos)
    if plan is None:
        raise ValueError('分 P 编码、分辨率、音轨或颜色参数不兼容；分 P 保留')
    if shutil.disk_usage(scratch_root).free < sum(part['size'] for part in inputs) + 1024**3:
        raise ValueError('兼容合并的临时空间不足；分 P 保留')
    temporary = destination.with_name('.' + destination.stem + '.compat-' + job['id'][:12] + '.tmp.mp4')
    if temporary.exists() or temporary.is_symlink():
        raise ValueError('兼容合并候选已存在，需先检查；分 P 保留')
    duration = sum(float(info['format']['duration']) for info in infos)
    (state / 'current-job.json').write_text(json.dumps({'job_id': job['id'], 'duration': duration,
                                'started_at': time.time(), 'encoder': 'copy', 'operation': 'merge'}))
    try:
        with tempfile.TemporaryDirectory(prefix='mixed-hevc-', dir=scratch_root) as directory:
            scratch = Path(directory)
            remuxed, remuxed_infos = [], []
            processor.checkpoint('encoding')
            for index, part in enumerate(inputs):
                unchanged(part, processor)
                target = scratch / f'part-{index:04d}.mp4'
                command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-n', '-copyts',
                           '-i', part['path'], '-map', '0:v:0', '-map', '0:a:0', '-c', 'copy',
                           '-bsf:v', 'hevc_mp4toannexb', '-tag:v', 'hev1', '-avoid_negative_ts', 'disabled',
                           '-video_track_timescale', str(plan['timescale']), '-movie_timescale', str(plan['movie_scale']),
                           '-movflags', '+faststart', str(target)]
                _run(processor, command)
                remuxed.append(target)
                remuxed_infos.append(_probe(processor, target))
            listing = scratch / 'parts.ffconcat'
            lines = ['ffconcat version 1.0']
            for file, info in zip(remuxed, remuxed_infos):
                escaped = str(file).replace("'", "'\\''")
                lines += ["file '" + escaped + "'", 'option analyzeduration 60000000',
                          'option probesize 100000000', 'duration ' + info['format']['duration']]
            listing.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'error', '-n', '-f', 'concat',
                       '-safe', '0', '-auto_convert', '0', '-i', str(listing), '-map', '0:v:0',
                       '-map', '0:a:0', '-c', 'copy', '-tag:v', 'hev1', '-avoid_negative_ts', 'make_zero',
                       '-video_track_timescale', str(plan['timescale']), '-movie_timescale', str(plan['movie_scale']),
                       '-movflags', '+faststart', str(temporary)]
            _run(processor, command)
            processor.checkpoint('verifying')
            output_info = _probe(processor, temporary)
            video = next(s for s in output_info['streams'] if s.get('codec_type') == 'video')
            if (video.get('codec_name'), video.get('codec_tag_string'), video.get('width'), video.get('height')) != (
                    'hevc', 'hev1', plan['videos'][0]['width'], plan['videos'][0]['height']):
                raise ValueError('兼容合并成品的视频参数不一致；分 P 保留')
            expected_duration = sum(float(info['format']['duration']) for info in remuxed_infos)
            if abs(float(output_info['format']['duration']) - expected_duration) > max(1.1, len(inputs) * .25):
                raise ValueError('兼容合并成品时长不一致；分 P 保留')
            video_proof = _compare_stream(processor, inputs, temporary, 'video', scratch)
            audio_proof = _compare_stream(processor, inputs, temporary, 'audio', scratch)
            tolerance = max(Fraction(1, 20), Fraction(2048, plan['audio_rate']))
            for video_start, audio_start in zip(video_proof['starts'], audio_proof['starts']):
                if abs((audio_start[0] - video_start[0]) - (audio_start[1] - video_start[1])) > tolerance:
                    raise ValueError('分 P 的音画起始时序不一致；分 P 保留')
            boundaries = _boundaries(processor, temporary, remuxed_infos, plan['videos'])
            frames = media_integrity.output_decode(processor, temporary, job['id'])
            if frames != video_proof['packets']:
                raise ValueError('合并成品解码帧数与画面包数不一致；分 P 保留')
            for part in inputs:
                unchanged(part, processor)
            with temporary.open('rb+') as file:
                os.fsync(file.fileno())
            proof = {'parts': len(inputs), 'skipped': json.loads(record['skipped']),
                     'duration': float(output_info['format']['duration']), 'expected_duration': expected_duration,
                     'packet_counts': [video_proof['packets'], audio_proof['packets']],
                     'payload_hashes': {'video_without_parameter_sets': video_proof['sha256'],
                                        'audio': audio_proof['sha256']},
                     'video_parameter_sets': 'in_band_with_color_boundary_checks',
                     'max_pts_deviation_seconds': max(video_proof['max_pts_deviation_seconds'],
                                                      audio_proof['max_pts_deviation_seconds']),
                     'max_pts_tolerance_seconds': max(video_proof['max_pts_tolerance_seconds'],
                                                      audio_proof['max_pts_tolerance_seconds']),
                     'full_output_decode': True, 'decoded_video_frames': frames, 'boundaries': boundaries,
                     'retained_parts_reason': 'mixed_hevc_parameter_sets', 'verified_at': time.time()}
            with processor.publication() as db:
                for part in inputs:
                    unchanged(part, processor)
                os.link(temporary, destination)
                temporary.unlink()
                sync_directory(destination.parent)
                stat = destination.stat()
                db.execute('UPDATE merge_jobs SET verification=?,delete_parts=0 WHERE id=?',
                           (json.dumps(proof, ensure_ascii=False), job['id']))
                db.execute("UPDATE jobs SET status='published',output=?,output_size=?,output_mtime=?,updated=? WHERE id=?",
                           (str(destination), stat.st_size, stat.st_mtime_ns, time.time(), job['id']))
            with processor.connect() as db:
                published = dict(db.execute('SELECT * FROM jobs WHERE id=?', (job['id'],)).fetchone())
                saved = dict(db.execute('SELECT * FROM merge_jobs WHERE id=?', (job['id'],)).fetchone())
            finish(processor, published, saved)
    finally:
        if temporary.exists() and not temporary.is_symlink():
            temporary.unlink()
