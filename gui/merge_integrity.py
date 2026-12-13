from fractions import Fraction
import json
import os
import re
import shutil
import subprocess
import time


class IntegrityError(ValueError):
    pass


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
        # Re-encoded streams can expose duplicate output DTS while every input
        # packet decodes successfully. Ignore only that null-muxer warning;
        # decoder errors still fail closed.
        _run(
            processor,
            command,
            stdout=subprocess.DEVNULL,
            allow_null_muxer_timestamp_warnings=True,
        )
        return _progress(progress.read_bytes())
    except (IntegrityError, OSError) as exc:
        raise IntegrityError(f'成品完整解码失败：{exc}；原文件保留') from exc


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
