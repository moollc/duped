#!/usr/bin/env python3
"""Duped, a local duplicate media reconciler."""
import argparse
import errno
import fcntl
import hashlib
import json
import math
import mimetypes
import os
import pty
import re
import selectors
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import termios
import threading
import time
import uuid
from concurrent.futures import Future
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
STATE = Path.home() / '.gemini/duped'
LOCK = threading.RLock()
FILE_OPERATIONS_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
SCAN_PROC = None
SCAN_THREAD = None
SCAN_ACTIVE = ('running', 'cancelling')
VOLUMES_ROOT = Path('/Volumes')
DEFAULT_EXCLUDES = [
    '.Trashes', 'CacheClip', '.Spotlight-V100', '.fseventsd', '_dupes_review',
    '/Users/*/Library/**', '/Library/**', '/System/**', '/private/**',
    '**/*.app/**', '**/*.photoslibrary/**', '**/node_modules/**',
]
DEFAULT_SETTINGS = {
    'priority_prefixes': [],
    'use_default_excludes': True,
    'custom_excludes': [],
}
PROTECTED_EXTS = {'.drp', '.drt', '.prproj'}
PROTECTED_PACKAGES = {
    '.photoslibrary': 'Photos library',
    '.fcpbundle': 'Final Cut Pro library',
    '.imovielibrary': 'iMovie library',
    '.app': 'Application bundle',
    '.lrcat': 'Lightroom catalog',
    '.aplibrary': 'Aperture library',
}
PROTECTED_DIR_NAMES = {
    'resolve project backups': ('Resolve Project Backups', 'DaVinci Resolve'),
    'adobe premiere pro auto-save': ('Adobe Premiere Pro Auto-Save', 'Premiere Pro'),
}
PROJECT_ANCESTOR_DEPTH = 4
VIDEO_TYPES = {
    '.mov': 'video/quicktime', '.mp4': 'video/mp4', '.m4v': 'video/x-m4v',
    '.mkv': 'video/x-matroska', '.mxf': 'application/mxf', '.avi': 'video/x-msvideo',
    '.webm': 'video/webm', '.mts': 'video/mp2t', '.m2ts': 'video/mp2t',
    '.braw': 'video/x-braw', '.r3d': 'video/x-red', '.ari': 'video/x-arri',
    '.mpg': 'video/mpeg', '.mpeg': 'video/mpeg', '.wmv': 'video/x-ms-wmv',
    '.3gp': 'video/3gpp', '.ts': 'video/mp2t', '.vob': 'video/dvd',
    '.mj2': 'video/mj2', '.dpx': 'image/x-dpx',
}
VIDEO = set(VIDEO_TYPES)
IMAGE = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif', '.bmp', '.svg', '.ico',
         '.tif', '.tiff', '.heic', '.heif', '.dng', '.cr2', '.cr3', '.nef', '.arw', '.raf',
         '.orf', '.rw2', '.psd', '.exr'}
AUDIO = {'.mp3', '.aac', '.m4a', '.wav', '.aif', '.aiff', '.flac', '.ogg', '.opus',
         '.wma', '.alac', '.caf', '.ac3'}
MEDIA = VIDEO | IMAGE | AUDIO
MEDIA_GLOB = '*.{' + ','.join(sorted(ext[1:] for ext in MEDIA)) + '}'
THUMBNAIL_WORKERS = threading.BoundedSemaphore(3)
THUMBNAIL_LOCK = threading.Lock()
THUMBNAIL_IN_FLIGHT = {}
THUMBNAIL_FAILURE_TTL = 3600
MAX_BODY = 1_048_576
MAX_REJECTED_BODY = 65_536
SCAN_CACHE = (None, {'groups': []}, frozenset())
SCAN_STAGES = {
    name: index for index, name in enumerate((
        'starting', 'initializing', 'scanning', 'filtering', 'grouping_size',
        'grouping_paths', 'hashing_prefix', 'hashing_suffix', 'hashing_full', 'finalizing',
    ))
}
FCLONES_PHASES = {
    'Initializing': 'initializing', 'Scanning files': 'scanning',
    'Grouping by size': 'grouping_size', 'Grouping by paths': 'grouping_paths',
    'Grouping by prefix': 'hashing_prefix', 'Grouping by suffix': 'hashing_suffix',
    'Grouping by contents': 'hashing_full',
}
PTY_RECORD_END = re.compile(rb'\r\n?|\n|\x1b\[\d*D')
ANSI_ESCAPE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
FCLONES_PROGRESS = re.compile(
    r'^(?:\d+\s*/\s*\d+:\s*)?(' + '|'.join(FCLONES_PHASES) + r')\s*\[[^\]]*\]\s*(.*)$'
)
PROGRESS_QUANTITY = re.compile(r'([\d,]+(?:\.\d+)?)\s*([KMGTPE]i?B|B)?', re.IGNORECASE)
BYTE_UNITS = {'b': 1, **{prefix + 'b': 1000 ** power
                         for power, prefix in enumerate('kmgtpe', 1)},
              **{prefix + 'ib': 1024 ** power for power, prefix in enumerate('kmgtpe', 1)}}


class APIError(Exception):
    def __init__(self, http_status, message, **details):
        super().__init__(message)
        self.status = http_status
        self.payload = {'error': message, **details}


class ThumbnailDecodeError(FileNotFoundError):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def absolute_path(path):
    return isinstance(path, str) and '\x00' not in path and os.path.isabs(path)


def find_tool(name):
    found = shutil.which(name) or shutil.which(name, path='/opt/homebrew/bin:/usr/local/bin')
    if not found:
        raise FileNotFoundError(f'{name} is required. Install it with Homebrew and restart Duped.')
    return found


def mounted_volumes():
    try:
        with os.scandir(VOLUMES_ROOT) as entries:
            return sorted(
                ({'name': entry.name, 'path': entry.path}
                 for entry in entries if not entry.name.startswith('.') and not entry.is_symlink()
                 and entry.is_dir() and os.path.realpath(entry.path) != '/'),
                key=lambda volume: volume['name'].casefold(),
            )
    except FileNotFoundError:
        return []


def project_type(suffix):
    return 'Premiere Pro' if suffix == '.prproj' else 'DaVinci Resolve'


def package_reason(path):
    for part in (path, *path.parents):
        if reason := PROTECTED_PACKAGES.get(part.suffix.lower()):
            return reason
    return None


def detect_protection(path, dir_cache=None):
    path = Path(path)
    if reason := package_reason(path):
        return True, reason
    suffix = path.suffix.lower()
    if suffix in PROTECTED_EXTS:
        return True, f'{project_type(suffix)} project file'
    for parent in path.parents:
        marker = PROTECTED_DIR_NAMES.get(parent.name.lower())
        if marker:
            return True, marker[0]

    cache = {} if dir_cache is None else dir_cache
    boundaries = {Path('/'), Path('/Volumes'), Path.home()}
    for directory in list(path.parents)[:PROJECT_ANCESTOR_DEPTH]:
        if directory in boundaries or directory.parent == Path('/Volumes'):
            break
        key = str(directory)
        if key not in cache:
            projects = set()
            try:
                with os.scandir(directory) as children:
                    for child in children:
                        suffix = Path(child.name).suffix.lower()
                        marker = PROTECTED_DIR_NAMES.get(child.name.lower())
                        if suffix in PROTECTED_EXTS and child.is_file():
                            projects.add(project_type(suffix))
                        if marker and child.is_dir():
                            projects.add(marker[1])
            except OSError:
                pass
            cache[key] = min(projects, default=None)
        if cache[key]:
            return True, f'Inside {cache[key]} project tree'
    return False, None


def annotate_file(file, cache):
    if 'protected' not in file:
        file['protected'], file['protected_reason'] = detect_protection(file['path'], cache)
    else:
        file.setdefault('protected_reason', None)
        if not file['protected'] and (reason := package_reason(Path(file['path']))):
            file.update(protected=True, protected_reason=reason)


def normalize(groups):
    result = []
    for group in groups:
        files = group['files']
        if len(files) < 2:
            continue
        result.append({**group, 'reclaimable_bytes': group['size'] * (len(files) - 1)})
    return sorted(result, key=lambda g: g['reclaimable_bytes'], reverse=True)


def parse_fclones(payload):
    data = json.loads(payload)
    groups, dir_cache = [], {}
    for raw in data['groups']:
        size, paths = raw['file_len'], raw['files']
        if not isinstance(size, int) or not isinstance(paths, list) or not all(
            absolute_path(path) for path in paths
        ):
            raise ValueError('Unexpected fclones JSON schema')
        files = []
        for path in dict.fromkeys(paths):
            try:
                info = os.stat(path)
            except OSError:
                info = None
            file = {'path': path, 'size': size, 'mtime': info.st_mtime if info else None,
                    'mtime_ns': info.st_mtime_ns if info else None}
            annotate_file(file, dir_cache)
            files.append(file)
        groups.append({'id': raw['file_hash'], 'size': size, 'files': files})
    return normalize(groups)


def summary(groups):
    return {'groups': len(groups), 'redundant_files': sum(len(g['files']) - 1 for g in groups),
            'reclaimable_bytes': sum(g['reclaimable_bytes'] for g in groups)}


def read_scan():
    """Return the shared scan snapshot. Callers must copy before editing."""
    global SCAN_CACHE
    path = STATE / 'last-scan.json'
    with LOCK:
        try:
            info = path.stat()
            key = (path, info.st_mtime_ns, info.st_size)
            if key == SCAN_CACHE[0]:
                return SCAN_CACHE[1]
            with path.open(encoding='utf-8') as stream:
                info = os.fstat(stream.fileno())
                scan = json.load(stream)
        except FileNotFoundError:
            SCAN_CACHE = (None, {'groups': []}, frozenset())
            return SCAN_CACHE[1]
        groups = normalize(scan['groups'])
        directory_cache = {}
        paths = set()
        for group in groups:
            for file in group['files']:
                annotate_file(file, directory_cache)
                paths.add(file['path'])
        scan['groups'] = groups
        scan['summary'] = summary(groups)
        SCAN_CACHE = ((path, info.st_mtime_ns, info.st_size), scan, frozenset(paths))
        return scan


def known_scan_paths():
    with LOCK:
        read_scan()
        return SCAN_CACHE[2]


def write_json(name, data):
    with LOCK:
        STATE.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=STATE, delete=False) as f:
                temp = Path(f.name)
                json.dump(data, f)
            os.replace(temp, STATE / name)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


def save_groups(groups, **metadata):
    global SCAN_CACHE
    with LOCK:
        write_json('last-scan.json', {**metadata, 'groups': groups, 'summary': summary(groups)})
        SCAN_CACHE = (None, {'groups': []}, frozenset())


def load_settings():
    with LOCK:
        try:
            return {**DEFAULT_SETTINGS, **json.loads((STATE / 'settings.json').read_text(encoding='utf-8'))}
        except FileNotFoundError:
            return DEFAULT_SETTINGS.copy()


def validate_excludes(use_defaults, patterns):
    if not isinstance(use_defaults, bool):
        raise ValueError('use_default_excludes must be a boolean')
    if not isinstance(patterns, list) or not all(
        isinstance(p, str) and p.strip() and '\x00' not in p and not p.startswith('-')
        for p in patterns
    ):
        raise ValueError('Provide valid custom exclude patterns')


def save_settings(data):
    with LOCK:
        settings = load_settings()
        prefixes = data.get('priority_prefixes', settings['priority_prefixes'])
        if not isinstance(prefixes, list) or not all(absolute_path(p) for p in prefixes):
            raise ValueError('Provide absolute folder priority prefixes')
        use_defaults = data.get('use_default_excludes', settings['use_default_excludes'])
        patterns = data.get('custom_excludes', settings['custom_excludes'])
        validate_excludes(use_defaults, patterns)
        settings = {
            'priority_prefixes': list(dict.fromkeys(p.rstrip('/') or '/' for p in prefixes)),
            'use_default_excludes': use_defaults, 'custom_excludes': patterns,
        }
        write_json('settings.json', settings)
        return settings


def priority_rank(path, prefixes):
    return next((i for i, prefix in enumerate(prefixes)
                 if path == prefix or path.startswith(prefix.rstrip('/') + '/')), len(prefixes))


def select_removable(group, strategy, priority_prefixes, respect_priority=True):
    unprotected = [f for f in group['files'] if not f.get('protected')]
    if len(unprotected) < len(group['files']):
        return [f['path'] for f in unprotected]

    def keep_key(file):
        path, mtime = file['path'], file.get('mtime')
        rank = priority_rank(path, priority_prefixes) if respect_priority or strategy == 'priority' else 0
        if mtime is None:
            mtime = math.inf
        elif strategy == 'newest':
            mtime = -mtime
        if strategy == 'shortest':
            return rank, len(path), mtime, path
        return rank, mtime, len(path), path

    return [f['path'] for f in sorted(unprotected, key=keep_key)[1:]]


def initial_scan_state():
    return {
        'job_id': None, 'status': 'idle', 'stage': 'idle', 'message': '',
        'files_scanned': 0, 'matched_files': 0, 'candidates': 0, 'redundant_files': 0,
        'progress_current': None, 'progress_total': None, 'progress_pct': None, 'live_line': '',
        'elapsed_seconds': 0, 'elapsed_sec': 0, 'scan_started_at': None, 'scan_started_ns': None,
        'started_at': None, 'finished_at': None, 'paths': [],
        'min_size': None, 'excludes': [], 'all_files': False, 'log_tail': [],
        'warnings': [], 'warning_count': 0, 'summary': None, 'error': None,
        'scanned_at': None,
        'cancel_requested': False, '_started_clock': None,
    }


SCAN_STATE = initial_scan_state()
SCAN_REMOVED = set()


def scan_snapshot():
    """Copy the state while the caller holds SCAN_LOCK."""
    state = SCAN_STATE.copy()
    state['log_tail'] = list(state['log_tail'])
    state['warnings'] = list(state['warnings'])
    started = state.pop('_started_clock')
    state.pop('cancel_requested')
    if state['status'] in SCAN_ACTIVE:
        state['elapsed_seconds'] = state['elapsed_sec'] = round(time.monotonic() - started, 1)
    return state


def scan_status():
    with SCAN_LOCK:
        state = scan_snapshot()
    if state['status'] == 'idle':
        scan = read_scan()
        state['summary'] = scan.get('summary') or summary([])
        state['scanned_at'] = scan.get('scanned_at')
        state['paths'] = scan.get('paths', [])
        state['all_files'] = scan.get('all_files')
        state['scan_started_ns'] = scan.get('scan_started_ns')
        state['warnings'] = scan.get('warnings', [])
        state['warning_count'] = scan.get('warning_count', 0)
    return state


def set_scan_stage(stage):
    """Advance the phase while holding SCAN_LOCK, ignoring terminal redraws of finished phases."""
    previous = SCAN_STATE['stage']
    if SCAN_STAGES[stage] < SCAN_STAGES.get(previous, -1):
        return False
    if stage != previous:
        SCAN_STATE.update(stage=stage, progress_current=None, progress_total=None, progress_pct=None)
    return True


def progress_quantity(text):
    match = PROGRESS_QUANTITY.fullmatch(text.strip())
    if not match:
        return None
    value = match[1].replace(',', '')
    return int(float(value) * BYTE_UNITS[match[2].lower()]) if match[2] else int(float(value))


def update_live_progress(phase, readout):
    stage = FCLONES_PHASES[phase]
    if not set_scan_stage(stage):
        return
    readout = ' '.join(readout.split())
    parts = readout.split('/', 1)
    current = progress_quantity(parts[0])
    total = progress_quantity(parts[1]) if len(parts) == 2 else None
    percent = round(min(100, 100 * current / total), 1) if current is not None and total else None
    SCAN_STATE.update(progress_current=current, progress_total=total, progress_pct=percent,
                      live_line=f'{phase} · {readout}' if readout else phase)
    if stage == 'scanning' and current is not None:
        SCAN_STATE['files_scanned'] = max(SCAN_STATE['files_scanned'], current)


def update_scan_progress(line):
    line = ANSI_ESCAPE.sub('', line).strip()
    if not line:
        return
    if progress := FCLONES_PROGRESS.fullmatch(line):
        with SCAN_LOCK:
            if not SCAN_STATE['cancel_requested']:
                update_live_progress(*progress.groups())
        return
    message = line.split('fclones: ', 1)[-1].lstrip()
    level = re.match(r'^(info|warn(?:ing)?|error|debug|trace):\s*', message)
    if level:
        message = message[level.end():]
    with SCAN_LOCK:
        SCAN_STATE['log_tail'] = (SCAN_STATE['log_tail'] + [line])[-10:]
        if level and level[1] in ('warn', 'warning'):
            SCAN_STATE['warnings'] = (SCAN_STATE['warnings'] + [message])[-20:]
            SCAN_STATE['warning_count'] += 1
        if SCAN_STATE['cancel_requested']:
            return
        SCAN_STATE['message'] = message
        if 'Started grouping' in message:
            set_scan_stage('initializing')
        scanned = re.search(r'Scanned (\d+) file entries', message)
        matched = re.search(r'Found (\d+) \([^)]+\) files matching selection criteria', message)
        candidates = re.search(r'Found (\d+) \([^)]+\) candidates after grouping by (size|paths|prefix|suffix)', message)
        redundant = re.search(r'Found (\d+) \([^)]+\) redundant files', message)
        if scanned:
            set_scan_stage('scanning')
            SCAN_STATE['files_scanned'] = int(scanned[1])
        elif matched:
            set_scan_stage('filtering')
            SCAN_STATE['matched_files'] = int(matched[1])
        elif candidates:
            set_scan_stage(FCLONES_PHASES[f'Grouping by {candidates[2]}'])
            SCAN_STATE['candidates'] = int(candidates[1])
        elif redundant:
            set_scan_stage('finalizing')
            SCAN_STATE['redundant_files'] = int(redundant[1])


def read_scan_streams(proc, master, output):
    """Drain the JSON pipe and the PTY concurrently, even when either fills."""
    pending = b''
    with selectors.DefaultSelector() as selector, output.open('wb') as result:
        selector.register(proc.stdout, selectors.EVENT_READ)
        selector.register(master, selectors.EVENT_READ)
        while selector.get_map():
            for key, _ in selector.select():
                try:
                    chunk = os.read(key.fd, 65536)
                except OSError as exc:
                    if key.fd != master or exc.errno != errno.EIO:
                        raise
                    chunk = b''  # macOS reports a closed PTY slave as EIO.
                if not chunk:
                    selector.unregister(key.fileobj)
                elif key.fd == master:
                    *lines, pending = PTY_RECORD_END.split(pending + chunk)
                    for line in lines:
                        update_scan_progress(line.decode(errors='replace'))
                else:
                    result.write(chunk)
        if pending:
            update_scan_progress(pending.decode(errors='replace'))


def signal_scan_group(proc, signum):
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        pass


def kill_after_timeout(proc):
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    # A descendant can still hold the PTY or pipe after the leader exits.
    signal_scan_group(proc, signal.SIGKILL)


def terminate_scan(proc):
    signal_scan_group(proc, signal.SIGTERM)
    threading.Thread(target=kill_after_timeout, args=(proc,), daemon=True).start()


def finish_scan(status, message, *, result=None, error=None):
    elapsed = round(time.monotonic() - SCAN_STATE['_started_clock'], 1)
    SCAN_STATE.update(status=status, stage='done', message=message, finished_at=timestamp(),
                      elapsed_seconds=elapsed, elapsed_sec=elapsed,
                      summary=result, error=error)


def run_fclones(cmd, output):
    global SCAN_PROC
    master, slave = pty.openpty()
    proc = None
    try:
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 160, 0, 0))
            with SCAN_LOCK:
                if SCAN_STATE['cancel_requested']:
                    return None
                proc = SCAN_PROC = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=slave, start_new_session=True,
                    env={**os.environ, 'TERM': 'xterm-256color'},
                )
        finally:
            os.close(slave)
        read_scan_streams(proc, master, output)
        return proc.wait()
    finally:
        os.close(master)
        if proc is not None:
            if proc.poll() is None:
                terminate_scan(proc)
                proc.wait()
            proc.stdout.close()
            with SCAN_LOCK:
                SCAN_PROC = None


def run_scan(paths, minimum, excludes, all_files):
    groups, error = None, None
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=STATE) as work:
            output = Path(work) / 'scan.json'
            cmd = [find_tool('fclones'), 'group', '--format', 'json', '--min', minimum, '--ignore-case']
            if not all_files:
                cmd.extend(['--name', MEDIA_GLOB])
            for pattern in excludes:
                glob = pattern if any(c in pattern for c in '*/?') else f'**/{pattern}/**'
                cmd.extend(['--exclude', glob])
            code = run_fclones(cmd + paths, output)
            with SCAN_LOCK:
                cancelled = SCAN_STATE['cancel_requested']
                tail = SCAN_STATE['log_tail']
                if not cancelled and code == 0:
                    set_scan_stage('finalizing')
                    SCAN_STATE['message'] = 'Preparing duplicate groups'
            if not cancelled and code == 0:
                groups = parse_fclones(output.read_text(encoding='utf-8'))
            elif not cancelled:
                errors = [line.split('error:', 1)[1].strip()
                          for line in tail if re.search(r'fclones:\s+error:', line)]
                error = '\n'.join(errors) if errors else tail[-1] if tail else 'Scan failed'
    except Exception as exc:
        error = str(exc) or 'Scan failed'

    # Keep group membership stable during reconciliation, including its last-copy check.
    with FILE_OPERATIONS_LOCK, LOCK, SCAN_LOCK:
        if SCAN_STATE['cancel_requested']:
            finish_scan('cancelled', 'Scan cancelled')
        elif error is not None:
            finish_scan('failed', 'Scan failed', error=error)
        else:
            groups = without_paths(groups, SCAN_REMOVED)
            scanned_at = timestamp()
            warning_count = SCAN_STATE['warning_count']
            try:
                save_groups(groups, scanned_at=scanned_at, paths=paths, min_size=minimum,
                            excludes=excludes, all_files=all_files, warnings=SCAN_STATE['warnings'],
                            warning_count=warning_count, scan_started_ns=SCAN_STATE['scan_started_ns'])
            except OSError as exc:
                finish_scan('failed', 'Scan failed', error=str(exc))
            else:
                SCAN_STATE['scanned_at'] = scanned_at
                message = 'Scan completed with warnings' if warning_count else 'Scan complete'
                finish_scan('completed', message, result=summary(groups))


def start_scan(data):
    global SCAN_THREAD
    with SCAN_LOCK:
        if SCAN_STATE['status'] in SCAN_ACTIVE:
            raise APIError(409, 'A scan is already running', status=scan_snapshot())
    paths = data.get('paths')
    if not isinstance(paths, list) or not paths:
        raise ValueError('Provide existing absolute directory paths')
    invalid = [path for path in paths if not absolute_path(path) or not os.path.isdir(path)
               or not os.access(path, os.R_OK | os.X_OK)]
    if invalid:
        labels = ', '.join(path if isinstance(path, str) and path else repr(path) for path in invalid)
        raise APIError(400, f'Scan folders must be accessible absolute directories. Check {labels}',
                       invalid_paths=invalid)
    all_files = data.get('all_files', False)
    if not isinstance(all_files, bool):
        raise ValueError('all_files must be a boolean')
    minimum = data.get('min_size', '1M')
    if not isinstance(minimum, str) or not re.fullmatch(r'[0-9]+(?:[KMGT]i?B?)?', minimum, re.IGNORECASE):
        raise ValueError('Invalid minimum size')
    settings = load_settings()
    use_defaults = data.get('use_default_excludes', settings['use_default_excludes'])
    custom = data.get('custom_excludes', settings['custom_excludes'])
    validate_excludes(use_defaults, custom)
    excludes = list(dict.fromkeys((DEFAULT_EXCLUDES if use_defaults else []) + custom))
    with SCAN_LOCK:
        if SCAN_STATE['status'] in SCAN_ACTIVE:
            raise APIError(409, 'A scan is already running', status=scan_snapshot())
        started_at = timestamp()
        SCAN_STATE.clear()
        SCAN_STATE.update(initial_scan_state(), job_id=uuid.uuid4().hex, status='running',
                          stage='starting', message='Starting fclones', started_at=started_at,
                          scan_started_at=started_at, scan_started_ns=time.time_ns(),
                          _started_clock=time.monotonic(), paths=paths, min_size=minimum, excludes=excludes,
                          all_files=all_files)
        SCAN_REMOVED.clear()
        SCAN_THREAD = threading.Thread(target=run_scan, args=(paths, minimum, excludes, all_files), daemon=True)
        SCAN_THREAD.start()
        return scan_snapshot()


def cancel_scan():
    with SCAN_LOCK:
        if SCAN_STATE['status'] not in SCAN_ACTIVE:
            raise APIError(409, 'No active scan to cancel')
        if not SCAN_STATE['cancel_requested']:
            SCAN_STATE.update(cancel_requested=True, status='cancelling', message='Cancelling scan')
            if SCAN_PROC is not None:
                terminate_scan(SCAN_PROC)
        return {'ok': True, 'job_id': SCAN_STATE['job_id'], 'status': 'cancelling'}


def cleanup_scan():
    try:
        cancel_scan()
    except APIError:
        return
    if SCAN_THREAD is not None:
        SCAN_THREAD.join(timeout=5)


def resolve_allowed_media(path):
    if not absolute_path(path):
        raise ValueError('Provide an absolute file path')
    if path not in known_scan_paths():
        raise FileNotFoundError('File does not exist or is not in the current scan')
    real = os.path.realpath(path)
    info = os.stat(real)
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError('File does not exist')
    return real, info


def parse_range_header(range_header, file_size):
    if range_header is None or not range_header.startswith('bytes='):
        return None
    match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', range_header)
    if not match or not any(match.groups()) or not file_size:
        raise ValueError('Range not satisfiable')
    first, last = match.groups()
    if not first:
        suffix = int(last)
        if suffix > 0:
            return max(0, file_size - suffix), file_size - 1
    else:
        start = int(first)
        end = min(int(last), file_size - 1) if last else file_size - 1
        if start <= end:
            return start, end
    raise ValueError('Range not satisfiable')


def sips(source, output):
    subprocess.run(['/usr/bin/sips', '-s', 'format', 'jpeg', '-Z', '320', str(source),
                    '--out', str(output)], capture_output=True, timeout=8, check=True)


def has_thumbnail(output):
    try:
        info = output.stat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def extract_video_frame(path, output, seek=None):
    cmd = [find_tool('ffmpeg'), '-v', 'error']
    if seek is not None:
        cmd.extend(['-ss', f'{seek:.3f}'])
    cmd.extend(['-i', path, '-frames:v', '1', '-vf', 'scale=320:320:force_original_aspect_ratio=decrease',
                '-q:v', '4', '-y', str(output)])
    subprocess.run(cmd, capture_output=True, timeout=10, check=True)


def video_seek(path, frame):
    try:
        run = subprocess.run([find_tool('ffprobe'), '-v', 'error', '-show_entries',
                              'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', path],
                             capture_output=True, text=True, timeout=5, check=True)
        duration = float(run.stdout.strip())
        if math.isfinite(duration) and duration >= 0.2:
            return max(0.0, min(duration - 0.1, duration * int(frame) / 100))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def extract_image_thumbnail(real, output, work):
    decode_failed = False
    try:
        sips(real, output)
    except subprocess.CalledProcessError:
        decode_failed = not has_thumbnail(output)
        output.unlink(missing_ok=True)
    if has_thumbnail(output):
        return
    try:
        subprocess.run(['/usr/bin/qlmanage', '-t', '-s', '320', '-o', work, real],
                       capture_output=True, timeout=8, check=True)
    except subprocess.CalledProcessError:
        if decode_failed:
            raise ThumbnailDecodeError('No thumbnail available') from None
        return
    png = next(Path(work).glob('*.png'), None)
    if png is not None:
        sips(png, output)
    elif decode_failed:
        raise ThumbnailDecodeError('No thumbnail available')


def generate_thumbnail(real, target, is_video, frame):
    with tempfile.TemporaryDirectory(dir=target.parent) as work:
        output = Path(work) / 'thumb.jpg'
        try:
            if is_video:
                seek = video_seek(real, frame) if frame else None
                extract_video_frame(real, output, seek)
            else:
                extract_image_thumbnail(real, output, work)
        except subprocess.CalledProcessError:
            if not has_thumbnail(output):
                raise ThumbnailDecodeError('No thumbnail available') from None
            return False
        if not has_thumbnail(output):
            return False
        os.replace(output, target)
        return True


def thumbnail(path, frame=None):
    if frame and frame not in ('10', '50', '85'):
        raise ValueError('Invalid frame percent; use 10, 50, or 85')
    if absolute_path(path) and Path(path).suffix.lower() not in MEDIA:
        raise FileNotFoundError('No thumbnail for this file type')
    real, info = resolve_allowed_media(path)
    suffix = Path(real).suffix.lower()
    if suffix not in MEDIA:
        raise FileNotFoundError('No thumbnail for this file type')
    is_video = suffix in VIDEO
    frame = (frame or None) if is_video else None
    identity = f'{real}:{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_size}:{frame}'
    key = hashlib.sha256(os.fsencode(identity)).hexdigest()
    target = STATE / 'thumbs' / (key + '.jpg')
    # Old failure markers can include recoverable timeouts or missing tools.
    failure = target.with_suffix('.v2.fail')

    with THUMBNAIL_LOCK:
        pending = THUMBNAIL_IN_FLIGHT.get(target)
        if pending is None:
            if has_thumbnail(target):
                return target
            try:
                failed_at = failure.stat().st_mtime
            except FileNotFoundError:
                pass
            else:
                if time.time() - failed_at < THUMBNAIL_FAILURE_TTL:
                    raise FileNotFoundError('No thumbnail available')
            generation = THUMBNAIL_IN_FLIGHT[target] = Future()
    if pending is not None:
        return pending.result()

    try:
        with THUMBNAIL_WORKERS:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                generated = generate_thumbnail(real, target, is_video, frame)
            except ThumbnailDecodeError:
                failure.touch()
                raise FileNotFoundError('No thumbnail available') from None
            except (FileNotFoundError, subprocess.TimeoutExpired):
                raise FileNotFoundError('No thumbnail available') from None
            if not generated:
                raise FileNotFoundError('No thumbnail available')
        generation.set_result(target)
        return target
    except BaseException as exc:
        generation.set_exception(exc)
        raise
    finally:
        with THUMBNAIL_LOCK:
            del THUMBNAIL_IN_FLIGHT[target]


def append_ledger(event):
    with LOCK:
        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / 'reconcile-ledger.jsonl').open('a+b') as stream:
            # Keep a new event readable even after an interrupted previous append.
            if stream.tell():
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b'\n':
                    stream.write(b'\n')
            stream.write((json.dumps(event) + '\n').encode('utf-8'))
            stream.flush()


def load_ledger():
    with LOCK:
        entries = {}
        try:
            with (STATE / 'reconcile-ledger.jsonl').open('rb') as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                        event_id, kind = event['id'], event['event']
                        if kind == 'quarantine':
                            entry = {key: event[key] for key in (
                                'id', 'timestamp', 'source_path', 'quarantined_path', 'group_id', 'size'
                            )}
                            entries[event_id] = dict(entry, status='quarantined', restored_at=None,
                                                     restored_path=None)
                        elif kind == 'restore' and event_id in entries:
                            entries[event_id].update(status='restored', restored_at=event['timestamp'],
                                                     restored_path=event['restored_path'])
                    except (ValueError, KeyError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        return sorted(reversed(list(entries.values())), key=lambda e: e['timestamp'], reverse=True)


def ledger_page(status, offset, limit):
    if status not in ('all', 'quarantined', 'restored'):
        raise ValueError('Invalid ledger status')
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError('Invalid ledger offset or limit')
    with LOCK:
        ledger = load_ledger()
        count = sum(e['status'] == 'quarantined' for e in ledger)
        filtered = [e for e in ledger if status == 'all' or e['status'] == status]
        entries = [dict(entry, file_exists=os.path.isfile(entry['quarantined_path']),
                        destination_exists=os.path.lexists(entry['source_path']))
                   for entry in filtered[offset:offset + limit]]
    return {'entries': entries, 'total': len(filtered), 'quarantined_count': count}


def _review_base_for(source):
    if source.parts[:2] == ('/', 'Volumes') and len(source.parts) > 3:
        return Path(*source.parts[:3])
    if source.is_relative_to(Path.home()):
        return Path.home()
    return Path('/')


def _review_root_for(source):
    base = _review_base_for(Path(source))
    return (Path.home() if base == Path('/') else base) / '_dupes_review'


def inside_review(path):
    return '_dupes_review' in Path(path).parts


def review_relative_path(path, source):
    if not absolute_path(path):
        raise ValueError('Invalid quarantined path')
    root = _review_root_for(source)
    expected = root.parent.resolve() / root.name
    real = Path(path).resolve()
    if root.resolve() != expected or real == expected or not real.is_relative_to(expected):
        raise ValueError('Invalid quarantined path')
    return real


def reserve_destination(original, suffix, *, rename):
    destination = original
    number = 0
    while True:
        try:
            fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            return destination
        except FileExistsError:
            if not rename:
                raise
            number += 1
            destination = original.with_name(f'{original.stem}{suffix}{number}{original.suffix}')


def move_reserved(source, destination):
    try:
        shutil.move(str(source), str(destination))
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def quarantine(path):
    source = Path(path).absolute()
    if not source.is_file() or source.is_symlink():
        raise ValueError('File is missing or is not a regular file')
    if inside_review(source) or inside_review(source.resolve()):
        raise ValueError('File is already in the review folder')
    root = _review_root_for(source)
    original = root / source.relative_to(_review_base_for(source))
    # Validate the parent first so collision handling can skip existing symlinks.
    review_relative_path(str(original.parent / '.reservation'), source)
    original.parent.mkdir(parents=True, exist_ok=True)
    destination = reserve_destination(original, '_', rename=True)
    move_reserved(source, destination)
    return str(destination)


def log_move(event, current, previous):
    try:
        append_ledger(event)
    except OSError as exc:
        try:
            target = reserve_destination(Path(previous), '_', rename=False)
            move_reserved(current, target)
        except OSError as rollback:
            raise OSError(f'Could not update ledger or move file back from {current}: {rollback}') from exc
        raise


def restore(data):
    entry_id = data.get('id')
    collision = data.get('on_collision', 'error')
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ValueError('Provide a ledger entry ID')
    if collision not in ('error', 'rename'):
        raise ValueError('Invalid collision action')
    with FILE_OPERATIONS_LOCK:
        entry = next((e for e in load_ledger() if e['id'] == entry_id), None)
        if entry is None:
            raise APIError(404, 'Ledger entry not found', code='not_found')
        if entry['status'] != 'quarantined':
            raise APIError(409, 'Entry already restored', code='already_restored')
        source, quarantined = entry['source_path'], entry['quarantined_path']
        if not absolute_path(source) or inside_review(source) or inside_review(Path(source).parent.resolve()):
            raise ValueError('Invalid source path')
        real = review_relative_path(quarantined, source)
        if not real.is_file():
            raise APIError(404, 'Quarantined file is missing', code='missing_quarantined_file')
        original = Path(source)
        original.parent.mkdir(parents=True, exist_ok=True)
        try:
            target = reserve_destination(original, '_restored_', rename=collision == 'rename')
        except FileExistsError:
            raise APIError(409, 'Destination already exists', code='destination_exists',
                           source_path=source, quarantined_path=quarantined) from None
        move_reserved(real, target)
        log_move({'event': 'restore', 'id': entry_id, 'timestamp': timestamp(),
                  'restored_path': str(target), 'status': 'restored'}, target, real)
    return {'ok': True, 'id': entry_id, 'source_path': source,
            'restored_path': str(target), 'status': 'restored'}


def without_paths(groups, paths):
    if not paths:
        return groups
    return normalize([{**g, 'files': [f for f in g['files'] if f['path'] not in paths]} for g in groups])


def matches_scan(file, info, scan_started_ns):
    if not stat.S_ISREG(info.st_mode) or info.st_size != file['size']:
        return False
    if scan_started_ns is not None and info.st_mtime_ns > scan_started_ns:
        return False
    if file.get('mtime_ns') is not None:
        return info.st_mtime_ns == file['mtime_ns']
    return file.get('mtime') is None or info.st_mtime == file['mtime']


def require_surviving_copy(group, source_real, removed, scan_started_ns):
    changed = False
    for file in group['files']:
        path = file['path']
        if path in removed or os.path.realpath(path) == source_real:
            continue
        try:
            info = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        if matches_scan(file, info, scan_started_ns):
            return
        changed = True
    if changed:
        raise ValueError('Surviving copies changed since scan. Scan again before moving this file.')
    raise ValueError('Cannot remove the last surviving copy of a group')


def reconcile(data):
    action = data.get('action')
    paths = data.get('paths')
    allow_protected = data.get('allow_protected', False)
    if action not in ('quarantine', 'trash'):
        raise ValueError('Unknown action')
    if not isinstance(paths, list) or not all(absolute_path(p) for p in paths):
        raise ValueError('Provide absolute file paths')
    if not isinstance(allow_protected, bool):
        raise ValueError('allow_protected must be a boolean')
    moved, errors = [], []
    with FILE_OPERATIONS_LOCK:
        scan = deepcopy(read_scan())
        groups = scan['groups']
        scan_started_ns = scan.get('scan_started_ns')
        known = {}
        for group in groups:
            for file in group['files']:
                known.setdefault(file['path'], []).append((group, file))
        dir_cache = {}
        removed = set()
        protection_changed = False
        for path in dict.fromkeys(paths):
            try:
                if path not in known:
                    raise ValueError('File is missing or not in the current scan')
                source = Path(path)
                memberships = known[path]
                group, file = memberships[0]
                try:
                    info = source.lstat()
                except FileNotFoundError:
                    raise ValueError('File changed since scan or is missing. Scan again before moving it.') from None
                if not all(matches_scan(member, info, scan_started_ns) for _, member in memberships):
                    raise ValueError('File changed since scan. Scan again before moving it.')
                real = str(source.resolve())
                if not allow_protected:
                    protected, reason = detect_protection(path, dir_cache)
                    if not protected and real != path:
                        protected, reason = detect_protection(real, dir_cache)
                    for _, member in memberships:
                        if protected and not member.get('protected'):
                            member.update(protected=True, protected_reason=reason)
                            protection_changed = True
                    if protected or any(member.get('protected') for _, member in memberships):
                        raise ValueError('Protected project file (override required)')
                for member_group, _ in memberships:
                    require_surviving_copy(member_group, real, removed, scan_started_ns)
                if action == 'quarantine':
                    destination = quarantine(path)
                    log_move({'event': 'quarantine', 'id': uuid.uuid4().hex, 'timestamp': timestamp(),
                              'source_path': path, 'quarantined_path': destination, 'group_id': group['id'],
                              'size': file.get('size', group['size']), 'status': 'quarantined'}, destination, path)
                else:
                    subprocess.run(
                        ['/usr/bin/osascript', '-e', 'on run argv',
                         '-e', 'tell application "Finder" to delete POSIX file (item 1 of argv)',
                         '-e', 'end run', '--', path],
                        capture_output=True, text=True, check=True, timeout=60,
                    )
                    destination = 'Trash'
                removed.add(path)
                moved.append({'path': path, 'destination': destination})
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append({'path': path, 'error': str(exc)})
        if removed:
            with SCAN_LOCK:
                if SCAN_STATE['status'] in SCAN_ACTIVE:
                    SCAN_REMOVED.update(removed)
        if removed or protection_changed:
            metadata = {key: value for key, value in scan.items() if key not in ('groups', 'summary')}
            save_groups(without_paths(groups, removed), **metadata)
    return {'moved': moved, 'errors': errors}


def reveal(path):
    if not absolute_path(path):
        raise ValueError('Provide an absolute file path')
    with LOCK:
        allowed = path in known_scan_paths() or any(
            path == entry[key] for entry in load_ledger()
            for key in ('source_path', 'quarantined_path', 'restored_path')
        )
        if not allowed or not os.path.exists(path):
            raise FileNotFoundError('Path does not exist or is not in the scan or ledger')
    subprocess.run(['/usr/bin/open', '-R', path], check=True, capture_output=True, timeout=15)
    return {'ok': True}


class Handler(BaseHTTPRequestHandler):
    def loopback_hosts(self):
        port = self.server.server_port
        return {f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}'}

    def check_host(self):
        if self.headers.get('Host', '').lower() not in self.loopback_hosts():
            raise APIError(403, 'Host not allowed')

    def send(self, status, payload, content_type='application/json', **headers):
        body = json.dumps(payload).encode() if content_type == 'application/json' else payload
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        for header, value in headers.items():
            self.send_header(header, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def send_media(self, path):
        real, info = resolve_allowed_media(path)
        if self.command == 'HEAD':
            self.stream_media(real, info)
            return
        fd = os.open(real, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise FileNotFoundError('File changed while opening')
            self.stream_media(real, opened, stream)

    def stream_media(self, real, info, stream=None):
        size = info.st_size
        headers = {'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff',
                   'Cache-Control': 'no-store', 'Cross-Origin-Resource-Policy': 'same-origin',
                   'Content-Security-Policy': "sandbox; default-src 'none'"}
        try:
            bounds = parse_range_header(self.headers.get('Range'), size)
        except ValueError as exc:
            self.send(416, {'error': str(exc)}, **headers, **{'Content-Range': f'bytes */{size}'})
            return
        start, end = bounds if bounds is not None else (0, size - 1)
        remaining = end - start + 1
        content_type = VIDEO_TYPES.get(Path(real).suffix.lower()) or mimetypes.guess_type(real)[0]
        self.send_response(206 if bounds is not None else 200)
        self.send_header('Content-Type', content_type or 'application/octet-stream')
        self.send_header('Content-Length', str(remaining))
        if bounds is not None:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        for header, value in headers.items():
            self.send_header(header, value)
        self.end_headers()
        if stream is not None:
            stream.seek(start)
            while remaining:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self.check_host()
            url = urlparse(self.path)
            args = parse_qs(url.query, keep_blank_values=True)

            def query(key, default=''):
                return args.get(key, [default])[0]

            if url.path == '/':
                self.send(200, (ROOT / 'index.html').read_bytes(), 'text/html; charset=utf-8', **{
                    'X-Frame-Options': 'DENY', 'Content-Security-Policy': "frame-ancestors 'none'",
                })
            elif url.path == '/api/health':
                self.send(200, {'ok': True, 'app': 'duped'})
            elif url.path == '/api/volumes':
                self.send(200, {'volumes': mounted_volumes()})
            elif url.path == '/api/groups':
                offset = max(0, int(query('offset', '0')))
                limit = min(200, max(1, int(query('limit', '40'))))
                q = query('q').lower()
                scan = read_scan()
                groups = scan['groups']
                filtered = [g for g in groups if any(q in f['path'].lower() for f in g['files'])] if q else groups
                self.send(200, {'groups': filtered[offset:offset + limit], 'total': len(filtered),
                                'summary': scan.get('summary') or summary([]),
                                'scanned_at': scan.get('scanned_at')})
            elif url.path == '/api/scan/status':
                self.send(200, scan_status(), **{'Cache-Control': 'no-store'})
            elif url.path == '/api/thumb':
                body = thumbnail(query('path'), query('frame')).read_bytes()
                self.send(200, body, 'image/jpeg', **{
                    'Cache-Control': 'private, max-age=3600', 'X-Content-Type-Options': 'nosniff',
                    'Cross-Origin-Resource-Policy': 'same-origin',
                })
            elif url.path == '/api/media':
                self.send_media(query('path'))
            elif url.path == '/api/settings':
                self.send(200, {**load_settings(), 'default_excludes': DEFAULT_EXCLUDES})
            elif url.path == '/api/ledger':
                self.send(200, ledger_page(query('status', 'all'), int(query('offset', '0')),
                                           int(query('limit', '100'))))
            else:
                self.send(404, {'error': 'Not found'})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except APIError as exc:
            if exc.status == 403 and urlparse(self.path).path == '/':
                local_url = f'http://127.0.0.1:{self.server.server_port}/'
                page = ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Open Duped locally</title>'
                        '<h1>Open Duped locally</h1><p>Duped is available only on this Mac. '
                        f'<a href="{local_url}">Open Duped at {local_url}</a>.</p></html>')
                self.send(403, page.encode(), 'text/html; charset=utf-8')
            else:
                self.send(exc.status, exc.payload)
        except FileNotFoundError as exc:
            self.send(404, {'error': str(exc)})
        except (ValueError, KeyError) as exc:
            self.send(400, {'error': str(exc)})
        except Exception as exc:
            self.send(500, {'error': str(exc)})

    def drain_rejected_body(self):
        if self.headers.get('Transfer-Encoding') is not None:
            return
        try:
            remaining = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return
        if not 0 < remaining <= MAX_REJECTED_BODY:
            return

        # http.client may send headers and body separately. Read the body before
        # closing the connection so a small rejected POST can receive its 403.
        original_timeout = self.connection.gettimeout()
        deadline = time.monotonic() + 1
        try:
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(remaining)
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            self.connection.settimeout(original_timeout)

    def do_POST(self):
        try:
            origin = self.headers.get('Origin')
            if origin is not None and origin.lower() not in {f'http://{host}' for host in self.loopback_hosts()}:
                self.drain_rejected_body()
                raise APIError(403, 'Origin not allowed')
            self.check_host()
            length = int(self.headers.get('Content-Length', '0'))
            if length > MAX_BODY:
                raise APIError(413, 'Request body is too large')
            if length < 0 or self.headers.get('Transfer-Encoding') is not None:
                raise ValueError('Invalid request body framing')
            data = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(data, dict):
                raise ValueError('Provide a JSON object')
            route = urlparse(self.path).path
            if route == '/api/scan':
                self.send(202, start_scan(data))
            elif route == '/api/scan/cancel':
                self.send(200, cancel_scan())
            elif route == '/api/settings':
                self.send(200, {**save_settings(data), 'default_excludes': DEFAULT_EXCLUDES})
            elif route == '/api/reconcile':
                self.send(200, reconcile(data))
            elif route == '/api/restore':
                self.send(200, restore(data))
            elif route == '/api/reveal':
                self.send(200, reveal(data.get('path')))
            else:
                self.send(404, {'error': 'Not found'})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except APIError as exc:
            self.send(exc.status, exc.payload)
        except FileNotFoundError as exc:
            self.send(404, {'error': str(exc)})
        except (ValueError, KeyError, TypeError) as exc:
            self.send(400, {'error': str(exc)})
        except Exception as exc:
            self.send(500, {'error': str(exc)})


def handle_sigterm(signum, frame):
    raise SystemExit(0)


class IPv6LoopbackServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8787)
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, handle_sigterm)
    try:
        with ExitStack() as servers:
            httpd = servers.enter_context(ThreadingHTTPServer(('127.0.0.1', options.port), Handler))
            port = httpd.server_port
            try:
                ipv6 = servers.enter_context(IPv6LoopbackServer(('::1', port), Handler))
            except OSError as exc:
                if exc.errno not in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL):
                    raise
            else:
                threading.Thread(target=ipv6.serve_forever, daemon=True).start()
                servers.callback(ipv6.shutdown)
            print(f'Duped listening at http://127.0.0.1:{port}', flush=True)
            httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        raise SystemExit(f'Could not start Duped on port {options.port}. {exc}') from None
    finally:
        cleanup_scan()
