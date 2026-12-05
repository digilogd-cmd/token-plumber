# -*- coding: utf-8 -*-
"""
가짜 대화 폴더 만들기 — 둘러보기(--demo)와 자동 시험이 같이 쓴다.
실제 세 도구가 남기는 기록과 같은 모양의 줄을 만들지만, 내용은 전부 지어낸 것이다.
"""
import json
import os
import random
import time
import uuid as uuidlib

import plumber_core as core

DAY = 86400
_TS = {'v': '2026-10-01T00:00:00.000Z'}     # 지금 적는 줄의 시각 (대화를 만든 날짜를 흉내 낸다)


def _iso(ts):
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(ts))


def _dump(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')


class Ids(object):
    def __init__(self, seed):
        self.rnd = random.Random(seed)

    def new(self):
        return str(uuidlib.UUID(int=self.rnd.getrandbits(128), version=4))


def filler(rnd, n, kind='log'):
    """그럴듯한 도구 출력 n 글자."""
    if kind == 'b64':
        return ''.join(rnd.choice('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/') for _ in range(n))
    words = ['build', 'ok', 'src/app/page.js', 'warning', 'npm', 'compiled', '모듈', '완료', 'test', 'passed',
             'GET /api/items 200', 'chunk', 'node_modules', '경고', 'line', 'export default', 'return', 'const']
    out = []
    size = 0
    i = 0
    while size < n:
        i += 1
        line = '%04d  %s %s %s\n' % (i, rnd.choice(words), rnd.choice(words), rnd.choice(words))
        out.append(line)
        size += len(line)
    return ''.join(out)[:n]


# ───────────── Claude Code 줄 ─────────────

def cl_user(ids, parent, text, sid, cwd):
    u = ids.new()
    return u, _dump({'parentUuid': parent, 'isSidechain': False, 'type': 'user',
                     'message': {'role': 'user', 'content': text}, 'uuid': u,
                     'timestamp': _TS['v'], 'cwd': cwd, 'sessionId': sid})


def cl_assistant(ids, parent, text, sid, cwd, tokens, tool=None):
    u = ids.new()
    content = [{'type': 'text', 'text': text}]
    tool_id = None
    if tool:
        tool_id = 'toolu_' + ids.new().replace('-', '')[:20]
        content.append({'type': 'tool_use', 'id': tool_id, 'name': tool[0], 'input': tool[1]})
    return u, tool_id, _dump({
        'parentUuid': parent, 'isSidechain': False,
        'message': {'model': 'claude-demo', 'id': 'msg_' + ids.new().replace('-', '')[:20], 'type': 'message',
                    'role': 'assistant', 'content': content,
                    'usage': {'input_tokens': 3, 'cache_creation_input_tokens': 1200,
                              'cache_read_input_tokens': max(0, tokens - 1203), 'output_tokens': 300}},
        'requestId': 'req_demo', 'type': 'assistant', 'uuid': u, 'timestamp': _TS['v'],
        'cwd': cwd, 'sessionId': sid})


def cl_tool_result(ids, parent, tool_id, output, sid, cwd, image_b64=None):
    u = ids.new()
    if image_b64:
        inner = [{'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': image_b64}}]
        tur = {'type': 'image', 'file': {'base64': image_b64, 'type': 'image/png', 'originalSize': len(image_b64)}}
    else:
        inner = output
        tur = {'stdout': output, 'stderr': '', 'interrupted': False, 'isImage': False}
    return u, _dump({'parentUuid': parent, 'isSidechain': False, 'type': 'user',
                     'message': {'role': 'user', 'content': [{'tool_use_id': tool_id, 'type': 'tool_result',
                                                              'content': inner}]},
                     'uuid': u, 'timestamp': _TS['v'], 'toolUseResult': tur,
                     'cwd': cwd, 'sessionId': sid})


def cl_boundary(ids, logical_parent, pre_tokens, head=None, tail=None, post_tokens=None):
    u = ids.new()
    meta = {'trigger': 'auto', 'preTokens': pre_tokens}
    if post_tokens:
        meta['postTokens'] = post_tokens
    if head:
        meta['preservedSegment'] = {'headUuid': head, 'anchorUuid': u, 'tailUuid': tail}
    return u, _dump({'parentUuid': None, 'logicalParentUuid': logical_parent, 'isSidechain': False, 'type': 'system',
                     'subtype': 'compact_boundary', 'content': 'Conversation compacted', 'uuid': u, 'level': 'info',
                     'compactMetadata': meta})


def cl_snapshot(ids, size=200):
    return _dump({'type': 'file-history-snapshot', 'messageId': ids.new(),
                  'snapshot': {'trackedFileBackups': {'src/app/page.js': {'backup': 'x' * size}}}})


def cl_title(title, sid):
    return _dump({'type': 'custom-title', 'customTitle': title, 'sessionId': sid})


def build_claude_session(path, sid, title, cwd, seed, rounds=40, out_chars=20000, compactions=(),
                         preserve=6, final_tokens=85000, long_user=0, images=0, age_days=5, end_on_boundary=False,
                         span_days=3):
    """
    rounds 번의 '질문 → 도구 호출 → 도구 결과 → 답' 을 적는다.
    compactions = 요약이 일어나는 라운드 번호들. 요약은 직전 preserve 개 메시지를 '그대로 남긴 구간'으로 적는다.
    돌려주는 값: 시험에서 대조할 사실들.
    """
    ids = Ids(seed)
    rnd = random.Random(seed)
    lines = []
    facts = {'user_texts': [], 'assistant_texts': [], 'snapshots': 0, 'head_uuid_line': None, 'boundary_line': None,
             'tool_results': 0}
    chain = []           # (uuid, 줄 번호)
    parent = None
    lines.append(cl_title(title, sid))
    last_use = time.time() - age_days * DAY
    for r in range(rounds):
        # 마지막으로 쓴 날까지 span_days 에 걸쳐 조금씩 쓴 대화처럼 시각을 적는다
        _TS['v'] = _iso(last_use - (rounds - 1 - r) * span_days * DAY / max(1, rounds - 1))
        text = '%d번째 요청입니다. %s 부분을 고쳐 주세요.' % (r + 1, title)
        if long_user and r == 1:
            text = ('아래는 제가 직접 쓴 긴 기획 글입니다. ' + '고객이 얻는 결과를 먼저 말하고 기능은 그다음에 설명합니다. ' * (long_user // 30))
        u, line = cl_user(ids, parent, text, sid, cwd)
        facts['user_texts'].append(text)
        chain.append((u, len(lines)))
        lines.append(line)
        if r % 5 == 0:
            lines.append(cl_snapshot(ids))
            facts['snapshots'] += 1
        a_text = '네, %d번째 요청을 확인했습니다. 먼저 관련 파일을 살펴보겠습니다.' % (r + 1)
        au, tool_id, line = cl_assistant(ids, u, a_text, sid, cwd, 30000 + r * 900,
                                         tool=('Bash', {'command': 'npm run build', 'description': '빌드'}))
        facts['assistant_texts'].append(a_text)
        chain.append((au, len(lines)))
        lines.append(line)
        img = filler(rnd, 60000, 'b64') if (images and r % max(1, rounds // images) == 0) else None
        tu, line = cl_tool_result(ids, au, tool_id, filler(rnd, out_chars), sid, cwd, image_b64=img)
        facts['tool_results'] += 1
        chain.append((tu, len(lines)))
        lines.append(line)
        done = '%d번째 작업을 마쳤습니다. 빌드가 통과했고 화면에서 확인했습니다.' % (r + 1)
        fu, _, line = cl_assistant(ids, tu, done, sid, cwd,
                                   final_tokens if r == rounds - 1 else 31000 + r * 900)
        facts['assistant_texts'].append(done)
        chain.append((fu, len(lines)))
        lines.append(line)
        parent = fu
        if (r + 1) in compactions:
            head = chain[-preserve] if preserve and len(chain) >= preserve else None
            bu, line = cl_boundary(ids, parent, 180000, head=head[0] if head else None,
                                   tail=parent if head else None, post_tokens=14000)
            facts['boundary_line'] = len(lines)
            facts['head_uuid_line'] = head[1] if head else len(lines)
            lines.append(line)
            su, line = cl_user(ids, bu, 'This session is being continued from a previous conversation. 요약: ...', sid, cwd)
            lines.append(line)
            parent = su
            lines.append(cl_title(title, sid))
    if end_on_boundary:
        bu, line = cl_boundary(ids, parent, 190000, post_tokens=15500)
        facts['boundary_line'] = len(lines)
        facts['head_uuid_line'] = len(lines)
        lines.append(line)
        su, line = cl_user(ids, bu, 'This session is being continued from a previous conversation. 요약: ...', sid, cwd)
        lines.append(line)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.writelines(lines)
    old = time.time() - age_days * DAY
    os.utime(path, (old, old))
    facts['lines'] = len(lines)
    return facts


def fake_compact_runner(exe, sess, timeout):
    """
    둘러보기·자동 시험용. 진짜 Claude Code 를 부르지 않고, /compact 뒤에 남는 것과 같은 모양의 줄
    (요약 표시 + 요약문)을 대화 파일 끝에 덧붙인다.
    """
    ids = Ids(int(time.time() * 1000) & 0xffffffff)
    pre = int(sess.get('activeTokens') or 100000)
    _TS['v'] = _iso(time.time())
    bu, boundary = cl_boundary(ids, None, pre, post_tokens=max(6000, int(pre * 0.07)))
    _, summary = cl_user(ids, bu, 'This session is being continued from a previous conversation. 요약: ...',
                         sess.get('sessionId', ''), sess.get('project', ''))
    with open(sess['path'], 'ab') as f:
        f.write(boundary)
        f.write(summary)
    return {'ok': True, 'msg': ''}


# ───────────── Codex 줄 ─────────────

def build_codex_session(path, sid, cwd, seed, rounds=30, out_chars=15000, compactions=(), images=0,
                        final_tokens=120000, age_days=9, span_days=3):
    rnd = random.Random(seed)
    lines = []
    facts = {'compacted_lines': [], 'agent_texts': [], 'item_completed': 0}
    n = [0]
    stamp = ['2026-10-02T00:00:00.000Z']

    def rec(typ, payload):
        lines.append(_dump({'timestamp': stamp[0], 'ordinal': n[0], 'type': typ, 'payload': payload}))
        n[0] += 1

    last_use = time.time() - age_days * DAY
    stamp[0] = _iso(last_use - span_days * DAY)
    rec('session_meta', {'session_id': sid, 'id': sid, 'cwd': cwd, 'originator': 'demo'})
    history = []
    for r in range(rounds):
        stamp[0] = _iso(last_use - (rounds - 1 - r) * span_days * DAY / max(1, rounds - 1))
        q = '%d번째 요청: 백테스트 결과를 다시 확인해 주세요.' % (r + 1)
        rec('event_msg', {'type': 'user_message', 'message': q})
        rec('response_item', {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': q}]})
        call = 'call_%04d' % r
        rec('response_item', {'type': 'function_call', 'name': 'shell', 'arguments': '{"cmd":"python run.py"}',
                              'call_id': call})
        if images and r % max(1, rounds // images) == 0:
            out = [{'type': 'input_text', 'text': 'Script completed\n'},
                   {'type': 'input_image', 'image_url': 'data:image/png;base64,' + filler(rnd, 80000, 'b64')}]
            rec('response_item', {'type': 'custom_tool_call_output', 'call_id': call, 'output': out})
        else:
            rec('response_item', {'type': 'function_call_output', 'call_id': call, 'output': filler(rnd, out_chars)})
        ans = '%d번째 확인을 마쳤습니다. 수익 곡선은 수수료를 넣으면 평평해집니다.' % (r + 1)
        facts['agent_texts'].append(ans)
        rec('response_item', {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': ans}]})
        rec('event_msg', {'type': 'item_completed', 'thread_id': sid, 'item': {'type': 'agent_message', 'text': ans}})
        facts['item_completed'] += 1
        tokens = final_tokens if r == rounds - 1 else 40000 + r * 2500
        rec('event_msg', {'type': 'token_count', 'info': {
            'total_token_usage': {'input_tokens': tokens * (r + 1), 'cached_input_tokens': tokens * r},
            'last_token_usage': {'input_tokens': tokens, 'cached_input_tokens': tokens - 800, 'output_tokens': 200},
            'model_context_window': 258400}})
        history.append({'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': ans}]})
        if (r + 1) in compactions:
            facts['compacted_lines'].append(len(lines))
            rec('compacted', {'message': '', 'replacement_history': list(history) + [
                {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': filler(rnd, 60000)}]}]})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.writelines(lines)
    old = time.time() - age_days * DAY
    os.utime(path, (old, old))
    facts['lines'] = len(lines)
    return facts


# ───────────── Antigravity ─────────────

def build_antigravity_session(brain_dir, cid, prompt, seed, steps=12, age_days=3):
    rnd = random.Random(seed)
    conv = os.path.join(brain_dir, cid)
    logs = os.path.join(conv, '.system_generated', 'logs')
    os.makedirs(logs, exist_ok=True)
    lines = [_dump({'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                    'content': '<USER_REQUEST>\n%s\n</USER_REQUEST>' % prompt})]
    sizes = {}
    for i in range(1, steps + 1):
        lines.append(_dump({'step_index': i, 'source': 'MODEL', 'type': 'RUN_COMMAND', 'status': 'DONE',
                            'content': 'Created At: ...\n명령을 실행했습니다 (%d).' % i}))
        size = 400 if i % 4 == 0 else rnd.randint(9000, 90000)
        d = os.path.join(conv, '.system_generated', 'steps', str(i))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'output.txt'), 'wb') as f:
            f.write(('명령 결과 %d\n' % i + filler(rnd, size)).encode('utf-8'))
        sizes[i] = os.path.getsize(os.path.join(d, 'output.txt'))
    tp = os.path.join(logs, 'transcript.jsonl')
    with open(tp, 'wb') as f:
        f.writelines(lines)
    old = time.time() - age_days * DAY
    os.utime(tp, (old, old))
    return {'transcript': tp, 'step_sizes': sizes}


# ───────────── 둘러보기용 한 벌 ─────────────

def build_demo_home(home):
    """가짜 사용자 폴더 하나를 통째로 만든다."""
    ids = Ids(20261113)
    cl = os.path.join(home, '.claude', 'projects')
    shared = ids.new()
    # (작업 폴더, 대화 번호, 제목, 기록 폴더 이름 뒤에 붙일 말, 만들기 옵션)
    # 작업 폴더는 실제로 만들어 둔다 — '대신 요약' 은 그 폴더가 있어야 할 수 있다.
    plan = [
        ('shop-site', shared, '쇼핑몰 홈페이지 개편', '', dict(rounds=120, out_chars=42000, compactions=(40, 90), final_tokens=412000, long_user=9000, images=6, age_days=2)),
        ('shop-site', shared, '쇼핑몰 홈페이지 개편 (옮기기 전 폴더)', '-old', dict(rounds=70, out_chars=36000, compactions=(40,), final_tokens=96000, age_days=40)),
        ('trading-bot', ids.new(), '골드 봇 백테스트', '', dict(rounds=90, out_chars=30000, compactions=(30, 60), final_tokens=148000, images=3, age_days=6)),
        ('ebook', ids.new(), '전자책 3장 교정', '', dict(rounds=35, out_chars=9000, final_tokens=38000, long_user=6000, age_days=1)),
        ('ebook', ids.new(), '표지 시안 정리', '', dict(rounds=14, out_chars=4000, final_tokens=21000, age_days=12)),
        ('video', ids.new(), '쇼츠 자막 자동화', '', dict(rounds=60, out_chars=26000, compactions=(55,), final_tokens=67000, age_days=18, end_on_boundary=True)),
        ('newsletter', ids.new(), '뉴스레터 자동 발송', '', dict(rounds=50, out_chars=22000, compactions=(25,), final_tokens=176000, age_days=23)),
        ('', ids.new(), '', '', dict(rounds=4, out_chars=800, final_tokens=9000, age_days=0)),
    ]
    for i, (name, sid, title, suffix, kw) in enumerate(plan):
        cwd = os.path.join(home, 'work', name) if name else home
        os.makedirs(cwd, exist_ok=True)
        proj = core.claude_project_dir(cwd) + suffix
        build_claude_session(os.path.join(cl, proj, sid + '.jsonl'), sid, title, cwd, seed=100 + i, **kw)

    cx = os.path.join(home, '.codex')
    index = []
    cplan = [
        ('트리코어 전략 점검', 'C:\\Users\\me\\Documents\\trading', dict(rounds=110, out_chars=24000, compactions=(20, 45, 70, 95), images=8, final_tokens=236000, age_days=4)),
        ('블로그 마케팅 실행', 'E:\\work\\marketing', dict(rounds=70, out_chars=18000, compactions=(30, 60), images=10, final_tokens=131000, age_days=11)),
        ('앱 아이콘 다시 뽑기', 'E:\\work\\app', dict(rounds=18, out_chars=7000, images=4, final_tokens=44000, age_days=25)),
        ('환불 정책 문구', 'E:\\work\\shop-site', dict(rounds=6, out_chars=1500, final_tokens=12000, age_days=33)),
    ]
    for i, (title, cwd, kw) in enumerate(cplan):
        sid = ids.new()
        day = '2026/10/%02d' % (3 + i)
        build_codex_session(os.path.join(cx, 'sessions', *day.split('/'), 'rollout-2026-10-%02dT09-00-00-%s.jsonl' % (3 + i, sid)),
                            sid, cwd, seed=300 + i, **kw)
        index.append(_dump({'id': sid, 'thread_name': title, 'updated_at': '2026-10-05T00:00:00Z'}))
    with open(os.path.join(cx, 'session_index.jsonl'), 'wb') as f:
        f.writelines(index)

    brain = os.path.join(home, '.gemini', 'antigravity', 'brain')
    for i, (prompt, steps) in enumerate([('새벽 리서치 보고서를 정리해 주세요', 46), ('컴퓨터 부품 견적을 뽑아 주세요', 22),
                                         ('안드로이드 런처 기획서를 써 주세요', 9)]):
        build_antigravity_session(brain, ids.new(), prompt, seed=500 + i, steps=steps, age_days=2 + i * 6)
    return home
