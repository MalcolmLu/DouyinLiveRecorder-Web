"""One-shot library HEVC batch that yields to every recorder queue operation.

Run in a separate container with only the requested library mounted read/write.
No Docker socket, network access or recorder restart is required.
"""
import argparse
from contextlib import nullcontext
from fractions import Fraction
import hashlib
import importlib.util
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import queue_control
import media_integrity
from library_policy import retention_details
from platform_utils import acquire_lock
from shared import read_json, write_json

VIDEO_SUFFIXES = {'.mp4', '.mkv', '.flv', '.ts', '.mts', '.m2ts', '.mov', '.avi', '.webm', '.m4v', '.wmv'}
LOG = logging.getLogger('library_h265')


class PriorityGate:
    def __init__(self, database, required_sessions=(), *, historical_database=None):
        self.database = Path(database)
        self.historical_database = Path(historical_database) if historical_database is not None else None
        if not isinstance(required_sessions, (list, tuple)) or len(required_sessions)>10000 or any(
                not isinstance(value,str) or not re.fullmatch(r'[0-9a-f]{64}',value) for value in required_sessions):
            raise ValueError('Invalid prerequisite merge sessions')
        self.required_sessions = list(dict.fromkeys(required_sessions))
        self.connection = None
        self.history_connection = None
        self.lock = threading.Lock()
        self.last_warning = 0

    def reason(self):
        return self.reason_for(None, 'primary')

    def reason_for(self, job_id, role, history_db=None):
        with self.lock:
            return self._reason(job_id, role, history_db)

    def encoder_demand(self):
        """Let runnable live work take the encoder while history keeps its progress."""
        with self.lock:
            try:
                if self.connection is None:
                    return 'primary_unavailable'
                db = self.connection
                state = queue_control.snapshot(db)
                if not state['online'] or state['mode'] != 'running':
                    return 'primary_unavailable'
                if any(worker['phase'] in ('starting', 'preparing', 'encoding', 'waiting_encoder')
                       for worker in state['workers']):
                    return 'primary_busy'
                active = db.execute("SELECT count(*) FROM jobs WHERE status IN ('running','published')").fetchone()[0]
                if (active < min(queue_control.MAX_TASKS, state['max_workers']) and
                        (not active or state['parallel_wait_reason'] not in ('memory', 'storage')) and
                        queue_control.next_runnable(db, include_published=False) is not None):
                    return 'primary_busy'
                return None
            except (OSError, sqlite3.Error, KeyError):
                self.close()
                return 'primary_unavailable'

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        if self.history_connection is not None:
            self.history_connection.close()
            self.history_connection = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _history_allowed(self, db, job_id, role, capacity):
        marker = db.execute('SELECT priority_job_id FROM queue_control WHERE id=1').fetchone()[0]
        owners = []
        if marker and queue_control.priority_status(db, marker) in ('queued', 'running', 'published'):
            owners.append(('priority', marker))
        # A promoted worker can finish encoding after its marker is cleared and
        # continue into verification. Keep that live worker in the shared
        # capacity accounting, otherwise its next checkpoint mistakes the
        # ordinary worker for an unrelated task and pauses the verifier.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='queue_priority_worker'").fetchone():
            promoted = db.execute(
                'SELECT job_id,phase,heartbeat,protocol FROM queue_priority_worker WHERE id=1'
            ).fetchone()
            now = time.time()
            if (promoted and promoted['job_id'] and promoted['protocol'] == queue_control.PROTOCOL
                    and promoted['phase'] != 'offline'
                    and 0 <= now - promoted['heartbeat'] < 15
                    and queue_control.priority_status(db, promoted['job_id']) in ('running', 'published')
                    and ('priority', promoted['job_id']) not in owners):
                owners.append(('priority', promoted['job_id']))
        ordinary = []
        for name, owner in [('queue_worker','primary'), ('queue_parallel_worker','parallel'),
                            ('queue_parallel_worker2','parallel2')]:
            row = db.execute('SELECT job_id,phase FROM ' + name + ' WHERE id=1').fetchone()
            if row and row['job_id'] and row['phase'] != 'offline' and queue_control.priority_status(db, row['job_id']) in ('running','published'):
                ordinary.append((owner, row['job_id'], row['phase']))
        # Keep completed encodes verifying while live takes the encoder.
        ordinary.sort(key=lambda item: item[2] not in ('verifying', 'publishing', 'finalizing'))
        owners.extend((owner, identifier) for owner, identifier, _ in ordinary)
        if job_id is not None and job_id == marker:
            return capacity > 0
        if job_id is not None:
            return (role, job_id) in owners[:capacity]
        if role == 'primary' and marker and queue_control.priority_status(db, marker) == 'queued':
            return capacity > 0
        return len(owners) < capacity and all(owner != role for owner, _ in owners)

    def _reason(self, job_id=None, role='primary', history_db=None):
        try:
            if self.connection is None:
                self.connection = sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True,
                                                   timeout=.2, isolation_level=None, check_same_thread=False)
                self.connection.execute('PRAGMA query_only=ON')
            db = self.connection
            # Keep a read-only WAL client open so SQLite's coordination files
            # remain available through a read-only Docker bind mount. Each
            # SELECT is autocommitted and observes the latest primary state.
            if db is not None:
                db.row_factory = sqlite3.Row
                state = queue_control.snapshot(db)
                if not state['online'] or state['phase'] == 'maintenance':
                    self.close()
                    return 'primary_unavailable'
                if state['mode'] != 'running':
                    return 'primary_paused'
                if self.required_sessions:
                    placeholders=','.join('?' for _ in self.required_sessions)
                    completed=db.execute("SELECT count(*) FROM merge_sessions JOIN jobs ON jobs.id=merge_sessions.job_id "
                                         "WHERE merge_sessions.id IN ("+placeholders+") AND jobs.status='done'",
                                         self.required_sessions).fetchone()[0]
                    if completed!=len(self.required_sessions):
                        return 'primary_prerequisites'
                if self.historical_database is None:
                    if db.execute("SELECT 1 FROM jobs WHERE status IN ('queued','running','published') LIMIT 1").fetchone() or state['phase'] != 'idle':
                        return 'primary_busy'
                else:
                    capacity = queue_control.MAX_TASKS - queue_control.live_demand(db)
                    if capacity <= 0:
                        return 'primary_busy'
                    if capacity < queue_control.MAX_TASKS:
                        if history_db is None:
                            if self.history_connection is None:
                                self.history_connection = sqlite3.connect(self.historical_database.as_uri() + '?mode=ro', uri=True,
                                                                          timeout=.2, isolation_level=None, check_same_thread=False)
                                self.history_connection.row_factory = sqlite3.Row
                                self.history_connection.execute('PRAGMA query_only=ON')
                            history_db = self.history_connection
                        if not self._history_allowed(history_db, job_id, role, capacity):
                            return 'primary_busy'
            return None
        except (OSError, sqlite3.Error, KeyError) as exc:
            # Missing/stale primary state never permits competing GPU work.
            self.close()
            if time.monotonic() - self.last_warning > 60:
                LOG.warning('Primary queue read unavailable: %s; background work waits', exc)
                self.last_warning = time.monotonic()
            return 'primary_unavailable'


class PriorityControl(queue_control.JobControl):
    def __init__(self, *args, gate, **kwargs):
        kwargs.setdefault('encoder_lock', Path(args[0]).parent / 'shared-encoder.lock')
        super().__init__(*args, **kwargs)
        self.gate = gate
        self.last_reason = None

    def wait_reason(self, mode, waiting_priority):
        if mode == "paused":
            return "paused"
        # A completed encode can continue through publication and verification
        # while another task uses the shared encoder. The three-task budget is
        # enforced by admission; yielding here caused verifiers to stall behind
        # a released priority marker.
        if self.phase in ("verifying", "publishing", "finalizing"):
            return None
        role = 'priority' if self.priority_worker else 'parallel2' if self.parallel_worker == 2 else 'parallel' if self.parallel_worker else 'primary'
        reason_for = getattr(type(self.gate), 'reason_for', None)
        gate_reason = lambda: self.gate.reason_for(self.job_id, role) if callable(reason_for) else self.gate.reason()
        reason = super().wait_reason(mode, waiting_priority) or gate_reason()
        demand = getattr(type(self.gate), 'encoder_demand', None)
        if reason is None and self.phase == 'encoding' and callable(demand):
            reason = self.gate.encoder_demand()
        if reason != self.last_reason:
            if reason or self.last_reason:
                LOG.info('Priority %s job=%s', reason or 'resumed', self.job_id)
            self.last_reason = reason
        return reason

    def wait_phase(self, reason):
        if reason in ('paused', 'priority_wait'):
            return reason
        return 'waiting_prerequisites' if reason == 'primary_prerequisites' else 'waiting_priority'


def safe_path(root, file, strict=True):
    root, file = Path(root).resolve(strict=True), Path(file)
    file.relative_to(root)
    # Reject symlink ancestors too; resolving first would hide them.
    for part in [file, *file.parents]:
        if part == root:
            break
        if part.is_symlink():
            raise ValueError('Symbolic links are excluded; original retained')
    resolved = file.resolve(strict=strict)
    resolved.relative_to(root)
    return resolved


def processor(config, root, home=None):
    config, root = Path(config).resolve(), Path(root).resolve(strict=True)
    bundled = Path(__file__).with_name('library_processor.py')
    source = Path(os.environ.get('LIBRARY_PROCESSOR', str(bundled if bundled.is_file() else Path(__file__).parent.parent / 'h265/postprocess.py')))
    spec = importlib.util.spec_from_file_location('library_processor_instance', source)
    p = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(p)
    p.HOME = Path(home) if home else config / 'library/h265'
    p.DB, p.ROOT = p.HOME / 'queue.sqlite3', root
    p.RUNTIME = config / 'h265/runtime/usr/lib/x86_64-linux-gnu'
    p.LOG = LOG
    p.LOW_PRIORITY_MEDIA_CHECKS = True
    p.recording_roots = lambda *_: [root]
    return p


def migrate(p):
    with p.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS library_batch(id INTEGER PRIMARY KEY CHECK(id=1),'
                   'root TEXT NOT NULL,label TEXT NOT NULL,created REAL NOT NULL,sidecars INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS library_files(id TEXT PRIMARY KEY,destination TEXT,'
                   'verification TEXT,already_hevc INTEGER NOT NULL DEFAULT 0,retry_requested INTEGER NOT NULL DEFAULT 0)')


def seed(p, label='录播姬历史录像'):
    migrate(p)
    with p.connect() as db:
        if db.execute('SELECT 1 FROM library_batch').fetchone():
            raise ValueError('This batch was already imported; no rescan was performed')
    videos, sidecars = [], 0
    for base, dirs, files in os.walk(p.ROOT, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not Path(base, d).is_symlink())
        for name in sorted(files):
            path = Path(base, name)
            if name.startswith('.') or path.is_symlink():
                continue
            if path.suffix.lower() not in VIDEO_SUFFIXES:
                sidecars += 1
                continue
            path = safe_path(p.ROOT, path)
            stat = path.stat()
            if path.is_file():
                videos.append((path, stat))
    created = time.time()
    videos.sort(key=lambda item: (item[1].st_size, str(item[0])))
    with p.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO library_batch VALUES(1,?,?,?,?)', (str(p.ROOT), label, created, sidecars))
        for path, stat in videos:
            identifier = hashlib.sha256(f'{path}\0{stat.st_size}\0{stat.st_mtime_ns}'.encode()).hexdigest()
            db.execute('INSERT INTO jobs(id,source,size,mtime,delete_source,h264,created,updated) VALUES(?,?,?,?,1,0,?,?)',
                       (identifier, str(path), stat.st_size, stat.st_mtime_ns, created, created))
            db.execute('INSERT INTO library_files(id) VALUES(?)', (identifier,))
            queue_control.append_job(db, identifier)
    return {'videos': len(videos), 'bytes': sum(s.st_size for _, s in videos), 'sidecars_retained': sidecars}


def stream_info(p, file, packets=False):
    command = ['ffprobe', '-v', 'error', '-analyzeduration', '60000000', '-probesize', '100000000']
    if packets:
        command += ['-count_packets']
    command += ['-show_streams', '-show_format', '-of', 'json', str(file)]
    try:
        result = p.run_process(command, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=scan_limit(file.stat().st_size))
        return json.loads(result.stdout)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b'').decode(errors='replace')[-2000:]
        raise ValueError(f'FFprobe failed ({exc.returncode}): {detail}; original retained') from exc


def video_dts_sample(source, limit=12000):
    """Detect FLV video clocks that cannot drive a monotonic MP4 muxer."""
    command = [
        'ffprobe', '-v', 'error', '-select_streams', 'v:0',
        '-show_packets', '-show_entries', 'packet=dts_time',
        '-of', 'csv=p=0', str(source),
    ]
    if os.name != 'nt' and shutil.which('nice'):
        command[0:0] = [shutil.which('nice'), '-n', '10']
    command[-1:-1]=['-read_intervals',f'%+#{limit}']
    sample_result=subprocess.run(command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE,text=True,timeout=300)
    if sample_result.returncode:
        raise ValueError('Video timestamp sample failed: '+sample_result.stderr[-2000:]+'; original retained')
    values=[]
    missing=0
    for line in sample_result.stdout.splitlines()[:limit]:
        try:
            values.append(float(line.strip().strip(',')))
        except ValueError:
            missing+=1

    regressions = duplicates = longest_equal_run = 0
    equal_run = 0
    previous = None
    for value in values:
        if previous is not None:
            if value < previous:
                regressions += 1
                equal_run = 0
            elif value == previous:
                duplicates += 1
                equal_run += 1
                longest_equal_run = max(longest_equal_run, equal_run)
            else:
                equal_run = 0
        else:
            equal_run = 1
            longest_equal_run = 1
        previous = value
    observed = len(values) + missing
    if observed < 20:
        raise ValueError('Video timestamp sample is too short; original retained')
    bad = regressions + duplicates + missing
    return {
        'sampled_packets': observed,
        'parsed_packets': len(values),
        'missing_packets': missing,
        'dts_regressions': regressions,
        'duplicate_dts': duplicates,
        'longest_equal_run': longest_equal_run,
        'bad_fraction': bad / observed,
        'needs_repair': (
            bad > max(20, observed // 50)
            or longest_equal_run >= 30
        ),
    }


def frame_rate(value):
    try:
        numerator, denominator = str(value).split('/', 1)
        rate = Fraction(int(numerator), int(denominator))
    except (AttributeError, ValueError, ZeroDivisionError):
        raise ValueError('Video frame rate is not usable; original retained')
    if rate <= 0 or rate > 120:
        raise ValueError('Video frame rate is outside the supported range; original retained')
    return rate


def video_frame_count(p, source):
    """Count decoded pictures before rebuilding a damaged video clock."""
    result = p.run_process(
        [
            'ffprobe', '-v', 'error', '-select_streams', 'v:0',
            '-count_frames', '-show_entries', 'stream=nb_read_frames',
            '-of', 'json', str(source),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=scan_limit(source.stat().st_size),
    )
    try:
        streams = json.loads(result.stdout).get('streams', [])
        frames = int(streams[0]['nb_read_frames'])
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('Video frame count is unavailable; original retained') from exc
    if frames <= 0:
        raise ValueError('Video frame count is empty; original retained')
    return frames


def audio_frame_count(p, source):
    """Count decoded AAC frames when duplicate packet timestamps are unsafe."""
    result = p.run_process(
        [
            'ffprobe', '-v', 'error', '-select_streams', 'a:0',
            '-count_frames', '-show_entries', 'stream=nb_read_frames',
            '-of', 'json', str(source),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=scan_limit(source.stat().st_size),
    )
    try:
        streams = json.loads(result.stdout).get('streams', [])
        frames = int(streams[0]['nb_read_frames'])
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('AAC frame count is unavailable; original retained') from exc
    if frames <= 0:
        raise ValueError('AAC frame count is empty; original retained')
    return frames


def audio_packet_clock_sample(p, source):
    """Measure AAC packet timestamps before rewriting a broken FLV clock."""
    command = [
        'ffprobe', '-v', 'error', '-select_streams', 'a:0',
        '-show_entries', 'packet=dts_time', '-of', 'csv=p=0', str(source),
    ]
    result = p.run_process(
        command,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=scan_limit(source.stat().st_size),
    )
    count = missing = backwards = equal = forward = 0
    previous = None
    equal_run = 0
    longest_equal_run = 0
    first = None
    for raw in result.stdout.decode(errors='strict').splitlines():
        value = raw.strip().strip(',')
        try:
            current = Fraction(value) if value and value != 'N/A' else None
        except (ValueError, ZeroDivisionError):
            current = None
        if current is None:
            missing += 1
            continue
        if first is None:
            first = current
        if previous is not None:
            delta = current - previous
            if delta < 0:
                backwards += 1
            elif delta == 0:
                equal += 1
            else:
                forward += 1
        if current == previous:
            equal_run += 1
            longest_equal_run = max(longest_equal_run, equal_run + 1)
        else:
            equal_run = 0
        previous = current
        count += 1
    if count <= 0:
        raise ValueError('AAC packet clock scan found no packets; original retained')
    needs_repair = (
        missing > max(20, count // 1000)
        or backwards > 20
        or equal > max(20, count // 1000)
        or longest_equal_run >= 30
    )
    return {
        'packets': count,
        'missing_timestamps': missing,
        'backwards': backwards,
        'equal': equal,
        'forward': forward,
        'longest_equal_run': longest_equal_run,
        'first_timestamp_seconds': float(first or 0),
        'last_timestamp_seconds': float(previous or 0),
        'needs_repair': needs_repair,
    }


def audio_clock_sample(p, source, info):
    """Detect AAC clocks whose packet timestamps are corrupt or frozen."""
    try:
        container_duration = Fraction(info['format']['duration'])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    if container_duration <= 0:
        return None
    audios = [
        stream
        for stream in info.get('streams', [])
        if stream.get('codec_type') == 'audio'
    ]
    if len(audios) != 1:
        return None
    audio = audios[0]
    if audio.get('codec_name') != 'aac':
        return None
    try:
        sample_rate = int(audio['sample_rate'])
        packets = int(audio['nb_read_packets'])
    except (KeyError, TypeError, ValueError):
        return None
    if sample_rate <= 0 or packets <= 0:
        return None
    expected_duration = Fraction(packets * 1024, sample_rate)
    # Long recordings can hide a ten-minute timestamp freeze behind a small
    # percentage. A discrepancy larger than several AAC frames still warrants
    # a packet-clock scan; the scan, not this prefilter, decides repair.
    excess = expected_duration - container_duration
    threshold = Fraction(5)
    if excess <= threshold:
        return None
    packet_clock = audio_packet_clock_sample(p, source)
    if packet_clock['packets'] != packets:
        raise ValueError(
            'AAC packet clock scan count changed; original retained'
        )
    if not packet_clock['needs_repair']:
        return None
    source_frames = audio_frame_count(p, source)
    decoded_duration = Fraction(source_frames * 1024, sample_rate)
    timestamp_repair = source_frames == packets
    return {
        'kind': 'aac_1024_sample_clock',
        'method': (
            'packet_cfr' if timestamp_repair else 'decoded_monotonic'
        ),
        'sample_rate': sample_rate,
        'packets': packets,
        'source_frames': source_frames,
        'source_container_duration_seconds': float(container_duration),
        'expected_duration_seconds': float(
            expected_duration if timestamp_repair else decoded_duration
        ),
        'decoded_duration_seconds': float(decoded_duration),
        'excess_duration_seconds': float(excess),
        'threshold_seconds': float(threshold),
        'packet_clock': packet_clock,
        'repair': (
            'preserve AAC payloads and assign a monotonic 1024-sample clock'
            if timestamp_repair
            else 'decode and re-encode AAC on its natural monotonic sample clock'
        ),
    }


def destination_for(source, info, identifier):
    streams = info.get('streams', [])
    # Matroska preserves subtitle/attachment tracks and audio such as PCM/Vorbis.
    extra = any(s.get('codec_type') not in ('video', 'audio') or
                (s.get('codec_type') == 'audio' and s.get('codec_name') not in ('aac', 'mp3', 'ac3', 'eac3', 'alac')) for s in streams)
    suffix = '.mkv' if extra or source.suffix.lower() == '.mkv' else '.mp4'
    destination = source.with_suffix(suffix)
    if destination != source and destination.exists():
        destination = source.with_name(source.stem + '.H265-' + identifier[:8] + suffix)
    if destination != source and destination.exists():
        raise FileExistsError('H.265 destination already exists; both files retained')
    return destination


def verify_streams(
    p,
    job,
    source,
    output,
    *,
    video_clock_repair=None,
    audio_clock_repair=None,
):
    before, after = stream_info(p, source, True), stream_info(p, output, True)
    original, encoded = before['streams'], after['streams']
    original_audio = [
        stream for stream in original if stream.get('codec_type') == 'audio'
    ]
    encoded_audio = [
        stream for stream in encoded if stream.get('codec_type') == 'audio'
    ]
    if len(original) != len(encoded):
        raise ValueError('Library verification: stream count changed; original retained')
    counts = []
    packet_accounting = []
    progress_path = p.state_home() / 'progress.txt'
    progress = {}
    if progress_path.is_file():
        progress = dict(
            line.split('=', 1)
            for line in progress_path.read_text(errors='replace').splitlines()
            if '=' in line
        )
    encoded_video_frames = int(progress.get('frame', '0') or 0)
    for first, second in zip(original, encoded):
        kind = first.get('codec_type')
        if second.get('codec_type') != kind:
            raise ValueError('Library verification: stream order changed; original retained')
        keys = ('width', 'height') if kind == 'video' else ('codec_name', 'sample_rate', 'channels', 'channel_layout')
        if any(first.get(k) != second.get(k) for k in keys):
            raise ValueError(f'Library verification: {kind} parameters changed; original retained')
        if kind == 'video' and second.get('codec_name') != 'hevc':
            raise ValueError('Library verification: video is not HEVC; original retained')
        a, b = first.get('nb_read_packets'), second.get('nb_read_packets')
        audio_count_repair = bool(
            kind == 'audio'
            and audio_clock_repair
            and audio_clock_repair.get('method') == 'decoded_monotonic'
        )
        if kind == 'video' and video_clock_repair:
            if progress.get('progress') != 'end' or encoded_video_frames <= 0:
                raise ValueError('Video timestamp repair progress is incomplete; original retained')
            expected_frames = int(video_clock_repair.get('source_frames') or 0)
            source_packets = int(video_clock_repair.get('source_packets') or 0)
            if expected_frames <= 0 or source_packets <= 0:
                raise ValueError('Video timestamp repair frame proof is missing; original retained')
            if encoded_video_frames != expected_frames:
                raise ValueError(
                    f'Library verification: repaired frame count changed '
                    f'({expected_frames}/{encoded_video_frames}); original retained'
                )
            if int(b or 0) != encoded_video_frames:
                raise ValueError(
                    f'Library verification: repaired video packets differ from encoded frames '
                    f'({encoded_video_frames}/{b}); original retained'
                )
            counts.append(int(b))
            continue
        if (
            (a != b and not audio_count_repair)
            or (kind in ('video', 'audio') and (a is None or int(a) <= 0))
        ):
            if kind == 'video' and a and b and str(a).isdigit() and str(b).isdigit() and int(a) > int(b):
                audit = media_integrity.classify_avc_packet_difference(
                    p, source, first, int(a) - int(b), job
                )
                if (audit and audit.get('matches_known')
                        and audit.get('config_packets') == int(a) - int(b)
                        and audit.get('picture_packets') == int(b)):
                    packet_accounting.append({
                        'source_packets': a,
                        'encoded_packets': b,
                        'excluded_avc_configuration_packets': audit['config_packets'],
                        'config_examples': audit['examples']['config'],
                    })
                    a = b
            if a != b:
                raise ValueError(f'Library verification: {kind} packet counts differ ({a}/{b}); original retained')
        counts.append(b if audio_count_repair else a)
    p.checkpoint('verifying')
    try:
        decoded_frames = media_integrity.output_decode(p, output, job['id'])
    except media_integrity.IntegrityError as exc:
        raise ValueError(
            'Library verification: output decode failed: ' + str(exc)
        ) from exc
    if video_clock_repair and decoded_frames != counts[0]:
        raise ValueError(
            f'Library verification: repaired decoded-frame count differs '
            f'({decoded_frames}/{counts[0]}); original retained'
        )
    if audio_clock_repair and audio_clock_repair.get('method') == 'decoded_monotonic':
        decoded_audio = media_integrity.decoded_audio_span(
            p, output, job['id']
        )
        expected_audio_duration = float(
            audio_clock_repair['decoded_duration_seconds']
        )
        if abs(decoded_audio['duration_seconds'] - expected_audio_duration) > 1.0:
            raise ValueError(
                'Library verification: decoded audio duration changed '
                f"({expected_audio_duration}/{decoded_audio['duration_seconds']}); "
                'original retained'
            )
        audio_proof = [{
            'packets': int(encoded_audio[0].get('nb_read_packets') or 0),
            'timestamp_mode': 'decoded_aac_monotonic',
            'source_packets': int(original_audio[0].get('nb_read_packets') or 0),
            'source_frames': int(audio_clock_repair.get('source_frames') or 0),
            'expected_duration_seconds': expected_audio_duration,
            'decoded_audio': decoded_audio,
            'full_decode': True,
            'relative_pts_checked': True,
        }]
    else:
        audio_proof = media_integrity.compare_audio(
            p,
            source,
            output,
            original,
            encoded,
            job['id'],
            audio_clock_repair=audio_clock_repair,
        )
    proof = {'verified_at': time.time(), 'packet_counts': counts, 'full_output_decode': True,
             'decoded_video_frames': decoded_frames, 'video_timebase': 'demux',
             'codec': 'hevc', 'audio_payloads': audio_proof,
             'flv_packet_accounting': packet_accounting,
             'video_clock_repair': video_clock_repair,
             'audio_clock_repair': audio_clock_repair}
    with p.connect() as db:
        db.execute('UPDATE library_files SET verification=? WHERE id=?', (json.dumps(proof), job['id']))


class SourceBusy(Exception):
    pass


class NoSpaceSaved(Exception):
    def __init__(self, candidate_size):
        self.candidate_size = candidate_size
        super().__init__('Verified conversion is not smaller; original retained')


# One low priority preflight lane, independent of encoder and verifier leases.
SCAN_VERSION = 1

def scan_limit(size):
    return min(7*86400, max(7200, 3600 + size // (512*1024)))

def cache_key(job):
    return [SCAN_VERSION,job['id'],job['source'],job['size'],job['mtime']]

def cached(p, job):
    data = read_json(p.HOME/'preflight'/(job['id']+'.json'), {}) or {}
    if data.get('key') == cache_key(job) and isinstance(data.get('result'),list) and len(data['result'])==3:
        return data['result']

class ScanInterrupted(Exception):
    pass

class Scanner:
    def __init__(self,p,job,stop):
        self.p,self.job,self.stop=p,job,stop
        self.path=p.HOME/'preflight'/'active.json'
        self.stage='probe'
        self.percent=0
        self.last=0
        self.started=time.time()

    def report(self,paused=False,force=False):
        if not force and time.monotonic()-self.last<3:
            return
        self.last=time.monotonic()
        write_json(self.path,dict(job_id=self.job['id'],name=Path(self.job['source']).name,
            size=self.job['size'],mtime=self.job['mtime'],kind='preflight',stage=self.stage,
            started=self.started,updated=time.time(),paused=paused,percent=round(self.percent,2)))

    def check(self,proc=None):
        suspended=False
        while True:
            if self.stop():
                raise ScanInterrupted()
            mode,marker,status=self.db.execute('SELECT mode,priority_job_id,status FROM queue_control,jobs WHERE jobs.id=?',(self.job['id'],)).fetchone() or (None,None,None)
            if status not in ('queued','preflight','running') or mode not in ('running','paused'):
                raise ScanInterrupted()
            if mode=='running':
                if suspended and proc and proc.poll() is None:
                    proc.send_signal(signal.SIGCONT)
                return suspended
            if not suspended and proc and proc.poll() is None:
                proc.send_signal(signal.SIGSTOP)
            suspended=True
            self.report(True)
            time.sleep(1)

    def run_process(self,cmd,**opts):
        opts.pop('timeout',None)
        check=opts.pop('check',False)
        size=self.job['size']
        if '-count_frames' in cmd and 'v:0' in cmd:
            self.stage,lo,hi='video',10,90
            cmd=cmd[:1]+['-threads','2']+cmd[1:]
        elif '-count_frames' in cmd:
            self.stage,lo,hi='audio',95,99.99
        elif '-show_entries' in cmd:
            self.stage,lo,hi='audio_clock',90,95
        else:
            self.stage,lo,hi='probe',0,10
        self.percent=lo
        self.check()
        self.report(force=True)
        proc=subprocess.Popen(cmd,**opts)
        elapsed=idle=offset=0
        last=time.monotonic()
        try:
            while True:
                try:
                    stdout,stderr=proc.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                paused=self.check(proc)
                now=time.monotonic()
                delta=0 if paused else now-last
                last=now
                elapsed+=delta
                idle+=delta
                try:
                    for f in Path('/proc',str(proc.pid),'fd').iterdir():
                        if os.readlink(f)==self.job['source']:
                            pos=int((f.parent.parent/'fdinfo'/f.name).read_text().split()[1])
                            if pos>offset:
                                offset=pos
                                idle=0
                                self.percent=lo+(hi-lo)*min(.9999,pos/max(size,1))
                            break
                except (OSError,ValueError,IndexError):
                    pass
                self.report()
                if elapsed>scan_limit(size) or (Path('/proc/self/fdinfo').exists() and idle>1800):
                    raise TimeoutError('预检超过安全时限或 30 分钟读取位置未推进，原片保留')
            if check and proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode,cmd,stdout,stderr)
            return subprocess.CompletedProcess(cmd,proc.returncode,stdout,stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    def perform(self):
        p,job=self.p,self.job
        self.db=sqlite3.connect(p.DB,timeout=30,isolation_level=None)
        try:
            self.check()
            source=safe_path(p.ROOT,job['source'])
            if not p.unchanged(source,job):
                raise ValueError('预检前源文件已变动，原片保留')
            if time.time()-source.stat().st_mtime<300 or p.opened_by_ffmpeg(source):
                raise SourceBusy()
            self.report(force=True)
            result=inspect_source(self,source)
            self.check()
            if not p.unchanged(source,job):
                raise ValueError('预检中源文件已变动，原片保留')
            write_json(self.path.with_name(job['id']+'.json'),dict(key=cache_key(job),result=result))
            self.stage,self.percent='ready',100
            self.report(force=True)
        finally:
            self.db.close()

def scan_loop(p,stop):
    directory=p.HOME/'preflight'
    directory.mkdir(exist_ok=True)
    with (directory/'scanner.lock').open('a') as lock:
        try:
            acquire_lock(lock,blocking=False)
        except BlockingIOError:
            # The temporary migration scanner owns this lock until the
            # previous supervisor exits. Do not start another media scan.
            while not stop():
                time.sleep(5)
                try:
                    acquire_lock(lock,blocking=False)
                    break
                except BlockingIOError:
                    continue
            if stop():
                return
        if hasattr(os, "nice"):
            os.nice(10)
        db=sqlite3.connect(p.DB,timeout=30,isolation_level=None)
        db.row_factory=sqlite3.Row
        while not stop():
            mode,marker=db.execute('SELECT mode,priority_job_id FROM queue_control WHERE id=1').fetchone()
            if mode!='running':
                if mode=='stopped':
                    db.execute("UPDATE jobs SET status='stopped',updated=? WHERE status='preflight'",(time.time(),))
                time.sleep(2)
                continue
            rows=db.execute("""SELECT jobs.* FROM jobs LEFT JOIN queue_order ON jobs.id=job_id
              WHERE status IN ('queued','preflight') ORDER BY status='preflight' DESC,
              jobs.id IS ? DESC,position IS NULL,position,created,jobs.id LIMIT 4""",(marker,)).fetchall()
            ready=[]
            pending=[]
            for row in rows:
                if cached(p,row):
                    ready.append(row['id'])
                    if row['status']=='preflight':
                        db.execute("UPDATE jobs SET status='queued',updated=? WHERE id=? AND status='preflight'",(time.time(),row['id']))
                else:
                    pending.append(row)
            state=directory/'ready.json'
            if read_json(state,None)!=ready:
                write_json(state,ready)
            if not pending:
                time.sleep(2)
                continue
            job=pending[0]
            try:
                Scanner(p,job,stop).perform()
            except ScanInterrupted:
                time.sleep(1)
            except SourceBusy:
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if db.execute("SELECT status FROM jobs WHERE id=?",(job['id'],)).fetchone()[0]=='queued':
                        queue_control.append_job(db,job['id'])
                        queue_control.clear_priority(db,job['id'])
                time.sleep(5)
            except sqlite3.OperationalError:
                LOG.exception('Temporary database problem, retrying preflight')
                time.sleep(5)
            except Exception as exc:
                LOG.exception('Preflight %s',job['id'])
                db.execute("""UPDATE jobs SET status='failed',error=?,updated=? WHERE id=?
                    AND status IN ('queued','preflight') AND size=? AND mtime=?""",
                    ('预检失败，原片保留 '+str(exc)[:500],time.time(),job['id'],job['size'],job['mtime']))
            finally:
                (directory/'active.json').unlink(missing_ok=True)
        db.close()


def inspect_source(p,source):
    info = stream_info(p, source, source.suffix.lower() == '.flv')
    videos = [s for s in info.get('streams', []) if s.get('codec_type') == 'video']
    if len(videos) != 1 or videos[0].get('disposition', {}).get('attached_pic'):
        raise ValueError('Expected one video stream; multiple videos/cover tracks require review; original retained')
    if videos[0].get('codec_name') == 'hevc':
        return info,None,None
    video_clock_repair = None
    audio_clock_repair = None
    if source.suffix.lower() == '.flv':
        sample = video_dts_sample(source)
        if sample['needs_repair']:
            rate = frame_rate(videos[0].get('avg_frame_rate'))
            video_clock_repair = {
                **sample,
                'frame_rate': str(rate),
                'time_base': str(Fraction(1, 1) / rate),
                'source_packets': int(videos[0].get('nb_read_packets') or 0),
                'source_frames': video_frame_count(p, source),
                'repair': 'monotonic output packet timestamps',
            }
            LOG.warning(
                'Video clock repair required file=%s sample=%s rate=%s',
                source.name, sample, rate,
            )
        audio_clock_repair = audio_clock_sample(p, source, info)
        if audio_clock_repair:
            LOG.warning(
                'Audio clock repair required file=%s sample=%s',
                source.name, audio_clock_repair,
            )
    return info,video_clock_repair,audio_clock_repair


def encode(p, job):
    source = safe_path(p.ROOT, job['source'])
    if time.time() - source.stat().st_mtime < 300 or p.opened_by_ffmpeg(source):
        raise SourceBusy()
    if not p.unchanged(source, job):
        raise ValueError('Source changed since batch import; original retained. Retry after recording finishes.')
    prepared=cached(p,job)
    if prepared is None:
        # Compatibility during rolling upgrades or standalone execution.
        prepared=inspect_source(p,source)
    info,video_clock_repair,audio_clock_repair=prepared
    videos=[s for s in info['streams'] if s.get('codec_type')=='video']
    if videos[0].get('codec_name') == 'hevc':
        p.probe(source)
        # The only existing HEVC copy is already the requested final format.
        with p.publication() as db:
            if not p.unchanged(source, job):
                raise ValueError('Source changed while checking HEVC; original retained')
            db.execute("UPDATE jobs SET status='done',output=source,output_size=size,output_mtime=mtime,error=NULL,updated=? WHERE id=?",
                       (time.time(), job['id']))
            db.execute('UPDATE library_files SET already_hevc=1 WHERE id=?', (job['id'],))
        LOG.info('Already HEVC; retained final file %s', source.relative_to(p.ROOT))
        return
    if shutil.disk_usage(source.parent).free < job['size'] * 2 + 512 * 1024 * 1024:
        raise ValueError('Not enough free space for safe conversion; original retained')
    destination = destination_for(source, info, job['id'])
    with p.connect() as db:
        db.execute('UPDATE library_files SET destination=? WHERE id=?', (str(destination), job['id']))
    def verify_candidate(original, candidate):
        verify_streams(
            p, job, original, candidate,
            video_clock_repair=video_clock_repair,
            audio_clock_repair=audio_clock_repair,
        )
        candidate_size = candidate.stat().st_size
        if candidate_size >= job['size']:
            # Raising inside the processor's verification callback makes its
            # normal cleanup discard only the unpublished candidate.
            raise NoSpaceSaved(candidate_size)

    try:
        p.encode(job, destination_override=destination, preserve_streams=True,
                 normalize_video_packets=video_clock_repair,
                 normalize_audio_clock=audio_clock_repair,
                 verify_output=verify_candidate)
    except NoSpaceSaved as decision:
        with p.publication() as db:
            if safe_path(p.ROOT, source) != source or not p.unchanged(source, job):
                raise ValueError('Source changed before retaining original; original retained')
            if p.opened_by_ffmpeg(source):
                raise SourceBusy()
            row = db.execute('SELECT verification FROM library_files WHERE id=?', (job['id'],)).fetchone()
            verified = json.loads(row['verification']) if row and row['verification'] else None
            if not isinstance(verified, dict) or not verified.get('full_output_decode'):
                raise ValueError('Candidate verification proof missing; original retained')
            proof = {'decision': 'retained_original', 'reason': 'not_smaller',
                     'source_size': job['size'], 'candidate_size': decision.candidate_size,
                     'candidate_verification': verified, 'decided_at': time.time()}
            db.execute("UPDATE jobs SET status='done',output=source,output_size=size,output_mtime=mtime,"
                       "error=NULL,updated=? WHERE id=?", (time.time(), job['id']))
            db.execute('UPDATE library_files SET destination=?,verification=? WHERE id=?',
                       (str(source), json.dumps(proof), job['id']))
        LOG.info('No space saved; retained original %s source_bytes=%s candidate_bytes=%s',
                 source.relative_to(p.ROOT), job['size'], decision.candidate_size)


def retry_requested(p):
    with p.connect() as db:
        rows = db.execute("SELECT jobs.*,library_files.verification FROM jobs JOIN library_files USING(id) "
                          "WHERE retry_requested=1 AND status IN ('failed','stopped','done')").fetchall()
        for job in rows:
            if job['status'] == 'done' and not retention_details(job['verification'])['retained_original']:
                db.execute('UPDATE library_files SET retry_requested=0 WHERE id=?', (job['id'],))
                continue
            try:
                source = safe_path(p.ROOT, job['source'])
                stat = source.stat()
                db.execute("UPDATE jobs SET size=?,mtime=?,status='queued',error=NULL,updated=? WHERE id=?",
                           (stat.st_size, stat.st_mtime_ns, time.time(), job['id']))
                queue_control.append_job(db, job['id'])
                db.execute('UPDATE library_files SET verification=NULL WHERE id=?', (job['id'],))
                db.execute('DELETE FROM deleted_jobs WHERE id=?', (job['id'],)) if db.execute("SELECT 1 FROM sqlite_master WHERE name='deleted_jobs'").fetchone() else None
                LOG.info('Retry requested %s', source.relative_to(p.ROOT))
            except (OSError, ValueError) as exc:
                db.execute('UPDATE jobs SET error=?,updated=? WHERE id=?', (str(exc), time.time(), job['id']))
                LOG.error('Retry rejected %s: %s', Path(job['source']).name, exc)
            db.execute('UPDATE library_files SET retry_requested=0 WHERE id=?', (job['id'],))


def run_priority_job(p, identifier, primary):
    p.HOME.mkdir(parents=True, exist_ok=True)
    with (p.HOME / 'priority-worker.lock').open('a') as lock:
        try:
            acquire_lock(lock, blocking=False)
        except BlockingIOError:
            return
        _run_priority_job(p, identifier, primary)


def _run_priority_job(p, identifier, primary):
    """Encode one promoted queued library file in an isolated worker process."""
    migrate(p)
    with p.connect() as db:
        job = queue_control.claim_priority(db, identifier)
        if job is None:
            return
    previous_state = p.STATE_HOME
    p.STATE_HOME = p.HOME / 'priority-state'
    p.STATE_HOME.mkdir(parents=True, exist_ok=True)
    prerequisites = read_json(p.HOME / 'prerequisites.json', {}).get('sessions', [])
    gate = PriorityGate(primary, prerequisites, historical_database=p.DB)
    token = 'priority:' + uuid.uuid4().hex
    with queue_control.priority_lifetime() as shutdown:
        p.JOB_CONTROL = PriorityControl(p.DB, token, identifier, shutdown, gate=gate, priority_worker=True)
        try:
            p.JOB_CONTROL.report('preparing', force=True)
            p.checkpoint('preparing')
            encode(p, job)
        except SourceBusy:
            with p.connect() as db:
                db.execute("UPDATE jobs SET status='queued',updated=? WHERE id=?", (time.time(), identifier))
                queue_control.append_job(db, identifier)
        except queue_control.JobStopped:
            with p.connect() as db:
                db.execute("UPDATE jobs SET status='stopped',error=NULL,updated=? WHERE id=? AND status='running'",
                           (time.time(), identifier))
        except queue_control.WorkerShutdown:
            with p.connect() as db:
                mode = db.execute('SELECT mode FROM queue_control WHERE id=1').fetchone()[0]
                db.execute("UPDATE jobs SET status=?,error=NULL,updated=? WHERE id=? AND status='running'",
                           ('stopped' if mode == 'stopped' else 'queued', time.time(), identifier))
        except Exception as exc:
            with p.connect() as db:
                db.execute("UPDATE jobs SET status='failed',error=?,updated=? WHERE id=? AND status='running'",
                           (str(exc), time.time(), identifier))
            LOG.error('Priority library job failed %s: %s', identifier, exc)
        finally:
            p.JOB_CONTROL.close()
            p.JOB_CONTROL = None
            gate.close()
            with p.connect() as db:
                queue_control.runtime(db, token, 'offline', priority=True)
                queue_control.clear_priority(db, identifier)
            for name in ('current-job.json', 'progress.txt'):
                (p.STATE_HOME / name).unlink(missing_ok=True)
            p.STATE_HOME = previous_state


def run_parallel_job(p, identifier, primary):
    """Process an already reserved historical job in an isolated worker."""
    p.HOME.mkdir(parents=True, exist_ok=True)
    token = os.environ.get('DLR_PARALLEL_TOKEN', '')
    if not token.startswith('parallel:'):
        return
    slot = int(os.environ.get('DLR_PARALLEL_SLOT', '1'))
    if slot not in (1, 2):
        return
    suffix = '' if slot == 1 else '2'
    with (p.HOME / ('parallel-worker' + suffix + '.lock')).open('a') as lock:
        try:
            acquire_lock(lock, blocking=False)
        except BlockingIOError:
            return
        with queue_control.priority_lifetime('DLR_PARALLEL_PARENT_PID') as shutdown:
            with p.connect() as db:
                job = queue_control.claim_reserved_parallel(db, identifier, token, slot)
            if job is None:
                return
            previous_state = p.STATE_HOME
            p.STATE_HOME = p.HOME / ('parallel' + suffix + '-state')
            p.STATE_HOME.mkdir(parents=True, exist_ok=True)
            prerequisites = read_json(p.HOME / 'prerequisites.json', {}).get('sessions', [])
            gate = PriorityGate(primary, prerequisites, historical_database=p.DB)
            p.JOB_CONTROL = PriorityControl(p.DB, token, identifier, shutdown, gate=gate, parallel_worker=slot)
            try:
                p.JOB_CONTROL.report('preparing', force=True)
                p.checkpoint('preparing')
                encode(p, job)
            except SourceBusy:
                with p.connect() as db:
                    db.execute("UPDATE jobs SET status='queued',updated=? WHERE id=?", (time.time(), identifier))
                    queue_control.append_job(db, identifier)
            except queue_control.JobStopped:
                with p.connect() as db:
                    db.execute("UPDATE jobs SET status='stopped',error=NULL,updated=? WHERE id=? AND status='running'",
                               (time.time(), identifier))
            except queue_control.WorkerShutdown:
                with p.connect() as db:
                    mode = db.execute('SELECT mode FROM queue_control WHERE id=1').fetchone()[0]
                    db.execute("UPDATE jobs SET status=?,error=NULL,updated=? WHERE id=? AND status='running'",
                               ('stopped' if mode == 'stopped' else 'queued', time.time(), identifier))
            except Exception as exc:
                with p.connect() as db:
                    db.execute("UPDATE jobs SET status='failed',error=?,updated=? WHERE id=? AND status='running'",
                               (str(exc), time.time(), identifier))
                LOG.error('Parallel library job failed %s: %s', identifier, exc)
            finally:
                p.JOB_CONTROL.close(); p.JOB_CONTROL = None; gate.close()
                with p.connect() as db:
                    queue_control.runtime(db, token, 'offline', parallel=slot)
                for name in ('current-job.json', 'progress.txt'):
                    (p.STATE_HOME / name).unlink(missing_ok=True)
                p.STATE_HOME = previous_state


def worker(p, primary):
    migrate(p)
    p.HOME.mkdir(parents=True, exist_ok=True)
    scratch = p.HOME / 'tmp'
    scratch.mkdir(exist_ok=True)
    # A timestamp-normalization reference can be as large as the original
    # recording. Keep it on the NAS volume rather than the container tmpfs.
    os.environ['TMPDIR'] = str(scratch)
    tempfile.tempdir = None
    with (p.HOME / 'worker.lock').open('a') as lock:
        try:
            acquire_lock(lock, blocking=False)
        except BlockingIOError:
            return
        handler = RotatingFileHandler(p.HOME / 'postprocess.log', maxBytes=5*1024*1024, backupCount=5)
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        LOG.addHandler(handler); LOG.setLevel(logging.INFO)
        token, stopped = uuid.uuid4().hex, [False]
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stopped.__setitem__(0, True))
        queue_control.wait_for_secondary_exit(p.HOME, lambda: stopped[0])
        (p.HOME / 'worker.pid').write_text(str(os.getpid()))
        prerequisites = read_json(p.HOME / 'prerequisites.json', {}).get('sessions', [])
        gate = PriorityGate(primary, prerequisites, historical_database=p.DB)
        with p.connect() as db:
            state = db.execute('SELECT mode,stop_job_id FROM queue_control WHERE id=1').fetchone()
            if state['mode'] == 'stopped':
                db.execute("UPDATE jobs SET status='stopped' WHERE status='running'")
            db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
        LOG.info('Library worker ready; recorder transcodes and merges have highest priority; scratch=%s', tempfile.gettempdir())
        command = [sys.executable, str(Path(__file__).resolve()), '--config', str(p.HOME.parent.parent),
                   '--root', str(p.ROOT), '--parallel-worker']
        parallel = queue_control.ParallelManagers([
            queue_control.ParallelManager(p.DB, command, p.HOME / ('parallel-worker' + ('' if slot == 1 else '2') + '.log'),
                admission=lambda db, role=('parallel' if slot == 1 else 'parallel2'): nullcontext(gate.reason_for(None, role, db)),
                slot=slot)
            for slot in (1, 2)])
        queue_control.SCAN_HOME = p.HOME
        scanner=None
        next_start=0
        try:
            while not stopped[0]:
                if (scanner is None or scanner.poll() is not None) and time.monotonic()>=next_start:
                    scanner=subprocess.Popen(command[:-1]+['--scanner'],env=dict(os.environ,DLR_SCAN_PARENT=str(os.getpid())))
                    next_start=time.monotonic()+10
                parallel.reap()
                safe_for_priority = parallel.safe_for_priority()
                retry_requested(p)
                with p.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    queue_control.release_priority(db)
                    mode = db.execute('SELECT mode FROM queue_control WHERE id=1').fetchone()[0]
                    reason = gate.reason() if mode == 'running' else None
                    job = None
                    if mode == 'running' and reason is None:
                        marker = db.execute('SELECT priority_job_id FROM queue_control WHERE id=1').fetchone()[0]
                        job = None if marker and not safe_for_priority else queue_control.next_primary_runnable(
                            db, priority_ready=bool(marker and safe_for_priority))
                        if job and job['status'] != 'published':
                            db.execute("UPDATE jobs SET status='running',updated=? WHERE id=?", (time.time(), job['id']))
                            db.execute('UPDATE queue_control SET order_revision=order_revision+1 WHERE id=1')
                    phase = mode if mode != 'running' else 'waiting_prerequisites' if reason == 'primary_prerequisites' else 'waiting_priority' if reason else 'preparing' if job else 'idle'
                    queue_control.runtime(db, token, phase, job['id'] if job else None)
                if not job:
                    time.sleep(.5); continue
                p.JOB_CONTROL = PriorityControl(
                    p.DB, token, job['id'], lambda: stopped[0], gate=gate,
                    priority_command=[sys.executable, str(Path(__file__).resolve()),
                                      '--config', str(p.HOME.parent.parent), '--root', str(p.ROOT), '--priority-worker'],
                    priority_log=p.HOME / 'priority-worker.log', parallel_manager=parallel)
                try:
                    if job['status'] == 'published':
                        with p.connect() as db:
                            proof = db.execute('SELECT verification FROM library_files WHERE id=?', (job['id'],)).fetchone()[0]
                        if not proof:
                            raise ValueError('Published batch output has no verification proof; sources retained')
                        p.finish_published(job)
                    else:
                        encode(p, job)
                except SourceBusy:
                    with p.connect() as db:
                        db.execute("UPDATE jobs SET status='queued',updated=? WHERE id=?", (time.time(), job['id']))
                        queue_control.append_job(db, job['id'])
                        queue_control.clear_priority(db, job['id'])
                    time.sleep(1)
                except queue_control.JobStopped:
                    with p.connect() as db:
                        db.execute("UPDATE jobs SET status='stopped',error=NULL,updated=? WHERE id=? AND status='running'", (time.time(), job['id']))
                    LOG.info('Stopped %s; source retained', job['source'])
                except queue_control.WorkerShutdown:
                    with p.connect() as db:
                        db.execute("UPDATE jobs SET status='queued',error=NULL,updated=? WHERE id=? AND status='running'", (time.time(), job['id']))
                    break
                except Exception as exc:
                    with p.connect() as db:
                        db.execute("UPDATE jobs SET status='failed',error=?,updated=? WHERE id=?", (str(exc), time.time(), job['id']))
                    LOG.error('Failed file=%s job=%s reason=%s; available originals retained', job['source'], job['id'], exc)
                finally:
                    if p.JOB_CONTROL is not None:
                        p.JOB_CONTROL.close()
                    p.JOB_CONTROL = None
                    with p.connect() as db:
                        queue_control.release_priority(db)
        finally:
            if scanner is not None and scanner.poll() is None:
                scanner.terminate()
            parallel.close()
            gate.close()
            with p.connect() as db:
                queue_control.runtime(db, token, 'offline')
            LOG.removeHandler(handler); handler.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=Path(os.environ.get('RECORDER_CONFIG_DIR', '/app/config')))
    parser.add_argument('--root', type=Path, default=Path(os.environ.get('LIBRARY_ROOT', '/app/library')))
    parser.add_argument('--seed', action='store_true')
    parser.add_argument('--scanner',action='store_true')
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--priority-worker', metavar='JOB_ID')
    parser.add_argument('--parallel-worker', metavar='JOB_ID')
    args = parser.parse_args()
    p = processor(args.config, args.root)
    if args.scanner:
        with queue_control.priority_lifetime('DLR_SCAN_PARENT') as stop:
            scan_loop(p,stop)
        return
    if args.parallel_worker:
        run_parallel_job(p, args.parallel_worker, args.config / 'h265/queue.sqlite3')
        return
    if args.priority_worker:
        run_priority_job(p, args.priority_worker, args.config / 'h265/queue.sqlite3')
        return
    if args.seed:
        cfg = json.loads((args.config / 'h265/settings.json').read_text())
        cfg['enabled'] = True
        write_json(p.HOME / 'settings.json', cfg)
        print(json.dumps(seed(p), ensure_ascii=False))
    if args.worker:
        worker(p, args.config / 'h265/queue.sqlite3')


if __name__ == '__main__':
    main()
