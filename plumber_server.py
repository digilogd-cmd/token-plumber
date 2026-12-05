# -*- coding: utf-8 -*-
"""
Token Plumber 5 — 내 PC 안에서만 도는 작은 서버 + 화면(index.html)

    python plumber_server.py            # 켜고 브라우저를 연다
    python plumber_server.py --demo     # 가짜 대화로 둘러보기 (실제 기록은 건드리지 않음)

보안
  - 127.0.0.1 에만 열린다 (같은 PC 에서만 접속).
  - 요청마다 Host · Origin · Sec-Fetch-Site 를 확인하고, 켤 때마다 새로 만드는 열쇠(X-Plumber-Token)가
    없으면 모든 기능을 거절한다. 다른 웹사이트가 몰래 이 서버를 부를 수 없다.
  - 화면은 파일 경로나 명령을 보내지 않는다. '대화 열쇠'만 보내고, 실제 경로는 서버가 직접 찾은 목록에서 꺼낸다.
  - index.html 한 장 말고는 어떤 파일도 내주지 않는다.
"""
import argparse
import glob
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import plumber_core as core

KEY_RE = re.compile(r'^[a-z]{2}[0-9a-f]{18}$')
MAX_BODY = 1 << 20
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def claude_compact_runner(exe, sess, timeout):
    """Claude Code 를 화면 없이 열어 그 대화에 /compact 를 보낸다. 인자는 배열로만 넘긴다(shell 없음)."""
    if not core.SESSION_ID_RE.match(sess.get('sessionId') or ''):
        return {'ok': False, 'msg': '대화 번호가 올바르지 않습니다.'}
    flags = 0x08000000 if os.name == 'nt' else 0        # CREATE_NO_WINDOW: 검은 창을 띄우지 않는다
    try:
        p = subprocess.run([exe, '--resume', sess['sessionId'], '-p', '/compact', '--output-format', 'json'],
                           cwd=sess['project'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout, creationflags=flags, shell=False)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'msg': '%d분 안에 끝나지 않아 멈췄습니다.' % (timeout // 60)}
    except OSError as e:
        return {'ok': False, 'msg': 'Claude Code 를 실행하지 못했습니다 (%s).' % e}
    out = p.stdout.decode('utf-8', 'replace').strip()
    try:
        d = json.loads(out)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    if p.returncode != 0 or d.get('is_error'):
        msg = str(d.get('result') or p.stderr.decode('utf-8', 'replace').strip() or out or '알 수 없는 이유').strip()
        return {'ok': False, 'msg': ' '.join(msg.split())[:240]}
    return {'ok': True, 'msg': ''}


class App(object):
    def __init__(self, cfg, port, idle_minutes=30):
        self.cfg = cfg
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self.store = core.Store(cfg)
        self.scanner = core.Scanner(cfg, self.store)
        self.jobs = {}
        self.jobs_lock = threading.Lock()
        self.work_lock = threading.Lock()      # 파일을 고치는 작업은 한 번에 하나만
        self.last_seen = time.time()
        self.idle_minutes = idle_minutes
        self.httpd = None
        self.demo = False

    # ── 작업(시간이 걸리는 일) ──
    def start_job(self, kind, fn):
        jid = secrets.token_hex(8)
        job = {'id': jid, 'kind': kind, 'state': 'running', 'done': 0, 'total': 0, 'label': '', 'result': None}
        with self.jobs_lock:
            for old in [k for k, v in self.jobs.items() if v['state'] != 'running' and time.time() - v.get('at', 0) > 600]:
                del self.jobs[old]
            self.jobs[jid] = job

        def run():
            with self.work_lock:
                try:
                    job['result'] = fn(job)
                    job['state'] = 'done'
                except Exception as e:
                    job['state'] = 'error'
                    job['result'] = {'ok': False, 'msg': '%s: %s' % (type(e).__name__, e)}
                job['at'] = time.time()
        threading.Thread(target=run, daemon=True).start()
        return jid

    def busy(self):
        with self.jobs_lock:
            return any(j['state'] == 'running' for j in self.jobs.values())

    def sessions_for(self, keys):
        out = []
        for k in keys:
            if isinstance(k, str) and KEY_RE.match(k):
                s = self.scanner.get(k)
                if s:
                    out.append(s)
        return out

    def run_clean(self, job, keys, deep, dry_run):
        sessions = self.sessions_for(keys)
        job['total'] = sum(s['size'] for s in sessions) or 1
        results = []
        for s in sessions:
            job['label'] = s['title']

            def tick(n):
                job['done'] += n
            start = job['done']
            try:
                r = core.clean_session(self.cfg, self.store, s, deep=deep, dry_run=dry_run, tick=tick)
            except Exception as e:
                r = core._skip('오류로 건너뜀: %s' % e, 'error', s, s['size'])
            job['done'] = start + s['size']
            results.append(r)
            if not dry_run and not r.get('skipped') and not r.get('nothing'):
                self.scanner.refresh_one(s['key'])
        done = [r for r in results if not r.get('skipped')]
        return {
            'ok': True, 'dryRun': dry_run, 'deep': deep, 'results': results,
            'beforeBytes': sum(r['beforeBytes'] for r in done), 'afterBytes': sum(r['afterBytes'] for r in done),
            'savedBytes': sum(r['savedBytes'] for r in done),
            'savedActiveBytes': sum(r.get('savedActiveBytes', 0) for r in done),
            'estTokens': sum(r.get('estTokens', 0) for r in done),
            'backupBytes': sum(r.get('backupBytes', 0) for r in done),
            'skipped': len(results) - len(done),
        }

    def run_compact(self, job, keys):
        """고른 Claude Code 대화를 하나씩, 그 도구 자신에게 요약(/compact)시킨다."""
        sessions = self.sessions_for(keys)
        job['total'] = len(sessions) or 1
        if self.demo:
            import plumber_demo
            exe, runner = 'demo', plumber_demo.fake_compact_runner
        else:
            exe, runner = self.find_exe('claude'), claude_compact_runner
        results = []
        for s in sessions:
            job['label'] = s['title']
            try:
                r = core.compact_session(self.cfg, self.store, s, exe, runner)
            except Exception as e:
                r = core._skip('오류로 건너뜀: %s' % e, 'error', s, s['size'])
            results.append(r)
            job['done'] += 1
            try:
                self.scanner.refresh_one(s['key'])
            except Exception:
                pass
        done = [r for r in results if not r.get('skipped')]
        return {
            'ok': True, 'results': results, 'skipped': len(results) - len(done),
            'tokensBefore': sum(r.get('tokensBefore') or 0 for r in done),
            'tokensAfter': sum(r.get('tokensAfter') or 0 for r in done),
            'afterKnown': all(r.get('tokensAfter') is not None for r in done),
            'backupBytes': sum(r.get('backupBytes', 0) for r in done),
        }

    def run_restore(self, job, key, force):
        job['total'] = 1
        r = core.restore_session(self.cfg, self.store, key, force=force)
        if r.get('ok'):
            self.scanner.refresh_one(key)
        job['done'] = 1
        return r

    # ── 대화 열기 ──
    def find_exe(self, platform):
        name = {'claude': 'claude', 'codex': 'codex'}[platform]
        hit = shutil.which(name)
        if hit:
            return hit
        local = os.path.join(self.cfg.home, 'AppData', 'Local')
        patterns = {
            'claude': [os.path.join(local, 'Claude-Data', '*', 'claude-code', '*', '*', 'claude.exe'),
                       os.path.join(self.cfg.home, '.local', 'bin', 'claude.exe')],
            'codex': [os.path.join(local, 'OpenAI', 'Codex', 'bin', '*', 'codex.exe')],
        }[platform]
        found = [p for pat in patterns for p in glob.glob(pat)]
        found.sort(key=os.path.getmtime, reverse=True)
        return found[0] if found else None

    def open_session(self, key, mode):
        s = self.scanner.get(key)
        if not s:
            return {'ok': False, 'msg': '목록에 없는 대화입니다. 다시 스캔해 주세요.'}
        if self.demo:
            return {'ok': False, 'msg': '둘러보기(데모)에서는 실제 프로그램을 열지 않습니다.'}
        if mode == 'reveal':
            if os.name != 'nt':
                return {'ok': False, 'msg': '이 기능은 윈도우에서만 됩니다.'}
            subprocess.Popen(['explorer', '/select,' + os.path.normpath(s['path'])])
            return {'ok': True, 'msg': '탐색기에서 파일 위치를 열었습니다.'}
        if mode == 'cli':
            if not s['canCli'] or not core.SESSION_ID_RE.match(s['sessionId']):
                return {'ok': False, 'msg': '이 대화는 터미널로 이어 열 수 없습니다.'}
            exe = self.find_exe(s['platform'])
            if not exe:
                return {'ok': False, 'msg': '%s 실행 파일을 찾지 못했습니다.' % core.PLATFORM_NAMES[s['platform']]}
            args = [exe, '--resume', s['sessionId']] if s['platform'] == 'claude' else [exe, 'resume', s['sessionId']]
            cwd = s['project'] if os.path.isdir(s.get('project') or '') else self.cfg.home
            flags = 0x00000010 if os.name == 'nt' else 0     # CREATE_NEW_CONSOLE
            subprocess.Popen(args, cwd=cwd, creationflags=flags, shell=False)
            return {'ok': True, 'msg': '새 터미널 창에서 대화를 열었습니다.'}
        return {'ok': False, 'msg': '알 수 없는 요청입니다.'}

    def watch_idle(self):
        while True:
            time.sleep(20)
            if self.idle_minutes <= 0:
                continue
            idle = time.time() - self.last_seen
            if idle > self.idle_minutes * 60 and not self.busy() and not self.scanner.progress['running']:
                print('[Token Plumber] %d분 동안 화면이 열려 있지 않아 스스로 종료합니다.' % self.idle_minutes)
                self.httpd.shutdown()
                return


class Handler(BaseHTTPRequestHandler):
    server_version = 'TokenPlumber'
    sys_version = ''
    protocol_version = 'HTTP/1.1'

    @property
    def app(self):
        return self.server.app

    def log_message(self, fmt, *args):
        pass

    # ── 문지기 ──
    def _origins(self):
        return ('http://127.0.0.1:%d' % self.app.port, 'http://localhost:%d' % self.app.port)

    def _gate(self, api):
        host = (self.headers.get('Host') or '').strip().lower()
        if host not in ('127.0.0.1:%d' % self.app.port, 'localhost:%d' % self.app.port):
            return False
        origin = self.headers.get('Origin')
        if origin is not None and origin not in self._origins():
            return False
        site = self.headers.get('Sec-Fetch-Site')
        if site is not None and site not in (('same-origin',) if api else ('same-origin', 'none')):
            return False
        if api:
            token = self.headers.get('X-Plumber-Token') or ''
            if not secrets.compare_digest(token.encode('utf-8'), self.app.token.encode('utf-8')):
                return False
        return True

    def _send(self, status, body, ctype):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', CSP)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def _deny(self):
        self._json({'ok': False, 'msg': 'forbidden'}, 403)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ('/', '/index.html'):
            if not self._gate(api=False):
                return self._deny()
            try:
                with open(os.path.join(core.APP_DIR, 'index.html'), 'r', encoding='utf-8') as f:
                    html = f.read()
            except OSError:
                return self._json({'ok': False, 'msg': 'index.html 이 없습니다'}, 500)
            html = html.replace('__PLUMBER_TOKEN__', self.app.token)
            self.app.last_seen = time.time()
            return self._send(200, html.encode('utf-8'), 'text/html; charset=utf-8')
        if not url.path.startswith('/api/'):
            return self._json({'ok': False, 'msg': 'not found'}, 404)
        if not self._gate(api=True):
            return self._deny()
        self.app.last_seen = time.time()
        if url.path == '/api/ping':
            return self._json({'ok': True, 'progress': self.app.scanner.progress, 'busy': self.app.busy()})
        if url.path == '/api/state':
            snap = self.app.scanner.snapshot()
            snap['demo'] = self.app.demo
            snap['roots'] = self.app.cfg.roots
            return self._json(snap)
        if url.path == '/api/job':
            jid = (parse_qs(url.query).get('id') or [''])[0]
            job = self.app.jobs.get(jid)
            if not job:
                return self._json({'ok': False, 'msg': '없는 작업입니다'}, 404)
            return self._json({k: job[k] for k in ('id', 'kind', 'state', 'done', 'total', 'label', 'result')})
        return self._json({'ok': False, 'msg': 'not found'}, 404)

    def do_POST(self):
        url = urlparse(self.path)
        if not url.path.startswith('/api/') or not self._gate(api=True):
            return self._deny()
        if 'application/json' not in (self.headers.get('Content-Type') or ''):
            return self._deny()
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return self._json({'ok': False, 'msg': '요청이 너무 큽니다'}, 413)
        try:
            body = json.loads(self.rfile.read(length).decode('utf-8') or '{}')
        except Exception:
            body = None
        if not isinstance(body, dict):
            return self._json({'ok': False, 'msg': '잘못된 요청입니다'}, 400)
        app = self.app
        app.last_seen = time.time()
        path = url.path

        if path == '/api/scan':
            started = app.scanner.start(force=bool(body.get('force')))
            return self._json({'ok': True, 'started': started})

        if path in ('/api/preview', '/api/clean'):
            keys = body.get('keys')
            if not isinstance(keys, list) or not keys or len(keys) > 5000:
                return self._json({'ok': False, 'msg': '대화를 하나 이상 골라 주세요.'}, 400)
            if app.busy():
                return self._json({'ok': False, 'msg': '다른 작업이 진행 중입니다. 끝난 뒤에 다시 해 주세요.'}, 409)
            deep, dry = bool(body.get('deep')), path == '/api/preview'
            jid = app.start_job('preview' if dry else 'clean', lambda job: app.run_clean(job, keys, deep, dry))
            return self._json({'ok': True, 'job': jid})

        if path == '/api/compact':
            keys = body.get('keys')
            if not isinstance(keys, list) or not keys or len(keys) > 200 \
                    or not all(isinstance(k, str) and KEY_RE.match(k) for k in keys):
                return self._json({'ok': False, 'msg': '요약할 대화를 하나 이상 골라 주세요. (한 번에 200개까지)'}, 400)
            if app.busy():
                return self._json({'ok': False, 'msg': '다른 작업이 진행 중입니다. 끝난 뒤에 다시 해 주세요.'}, 409)
            jid = app.start_job('compact', lambda job: app.run_compact(job, keys))
            return self._json({'ok': True, 'job': jid})

        if path == '/api/restore':
            key = body.get('key')
            if not isinstance(key, str) or not KEY_RE.match(key):
                return self._json({'ok': False, 'msg': '잘못된 요청입니다'}, 400)
            if app.busy():
                return self._json({'ok': False, 'msg': '다른 작업이 진행 중입니다. 끝난 뒤에 다시 해 주세요.'}, 409)
            force = bool(body.get('force'))
            jid = app.start_job('restore', lambda job: app.run_restore(job, key, force))
            return self._json({'ok': True, 'job': jid})

        if path == '/api/delete-backups':
            keys = body.get('keys')
            if not isinstance(keys, list) or not all(isinstance(k, str) and KEY_RE.match(k) for k in keys):
                return self._json({'ok': False, 'msg': '잘못된 요청입니다'}, 400)
            if app.busy():
                return self._json({'ok': False, 'msg': '다른 작업이 진행 중입니다. 끝난 뒤에 다시 해 주세요.'}, 409)
            with app.work_lock:
                freed = sum(core.delete_backups(app.cfg, app.store, k) for k in keys)
            return self._json({'ok': True, 'freedBytes': freed})

        if path == '/api/open':
            key, mode = body.get('key'), body.get('mode')
            if not isinstance(key, str) or not KEY_RE.match(key) or mode not in ('cli', 'reveal'):
                return self._json({'ok': False, 'msg': '잘못된 요청입니다'}, 400)
            try:
                return self._json(app.open_session(key, mode))
            except Exception as e:
                return self._json({'ok': False, 'msg': '열지 못했습니다: %s' % e})

        if path == '/api/quit':
            self._json({'ok': True})
            threading.Thread(target=app.httpd.shutdown, daemon=True).start()
            return
        return self._json({'ok': False, 'msg': 'not found'}, 404)


def make_server(cfg, port=8790, idle_minutes=30, tries=10):
    last = None
    for p in range(port, port + tries):
        try:
            httpd = ThreadingHTTPServer(('127.0.0.1', p), Handler)
        except OSError as e:
            last = e
            continue
        httpd.daemon_threads = True
        app = App(cfg, p, idle_minutes)
        app.httpd = httpd
        httpd.app = app
        return httpd, app
    raise last


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace')
        except Exception:
            pass
    ap = argparse.ArgumentParser(description='Token Plumber — AI 코딩 도구 대화 기록 정리기')
    ap.add_argument('--port', type=int, default=8790)
    ap.add_argument('--no-browser', action='store_true', help='브라우저를 자동으로 열지 않음')
    ap.add_argument('--home', help='대화 기록을 찾을 사용자 폴더 (기본: 내 사용자 폴더)')
    ap.add_argument('--data-dir', help='백업·장부를 둘 폴더 (기본: 프로그램 폴더의 plumber_data)')
    ap.add_argument('--demo', action='store_true', help='가짜 대화로 둘러보기 (실제 기록은 건드리지 않음)')
    ap.add_argument('--idle-minutes', type=int, default=30, help='화면을 닫고 이만큼 지나면 스스로 종료 (0=끄지 않음)')
    args = ap.parse_args(argv)

    home, data_dir = args.home, args.data_dir
    if args.demo:
        import tempfile
        import plumber_demo
        root = tempfile.mkdtemp(prefix='token-plumber-demo-')
        home, data_dir = os.path.join(root, 'home'), os.path.join(root, 'data')
        plumber_demo.build_demo_home(home)
    cfg = core.Config(home=home, data_dir=data_dir)
    httpd, app = make_server(cfg, args.port, args.idle_minutes)
    app.demo = bool(args.demo)
    url = 'http://127.0.0.1:%d/' % app.port
    print('[Token Plumber %s] %s' % (core.VERSION, url))
    if args.demo:
        print('  둘러보기(데모): 가짜 대화 폴더 %s' % home)
    print('  이 창을 닫으면 프로그램이 꺼집니다.')
    app.scanner.start()
    threading.Thread(target=app.watch_idle, daemon=True).start()
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if args.demo:
            shutil.rmtree(os.path.dirname(home), ignore_errors=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
