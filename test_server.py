import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode
import server


POPEN = subprocess.Popen


class SocketPairServer(ThreadingHTTPServer):
    """Run the real HTTP handler over local socket pairs without a listener."""

    def __init__(self, address, handler):
        super().__init__(address, handler, bind_and_activate=False)
        self.server_port = 8787
        self.stopped = threading.Event()

    def serve_forever(self, poll_interval=.5):
        self.stopped.wait()

    def shutdown(self):
        self.stopped.set()

    def connect(self):
        client, peer = socket.socketpair()
        self.process_request(peer, self.server_address)
        return client


class SocketPairConnection(http.client.HTTPConnection):
    def __init__(self, httpd, timeout=5):
        super().__init__('127.0.0.1', httpd.server_port, timeout=timeout)
        self.httpd = httpd

    def connect(self):
        self.sock = self.httpd.connect()
        self.sock.settimeout(self.timeout)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state = patch.object(server, 'STATE', self.root / 'state')
        self.state.start()

        self.scan_state = patch.object(server, 'SCAN_STATE', server.initial_scan_state())
        self.scan_state.start()
        self.scan_proc = patch.object(server, 'SCAN_PROC', None)
        self.scan_proc.start()
        self.scan_thread = patch.object(server, 'SCAN_THREAD', None)
        self.scan_thread.start()
        self.scan_removed = patch.object(server, 'SCAN_REMOVED', set())
        self.scan_removed.start()
        self.home = patch.object(Path, 'home', return_value=self.root)
        self.home.start()
        tool_lookup = patch.object(server, 'find_tool', side_effect=lambda name: '/tools/' + name)
        tool_lookup.start()
        self.addCleanup(tool_lookup.stop)
        if self._testMethodName == 'test_groups_and_missing_thumbnail':
            with socket.socket() as probe:
                try:
                    probe.bind(('127.0.0.1', 0))
                except PermissionError:
                    self.use_socket_pair_for_existing_test()

    def tearDown(self):
        server.cleanup_scan()
        if server.SCAN_THREAD is not None:
            server.SCAN_THREAD.join(timeout=5)
        self.home.stop()
        self.scan_removed.stop()
        self.scan_thread.stop()
        self.scan_proc.stop()
        self.scan_state.stop()
        self.state.stop()
        self.temp.cleanup()

    def test_parse_and_sort(self):
        payload = {'groups': [
            {'file_len': 10, 'file_hash': 'small', 'files': ['/a', '/b']},
            {'file_len': 20, 'file_hash': 'large', 'files': ['/c', '/d', '/e']}]}
        groups = server.parse_fclones(json.dumps(payload))
        self.assertEqual([g['id'] for g in groups], ['large', 'small'])
        self.assertEqual(groups[0]['reclaimable_bytes'], 40)
        self.assertEqual(server.summary(groups), {'groups': 2, 'redundant_files': 3, 'reclaimable_bytes': 50})

    def test_quarantine_preserves_structure_and_collision(self):
        home = self.root / 'home'
        source = home / 'media/nested/clip.mov'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'first')
        with patch.object(Path, 'home', return_value=home):
            dest = Path(server.quarantine(str(source)))
            self.assertEqual(dest, home / '_dupes_review/media/nested/clip.mov')
            self.assertFalse(source.exists())
            source.write_bytes(b'second')
            second = Path(server.quarantine(str(source)))
        self.assertNotEqual(dest, second)
        self.assertEqual(dest.read_bytes(), b'first')
        self.assertEqual(second.read_bytes(), b'second')

    def test_groups_and_missing_thumbnail(self):
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection('127.0.0.1', httpd.server_port)
        try:
            connection.request('GET', '/api/groups')
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())['summary']['groups'], 0)
            server.save_groups(server.parse_fclones(json.dumps({'groups': [{'file_len': 12, 'file_hash': 'x', 'files': ['/a', '/b']}]})))
            connection.request('GET', '/api/groups?offset=0&limit=1&q=a')
            response = connection.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertEqual(len(data['groups']), 1)
            self.assertEqual(data['summary']['reclaimable_bytes'], 12)
            connection.request('GET', '/api/groups?limit=invalid')
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            connection.request('GET', '/api/thumb?path=/missing-dupes-test-file')
            response = connection.getresponse()
            self.assertEqual(response.status, 404)
            self.assertIn('error', json.loads(response.read()))
        finally:
            connection.close()
            httpd.shutdown()
            httpd.server_close()
            thread.join()

    def use_socket_pair_for_existing_test(self):
        # Keep the original test body and use its TCP transport wherever permitted.
        httpd = SocketPairServer(('127.0.0.1', 0), server.Handler)
        self.addCleanup(httpd.server_close)
        server_patch = patch(__name__ + '.ThreadingHTTPServer', return_value=httpd)
        connection_patch = patch.object(http.client, 'HTTPConnection',
                                        side_effect=lambda *_: SocketPairConnection(httpd))
        for replacement in (server_patch, connection_patch):
            replacement.start()
            self.addCleanup(replacement.stop)

    def start_http(self):
        self.httpd = SocketPairServer(('127.0.0.1', 0), server.Handler)
        self.addCleanup(self.httpd.server_close)

    def request(self, method, path, data=None, headers=None):
        connection = SocketPairConnection(self.httpd)
        try:
            body = json.dumps(data) if data is not None else None
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            body = response.read()
            if response.getheader('Content-Type') == 'application/json' and body:
                body = json.loads(body)
            return response.status, response.headers, body
        finally:
            connection.close()

    def api(self, method, path, data=None, expected=200, headers=None):
        status, _, body = self.request(method, path, data, headers)
        self.assertEqual(status, expected, body)
        return body

    def wait_for_scan(self, target, field='status'):
        deadline = time.monotonic() + 5
        while True:
            result = self.api('GET', '/api/scan/status')
            if result[field] == target:
                return result
            if result['status'] not in server.SCAN_ACTIVE or time.monotonic() >= deadline:
                self.fail(f'Scan did not reach {target}: {result}')
            time.sleep(.01)

    def make_file(self, name, content=b'same bytes'):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def seed_group(self, *paths):
        files = [{'path': str(p), 'size': p.stat().st_size, 'mtime': p.stat().st_mtime} for p in paths]
        groups = server.normalize([{'id': 'seed', 'size': files[0]['size'], 'files': files}])
        server.save_groups(groups)
        return groups

    def scan_process(self, cmd, *, lines=None, **kwargs):
        payload = {'groups': [{'file_len': 2048, 'file_hash': 'new',
                               'files': [str(self.root / 'first'), str(self.root / 'second')]}]}
        lines = lines or ('fclones: info: Scanned 12 file entries\n'
                          'fclones: info: Found 2 (4.0 KB) redundant files\n')
        program = ("import os, sys; assert os.isatty(2) and not os.isatty(1); "
                   "os.write(2, sys.argv[1].encode()); sys.stdout.write(sys.argv[2])")
        return POPEN([sys.executable, '-c', program, lines, json.dumps(payload)], **kwargs)

    def test_async_scan_progress_and_default_excludes(self):
        self.start_http()
        with patch.object(server.subprocess, 'Popen', side_effect=self.scan_process) as popen:
            start = self.api('POST', '/api/scan', {'paths': [str(self.root)]}, expected=202)
            self.assertTrue(start['job_id'])
            result = self.wait_for_scan('completed')
        cmd = popen.call_args.args[0]
        exclude_args = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--exclude']
        self.assertEqual(exclude_args, ['**/.Trashes/**', '**/CacheClip/**', '**/.Spotlight-V100/**',
                                        '**/.fseventsd/**', '**/_dupes_review/**',
                                        '/Users/*/Library/**', '/Library/**', '/System/**', '/private/**',
                                        '**/*.app/**', '**/*.photoslibrary/**', '**/node_modules/**'])
        self.assertIn('--ignore-case', cmd)
        glob = cmd[cmd.index('--name') + 1]
        self.assertTrue(glob.startswith('*.{') and glob.endswith('}'))
        extensions = {'mov', 'mp4', 'heic', 'jpg', 'wav', 'mp3', 'braw', 'r3d', 'ari',
                      'mpg', 'mpeg', 'wmv', '3gp', 'ts', 'vob', 'mj2', 'dpx'}
        self.assertTrue(extensions <= set(glob[3:-1].split(',')))
        self.assertNotIn('-o', cmd)
        self.assertEqual(popen.call_args.kwargs['stdout'], subprocess.PIPE)
        self.assertTrue(popen.call_args.kwargs['start_new_session'])
        self.assertEqual(list(server.STATE.iterdir()), [server.STATE / 'last-scan.json'])
        self.assertEqual(result['files_scanned'], 12)
        self.assertEqual(result['summary']['groups'], 1)
        self.assertEqual(result['redundant_files'], 2)
        groups_response = self.api('GET', '/api/groups')
        self.assertEqual(groups_response['groups'][0]['id'], 'new')
        self.assertEqual(groups_response['scanned_at'], result['scanned_at'])
        self.assertEqual(server.read_scan()['scan_started_ns'], start['scan_started_ns'])

    def test_async_scan_exclude_override_and_custom_excludes(self):
        self.start_http()
        data = {'paths': [str(self.root)], 'use_default_excludes': False,
                'custom_excludes': ['ProxyMedia', '**/Render/**'], 'all_files': True}
        with patch.object(server.subprocess, 'Popen', side_effect=self.scan_process) as popen:
            self.api('POST', '/api/scan', data, expected=202)
            self.wait_for_scan('completed')
            self.api('POST', '/api/scan', dict(data, custom_excludes=['-bad']), expected=400)
            self.api('POST', '/api/scan', dict(data, all_files='true'), expected=400)
        cmd = popen.call_args.args[0]
        self.assertNotIn('--name', cmd)
        self.assertEqual([cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--exclude'],
                         ['**/ProxyMedia/**', '**/Render/**'])
        self.assertEqual(popen.call_count, 1)

    def test_scan_warnings_survive_log_tail_and_restart(self):
        self.start_http()
        warning = 'Failed to read dir /Volumes/Fixture/private. Permission denied.'

        def scan_process(*args, **kwargs):
            lines = 'fclones: warn: ' + warning + '\n' + 'fclones:  info: Progress\n' * 15
            return self.scan_process(*args, lines=lines, **kwargs)

        with patch.object(server.subprocess, 'Popen', side_effect=scan_process):
            self.api('POST', '/api/scan', {'paths': [str(self.root)]}, expected=202)
            result = self.wait_for_scan('completed')
        self.assertEqual(result['message'], 'Scan completed with warnings')
        self.assertEqual(result['warning_count'], 1)
        self.assertEqual(result['warnings'], [warning])
        self.assertFalse(any(warning in line for line in result['log_tail']))
        with patch.object(server, 'SCAN_STATE', server.initial_scan_state()):
            idle = self.api('GET', '/api/scan/status')
            self.assertEqual(idle['warnings'], [warning])
            self.assertEqual(idle['paths'], [str(self.root)])

    def test_scan_validation_identifies_failing_paths(self):
        self.start_http()
        invalid = [str(self.root / 'Missing Volume'), 'relative/folder']
        response = self.api('POST', '/api/scan', {'paths': [str(self.root)] + invalid}, expected=400)
        self.assertEqual(response['invalid_paths'], invalid)
        self.assertTrue(all(path in response['error'] for path in invalid))

    def test_async_scan_cancel_and_conflict(self):
        self.start_http()
        self.seed_group(self.make_file('keeper'), self.make_file('duplicate'))
        scan_file = server.STATE / 'last-scan.json'
        previous = scan_file.read_bytes()
        processes = []

        def launch(*args, **kwargs):
            # The grandchild ignores TERM and keeps both descriptors open.
            grandchild = ("import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                          "os.write(2, b'1/6: Scanning files [<==>] 1\\r'); time.sleep(30)")
            child = ("import subprocess, sys; "
                     "subprocess.Popen([sys.executable, '-c', sys.argv[1]]).wait()")
            process = POPEN([sys.executable, '-c', child, grandchild], **kwargs)
            processes.append(process)
            return process
        data = {'paths': [str(self.root)]}
        with patch.object(server.subprocess, 'Popen', side_effect=launch), \
                patch.object(server, 'signal_scan_group', wraps=server.signal_scan_group) as send_signal:
            self.api('POST', '/api/scan/cancel', expected=409)
            first = self.api('POST', '/api/scan', data, expected=202)
            self.wait_for_scan('scanning', 'stage')
            conflict = self.api('POST', '/api/scan', data, expected=409)
            self.assertEqual(conflict['status']['job_id'], first['job_id'])
            self.assertEqual(self.api('GET', '/api/groups')['groups'][0]['id'], 'seed')
            self.assertEqual(self.api('POST', '/api/scan/cancel')['status'], 'cancelling')
            self.wait_for_scan('cancelled')
            self.api('POST', '/api/scan/cancel', expected=409)
        process, = processes
        self.assertEqual(process.returncode, -signal.SIGTERM)
        self.assertTrue(process.stdout.closed)
        self.assertEqual([call.args for call in send_signal.call_args_list],
                         [(process, signal.SIGTERM), (process, signal.SIGKILL)])
        self.assertEqual(scan_file.read_bytes(), previous)

    def test_pty_progress_updates_live_counters_and_current_phase(self):
        self.start_http()
        program = r"""
import os, sys, time
def checkpoint(name):
    while not os.path.exists(os.path.join(sys.argv[1], name)):
        time.sleep(.01)
os.write(2, b'\x1b[J1/6: Scanning files [<==>] 1,234\x1b[1000D')
checkpoint('scanned')
os.write(2, b'fclones: info: Found 80 (8 KB) candidates after grouping by paths\n')
os.write(2, b'\x1b[32m4/6: Grouping by prefix [==> ] 25 / ')
os.write(2, b'100\x1b[0m\r')
checkpoint('prefix')
os.write(2, b'6/6: Grouping by contents [==> ] 2.5 MB / 5 MB\x1b[1000D')
os.write(2, b'5/6: Grouping by suffix [===>] 100 / 100\r')
checkpoint('hashed')
sys.stdout.write('{"padding":"' + 'X' * 250000 + '","groups":[]}')
os.write(2, b'fclones: info: Found 50 (5 KB) redundant files\n')
"""
        def launch(*args, **kwargs):
            return POPEN([sys.executable, '-c', program, str(self.root)], **kwargs)

        with patch.object(server.subprocess, 'Popen', side_effect=launch):
            start = self.api('POST', '/api/scan', {'paths': [str(self.root)]}, expected=202)
            scanning = self.wait_for_scan('scanning', 'stage')
            self.assertEqual(scanning['files_scanned'], 1234)
            self.assertEqual(scanning['progress_current'], 1234)
            self.assertIsNone(scanning['progress_pct'])
            self.assertNotIn('\x1b', scanning['live_line'])
            self.assertEqual(scanning['scan_started_at'], start['scan_started_at'])
            self.assertEqual(scanning['log_tail'], [])
            (self.root / 'scanned').touch()
            prefix = self.wait_for_scan('hashing_prefix', 'stage')
            self.assertEqual(prefix['candidates'], 80)
            self.assertEqual((prefix['progress_current'], prefix['progress_total'], prefix['progress_pct']),
                             (25, 100, 25))
            time.sleep(.15)
            (self.root / 'prefix').touch()
            hashing = self.wait_for_scan('hashing_full', 'stage')
            self.assertEqual(hashing['live_line'], 'Grouping by contents · 2.5 MB / 5 MB')
            self.assertEqual((hashing['progress_current'], hashing['progress_total'], hashing['progress_pct']),
                             (2500000, 5000000, 50))
            self.assertGreater(hashing['elapsed_seconds'], start['elapsed_seconds'])
            (self.root / 'hashed').touch()
            completed = self.wait_for_scan('completed')
        self.assertEqual(completed['redundant_files'], 50)

    def test_pty_is_closed_if_fclones_cannot_start(self):
        opened = []
        openpty = server.pty.openpty

        def capture_fds():
            opened.extend(openpty())
            return tuple(opened)

        with patch.object(server.pty, 'openpty', side_effect=capture_fds), \
                patch.object(server.subprocess, 'Popen', side_effect=FileNotFoundError('fixture')):
            with self.assertRaises(FileNotFoundError):
                server.run_fclones(['missing-fclones'], self.root / 'scan.json')
        self.assertEqual(len(opened), 2)
        for descriptor in opened:
            with self.assertRaises(OSError):
                os.fstat(descriptor)

    def test_media_range_streaming_head_and_path_validation(self):
        self.start_http()
        content = bytes(range(250)) * 4
        clip = self.make_file('clip.mp4', content)
        other = self.make_file('unlisted.mp4', content)
        self.seed_group(clip, self.make_file('copy.mp4', content))
        url = '/api/media?' + urlencode({'path': clip})
        status, headers, body = self.request('HEAD', url)
        self.assertEqual((status, body), (200, b''))
        self.assertEqual(headers['Accept-Ranges'], 'bytes')
        self.assertEqual(headers['Content-Length'], '1000')
        self.assertEqual(headers['Content-Type'], 'video/mp4')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(self.api('GET', url), content)
        for value, start, end in [('bytes=0-99', 0, 99), ('bytes=900-', 900, 999), ('bytes=-50', 950, 999)]:
            with self.subTest(value=value):
                status, headers, body = self.request('GET', url, headers={'Range': value})
                self.assertEqual(status, 206)
                self.assertEqual(headers['Content-Range'], f'bytes {start}-{end}/1000')
                self.assertEqual(int(headers['Content-Length']), end - start + 1)
                self.assertEqual(body, content[start:end + 1])
        for value in ('bytes=1500-2000', 'bytes=0-1,2-3', 'bytes=-'):
            status, headers, _ = self.request('GET', url, headers={'Range': value})
            self.assertEqual(status, 416)
            self.assertEqual(headers['Content-Range'], 'bytes */1000')
        status, headers, body = self.request('HEAD', url, headers={'Range': 'bytes=0-99'})
        self.assertEqual((status, headers['Content-Length'], body), (206, '100', b''))
        for path, status in [(other, 404), ('relative.mp4', 400), ('/invalid\0.mov', 400)]:
            self.api('GET', '/api/media?' + urlencode({'path': path}), expected=status)

    def test_thumb_scrub_frames_validation_and_cache(self):
        self.start_http()
        clip = self.make_file('clip.mov')
        self.seed_group(clip, self.make_file('copy.mov'))
        base_url = '/api/thumb?' + urlencode({'path': clip}) + '&frame='
        jpeg = b'\xff\xd8synthetic JPEG\xff\xd9'
        seeks = []

        def run(cmd, **kwargs):
            if cmd[0].endswith('/ffprobe'):
                return Mock(stdout='100.0\n')
            self.assertTrue(cmd[0].endswith('/ffmpeg'))
            seeks.append(cmd[cmd.index('-ss') + 1])
            Path(cmd[cmd.index('-y') + 1]).write_bytes(jpeg)
            return Mock()

        with patch.object(server.subprocess, 'run', side_effect=run) as process:
            for frame in (10, 50, 85, 50):
                status, headers, body = self.request('GET', base_url + str(frame))
                self.assertEqual((status, headers['Content-Type'], body), (200, 'image/jpeg', jpeg))
            self.api('GET', base_url + '42', expected=400)
            unlisted = self.make_file('unlisted.mov')
            self.api('GET', '/api/thumb?' + urlencode({'path': unlisted}), expected=404)
            self.assertEqual(process.call_count, 6)
        self.assertEqual(seeks, ['10.000', '50.000', '85.000'])

    def test_thumbnail_negative_cache_and_non_media_fast_404(self):
        self.start_http()
        broken = self.make_file('broken.mxf')
        document = self.make_file('notes.txt')
        self.seed_group(broken, document)
        broken_url = '/api/thumb?' + urlencode({'path': broken})
        document_url = '/api/thumb?' + urlencode({'path': document})
        failed = server.subprocess.CalledProcessError(1, ['ffmpeg'])
        with patch.object(server.subprocess, 'run', side_effect=failed) as process:
            with patch.object(server, 'resolve_allowed_media', wraps=server.resolve_allowed_media) as resolve:
                self.api('GET', document_url, expected=404)
                resolve.assert_not_called()
            process.assert_not_called()
            self.api('GET', broken_url, expected=404)
            self.api('GET', broken_url, expected=404)
            self.assertEqual(process.call_count, 1)
            self.assertTrue(process.call_args.args[0][0].endswith('/ffmpeg'))
            self.assertEqual(process.call_args.kwargs['timeout'], 10)
            marker, = (server.STATE / 'thumbs').glob('*.fail')
            early = time.time() - 3590
            os.utime(marker, (early, early))
            self.api('GET', broken_url, expected=404)
            self.assertEqual(process.call_count, 1)
            late = time.time() - 3601
            os.utime(marker, (late, late))
            self.api('GET', broken_url, expected=404)
            self.assertEqual(process.call_count, 2)

    def test_scrub_uses_first_frame_when_probe_duration_is_unavailable(self):
        self.start_http()
        short = self.make_file('short.mov')
        self.seed_group(short, self.make_file('copy.mov'))
        url = '/api/thumb?' + urlencode({'path': short})
        probe_outcomes = iter((Mock(stdout='.10\n'), subprocess.TimeoutExpired('ffprobe', 5)))

        def run(cmd, **kwargs):
            if cmd[0].endswith('/ffprobe'):
                result = next(probe_outcomes)
                if isinstance(result, Exception):
                    raise result
                return result
            self.assertTrue(cmd[0].endswith('/ffmpeg'))
            self.assertNotIn('-ss', cmd)
            Path(cmd[-1]).write_bytes(b'JPEG')
            return Mock()

        with patch.object(server.subprocess, 'run', side_effect=run) as process:
            for frame in ('10', '50'):
                self.assertEqual(self.api('GET', url + '&frame=' + frame), b'JPEG')
            self.assertEqual(process.call_count, 4)
        self.assertEqual(list((server.STATE / 'thumbs').glob('*.fail')), [])

    def test_transient_thumbnail_failures_are_retried(self):
        self.start_http()
        video = self.make_file('clip.mp4')
        image = self.make_file('clip.heic')
        self.seed_group(video, image)
        video_url = '/api/thumb?' + urlencode({'path': video})
        image_url = '/api/thumb?' + urlencode({'path': image})
        with patch.object(server.subprocess, 'run',
                          side_effect=subprocess.TimeoutExpired('ffmpeg', 10)) as process:
            for _ in range(2):
                self.api('GET', video_url, expected=404)
            self.assertEqual(process.call_count, 2)
        with patch.object(server, 'find_tool', side_effect=FileNotFoundError('ffmpeg')) as lookup:
            for _ in range(2):
                self.api('GET', video_url, expected=404)
            self.assertEqual(lookup.call_count, 2)
        with patch.object(server.subprocess, 'run', side_effect=[
            subprocess.CalledProcessError(1, ['/usr/bin/sips']),
            subprocess.TimeoutExpired('qlmanage', 8),
            subprocess.CalledProcessError(1, ['/usr/bin/sips']),
            subprocess.TimeoutExpired('qlmanage', 8),
        ]) as process:
            for _ in range(2):
                self.api('GET', image_url, expected=404)
            self.assertEqual(process.call_count, 4)
        self.assertEqual(list((server.STATE / 'thumbs').glob('*.fail')), [])

    def test_thumbnail_work_is_coalesced_and_limited_to_three(self):
        clips = [self.make_file(f'clip{index}.mov') for index in range(4)]
        self.seed_group(*clips)
        requests = [clips[0]] * 4 + clips[1:]
        ready = threading.Barrier(len(requests))
        three_active, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        calls = []
        active = peak = 0

        def request(clip):
            ready.wait(timeout=5)
            return server.thumbnail(str(clip))

        def generate(clip, target, *_):
            nonlocal active, peak
            with lock:
                calls.append(clip)
                active += 1
                peak = max(peak, active)
                if active == 3:
                    three_active.set()
            try:
                if not release.wait(5):
                    raise TimeoutError('Test did not release thumbnail workers')
                target.write_bytes(b'JPEG')
                return True
            finally:
                with lock:
                    active -= 1

        with patch.object(server, 'generate_thumbnail', side_effect=generate):
            with ThreadPoolExecutor(max_workers=len(requests)) as pool:
                results = [pool.submit(request, clip) for clip in requests]
                try:
                    self.assertTrue(three_active.wait(5))
                finally:
                    release.set()
                targets = [result.result(timeout=5) for result in results]
        self.assertEqual(len(set(targets)), len(clips))
        self.assertCountEqual(calls, [os.path.realpath(clip) for clip in clips])
        self.assertEqual(peak, 3)
        self.assertEqual(server.THUMBNAIL_IN_FLIGHT, {})

    def test_protected_project_trees_resolve_and_premiere(self):
        self.make_file('proj_resolve/show.drp')
        self.make_file('proj_pr/edit.prproj')
        self.make_file('stray.drp')
        cases = [
            ('proj_resolve/Media/clip.mov', 'Inside DaVinci Resolve project tree'),
            ('backups/Resolve Project Backups/auto/clip.mov', 'Resolve Project Backups'),
            ('proj_pr/Footage/clip.mov', 'Inside Premiere Pro project tree'),
            ('backups/Adobe Premiere Pro Auto-Save/clip.mov', 'Adobe Premiere Pro Auto-Save'),
            ('exports/clip.mov', None),
            ('Downloads/clip.mov', None),
        ]
        cache = {}
        for name, reason in cases:
            with self.subTest(name=name):
                clip = self.make_file(name)
                self.assertEqual(server.detect_protection(clip, cache), (reason is not None, reason))

    def test_bundle_protection_for_ancestor_files_and_cached_scans(self):
        self.start_http()
        cases = {
            '.photoslibrary': 'Photos library', '.fcpbundle': 'Final Cut Pro library',
            '.imovielibrary': 'iMovie library', '.app': 'Application bundle',
            '.lrcat': 'Lightroom catalog', '.aplibrary': 'Aperture library',
        }
        for extension, reason in cases.items():
            with self.subTest(extension=extension):
                self.assertEqual(server.detect_protection(self.root / ('Item' + extension)), (True, reason))
                clip = self.make_file(f'Package{extension.upper()}/Originals/clip.mov')
                self.assertEqual(server.detect_protection(clip), (True, reason))
        clip = self.root / 'Package.APLIBRARY/Originals/clip.mov'
        keeper = self.make_file('keeper.mov')
        groups = self.seed_group(clip, keeper)
        groups[0]['files'][0]['protected'] = False
        server.save_groups(groups)
        record = self.api('GET', '/api/groups')['groups'][0]['files'][0]
        self.assertTrue(record['protected'])
        self.assertEqual(record['protected_reason'], 'Aperture library')

    def test_smart_select_protection_folder_priority_and_reconcile_guard(self):
        archive_a = {'path': '/Volumes/ArchiveA/subfolder/clip.mov', 'mtime': 42}
        archive_b = {'path': '/Volumes/ArchiveB/clip.mov', 'mtime': 1}
        files = [archive_b, archive_a]
        prefixes = ['/Volumes/ArchiveA', '/Volumes/ArchiveB']
        for strategy in ('priority', 'oldest', 'shortest', 'newest'):
            self.assertEqual(server.select_removable({'files': files}, strategy, prefixes), [archive_b['path']])
        self.assertEqual(server.select_removable({'files': files}, 'oldest', prefixes, False), [archive_a['path']])
        archive_b['protected'] = True
        self.assertEqual(server.select_removable({'files': files}, 'priority', prefixes), [archive_a['path']])
        archive_a['protected'] = True
        self.assertEqual(server.select_removable({'files': files}, 'priority', prefixes), [])

        self.start_http()
        protected = self.make_file('project/Media/clip.mov')
        keeper = self.make_file('export/clip.mov')
        groups = self.seed_group(protected, keeper)
        for file in groups[0]['files']:
            file['protected'] = False
        server.save_groups(groups)
        self.make_file('project/edit.prproj')
        data = {'paths': [str(protected)], 'action': 'quarantine'}
        result = self.api('POST', '/api/reconcile', data)
        self.assertEqual(result['moved'], [])
        self.assertEqual(result['errors'], [
            {'path': str(protected), 'error': 'Protected project file (override required)'}])
        self.assertTrue(protected.is_file())
        files = self.api('GET', '/api/groups')['groups'][0]['files']
        self.assertEqual(files[0]['protected_reason'], 'Inside Premiere Pro project tree')
        result = self.api('POST', '/api/reconcile', dict(data, allow_protected=True))
        self.assertEqual(result['errors'], [])
        self.assertEqual(len(result['moved']), 1)
        self.assertFalse(protected.exists())

    def test_settings_get_post_and_validation(self):
        self.start_http()
        route = '/api/settings'
        defaults = self.api('GET', route)
        self.assertEqual(defaults, {
            'priority_prefixes': [],
            'use_default_excludes': True, 'custom_excludes': [], 'default_excludes': server.DEFAULT_EXCLUDES,
        })
        changed = {'priority_prefixes': ['/Masters/', '/Archive', '/Masters', '/'],
                   'use_default_excludes': False, 'custom_excludes': ['Render']}
        expected = dict(changed, priority_prefixes=['/Masters', '/Archive', '/'])
        saved = self.api('POST', route, changed)
        self.assertEqual(saved, dict(expected, default_excludes=server.DEFAULT_EXCLUDES))
        self.assertEqual(json.loads((server.STATE / 'settings.json').read_text()), expected)
        self.api('POST', route, {'priority_prefixes': ['relative']}, expected=400)
        self.assertEqual(self.api('GET', route), saved)

    def test_reconcile_rejects_modified_target_or_all_survivors(self):
        self.start_http()
        target = self.make_file('target.mov')
        survivor = self.make_file('copy.mov')
        original = target.read_bytes()
        self.seed_group(target, survivor)
        target.write_bytes(original + b'changed size')
        data = {'paths': [str(target)], 'action': 'quarantine'}
        result = self.api('POST', '/api/reconcile', data)
        self.assertEqual(result['moved'], [])
        self.assertIn('changed since scan', result['errors'][0]['error'])
        self.assertEqual(result['errors'][0]['path'], str(target))
        self.assertTrue(target.exists())

        target.write_bytes(original)
        current = survivor.stat()
        groups = self.seed_group(target, survivor)
        groups[0]['files'][1]['mtime_ns'] = current.st_mtime_ns
        server.save_groups(groups)
        survivor.write_bytes(b'x' * current.st_size)
        os.utime(survivor, ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000_000))
        with patch.object(server.subprocess, 'run') as process:
            result = self.api('POST', '/api/reconcile', dict(data, action='trash'))
        self.assertEqual(result['moved'], [])
        self.assertIn('changed since scan', result['errors'][0]['error'])
        self.assertEqual(result['errors'][0]['path'], str(target))
        process.assert_not_called()
        self.assertTrue(target.exists())

        keeper = self.make_file('another.mov')
        groups[0]['files'].append({'path': str(keeper), 'size': keeper.stat().st_size, 'mtime': None})
        server.save_groups(groups)
        self.assertEqual(len(self.api('POST', '/api/reconcile', data)['moved']), 1)

    def test_reconcile_rejects_mtime_newer_than_scan_start(self):
        self.start_http()
        target = self.make_file('target.mov')
        copy = self.make_file('copy.mov')
        scan_start = time.time_ns() - 5_000_000_000
        for path, mtime in ((target, scan_start - 1_000_000_000),
                            (copy, scan_start + 1_000_000_000)):
            os.utime(path, ns=(mtime, mtime))
        groups = self.seed_group(target, copy)
        for record, path in zip(groups[0]['files'], (target, copy)):
            record['mtime_ns'] = path.stat().st_mtime_ns
        server.save_groups(groups, scan_started_ns=scan_start)
        for path in (target, copy):
            result = self.api('POST', '/api/reconcile', {'paths': [str(path)], 'action': 'quarantine'})
            self.assertEqual(result['moved'], [])
            self.assertIn('changed since scan', result['errors'][0]['error'])
            self.assertTrue(path.is_file())

    def quarantine_for_restore(self, path):
        result = self.api('POST', '/api/reconcile', {'paths': [str(path)], 'action': 'quarantine'})
        self.assertEqual(result['errors'], [])
        destination = Path(result['moved'][0]['destination'])
        entries = self.api('GET', '/api/ledger')['entries']
        return next(e for e in entries if e['quarantined_path'] == str(destination))

    def test_quarantine_ledger_and_restore_roundtrip(self):
        self.start_http()
        path = self.make_file('footage/clip.mov')
        original = path.read_bytes()
        self.seed_group(path, self.make_file('copy.mov'))
        entry = self.quarantine_for_restore(path)
        ledger = server.STATE / 'reconcile-ledger.jsonl'
        before_restore = ledger.read_bytes()
        rows = before_restore.splitlines()
        self.assertEqual(len(rows), 1)
        event = json.loads(rows[0])
        self.assertEqual(event, {
            'event': 'quarantine', 'id': entry['id'], 'timestamp': entry['timestamp'],
            'source_path': str(path), 'quarantined_path': entry['quarantined_path'],
            'group_id': 'seed', 'size': len(original), 'status': 'quarantined',
        })
        self.assertTrue(event['id'])
        self.assertTrue(event['timestamp'])
        self.assertTrue(entry['file_exists'])
        self.assertFalse(entry['destination_exists'])
        result = self.api('POST', '/api/restore', {'id': entry['id']})
        self.assertEqual(result['restored_path'], str(path))
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(Path(entry['quarantined_path']).exists())
        self.assertTrue(ledger.read_bytes().startswith(before_restore))
        restored = self.api('GET', '/api/ledger')['entries'][0]
        self.assertEqual(restored['status'], 'restored')
        self.assertEqual(restored['restored_path'], str(path))
        error = self.api('POST', '/api/restore', {'id': entry['id']}, expected=409)
        self.assertEqual(error['code'], 'already_restored')

    def test_restore_collision_rename_and_missing_file(self):
        self.start_http()
        path = self.make_file('clip.mov')
        original = path.read_bytes()
        second = self.make_file('another.mov')
        self.seed_group(path, second, self.make_file('copy.mov'))
        entry = self.quarantine_for_restore(path)
        quarantined = Path(entry['quarantined_path'])
        path.write_bytes(b'replacement')
        data = {'id': entry['id']}
        error = self.api('POST', '/api/restore', data, expected=409)
        self.assertEqual(error['code'], 'destination_exists')
        self.assertEqual(path.read_bytes(), b'replacement')
        self.assertEqual(quarantined.read_bytes(), original)
        result = self.api('POST', '/api/restore', dict(data, on_collision='rename'))
        renamed = path.with_name('clip_restored_1.mov')
        self.assertEqual(result['restored_path'], str(renamed))
        self.assertEqual(renamed.read_bytes(), original)
        self.assertEqual(path.read_bytes(), b'replacement')
        missing = self.quarantine_for_restore(second)
        Path(missing['quarantined_path']).unlink()
        error = self.api('POST', '/api/restore', {'id': missing['id']}, expected=404)
        self.assertEqual(error['code'], 'missing_quarantined_file')
        error = self.api('POST', '/api/restore', {'id': 'unknown'}, expected=404)
        self.assertEqual(error['code'], 'not_found')

    def test_cross_origin_rejected_on_all_post_routes(self):
        self.start_http()
        for route in ('scan', 'scan/cancel', 'restore', 'settings', 'reconcile', 'reveal'):
            with self.subTest(route=route):
                result = self.api('POST', '/api/' + route, {}, expected=403,
                                  headers={'Origin': 'http://evil.example'})
                self.assertEqual(result['error'], 'Origin not allowed')
        status, _, _ = self.request('POST', '/api/settings', headers={'Content-Length': '1048577'})
        self.assertEqual(status, 413)

    def test_loopback_aliases_health_and_volumes(self):
        self.start_http()
        volumes = self.root / 'Volumes'
        for name in ('z Archive', 'Alpha', '.hidden'):
            (volumes / name).mkdir(parents=True)
        (volumes / 'not-a-volume.txt').touch()
        (volumes / 'Macintosh HD').symlink_to('/', target_is_directory=True)
        (volumes / 'Alias').symlink_to(volumes / 'Alpha', target_is_directory=True)
        for host in ('127.0.0.1:8787', 'localhost:8787', '[::1]:8787'):
            with self.subTest(host=host):
                headers = {'Host': host, 'Origin': 'http://' + host}
                with patch.object(server, 'read_scan', side_effect=AssertionError('Health must not read a scan')):
                    health = self.api('GET', '/api/health', headers=headers)
                self.assertEqual(health, {'ok': True, 'app': 'duped'})
                self.api('POST', '/api/settings', {}, headers=headers)
                with patch.object(server, 'VOLUMES_ROOT', volumes):
                    self.assertEqual(self.api('GET', '/api/volumes', headers=headers), {
                        'volumes': [{'name': name, 'path': str(volumes / name)} for name in ('Alpha', 'z Archive')]
                    })
        headers = {'Host': 'external.example:8787'}
        status, response_headers, page = self.request('GET', '/', headers=headers)
        self.assertEqual(status, 403)
        self.assertEqual(response_headers['Content-Type'], 'text/html; charset=utf-8')
        self.assertIn(b'Open Duped locally', page)
        self.api('GET', '/api/health', expected=403, headers=headers)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is needed for the preview keyboard test')
    def test_preview_space_respects_native_controls(self):
        page = (server.ROOT / 'index.html').read_text(encoding='utf-8')
        handler = page.split('function handlePreviewKey(', 1)[1].split("\ndocument.addEventListener('keydown'", 1)[0]
        program = """
const assert = require('node:assert/strict');
const modal = {tagName: 'DIALOG'};
const document = {body: {tagName: 'BODY'}};
let prevented = 0, plays = 0, pauses = 0, clicked = [];
const event = {preventDefault: () => prevented++};
const video = {tagName: 'VIDEO', hidden: false, paused: true,
  play() { plays++; this.paused = false; return Promise.resolve(); },
  pause() { pauses++; this.paused = true; }};
const $ = id => ({click: () => clicked.push(id)});
""" + 'function handlePreviewKey(' + handler + """
for (const control of [video, {tagName: 'BUTTON'}, {tagName: 'INPUT'}]) handlePreviewKey(event, control, ' ');
assert.deepEqual([prevented, plays, pauses], [0, 0, 0]);
handlePreviewKey(event, modal, ' ');
handlePreviewKey(event, document.body, ' ');
assert.deepEqual([prevented, plays, pauses], [2, 1, 1]);
handlePreviewKey(event, video, 'arrowleft');
handlePreviewKey(event, {tagName: 'BUTTON'}, 'arrowright');
assert.deepEqual(clicked, ['previewPrev', 'previewNext']);
"""
        run = subprocess.run([shutil.which('node'), '-'], input=program, text=True,
                             capture_output=True, timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_scan_cache_reuses_snapshot_and_tracks_file_changes(self):
        self.start_http()
        first = self.make_file('first.mov')
        second = self.make_file('second.mov')
        groups = self.seed_group(first, second)
        with patch.object(server.json, 'load', wraps=json.load) as parse:
            self.api('GET', '/api/groups')
            self.api('GET', '/api/groups?q=second')
            self.api('GET', '/api/scan/status')
            self.assertIn(str(first), server.known_scan_paths())
            self.assertEqual(parse.call_count, 1)
            groups[0]['id'] = 'saved again'
            server.save_groups(groups)
            self.assertEqual(self.api('GET', '/api/groups')['groups'][0]['id'], 'saved again')
            self.assertEqual(parse.call_count, 2)
            scan_path = server.STATE / 'last-scan.json'
            scan_path.write_text('{"groups": []}', encoding='utf-8')
            self.assertEqual(self.api('GET', '/api/groups')['groups'], [])
            self.assertEqual(server.known_scan_paths(), frozenset())
            self.assertEqual(parse.call_count, 3)


if __name__ == '__main__':
    unittest.main()
