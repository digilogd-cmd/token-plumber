# -*- coding: utf-8 -*-
"""
Token Plumber 5 — 엔진 (스캔 · 정리 · 되돌리기)

HTTP 와 화면은 plumber_server.py / index.html 에 있고, 이 파일은 디스크만 다룬다.

지키는 원칙
  1. 사람이 쓴 글과 AI 답변 글은 한 글자도 건드리지 않는다. 줄이는 것은 '도구가 내놓은 결과'뿐이다.
  2. 기본(안전 정리)은 AI 가 다시 읽지 않는 구간만 줄인다. 다시 읽는 구간은 '깊은 정리'를 고른 경우에만.
  3. 고치기 전에 원본을 통째로 백업하고, 새 파일을 다 쓴 뒤에만 바꿔치기한다.
  4. 쓰이고 있는 파일(최근 수정 · 다른 프로그램이 열어 둠 · 읽는 도중 변함)은 손대지 않는다.
  5. 숫자는 잰 것만 말한다. 토큰은 기록 파일에 적힌 실제 값만 쓰고, 추정에는 '약'을 붙인다.
"""
import base64
import collections
import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone

VERSION = '5.2.1'
APP_DIR = os.path.dirname(os.path.abspath(__file__))

PLATFORMS = ('claude', 'codex', 'antigravity')
PLATFORM_NAMES = {'claude': 'Claude Code', 'codex': 'Codex', 'antigravity': 'Antigravity'}

# 줄이는 기준
TAIL_KEEP = {'claude': 10, 'codex': 15}   # 파일 맨 끝 N줄은 어떤 경우에도 그대로 둔다
MIN_LINE = 2500                           # 이보다 짧은 줄은 볼 필요도 없다
TEXT_LIMIT = 1200                         # 이보다 긴 도구 결과만 줄인다
KEEP_HEAD = 800                           # 줄일 때 남기는 앞부분 글자 수
KEEP_HEAD_DEEP = 600                      # toolUseResult(화면 표시용 사본) 안쪽 문자열
ANTI_KEEP_LAST = 3                        # 안티그래비티: 가장 최근 스텝 N개는 그대로
ANTI_MIN_BYTES = 3500
ANTI_HEAD_BYTES = 950
LINE_OVERHEAD = 1800                      # 예상치 계산용: 줄인 뒤에도 남는 줄 크기 어림값

IMAGE_NOTE = '[Token Plumber: 이미지 정리됨 · image removed, original kept in backup]'
SESSION_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,80}$')
UUID_RE = re.compile(rb'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def trim_note(kb):
    return '\n…[Token Plumber: 원래 %dKB 결과의 앞부분만 남김 · trimmed, original kept in backup]' % kb


class Config(object):
    """어디를 읽고 어디에 보관할지. 시험할 때는 home / data_dir 을 임시 폴더로 바꿔 쓴다."""

    def __init__(self, home=None, data_dir=None, live_sec=180):
        self.home = os.path.abspath(home or os.path.expanduser('~'))
        self.data_dir = os.path.abspath(data_dir or os.path.join(APP_DIR, 'plumber_data'))
        self.live_sec = live_sec
        # Codex 는 CODEX_HOME 이 있으면 그 폴더를 쓴다 (시험처럼 home 을 직접 준 경우는 그 안의 .codex)
        env_codex = os.environ.get('CODEX_HOME') if home is None else None
        self.codex_home = os.path.abspath(os.path.expanduser(env_codex)) if env_codex else os.path.join(self.home, '.codex')
        self.roots = {
            'claude': os.path.join(self.home, '.claude', 'projects'),
            'codex': os.path.join(self.codex_home, 'sessions'),
            'antigravity': os.path.join(self.home, '.gemini', 'antigravity', 'brain'),
        }
        self.backup_dir = os.path.join(self.data_dir, 'backups')
        self.state_file = os.path.join(self.data_dir, 'state.json')
        self.cache_file = os.path.join(self.data_dir, 'scan_cache.json')
        self.legacy_history = os.path.join(APP_DIR, 'optimized_history.json')

    def ensure_dirs(self):
        os.makedirs(self.backup_dir, exist_ok=True)


# ───────────────────────────── 작은 도구들 ─────────────────────────────

def norm_path(p):
    return os.path.normcase(os.path.realpath(p))


def make_key(platform, path):
    """대화 번호가 아니라 '파일 위치'로 만든 열쇠. 같은 번호가 두 폴더에 있어도 서로 다르다."""
    h = hashlib.sha256((platform + '|' + norm_path(path)).encode('utf-8', 'surrogateescape')).hexdigest()
    return platform[:2] + h[:18]


def is_inside(path, root):
    try:
        return os.path.commonpath([norm_path(path), norm_path(root)]) == norm_path(root)
    except ValueError:
        return False


def fmt_time(ts):
    try:
        return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return ''


def now_stamp():
    return datetime.now().strftime('%Y%m%d-%H%M%S')


def atomic_write_json(path, obj):
    tmp = '%s.%d.tmp' % (path, os.getpid())
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    for i in range(8):                 # 백신 등이 방금 쓴 파일을 잠깐 붙잡으면 윈도우가 '액세스 거부'를 낸다
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 7:
                raise
            time.sleep(0.05 * (i + 1))


def read_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def same_stat(a, b):
    return a.st_size == b.st_size and a.st_mtime_ns == b.st_mtime_ns


def is_open_elsewhere(path):
    """다른 프로그램이 이 파일을 열어 두고 있는지 (윈도우 전용 확인. 다른 OS 에서는 알 수 없어 False)."""
    if os.name != 'nt':
        return False
    import ctypes
    from ctypes import wintypes
    GENERIC_READ = 0x80000000
    OPEN_EXISTING = 3
    ERROR_SHARING_VIOLATION = 32
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    handle = kernel32.CreateFileW(os.path.abspath(path), GENERIC_READ, 0, None, OPEN_EXISTING, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        return ctypes.get_last_error() == ERROR_SHARING_VIOLATION
    kernel32.CloseHandle(handle)
    return False


def tail_digest(path, end_offset, span=4096):
    """파일의 [end_offset-span, end_offset) 구간 지문. '정리 직후 모습 그대로인가'를 확인하는 데 쓴다."""
    start = max(0, end_offset - span)
    with open(path, 'rb') as f:
        f.seek(start)
        return hashlib.sha1(f.read(end_offset - start)).hexdigest()


def file_sha1(path):
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def gzip_copy(src, dst, tick=None):
    """src 를 gzip 으로 dst 에 복사하고 (원본 sha256, 원본 크기)를 돌려준다."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    h = hashlib.sha256()
    total = 0
    tmp = dst + '.part'
    with open(src, 'rb') as fin, open(tmp, 'wb') as raw_out:
        with gzip.GzipFile(fileobj=raw_out, mode='wb', compresslevel=1, mtime=0) as gz:
            for chunk in iter(lambda: fin.read(4 << 20), b''):
                h.update(chunk)
                gz.write(chunk)
                total += len(chunk)
                if tick:
                    tick(len(chunk))
        raw_out.flush()
        os.fsync(raw_out.fileno())
    os.replace(tmp, dst)
    return h.hexdigest(), total


def open_backup(path):
    return gzip.open(path, 'rb') if path.endswith('.gz') else open(path, 'rb')


def slim_str(s, keep=KEEP_HEAD):
    if not isinstance(s, str) or len(s) <= TEXT_LIMIT:
        return s, False
    kb = max(1, len(s.encode('utf-8', 'replace')) // 1024)
    return s[:keep] + trim_note(kb), True


def deep_slim(obj, depth=0):
    """dict/list 안쪽의 긴 문자열만 줄인다 (모양과 자료형은 그대로). 바뀐 개수를 돌려준다."""
    changed = 0
    if depth > 12:
        return obj, 0
    if isinstance(obj, dict):
        for k in list(obj.keys()):
            v = obj[k]
            if isinstance(v, str):
                nv, ch = slim_str(v, KEEP_HEAD_DEEP)
                if ch:
                    obj[k] = nv
                    changed += 1
            elif isinstance(v, (dict, list)):
                changed += deep_slim(v, depth + 1)[1]
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, str):
                nv, ch = slim_str(v, KEEP_HEAD_DEEP)
                if ch:
                    obj[i] = nv
                    changed += 1
            elif isinstance(v, (dict, list)):
                changed += deep_slim(v, depth + 1)[1]
    return obj, changed


def encode_like(raw, obj):
    """고친 내용을 원래 줄과 같은 줄바꿈으로 다시 적는다. 실패하거나 더 길어지면 None."""
    ending = b'\r\n' if raw.endswith(b'\r\n') else (b'\n' if raw.endswith(b'\n') else b'')
    try:
        body = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except UnicodeEncodeError:
        body = json.dumps(obj, ensure_ascii=True, separators=(',', ':')).encode('ascii')
    new = body + ending
    return new if len(new) < len(raw) else None


# ───────────────────────────── 줄 단위 변환 규칙 ─────────────────────────────

def claude_transform(raw):
    """
    Claude Code 한 줄. 돌려주는 값: (새 줄 또는 None=그대로, 줄인 결과 수, 지운 이미지 수, 줄인 글자 수)
    건드리는 곳은 두 군데뿐이다.
      - message.content[] 안의 tool_result (도구가 돌려준 결과)
      - toolUseResult (같은 결과를 화면에 그리려고 따로 적어 둔 사본)
    text(사람 글·AI 답변) · thinking · tool_use · 되감기 기록은 보지도 않는다.
    """
    if len(raw) < MIN_LINE or (b'"tool_result"' not in raw and b'"toolUseResult"' not in raw):
        return None, 0, 0, 0
    try:
        d = json.loads(raw)
    except Exception:
        return None, 0, 0, 0
    if not isinstance(d, dict) or d.get('type') == 'file-history-snapshot':
        return None, 0, 0, 0
    trimmed = images = chars = 0
    msg = d.get('message')
    if isinstance(msg, dict) and isinstance(msg.get('content'), list):
        for block in msg['content']:
            if not (isinstance(block, dict) and block.get('type') == 'tool_result'):
                continue
            rc = block.get('content')
            if isinstance(rc, str):
                new, ch = slim_str(rc)
                if ch:
                    chars += len(rc) - len(new)
                    block['content'] = new
                    trimmed += 1
            elif isinstance(rc, list):
                for i, sub in enumerate(rc):
                    if not isinstance(sub, dict):
                        continue
                    if sub.get('type') == 'image':
                        rc[i] = {'type': 'text', 'text': IMAGE_NOTE}
                        images += 1
                    elif isinstance(sub.get('text'), str):
                        new, ch = slim_str(sub['text'])
                        if ch:
                            chars += len(sub['text']) - len(new)
                            sub['text'] = new
                            trimmed += 1
    tur = d.get('toolUseResult')
    if isinstance(tur, str):
        new, ch = slim_str(tur, KEEP_HEAD_DEEP)
        if ch:
            d['toolUseResult'] = new
            trimmed += 1
    elif isinstance(tur, (dict, list)):
        trimmed += deep_slim(tur)[1]
    if not (trimmed or images):
        return None, 0, 0, 0
    new_raw = encode_like(raw, d)
    if new_raw is None:
        return None, 0, 0, 0
    return new_raw, trimmed, images, chars


def codex_is_compacted(raw):
    return b'"compacted"' in raw[:200] and re.search(rb'"type"\s*:\s*"compacted"', raw[:200]) is not None


def codex_transform(raw):
    """Codex 한 줄: 도구 결과(function_call_output / custom_tool_call_output)만 줄인다."""
    if len(raw) < MIN_LINE or b'_call_output"' not in raw[:600] or b'"response_item"' not in raw[:200]:
        return None, 0, 0, 0
    try:
        d = json.loads(raw)
    except Exception:
        return None, 0, 0, 0
    p = d.get('payload') if isinstance(d, dict) else None
    if not isinstance(p, dict) or d.get('type') != 'response_item':
        return None, 0, 0, 0
    if p.get('type') not in ('function_call_output', 'custom_tool_call_output'):
        return None, 0, 0, 0
    trimmed = images = chars = 0
    out = p.get('output')
    if isinstance(out, str):
        new, ch = slim_str(out)
        if ch:
            chars += len(out) - len(new)
            p['output'] = new
            trimmed += 1
    elif isinstance(out, list):
        for i, el in enumerate(out):
            if not isinstance(el, dict):
                continue
            if el.get('type') == 'input_image':
                out[i] = {'type': 'input_text', 'text': IMAGE_NOTE}
                images += 1
            elif isinstance(el.get('text'), str):
                new, ch = slim_str(el['text'])
                if ch:
                    chars += len(el['text']) - len(new)
                    el['text'] = new
                    trimmed += 1
    if not (trimmed or images):
        return None, 0, 0, 0
    new_raw = encode_like(raw, d)
    if new_raw is None:
        return None, 0, 0, 0
    return new_raw, trimmed, images, chars


# ───────────────────────────── 파일 분석 (한 번 훑기) ─────────────────────────────

_CWD_RE = re.compile(rb'"cwd":("(?:[^"\\]|\\.)*")')
_USAGE_RES = [re.compile(rb'"input_tokens":(\d+)'), re.compile(rb'"cache_creation_input_tokens":(\d+)'),
              re.compile(rb'"cache_read_input_tokens":(\d+)')]


def _first_text(content):
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [c.get('text', '') for c in content if isinstance(c, dict) and c.get('type') == 'text']
    else:
        parts = []
    for t in parts:
        t = (t or '').strip()
        if t and not t.startswith('<'):
            return ' '.join(t.split())[:90]
    return ''


_TS_NEEDLE = b'"timestamp":"'


def _local_day(stamp):
    """b'2026-12-05T03' (세계 표준시) → 이 PC 시간으로 '2026-12-05'."""
    try:
        s = stamp.decode('ascii')
        dt = datetime(int(s[0:4]), int(s[5:7]), int(s[8:10]), int(s[11:13]), tzinfo=timezone.utc)
        return dt.astimezone().strftime('%Y-%m-%d')
    except Exception:
        return ''


class _Days(object):
    """줄마다 적힌 시각에서 '이 대화를 쓴 날'을 모은다. 자주 쓰는 대화인지 가리는 데 쓴다."""

    def __init__(self):
        self.seen = {}
        self.days = set()

    def feed(self, raw, head_only=False):
        i = raw.find(_TS_NEEDLE, 0, 400) if head_only else raw.rfind(_TS_NEEDLE)
        if i < 0:
            return
        k = raw[i + 13:i + 26]
        d = self.seen.get(k)
        if d is None:
            d = self.seen[k] = _local_day(k)
        if d:
            self.days.add(d)

    def result(self):
        return sorted(self.days)[-14:]


def _claude_est(raw):
    n = len(raw)
    if n >= MIN_LINE and (b'"tool_result"' in raw or b'"toolUseResult"' in raw):
        return max(0, n - LINE_OVERHEAD)
    return 0


def _locate_uuid(path, uuid, before_idx):
    """uuid 가 자기 번호인 줄을 찾아 (줄번호, 바이트 위치, 그 앞까지의 누적 예상치)를 돌려준다."""
    needle = b'"uuid":"' + uuid.encode('ascii', 'ignore') + b'"'
    offset = est = 0
    with open(path, 'rb') as f:
        for idx, raw in enumerate(f):
            if idx >= before_idx:
                break
            if needle in raw:
                return (idx, offset, est)
            est += _claude_est(raw)
            offset += len(raw)
    return None


def analyze_claude(path, tick=None):
    """
    Claude Code 기록 한 파일을 한 번 훑어 구조를 잰다.
    '안 읽는 구간'의 끝(dead_end)은 마지막 요약 줄이 아니라, 그 요약이 '그대로 남기겠다'고 적어 둔
    구간(preservedSegment)의 첫 줄이다. 그 구간은 요약 뒤에도 AI 가 계속 읽는다.
    """
    lines = offset = 0
    compact_count = 0
    boundary_idx = -1
    boundary_meta = {}
    prev_boundary = (0, 0, 0)            # (줄번호, 바이트 위치, 누적 예상치)
    boundary_pos = (0, 0, 0)
    est_total = 0
    recent = collections.deque(maxlen=TAIL_KEEP['claude'])
    title_raw = agent_raw = None
    cwd = first_prompt = ''
    usage = None
    days = _Days()
    with open(path, 'rb') as f:
        for raw in f:
            n = len(raw)
            head = raw[:400]
            est = _claude_est(raw)
            days.feed(raw)
            if n < 4000:
                if b'"custom-title"' in head:
                    title_raw = raw
                elif b'"agent-name"' in head:
                    agent_raw = raw
            if not cwd:
                m = _CWD_RE.search(raw, 0, 6000)
                if m:
                    try:
                        cwd = json.loads(m.group(1))
                    except Exception:
                        pass
            if not first_prompt and lines < 600 and n < 300000 and b'"type":"user"' in raw:
                try:
                    d = json.loads(raw)
                    if d.get('type') == 'user' and not d.get('isMeta') and not d.get('isSidechain'):
                        first_prompt = _first_text((d.get('message') or {}).get('content'))
                except Exception:
                    pass
            if b'"compact_boundary"' in raw and n < 200000:
                try:
                    d = json.loads(raw)
                except Exception:
                    d = {}
                if d.get('type') == 'system' and d.get('subtype') == 'compact_boundary':
                    if boundary_idx >= 0:
                        prev_boundary = boundary_pos
                    compact_count += 1
                    boundary_idx = lines
                    boundary_pos = (lines, offset, est_total)
                    boundary_meta = d.get('compactMetadata') or {}
                    usage = None
            elif b'"usage"' in raw and b'"type":"assistant"' in raw and b'"isSidechain":true' not in raw:
                at = max(0, raw.rfind(b'"usage":{'))
                tot = sum(int(m.group(1)) for m in (r.search(raw, at) for r in _USAGE_RES) if m)
                if tot > 0:
                    usage = tot
            est_total += est
            recent.append(est)
            lines += 1
            offset += n
            if tick:
                tick(n)

    dead = (0, 0, 0)
    preserved = False
    if boundary_idx >= 0:
        dead = boundary_pos
        seg = boundary_meta.get('preservedSegment') or {}
        head_uuid = seg.get('headUuid')
        if head_uuid:
            preserved = True
            pos = _locate_uuid(path, head_uuid, boundary_idx) if isinstance(head_uuid, str) else None
            if pos:
                dead = pos
            else:
                dead = prev_boundary     # 남긴 구간의 시작을 못 찾으면 한 단계 물러선다

    title = ''
    for cand, field in ((title_raw, 'customTitle'), (agent_raw, 'agentName')):
        if cand and not title:
            try:
                title = (json.loads(cand).get(field) or '').strip()
            except Exception:
                pass
    tokens = usage
    note = ''
    if tokens is None and boundary_idx >= 0:
        post = boundary_meta.get('postTokens')
        if isinstance(post, int) and post > 0:
            tokens, note = post, '요약 직후 값'
        else:
            note = '요약 직후 — 아직 잰 값 없음'
    return {
        'lines': lines, 'bytes': offset, 'compactCount': compact_count,
        'boundaryIdx': boundary_idx, 'deadEndIdx': dead[0], 'deadBytes': dead[1],
        'estSafe': dead[2], 'estDeep': max(dead[2], est_total - sum(recent)),
        'preservedSegment': preserved,
        'title': title, 'firstPrompt': first_prompt, 'cwd': cwd,
        'activeTokens': tokens, 'tokensNote': note, 'contextWindow': None,
        'activeDays': days.result(),
    }


def analyze_codex(path, tick=None):
    """Codex 기록: 마지막 compacted 줄 앞은 다시 읽지 않는다 (그 줄이 대화 전체를 갈아 끼운다)."""
    lines = offset = 0
    compact_count = 0
    boundary = (-1, 0, 0)
    old_compacted_bytes = 0
    last_compacted_len = 0
    est_total = 0
    recent = collections.deque(maxlen=TAIL_KEEP['codex'])
    token_raw = None
    token_idx = -1
    sid = cwd = first_prompt = ''
    days = _Days()
    with open(path, 'rb') as f:
        for raw in f:
            n = len(raw)
            head = raw[:200]
            est = 0
            days.feed(raw, head_only=True)
            if lines == 0 and b'"session_meta"' in head:
                try:
                    p = json.loads(raw).get('payload') or {}
                    sid = p.get('id') or p.get('session_id') or ''
                    cwd = p.get('cwd') or ''
                except Exception:
                    pass
            if codex_is_compacted(raw):
                compact_count += 1
                old_compacted_bytes += last_compacted_len
                last_compacted_len = n
                boundary = (lines, offset, est_total)
            elif n >= MIN_LINE and b'_call_output"' in raw[:600] and b'"response_item"' in head:
                est = max(0, n - LINE_OVERHEAD)
            elif n < 6000 and b'"token_count"' in head:
                token_raw, token_idx = raw, lines
            elif not first_prompt and lines < 400 and n < 200000 and b'"user_message"' in head:
                try:
                    p = json.loads(raw).get('payload') or {}
                    first_prompt = ' '.join(str(p.get('message') or '').split())[:90]
                except Exception:
                    pass
            est_total += est
            recent.append(est)
            lines += 1
            offset += n
            if tick:
                tick(n)
    tokens = window = None
    note = ''
    if token_raw is not None:
        try:
            info = (json.loads(token_raw).get('payload') or {}).get('info') or {}
            last = info.get('last_token_usage') or {}
            window = info.get('model_context_window')
            if token_idx > boundary[0]:
                tokens = int(last.get('input_tokens') or 0) or None
        except Exception:
            pass
    if tokens is None and boundary[0] >= 0:
        note = '요약 직후 — 아직 잰 값 없음'
    est_safe = boundary[2] + old_compacted_bytes
    return {
        'lines': lines, 'bytes': offset, 'compactCount': compact_count,
        'boundaryIdx': boundary[0], 'deadEndIdx': max(0, boundary[0]), 'deadBytes': boundary[1] if boundary[0] >= 0 else 0,
        'estSafe': est_safe, 'estDeep': max(est_safe, old_compacted_bytes + est_total - sum(recent)),
        'preservedSegment': False,
        'title': '', 'firstPrompt': first_prompt, 'cwd': cwd, 'sessionId': sid,
        'activeTokens': tokens, 'tokensNote': note, 'contextWindow': window,
        'activeDays': days.result(),
    }


def antigravity_step_files(conv_dir):
    """(스텝 번호, 경로, 크기) 목록을 스텝 순서로."""
    out = []
    steps_dir = os.path.join(conv_dir, '.system_generated', 'steps')
    if os.path.isdir(steps_dir):
        for name in os.listdir(steps_dir):
            if not name.isdigit():
                continue
            p = os.path.join(steps_dir, name, 'output.txt')
            try:
                out.append((int(name), p, os.path.getsize(p)))
            except OSError:
                pass
    out.sort()
    return out


def analyze_antigravity(path, tick=None):
    conv_dir = os.path.dirname(os.path.dirname(os.path.dirname(path)))
    lines = offset = 0
    first_prompt = ''
    with open(path, 'rb') as f:
        for raw in f:
            n = len(raw)
            if not first_prompt and b'"USER_INPUT"' in raw[:200] and n < 300000:
                try:
                    c = str(json.loads(raw).get('content') or '')
                    if '<USER_REQUEST>' in c:
                        c = c.split('<USER_REQUEST>', 1)[1].split('</USER_REQUEST>', 1)[0]
                    first_prompt = ' '.join(c.split())[:90]
                except Exception:
                    pass
            lines += 1
            offset += n
            if tick:
                tick(n)
    steps = antigravity_step_files(conv_dir)
    steps_bytes = sum(s[2] for s in steps)
    old = steps[:-ANTI_KEEP_LAST] if len(steps) > ANTI_KEEP_LAST else []
    est_deep = sum(max(0, s[2] - ANTI_HEAD_BYTES - 150) for s in old if s[2] > ANTI_MIN_BYTES)
    return {
        'lines': lines, 'bytes': offset + steps_bytes, 'compactCount': 0,
        'boundaryIdx': -1, 'deadEndIdx': 0, 'deadBytes': 0,
        'estSafe': 0, 'estDeep': est_deep, 'preservedSegment': False,
        'title': '', 'firstPrompt': first_prompt, 'cwd': '',
        'activeTokens': None, 'tokensNote': '이 도구는 토큰 기록을 남기지 않습니다', 'contextWindow': None,
        'stepFiles': len(steps),
    }


ANALYZERS = {'claude': analyze_claude, 'codex': analyze_codex, 'antigravity': analyze_antigravity}


# ───────────────────────────── 제목 보조 자료 ─────────────────────────────

def load_codex_titles(cfg):
    titles = {}
    idx = os.path.join(cfg.codex_home, 'session_index.jsonl')
    try:
        with open(idx, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                try:
                    d = json.loads(line)
                    if d.get('id') and d.get('thread_name'):
                        titles[d['id']] = d['thread_name']
                except Exception:
                    pass
    except OSError:
        pass
    return titles


def load_antigravity_titles(cfg):
    """안티그래비티 사이드바 제목. 공개된 형식이 아니라 못 읽으면 조용히 빈 값."""
    titles = {}
    db = os.path.join(cfg.home, '.gemini', 'antigravity', 'conversation_summaries.db')
    if not os.path.exists(db):
        return titles
    try:
        conn = sqlite3.connect('file:%s?mode=ro' % db.replace('\\', '/'), uri=True)
        row = conn.execute("SELECT value FROM ItemTable WHERE key = "
                           "'antigravityUnifiedStateSync.trajectorySummaries'").fetchone()
        conn.close()
        if not row or not row[0]:
            return titles
        raw = base64.b64decode(row[0])
        hits = list(UUID_RE.finditer(raw))
        for i, m in enumerate(hits):
            end = hits[i + 1].start() if i + 1 < len(hits) else min(len(raw), m.end() + 1500)
            for bm in re.findall(rb'[A-Za-z0-9+/]{12,}={0,2}', raw[m.end():end])[:4]:
                try:
                    text = base64.b64decode(bm).decode('utf-8', errors='ignore')
                except Exception:
                    continue
                clean = ''.join(ch for ch in text if ch.isprintable()).strip()
                if len(clean) >= 4 and not clean.startswith(('http', 'file:')):
                    titles[m.group(0).decode('ascii')] = clean[:80]
                    break
    except Exception:
        pass
    return titles


# ───────────────────────────── 보관 기록 (백업 장부) ─────────────────────────────

class Store(object):
    """
    백업 장부. 대화 하나에 백업이 '쌓이는 순서'로 들어 있고, 되돌리기는 항상 맨 위(가장 최근)부터 한다.
    state.json 모양: {"version": 5, "backups": {key: {platform, sessionId, path, title, entries: [...]}}}
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        cfg.ensure_dirs()
        first_run = not os.path.exists(cfg.state_file)
        self.data = read_json(cfg.state_file, {})
        if not isinstance(self.data, dict) or 'backups' not in self.data:
            self.data = {'version': 5, 'backups': {}}
        if first_run:
            self._import_legacy()
            self.save()

    def save(self):
        with self.lock:
            atomic_write_json(self.cfg.state_file, self.data)

    def record(self, key):
        return self.data['backups'].get(key)

    def push(self, sess, entry):
        with self.lock:
            rec = self.data['backups'].setdefault(sess['key'], {
                'platform': sess['platform'], 'sessionId': sess['sessionId'],
                'path': sess['path'], 'title': sess.get('title', ''), 'entries': []})
            rec['title'] = sess.get('title', rec.get('title', ''))
            rec['entries'].append(entry)
            self.save()

    def pop(self, key):
        with self.lock:
            rec = self.data['backups'].get(key)
            if not rec or not rec['entries']:
                return None
            entry = rec['entries'].pop()
            if not rec['entries']:
                del self.data['backups'][key]
            self.save()
            return entry

    def total_bytes(self):
        return sum(e.get('backupBytes', 0) for r in self.data['backups'].values() for e in r['entries'])

    def _import_legacy(self):
        """예전 판(v3·v4)이 만든 백업을 장부에 올린다. 파일은 옮기지 않고 가리키기만 한다."""
        old = read_json(self.cfg.legacy_history, {})
        if not isinstance(old, dict):
            return
        for rec in old.values():
            if not isinstance(rec, dict):
                continue
            platform, path, bak = rec.get('platform'), rec.get('logPath'), rec.get('backupFile')
            if platform not in ('claude', 'codex') or not path or not bak or not os.path.isfile(bak):
                continue
            if not is_inside(path, self.cfg.roots[platform]):
                continue
            key = make_key(platform, path)
            self.data['backups'].setdefault(key, {
                'platform': platform, 'sessionId': rec.get('sessionId', ''), 'path': path,
                'title': rec.get('title', ''), 'entries': []})['entries'].append({
                    'id': 'legacy-' + hashlib.sha1(bak.encode('utf-8', 'replace')).hexdigest()[:10],
                    'kind': 'file', 'legacy': True, 'at': rec.get('optimizedAt', ''),
                    'mode': '예전 판', 'backupFile': bak, 'backupBytes': os.path.getsize(bak),
                    'origBytes': os.path.getsize(bak), 'sha256': None,
                    'afterBytes': rec.get('afterBytes'), 'afterTail': None,
                })


# ───────────────────────────── 스캔 ─────────────────────────────

def discover(cfg):
    """세 도구의 대화 파일을 찾는다. (크기·시각만 본다. 빠르다.)"""
    found = []
    root = cfg.roots['claude']
    if os.path.isdir(root):
        for proj in os.listdir(root):
            pdir = os.path.join(root, proj)
            if not os.path.isdir(pdir):
                continue
            for name in os.listdir(pdir):
                if name.endswith('.jsonl'):
                    found.append(('claude', os.path.join(pdir, name), name[:-6], proj))
    root = cfg.roots['codex']
    if os.path.isdir(root):
        for p in glob.glob(os.path.join(root, '**', '*.jsonl'), recursive=True):
            m = UUID_RE.findall(os.path.basename(p).encode('ascii', 'ignore'))
            found.append(('codex', p, m[-1].decode() if m else os.path.basename(p)[:-6], ''))
    root = cfg.roots['antigravity']
    if os.path.isdir(root):
        for name in os.listdir(root):
            p = os.path.join(root, name, '.system_generated', 'logs', 'transcript.jsonl')
            if os.path.isfile(p):
                found.append(('antigravity', p, name, ''))
    out = []
    for platform, path, sid, proj in found:
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({'platform': platform, 'path': os.path.abspath(path), 'sessionId': sid, 'project': proj,
                    'key': make_key(platform, path), 'size': st.st_size, 'mtime': st.st_mtime,
                    'mtime_ns': st.st_mtime_ns})
    return out


def token_level(tokens):
    if tokens is None:
        return 'unknown'
    if tokens >= 100000:
        return 'heavy'
    if tokens >= 40000:
        return 'mid'
    return 'light'


class Scanner(object):
    """뒤에서 도는 스캔. 한 번 본 파일은 크기·수정 시각이 같으면 다시 읽지 않는다."""

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.lock = threading.RLock()
        self.sessions = {}           # key -> 화면용 기록
        self.progress = {'running': False, 'done': 0, 'total': 0, 'bytesDone': 0, 'bytesTotal': 0,
                         'finishedAt': '', 'seconds': 0, 'error': ''}
        self.cache = read_json(cfg.cache_file, {})
        if not isinstance(self.cache, dict) or self.cache.get('v') != VERSION:
            self.cache = {'v': VERSION, 'files': {}}
        self._thread = None

    def start(self, force=False):
        with self.lock:
            if self.progress['running']:
                return False
            self.progress.update(running=True, done=0, total=0, bytesDone=0, bytesTotal=0, error='')
            self._thread = threading.Thread(target=self._run, args=(force,), daemon=True)
            self._thread.start()
            return True

    def wait(self, timeout=None):
        if self._thread:
            self._thread.join(timeout)

    def get(self, key):
        with self.lock:
            return self.sessions.get(key)

    def _run(self, force):
        t0 = time.time()
        try:
            files = discover(self.cfg)
            codex_titles = load_codex_titles(self.cfg)
            anti_titles = load_antigravity_titles(self.cfg)
            cached = self.cache['files']
            todo = []
            fresh = {}
            for f in files:
                c = cached.get(f['key'])
                if (not force and c and c.get('size') == f['size'] and c.get('mtime_ns') == f['mtime_ns']
                        and (f['platform'] != 'antigravity' or c.get('stepsSig') == self._steps_sig(f['path']))):
                    fresh[f['key']] = c
                else:
                    todo.append(f)
            with self.lock:
                self.progress.update(total=len(todo), bytesTotal=sum(f['size'] for f in todo))
                self.sessions = dict((f['key'], self._view(f, fresh[f['key']]['a'], codex_titles, anti_titles))
                                     for f in files if f['key'] in fresh)
                for f in todo:      # 아직 안 읽은 것도 크기만으로 먼저 보여 준다
                    self.sessions[f['key']] = self._view(f, None, codex_titles, anti_titles)
            todo.sort(key=lambda f: f['size'])
            last_save = time.time()
            for f in todo:
                def tick(n):
                    self.progress['bytesDone'] += n
                try:
                    a = ANALYZERS[f['platform']](f['path'], tick)
                except Exception as e:      # 한 파일이 이상해도 나머지는 계속
                    a = None
                    self.progress['error'] = '%s: %s' % (os.path.basename(f['path']), e)
                if a is not None:
                    entry = {'size': f['size'], 'mtime_ns': f['mtime_ns'], 'a': a}
                    if f['platform'] == 'antigravity':
                        entry['stepsSig'] = self._steps_sig(f['path'])
                    fresh[f['key']] = entry
                    with self.lock:
                        self.sessions[f['key']] = self._view(f, a, codex_titles, anti_titles)
                self.progress['done'] += 1
                if time.time() - last_save > 20:
                    self._save_cache(fresh)
                    last_save = time.time()
            self._save_cache(fresh)
        except Exception as e:
            self.progress['error'] = str(e)
        finally:
            self.progress.update(running=False, finishedAt=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                                 seconds=round(time.time() - t0, 1))

    def _steps_sig(self, transcript):
        conv = os.path.dirname(os.path.dirname(os.path.dirname(transcript)))
        steps = antigravity_step_files(conv)
        return '%d:%d' % (len(steps), sum(s[2] for s in steps))

    def _save_cache(self, fresh):
        self.cache = {'v': VERSION, 'files': fresh}
        try:
            atomic_write_json(self.cfg.cache_file, self.cache)
        except OSError:
            pass

    def refresh_one(self, key):
        """정리·되돌리기 뒤에 그 대화 하나만 다시 잰다."""
        with self.lock:
            s = self.sessions.get(key)
        if not s or not os.path.exists(s['path']):
            return
        st = os.stat(s['path'])
        f = {'platform': s['platform'], 'path': s['path'], 'sessionId': s['sessionId'], 'project': s.get('project', ''),
             'key': key, 'size': st.st_size, 'mtime': st.st_mtime, 'mtime_ns': st.st_mtime_ns}
        a = ANALYZERS[f['platform']](f['path'])
        entry = {'size': f['size'], 'mtime_ns': f['mtime_ns'], 'a': a}
        if f['platform'] == 'antigravity':
            entry['stepsSig'] = self._steps_sig(f['path'])
        with self.lock:
            self.cache['files'][key] = entry
            titles = {s['sessionId']: s['title']} if s.get('titleFromIndex') else {}
            view = self._view(f, a, titles, titles)
            self.sessions[key] = view
        self._save_cache(self.cache['files'])

    def _view(self, f, a, codex_titles, anti_titles):
        platform, sid = f['platform'], f['sessionId']
        from_index = False
        title = ''
        if platform == 'codex' and codex_titles.get(sid):
            title, from_index = codex_titles[sid], True
        elif platform == 'antigravity' and anti_titles.get(sid):
            title, from_index = anti_titles[sid], True
        a = a or {}
        title = title or a.get('title') or a.get('firstPrompt') or '%s 대화 %s' % (PLATFORM_NAMES[platform], sid[:8])
        size = a.get('bytes', f['size']) if platform == 'antigravity' else f['size']
        tokens = a.get('activeTokens')
        cli_ok = bool(SESSION_ID_RE.match(sid)) and platform in ('claude', 'codex')
        can_compact, compact_why = compact_eligibility(platform, sid, a.get('cwd') or '', f['path']) if a else (False, '')
        deep_link = ''
        if SESSION_ID_RE.match(sid):
            deep_link = {'claude': 'claude://code/continue?session=%s&source=desktop_action',
                         'codex': 'codex://threads/%s', 'antigravity': 'antigravity://conversation/%s'}[platform] % sid
        return {
            'key': f['key'], 'platform': platform, 'sessionId': sid, 'shortId': sid[:8],
            'title': title, 'titleFromIndex': from_index, 'firstPrompt': a.get('firstPrompt', ''),
            'project': a.get('cwd') or f.get('project', ''), 'path': f['path'],
            'size': size, 'mtime': f['mtime'], 'lastActive': fmt_time(f['mtime']),
            'isLive': (time.time() - f['mtime']) < self.cfg.live_sec,
            'analyzed': bool(a), 'lines': a.get('lines', 0), 'compactCount': a.get('compactCount', 0),
            'deadBytes': a.get('deadBytes', 0), 'activeBytes': max(0, size - a.get('deadBytes', 0)),
            'estSafe': a.get('estSafe', 0), 'estDeep': a.get('estDeep', 0),
            'activeTokens': tokens, 'tokensNote': a.get('tokensNote', ''),
            'contextWindow': a.get('contextWindow'), 'level': token_level(tokens),
            'deepLink': deep_link, 'canCli': cli_ok,
            'activeDays': a.get('activeDays') or [], 'canCompact': can_compact, 'compactWhy': compact_why,
        }

    def snapshot(self):
        """화면에 줄 전체 상태."""
        with self.lock:
            sessions = list(self.sessions.values())
            progress = dict(self.progress)
        now = time.time()
        backups = self.store.data['backups']
        out = []
        for s in sessions:
            s = dict(s)
            s['isLive'] = (now - s['mtime']) < self.cfg.live_sec
            rec = backups.get(s['key'])
            s['backups'] = [{
                'id': e['id'], 'at': e.get('at', ''), 'mode': e.get('mode', ''), 'legacy': bool(e.get('legacy')),
                'backupBytes': e.get('backupBytes', 0), 'origBytes': e.get('origBytes', 0),
                'afterBytes': e.get('afterBytes'),
            } for e in rec['entries']] if rec else []
            out.append(s)
        known = set(s['key'] for s in out)
        orphans = [{'key': k, 'title': r.get('title') or r.get('sessionId', ''), 'platform': r['platform'],
                    'path': r['path'], 'backupBytes': sum(e.get('backupBytes', 0) for e in r['entries'])}
                   for k, r in backups.items() if k not in known]
        totals = {}
        for p in PLATFORMS:
            ss = [s for s in out if s['platform'] == p]
            totals[p] = {'name': PLATFORM_NAMES[p], 'count': len(ss), 'bytes': sum(s['size'] for s in ss),
                         'estSafe': sum(s['estSafe'] for s in ss), 'estDeep': sum(s['estDeep'] for s in ss),
                         'found': os.path.isdir(self.cfg.roots[p])}
        return {
            'version': VERSION, 'progress': progress, 'sessions': out, 'totals': totals,
            'backupBytes': self.store.total_bytes(),
            'backupCount': sum(len(r['entries']) for r in backups.values()),
            'orphanBackups': orphans, 'liveSec': self.cfg.live_sec,
        }


# ───────────────────────────── 정리 ─────────────────────────────

def _skip(reason, code, sess, size=0):
    return {'key': sess['key'], 'title': sess.get('title', ''), 'platform': sess['platform'],
            'skipped': True, 'code': code, 'reason': reason, 'beforeBytes': size, 'afterBytes': size,
            'savedBytes': 0, 'savedActiveBytes': 0, 'trimmed': 0, 'images': 0, 'dropped': 0, 'estTokens': 0}


def _guard(cfg, sess):
    """손대도 되는 파일인지. 문제가 있으면 (이유, 코드)."""
    path, platform = sess['path'], sess['platform']
    if platform not in PLATFORMS or not is_inside(path, cfg.roots[platform]):
        return '이 프로그램이 다루는 폴더 밖의 파일입니다.', 'outside'
    if not os.path.isfile(path):
        return '파일이 없습니다 (지워졌거나 옮겨졌습니다).', 'missing'
    if time.time() - os.path.getmtime(path) < cfg.live_sec:
        return '방금 전까지 쓰이던 대화입니다. 그 창을 닫고 %d분 뒤에 다시 해 주세요.' % max(1, cfg.live_sec // 60), 'live'
    return None, None


def clean_session(cfg, store, sess, deep=False, dry_run=False, tick=None):
    """대화 하나를 정리한다 (dry_run 이면 계산만 하고 아무것도 쓰지 않는다)."""
    why, code = _guard(cfg, sess)
    if why:
        return _skip(why, code, sess)
    if sess['platform'] == 'antigravity':
        return _clean_antigravity(cfg, store, sess, deep, dry_run)
    return _clean_jsonl(cfg, store, sess, deep, dry_run, tick)


def _clean_jsonl(cfg, store, sess, deep, dry_run, tick):
    path, platform = sess['path'], sess['platform']
    st0 = os.stat(path)
    layout = ANALYZERS[platform](path)
    if not same_stat(st0, os.stat(path)):
        return _skip('읽는 사이에 파일이 바뀌었습니다. 쓰이고 있는 대화라 건너뜁니다.', 'changed', sess, st0.st_size)
    total, dead_end, boundary = layout['lines'], layout['deadEndIdx'], layout['boundaryIdx']
    protect_from = total - TAIL_KEEP[platform]
    transform = claude_transform if platform == 'claude' else codex_transform

    if not dry_run:
        free = shutil.disk_usage(os.path.dirname(path)).free
        if free < st0.st_size + (64 << 20):
            return _skip('디스크 여유 공간이 부족합니다 (작업용으로 %s 이상 필요).' % human(st0.st_size + (64 << 20)),
                         'nospace', sess, st0.st_size)
    tmp = '%s.plumber-%d.tmp' % (path, os.getpid())
    out = None if dry_run else open(tmp, 'wb')
    after = trimmed = images = dropped = saved_dead = saved_active = chars_active = images_active = 0
    seen = 0
    try:
        with open(path, 'rb') as f:
            for idx, raw in enumerate(f):
                seen += 1
                new = raw
                if idx < protect_from:
                    in_dead = idx < dead_end
                    if platform == 'codex' and idx < boundary and codex_is_compacted(raw):
                        new = b''                      # 이미 다음 요약으로 대체된 옛 요약본
                        dropped += 1
                        saved_dead += len(raw)
                    elif in_dead or deep:
                        cand, t, im, ch = transform(raw)
                        if cand is not None:
                            new = cand
                            trimmed += t
                            images += im
                            if in_dead:
                                saved_dead += len(raw) - len(cand)
                            else:
                                saved_active += len(raw) - len(cand)
                                chars_active += ch
                                images_active += im
                after += len(new)
                if out is not None and new:
                    out.write(new)
                if tick:
                    tick(len(raw))
        if out is not None:
            out.flush()
            os.fsync(out.fileno())
            out.close()
            out = None
        result = {
            'key': sess['key'], 'title': sess.get('title', ''), 'platform': platform, 'skipped': False,
            'beforeBytes': st0.st_size, 'afterBytes': after, 'savedBytes': st0.st_size - after,
            'savedDeadBytes': saved_dead, 'savedActiveBytes': saved_active,
            'trimmed': trimmed, 'images': images, 'dropped': dropped,
            # 다시 열 때 덜 읽게 될 양의 '어림값': 글자 3자 ≈ 1토큰, 이미지 1장 ≈ 1,500토큰
            'estTokens': int(chars_active / 3) + images_active * 1500,
            'deep': bool(deep), 'dryRun': bool(dry_run),
        }
        if seen != total or not same_stat(st0, os.stat(path)):
            return _skip('정리하는 사이에 파일이 바뀌었습니다. 쓰이고 있는 대화라 건너뜁니다.', 'changed', sess, st0.st_size)
        if dry_run:
            return result
        if not (trimmed or images or dropped):
            result.update(nothing=True)
            return result
        if os.path.getsize(tmp) != after:
            raise IOError('새 파일 크기가 계산과 다릅니다')

        stamp = now_stamp()
        bak = os.path.join(cfg.backup_dir, platform, sess['key'], stamp + '.jsonl.gz')
        sha, orig = gzip_copy(path, bak)
        if is_open_elsewhere(path):
            os.remove(bak)
            return _skip('다른 프로그램이 이 대화 파일을 열어 두고 있습니다. 그 프로그램(창)을 닫고 다시 해 주세요.',
                         'open', sess, st0.st_size)
        if orig != st0.st_size or not same_stat(st0, os.stat(path)):     # 바꿔치기 직전 마지막 확인
            os.remove(bak)
            return _skip('백업하는 사이에 파일이 바뀌었습니다. 쓰이고 있는 대화라 건너뜁니다.', 'changed', sess, st0.st_size)
        os.replace(tmp, path)
        os.utime(path, ns=(st0.st_atime_ns, st0.st_mtime_ns))   # '마지막 사용 시각'은 그대로 둔다
        entry = {
            'id': stamp + '-' + hashlib.sha1(os.urandom(8)).hexdigest()[:6], 'kind': 'file', 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'mode': '깊은 정리' if deep else '안전 정리', 'backupFile': bak, 'backupBytes': os.path.getsize(bak),
            'origBytes': st0.st_size, 'sha256': sha, 'afterBytes': after, 'afterTail': tail_digest(path, after),
            'afterSha256': _prefix_sha256(path, after),        # 앞부분을 같은 길이로 고쳐 써도 알아채도록 전체 지문
            'trimmed': trimmed, 'images': images, 'dropped': dropped,
        }
        store.push(sess, entry)
        result.update(backupBytes=entry['backupBytes'], backupId=entry['id'])
        return result
    finally:
        if out is not None:
            out.close()
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ───────────────────────────── 요약(/compact) 대신 시키기 ─────────────────────────────

COMPACT_MIN_TOKENS = 20000      # 이보다 가벼운 대화는 요약할 까닭이 없다


def claude_project_dir(cwd):
    """Claude Code 가 작업 폴더마다 기록을 두는 폴더 이름 (글자·숫자가 아닌 것은 전부 '-')."""
    return re.sub(r'[^A-Za-z0-9]', '-', os.path.realpath(cwd))


def compact_eligibility(platform, sid, cwd, path):
    """이 프로그램이 대신 요약을 시킬 수 있는 대화인지. (되는가, 안 되는 까닭)"""
    if platform != 'claude':
        return False, '%s 대화는 이 프로그램이 대신 요약할 수 없습니다. 그 창에서 직접 요약해 주세요.' % PLATFORM_NAMES.get(platform, platform)
    if not SESSION_ID_RE.match(sid or ''):
        return False, '대화 번호를 알 수 없습니다.'
    if not cwd or not os.path.isdir(cwd):
        return False, '이 대화를 만든 작업 폴더가 지금은 없어서 뒤에서 열 수 없습니다.'
    if claude_project_dir(cwd).lower() != os.path.basename(os.path.dirname(path)).lower():
        return False, '작업 폴더를 옮기기 전 자리에 남은 사본입니다. Claude Code 는 이 파일을 열지 않습니다.'
    return True, ''


def _prefix_sha256(path, length):
    """파일 앞 length 바이트의 지문."""
    h = hashlib.sha256()
    left = length
    with open(path, 'rb') as f:
        while left > 0:
            chunk = f.read(min(4 << 20, left))
            if not chunk:
                break
            h.update(chunk)
            left -= len(chunk)
    return h.hexdigest()


def _put_back(path, bak, sha, st0):
    """백업에서 원본을 그대로 되살린다 (요약이 실패했을 때)."""
    tmp = '%s.plumber-undo-%d.tmp' % (path, os.getpid())
    try:
        h = hashlib.sha256()
        with open_backup(bak) as src, open(tmp, 'wb') as out:
            for chunk in iter(lambda: src.read(4 << 20), b''):
                h.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if sha and h.hexdigest() != sha:
            raise IOError('백업 지문 불일치')
        os.replace(tmp, path)
        os.utime(path, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def compact_session(cfg, store, sess, exe, runner, timeout=1500):
    """
    Claude Code 대화 하나를 그 도구 자신에게 요약(/compact)시킨다.
    이 프로그램은 요약문을 직접 쓰지 않는다. 원본을 백업하고, runner 가 Claude Code 를 화면 없이 돌려 요약하게 한 뒤,
    '요약 표시가 하나 늘었고 원래 내용 뒤에 덧붙기만 했는지' 확인한다. 아니면 원본으로 되살리고 실패로 알린다.
    runner(exe, sess, timeout) → {'ok': bool, 'msg': str}
    """
    t0 = time.time()
    ok, why = compact_eligibility(sess['platform'], sess.get('sessionId', ''), sess.get('project', ''), sess['path'])
    if not ok:
        return _skip(why, 'unsupported', sess)
    why, code = _guard(cfg, sess)
    if why:
        return _skip(why, code, sess)
    if not exe:
        return _skip('Claude Code 실행 파일을 찾지 못했습니다.', 'noexe', sess)
    path = sess['path']
    st0 = os.stat(path)
    lay0 = analyze_claude(path)
    if not same_stat(st0, os.stat(path)):
        return _skip('읽는 사이에 파일이 바뀌었습니다. 쓰이고 있는 대화라 건너뜁니다.', 'changed', sess, st0.st_size)
    tok0 = lay0.get('activeTokens')
    if tok0 is None or tok0 < COMPACT_MIN_TOKENS:
        return _skip('이미 가벼운 대화라 요약할 필요가 없습니다.', 'light', sess, st0.st_size)
    if shutil.disk_usage(os.path.dirname(path)).free < st0.st_size + (64 << 20):
        return _skip('디스크 여유 공간이 부족합니다.', 'nospace', sess, st0.st_size)
    stamp = now_stamp()
    bak = os.path.join(cfg.backup_dir, 'claude', sess['key'], stamp + '-before-compact.jsonl.gz')
    sha, orig = gzip_copy(path, bak)
    if orig != st0.st_size or not same_stat(st0, os.stat(path)):
        os.remove(bak)
        return _skip('백업하는 사이에 파일이 바뀌었습니다. 쓰이고 있는 대화라 건너뜁니다.', 'changed', sess, st0.st_size)

    try:
        r = runner(exe, sess, timeout) or {}
    except Exception as e:
        r = {'ok': False, 'msg': '%s: %s' % (type(e).__name__, e)}
    st1 = os.stat(path) if os.path.isfile(path) else None
    lay1 = analyze_claude(path) if st1 else None
    good = bool(r.get('ok') and st1 and st1.st_size > st0.st_size
                and lay1['compactCount'] == lay0['compactCount'] + 1
                and _prefix_sha256(path, st0.st_size) == sha)      # 원래 내용은 한 글자도 안 바뀌고 뒤에 덧붙기만 했나
    if not good:
        msg = r.get('msg') or '요약이 끝났다는 표시가 기록에 남지 않았습니다.'
        untouched = bool(st1 and same_stat(st0, st1))
        kept = None
        if not untouched:
            if st1:                              # 요약하는 사이 이어 쓴 말이 있을 수 있다 → 지금 모습을 먼저 보관
                kstamp = now_stamp()
                kbak = os.path.join(cfg.backup_dir, 'claude', sess['key'], kstamp + '-failed-compact.jsonl.gz')
                try:
                    ksha, korig = gzip_copy(path, kbak)
                    kept = {'id': kstamp + '-fail', 'kind': 'file', 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                            'mode': '요약 실패 때 모습', 'backupFile': kbak, 'backupBytes': os.path.getsize(kbak),
                            'origBytes': korig, 'sha256': ksha}
                except Exception:
                    kept = None
            try:
                _put_back(path, bak, sha, st0)
                untouched = True
            except Exception:
                pass
        if untouched:
            try:
                os.remove(bak)
            except OSError:
                pass
            if kept:
                size_now = os.path.getsize(path)
                kept.update(afterBytes=size_now, afterTail=tail_digest(path, size_now),
                            afterSha256=_prefix_sha256(path, size_now))
                store.push(sess, kept)
                return _skip('요약하지 못했습니다: %s (대화는 요약 전 모습으로 되돌렸습니다. 요약하는 사이 바뀐 모습은 '
                             '백업 보관함에 "요약 실패 때 모습"으로 남겨 두었습니다.)' % msg, 'failed', sess, st0.st_size)
            return _skip('요약하지 못했습니다: %s (대화는 원래 그대로입니다.)' % msg, 'failed', sess, st0.st_size)
        if kept:                                 # 되살리지 못했으면 지금 파일이 곧 그 모습이라 따로 둘 필요가 없다
            try:
                os.remove(kept['backupFile'])
            except OSError:
                pass
        entry = {'id': stamp + '-keep', 'kind': 'file', 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                 'mode': '요약 실패 전 모습', 'backupFile': bak, 'backupBytes': os.path.getsize(bak),
                 'origBytes': st0.st_size, 'sha256': sha, 'afterBytes': None, 'afterTail': None}
        store.push(sess, entry)
        return _skip('요약하지 못했고 원래대로 되살리지도 못했습니다: %s (원본은 백업 보관함에 있습니다.)' % msg,
                     'failed', sess, st0.st_size)

    os.utime(path, ns=(st1.st_atime_ns, st0.st_mtime_ns))        # '마지막 사용 시각'은 그대로 둔다
    after = st1.st_size
    tok1 = lay1.get('activeTokens')
    entry = {
        'id': stamp + '-' + hashlib.sha1(os.urandom(8)).hexdigest()[:6], 'kind': 'file',
        'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'mode': '요약(/compact)',
        'backupFile': bak, 'backupBytes': os.path.getsize(bak), 'origBytes': st0.st_size, 'sha256': sha,
        'afterBytes': after, 'afterTail': tail_digest(path, after), 'afterSha256': _prefix_sha256(path, after),
        'noAppend': True,          # 요약 뒤에 이어 쓴 줄은 원본 뒤에 붙일 수 없다 (요약문에 매달려 있다)
        'tokensBefore': tok0, 'tokensAfter': tok1,
    }
    store.push(sess, entry)
    return {'key': sess['key'], 'title': sess.get('title', ''), 'platform': 'claude', 'skipped': False,
            'beforeBytes': st0.st_size, 'afterBytes': after, 'savedBytes': 0,
            'tokensBefore': tok0, 'tokensAfter': tok1,
            'backupBytes': entry['backupBytes'], 'backupId': entry['id'], 'seconds': int(time.time() - t0)}


def _cut_utf8(data):
    """바이트 중간에서 한글이 반 토막 나지 않게 끝을 다듬는다."""
    return data.decode('utf-8', errors='ignore').encode('utf-8')


def _clean_antigravity(cfg, store, sess, deep, dry_run):
    path = sess['path']
    conv_dir = os.path.dirname(os.path.dirname(os.path.dirname(path)))
    steps = antigravity_step_files(conv_dir)
    before = os.path.getsize(path) + sum(s[2] for s in steps)
    base = {'key': sess['key'], 'title': sess.get('title', ''), 'platform': 'antigravity', 'skipped': False,
            'beforeBytes': before, 'afterBytes': before, 'savedBytes': 0, 'savedDeadBytes': 0,
            'savedActiveBytes': 0, 'trimmed': 0, 'images': 0, 'dropped': 0, 'estTokens': 0,
            'deep': bool(deep), 'dryRun': bool(dry_run)}
    if not deep:
        base.update(nothing=True, note='안티그래비티는 요약 지점을 알 수 없어 "깊은 정리"에서만 줄입니다.')
        return base
    targets = [s for s in (steps[:-ANTI_KEEP_LAST] if len(steps) > ANTI_KEEP_LAST else []) if s[2] > ANTI_MIN_BYTES]
    if not targets:
        base.update(nothing=True)
        return base
    stamp = now_stamp()
    bdir = os.path.join(cfg.backup_dir, 'antigravity', sess['key'], stamp)
    files = []
    saved = 0
    for num, p, size in targets:
        with open(p, 'rb') as f:
            head = _cut_utf8(f.read(ANTI_HEAD_BYTES))
        new = head + trim_note(max(1, size // 1024)).encode('utf-8') + b'\n'
        if len(new) >= size:
            continue
        saved += size - len(new)
        if dry_run:
            files.append(num)
            continue
        st = os.stat(p)
        bak = os.path.join(bdir, 'step_%d.txt.gz' % num)
        sha, _ = gzip_copy(p, bak)
        tmp = '%s.plumber-%d.tmp' % (p, os.getpid())
        with open(tmp, 'wb') as f:
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        if not same_stat(st, os.stat(p)):
            os.remove(tmp)
            os.remove(bak)
            saved -= size - len(new)
            continue
        os.replace(tmp, p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        files.append({'step': num, 'path': p, 'backupFile': bak, 'origBytes': size, 'sha256': sha,
                      'afterSha1': hashlib.sha1(new).hexdigest(), 'backupBytes': os.path.getsize(bak)})
    base.update(afterBytes=before - saved, savedBytes=saved, savedActiveBytes=saved, trimmed=len(files))
    if not files:
        base.update(nothing=True)
    elif not dry_run:
        entry = {'id': stamp + '-' + hashlib.sha1(os.urandom(8)).hexdigest()[:6], 'kind': 'steps',
                 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'mode': '깊은 정리', 'backupFile': bdir,
                 'backupBytes': sum(x['backupBytes'] for x in files), 'origBytes': before,
                 'afterBytes': before - saved, 'files': files, 'trimmed': len(files)}
        store.push(sess, entry)
        base.update(backupBytes=entry['backupBytes'], backupId=entry['id'])
    return base


# ───────────────────────────── 되돌리기 ─────────────────────────────

def restore_session(cfg, store, key, force=False):
    """
    가장 최근 백업 하나를 되돌린다.
    정리한 뒤에 대화를 이어 했다면, 그 뒤에 덧붙은 줄은 원본 뒤에 그대로 이어 붙인다.
    파일이 예상과 다른 모양이면 덮어쓰지 않고 멈춘다 (force 면 지금 모습을 따로 보관한 뒤 되돌린다).
    """
    rec = store.record(key)
    if not rec or not rec['entries']:
        return {'ok': False, 'code': 'nobackup', 'msg': '이 대화의 백업이 없습니다.'}
    entry = rec['entries'][-1]
    platform, path = rec['platform'], rec['path']
    if not is_inside(path, cfg.roots[platform]):
        return {'ok': False, 'code': 'outside', 'msg': '이 프로그램이 다루는 폴더 밖의 파일입니다.'}
    owned = _owned_backup(cfg, entry)
    if not owned and not (entry.get('legacy') and entry.get('kind') == 'file'):   # 예전 판 백업은 읽기만 허용
        return {'ok': False, 'code': 'outside', 'msg': '장부에 적힌 백업 위치가 이 프로그램의 보관 폴더 밖입니다. 되돌리지 않았습니다.'}
    if entry.get('kind') == 'steps':
        return _restore_steps(cfg, store, key, rec, entry, force)
    bak = entry['backupFile']
    if not os.path.isfile(bak):
        return {'ok': False, 'code': 'lost', 'msg': '백업 파일이 사라졌습니다: %s' % bak}

    exists = os.path.isfile(path)
    appended_from = None
    st = None
    if exists:
        st = os.stat(path)
        if time.time() - st.st_mtime < cfg.live_sec:
            return {'ok': False, 'code': 'live', 'msg': '방금 전까지 쓰이던 대화입니다. 그 창을 닫고 잠시 뒤에 다시 해 주세요.'}
        after = entry.get('afterBytes')
        tail = entry.get('afterTail')
        whole = entry.get('afterSha256')
        if after is not None and st.st_size >= after and (tail is None or tail_digest(path, after) == tail) \
                and (tail is not None or st.st_size == after) \
                and (whole is None or _prefix_sha256(path, after) == whole):
            appended_from = after
            if entry.get('noAppend') and st.st_size > after:
                if not force:
                    return {'ok': False, 'code': 'conflict',
                            'msg': '요약한 뒤에 이 대화를 이어 쓰셨습니다. 요약 전으로 되돌리면 그 뒤에 나눈 대화는 이 파일에서 '
                                   '빠집니다. (계속하면 지금 모습을 먼저 따로 보관한 뒤 되돌립니다.)'}
                appended_from = None
        elif not force:
            return {'ok': False, 'code': 'conflict',
                    'msg': '정리한 뒤로 이 파일이 예상과 다르게 바뀌어 있습니다. 그대로 되돌리면 지금 내용이 원본으로 '
                           '덮어써집니다. (계속하면 지금 모습을 먼저 따로 보관한 뒤 되돌립니다.)'}
    if exists and shutil.disk_usage(os.path.dirname(path)).free < entry.get('origBytes', 0) + (64 << 20):
        return {'ok': False, 'code': 'nospace', 'msg': '디스크 여유 공간이 부족합니다.'}

    tmp = '%s.plumber-restore-%d.tmp' % (path, os.getpid())
    try:
        h = hashlib.sha256()
        with open_backup(bak) as src, open(tmp, 'wb') as out:
            for chunk in iter(lambda: src.read(4 << 20), b''):
                h.update(chunk)
                out.write(chunk)
            if entry.get('sha256') and h.hexdigest() != entry['sha256']:
                raise IOError('백업 파일이 손상되었습니다 (지문 불일치). 되돌리지 않았습니다.')
            kept = 0
            if appended_from is not None and st.st_size > appended_from:
                with open(path, 'rb') as cur:
                    cur.seek(appended_from)
                    for chunk in iter(lambda: cur.read(4 << 20), b''):
                        out.write(chunk)
                        kept += len(chunk)
            out.flush()
            os.fsync(out.fileno())
        safety = None
        if exists:
            if is_open_elsewhere(path):
                return {'ok': False, 'code': 'open', 'msg': '다른 프로그램이 이 대화 파일을 열어 두고 있습니다. 닫고 다시 해 주세요.'}
            if appended_from is None:          # force: 지금 모습을 먼저 보관
                stamp = now_stamp()
                sbak = os.path.join(cfg.backup_dir, platform, key, stamp + '-before-restore.jsonl.gz')
                sha, orig = gzip_copy(path, sbak)
                safety = {'id': stamp + '-keep', 'kind': 'file', 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                          'mode': '되돌리기 전 모습', 'backupFile': sbak, 'backupBytes': os.path.getsize(sbak),
                          'origBytes': orig, 'sha256': sha}
            if not same_stat(st, os.stat(path)):                          # 바꿔치기 직전 마지막 확인
                if safety:
                    os.remove(safety['backupFile'])
                return {'ok': False, 'code': 'changed', 'msg': '되돌리는 사이에 파일이 바뀌었습니다. 쓰이고 있는 대화입니다.'}
        os.replace(tmp, path)
        if st is not None:
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        store.pop(key)
        if owned:                              # 보관 폴더 밖의 파일은 읽기만 하고 지우지 않는다
            try:
                os.remove(bak)
            except OSError:
                pass
        if safety:
            size_now = os.path.getsize(path)
            safety.update(afterBytes=size_now, afterTail=tail_digest(path, size_now),
                          afterSha256=_prefix_sha256(path, size_now))
            store.push({'key': key, 'platform': platform, 'sessionId': rec.get('sessionId', ''),
                        'path': path, 'title': rec.get('title', '')}, safety)
        return {'ok': True, 'restoredBytes': os.path.getsize(path), 'keptNewBytes': kept, 'forced': bool(safety)}
    except IOError as e:
        return {'ok': False, 'code': 'error', 'msg': str(e)}
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _owned_backup(cfg, entry):
    """장부에 적힌 백업이 이 프로그램의 보관 폴더(또는 예전 판 보관 폴더) 안에 있는지. 밖이면 읽지도 지우지도 않는다."""
    target = entry.get('backupFile') or ''
    if not target:
        return False
    if is_inside(target, cfg.backup_dir) and norm_path(target) != norm_path(cfg.backup_dir):
        return True
    return bool(entry.get('legacy') and is_inside(target, os.path.join(APP_DIR, 'backups')))


def _restore_steps(cfg, store, key, rec, entry, force):
    """
    안티그래비티 '깊은 정리'를 되돌린다.
    먼저 전부 살펴보고(쓰기 없음), 문제가 없을 때만 한꺼번에 되돌린다.
    정리한 뒤 바뀐 파일이 있으면 멈추고, force 면 그 파일들의 지금 모습을 먼저 보관한 뒤 되돌린다.
    """
    bdir = entry['backupFile']
    conv_dir = os.path.dirname(os.path.dirname(os.path.dirname(rec['path'])))
    plan, changed = [], []
    for f in entry.get('files', []):
        p, bak = f.get('path') or '', f.get('backupFile') or ''
        if not (is_inside(p, conv_dir) and is_inside(p, cfg.roots['antigravity'])
                and is_inside(bak, bdir) and norm_path(bak) != norm_path(bdir)):
            return {'ok': False, 'code': 'outside', 'msg': '장부에 적힌 파일 위치가 이 대화 폴더 밖입니다. 되돌리지 않았습니다.'}
        if not os.path.isfile(bak):
            return {'ok': False, 'code': 'lost', 'msg': '백업 파일이 사라졌습니다: %s' % bak}
        if not os.path.isdir(os.path.dirname(p)):
            return {'ok': False, 'code': 'lost', 'msg': '대화 폴더가 사라져 되돌릴 자리가 없습니다.'}
        if os.path.isfile(p) and file_sha1(p) != f.get('afterSha1'):
            changed.append(f)
        plan.append(f)
    if changed and not force:
        return {'ok': False, 'code': 'conflict',
                'msg': '정리한 뒤로 바뀐 파일이 %d개 있습니다. 그대로 되돌리면 지금 내용이 원본으로 덮어써집니다. '
                       '(계속하면 지금 모습을 먼저 따로 보관한 뒤 되돌립니다.)' % len(changed)}

    safety = None
    if changed:                                  # force: 바뀐 파일의 지금 모습을 먼저 보관
        stamp = now_stamp()
        sdir = os.path.join(cfg.backup_dir, 'antigravity', key, stamp + '-before-restore')
        kept = []
        for f in changed:
            sbak = os.path.join(sdir, os.path.basename(f['backupFile']))
            sha, orig = gzip_copy(f['path'], sbak)
            kept.append({'step': f.get('step'), 'path': f['path'], 'backupFile': sbak, 'origBytes': orig,
                         'sha256': sha, 'afterSha1': None, 'backupBytes': os.path.getsize(sbak)})
        safety = {'id': stamp + '-keep', 'kind': 'steps', 'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                  'mode': '되돌리기 전 모습', 'backupFile': sdir, 'backupBytes': sum(x['backupBytes'] for x in kept),
                  'origBytes': sum(x['origBytes'] for x in kept), 'afterBytes': None, 'files': kept,
                  'trimmed': len(kept)}

    restored_sha1 = {}
    for f in plan:
        p = f['path']
        tmp = '%s.plumber-restore-%d.tmp' % (p, os.getpid())
        h = hashlib.sha1()
        try:
            with open_backup(f['backupFile']) as src, open(tmp, 'wb') as out:
                for chunk in iter(lambda: src.read(1 << 20), b''):
                    h.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        restored_sha1[norm_path(p)] = h.hexdigest()
    store.pop(key)
    shutil.rmtree(bdir, ignore_errors=True)
    if safety:
        for x in safety['files']:
            x['afterSha1'] = restored_sha1.get(norm_path(x['path']))
        store.push({'key': key, 'platform': 'antigravity', 'sessionId': rec.get('sessionId', ''),
                    'path': rec['path'], 'title': rec.get('title', '')}, safety)
    return {'ok': True, 'restoredFiles': len(plan), 'keptNewBytes': 0, 'forced': bool(safety)}


def delete_backups(cfg, store, key):
    """대화 하나의 백업을 전부 지운다. (되돌릴 수 없게 된다 — 화면에서 반드시 확인을 받는다.)"""
    with store.lock:
        rec = store.data['backups'].pop(key, None)
        store.save()
    if not rec:
        return 0
    freed = 0
    for e in rec['entries']:
        target = e.get('backupFile') or ''
        freed += e.get('backupBytes', 0)
        legacy_root = os.path.join(APP_DIR, 'backups')
        if not (is_inside(target, cfg.backup_dir) or (e.get('legacy') and is_inside(target, legacy_root))):
            continue                       # 장부에 적혀 있어도 보관 폴더 밖이면 지우지 않는다
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        elif os.path.isfile(target):
            try:
                os.remove(target)
            except OSError:
                pass
        parent = os.path.dirname(target)
        try:
            if is_inside(parent, cfg.backup_dir) and not os.listdir(parent):
                os.rmdir(parent)
        except OSError:
            pass
    return freed


def human(n):
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if abs(n) < 1024 or unit == 'GB':
            return ('%d %s' % (n, unit)) if unit == 'B' else ('%.1f %s' % (n, unit))
        n /= 1024.0
