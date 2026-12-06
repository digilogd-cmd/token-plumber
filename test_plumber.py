# -*- coding: utf-8 -*-
"""
Token Plumber 5 자동 시험.   실행:  python test_plumber.py

전부 임시 폴더의 가짜 대화로 한다. 실제 대화 기록은 읽지도 고치지도 않는다.
"""
import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import plumber_core as core      # noqa: E402
import plumber_demo as demo      # noqa: E402
import plumber_server as server  # noqa: E402


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for c in iter(lambda: f.read(1 << 20), b''):
            h.update(c)
    return h.hexdigest()


def read_lines(path):
    with open(path, 'rb') as f:
        return f.read().splitlines(keepends=True)


def texts_of(lines):
    """모든 줄에서 사람 글·AI 답변 글(text 블록, 문자열 content)을 순서대로 뽑는다."""
    out = []
    for raw in lines:
        try:
            d = json.loads(raw)
        except Exception:
            continue
        msg = d.get('message') if isinstance(d, dict) else None
        if isinstance(msg, dict):
            c = msg.get('content')
            if isinstance(c, str):
                out.append(c)
            elif isinstance(c, list):
                out.extend(b.get('text') for b in c if isinstance(b, dict) and b.get('type') == 'text')
        p = d.get('payload') if isinstance(d, dict) else None
        if isinstance(p, dict) and p.get('type') == 'message':
            out.extend(b.get('text') for b in p.get('content', []) if isinstance(b, dict))
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='plumber-test-')
        self.home = os.path.join(self.root, 'home')
        self.cfg = core.Config(home=self.home, data_dir=os.path.join(self.root, 'data'))
        self.cfg.legacy_history = os.path.join(self.root, 'no-legacy.json')
        self.ids = demo.Ids(7)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def store(self):
        return core.Store(self.cfg)

    def sess(self, platform, path, sid='s'):
        return {'key': core.make_key(platform, path), 'platform': platform, 'path': path, 'sessionId': sid,
                'title': 't', 'size': os.path.getsize(path)}

    def claude(self, proj='E--proj', sid=None, **kw):
        sid = sid or self.ids.new()
        path = os.path.join(self.cfg.roots['claude'], proj, sid + '.jsonl')
        args = dict(rounds=30, out_chars=20000, compactions=(12, 22), long_user=9000, images=3)
        args.update(kw)
        facts = demo.build_claude_session(path, sid, '시험 대화', 'E:\\proj', seed=11, **args)
        return path, sid, facts

    def codex(self, **kw):
        sid = self.ids.new()
        path = os.path.join(self.cfg.roots['codex'], '2026', '10', '02', 'rollout-2026-10-02T00-00-00-%s.jsonl' % sid)
        args = dict(rounds=30, out_chars=15000, compactions=(8, 16, 24), images=5)
        args.update(kw)
        facts = demo.build_codex_session(path, sid, 'E:\\proj', seed=21, **args)
        return path, sid, facts


class ClaudeCleaning(Base):
    def test_safe_clean_touches_only_the_unread_zone(self):
        path, sid, facts = self.claude()
        before = read_lines(path)
        r = core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid))
        after = read_lines(path)
        self.assertFalse(r['skipped'])
        self.assertGreater(r['savedBytes'], 100000)
        self.assertEqual(r['savedActiveBytes'], 0, '안전 정리는 AI 가 다시 읽는 구간을 건드리면 안 된다')
        self.assertEqual(len(before), len(after), '줄 수는 그대로여야 한다')
        self.assertEqual(texts_of(before), texts_of(after), '사람 글·AI 답변은 한 글자도 바뀌면 안 된다')
        head = facts['head_uuid_line']
        self.assertLess(head, facts['boundary_line'])
        self.assertEqual(before[head:], after[head:], "'그대로 남긴 구간'부터 끝까지는 바이트 하나 안 바뀐다")
        changed = [i for i in range(len(before)) if before[i] != after[i]]
        self.assertTrue(changed and max(changed) < head)
        for i in changed:
            self.assertIn(b'"tool_result"', before[i])
            self.assertTrue(after[i].endswith(b'\n'))
            json.loads(after[i])
        self.assertEqual(sum(b'file-history-snapshot' in l for l in after), facts['snapshots'], '되감기 기록 보존')

    def test_chain_and_types_survive(self):
        path, sid, _ = self.claude()
        core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid), deep=True)
        uuids, parents = set(), []
        for raw in read_lines(path):
            d = json.loads(raw)
            if 'uuid' in d:
                uuids.add(d['uuid'])
            if d.get('parentUuid'):
                parents.append(d['parentUuid'])
            tur = d.get('toolUseResult')
            if tur is not None:
                self.assertIsInstance(tur, dict)
                self.assertIn('stdout' if 'stdout' in tur else 'file', tur)
        self.assertTrue(all(p in uuids for p in parents), '질문·답 연결이 끊기면 안 된다')

    def test_deep_clean_reaches_read_zone_but_keeps_tail_and_text(self):
        path, sid, facts = self.claude()
        before = read_lines(path)
        r = core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid), deep=True)
        after = read_lines(path)
        self.assertGreater(r['savedActiveBytes'], 0)
        self.assertGreater(r['estTokens'], 0)
        self.assertEqual(texts_of(before), texts_of(after))
        self.assertEqual(before[-10:], after[-10:], '맨 끝 10줄은 깊은 정리에서도 그대로')
        self.assertGreater(r['images'], 0)

    def test_dry_run_writes_nothing_and_predicts_exactly(self):
        path, sid, _ = self.claude()
        st = self.store()
        h0, m0 = sha(path), os.stat(path).st_mtime_ns
        dry = core.clean_session(self.cfg, st, self.sess('claude', path, sid), dry_run=True)
        self.assertEqual(sha(path), h0)
        self.assertEqual(os.stat(path).st_mtime_ns, m0)
        self.assertFalse(st.data['backups'])
        self.assertEqual(os.listdir(os.path.dirname(path)), [os.path.basename(path)], '임시 파일이 남으면 안 된다')
        real = core.clean_session(self.cfg, st, self.sess('claude', path, sid))
        self.assertEqual(dry['afterBytes'], real['afterBytes'])
        self.assertEqual(os.path.getsize(path), real['afterBytes'])
        self.assertEqual(os.stat(path).st_mtime_ns, m0, "'마지막 사용 시각'은 그대로")

    def test_second_clean_finds_nothing(self):
        path, sid, _ = self.claude()
        st = self.store()
        core.clean_session(self.cfg, st, self.sess('claude', path, sid), deep=True)
        h = sha(path)
        r = core.clean_session(self.cfg, st, self.sess('claude', path, sid), deep=True)
        self.assertTrue(r.get('nothing'))
        self.assertEqual(sha(path), h)
        self.assertEqual(len(st.record(core.make_key('claude', path))['entries']), 1)

    def test_line_endings_and_odd_bytes_are_preserved(self):
        path, sid, _ = self.claude(rounds=20, compactions=(15,), preserve=0, long_user=0, images=0)
        lines = read_lines(path)
        self.assertIn(b'"tool_result"', lines[4])
        lines[4] = lines[4].rstrip(b'\n') + b'\r\n'                      # CRLF 줄
        lines.insert(5, b'{"type":"user","broken":"\xff\xfe' + b'x' * 4000 + b'"}\n')   # 깨진 글자가 든 줄
        lines.insert(6, b'this is not json at all ' + b'y' * 5000 + b'\n')
        with open(path, 'wb') as f:
            f.writelines(lines)
        old = time.time() - 5 * 86400
        os.utime(path, (old, old))
        core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid))
        after = read_lines(path)
        self.assertEqual(after[5], lines[5])
        self.assertEqual(after[6], lines[6])
        self.assertTrue(after[4].endswith(b'\r\n'))
        self.assertNotEqual(after[4], lines[4], '이 줄은 실제로 줄어든 줄이어야 시험 의미가 있다')
        self.assertEqual(sum(l.endswith(b'\r\n') for l in after), 1)

    def test_transform_never_touches_text_thinking_or_tool_input(self):
        big = '가' * 50000
        d = {'type': 'assistant', 'uuid': 'u', 'message': {'role': 'assistant', 'content': [
            {'type': 'text', 'text': big}, {'type': 'thinking', 'thinking': big, 'signature': 'sig'},
            {'type': 'tool_use', 'id': 't', 'name': 'Write', 'input': {'content': big}}]}}
        raw = (json.dumps(d, ensure_ascii=False) + '\n').encode('utf-8')
        self.assertIsNone(core.claude_transform(raw)[0])
        d['message']['content'].append({'type': 'tool_result', 'tool_use_id': 't', 'content': big})
        raw = (json.dumps(d, ensure_ascii=False) + '\n').encode('utf-8')
        new = json.loads(core.claude_transform(raw)[0])
        c = new['message']['content']
        self.assertEqual((c[0]['text'], c[1]['thinking'], c[2]['input']['content']), (big, big, big))
        self.assertLess(len(c[3]['content']), 1000)


class Safety(Base):
    def test_recently_used_file_is_left_alone(self):
        path, sid, _ = self.claude(age_days=0)
        h = sha(path)
        r = core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid))
        self.assertTrue(r['skipped'])
        self.assertEqual(r['code'], 'live')
        self.assertEqual(sha(path), h)

    def test_file_outside_known_folders_is_refused(self):
        path, sid, _ = self.claude()
        other = os.path.join(self.root, 'elsewhere.jsonl')
        shutil.copy(path, other)
        r = core.clean_session(self.cfg, self.store(), self.sess('claude', other, sid))
        self.assertEqual(r['code'], 'outside')

    def test_writer_appending_during_clean_loses_nothing(self):
        self.cfg.live_sec = 0            # '최근 사용' 보호를 꺼서 더 나쁜 상황을 만든다
        path, sid, _ = self.claude(rounds=160, out_chars=60000, compactions=(100,))
        base_lines = len(read_lines(path))
        stop = threading.Event()
        written = []

        def writer():
            i = 0
            while not stop.is_set() and i < 4000:
                with open(path, 'ab') as f:
                    f.write(('{"type":"live","seq":%d,"pad":"%s"}\n' % (i, 'p' * 200)).encode())
                written.append(i)
                i += 1
                time.sleep(0.001)
        t = threading.Thread(target=writer)
        t.start()
        time.sleep(0.05)
        results = [core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid)) for _ in range(3)]
        stop.set()
        t.join()
        self.assertTrue(all(r['skipped'] and r['code'] in ('changed', 'open') for r in results),
                        '쓰이고 있는 파일은 정리하지 않고 건너뛰어야 한다')
        lines = read_lines(path)
        seqs = [json.loads(l)['seq'] for l in lines[base_lines:]]
        self.assertEqual(seqs, written, '덧붙인 줄이 하나도 빠지거나 깨지면 안 된다')
        self.assertFalse([n for n in os.listdir(os.path.dirname(path)) if n.endswith('.tmp')])

    @unittest.skipUnless(os.name == 'nt', '윈도우 전용 확인')
    def test_file_held_open_by_another_program_is_left_alone(self):
        path, sid, _ = self.claude()
        h = sha(path)
        import msvcrt  # noqa: F401
        fd = os.open(path, os.O_RDWR | os.O_BINARY)       # 다른 프로그램이 열어 둔 상황
        try:
            self.assertTrue(core.is_open_elsewhere(path))
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            r = core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid))
        finally:
            os.close(fd)
        self.assertEqual(r.get('code'), 'open')
        self.assertEqual(sha(path), h)
        self.assertFalse(core.is_open_elsewhere(path))


class Restore(Base):
    def test_restore_is_exact_and_frees_the_backup(self):
        path, sid, _ = self.claude()
        st = self.store()
        h0, m0 = sha(path), os.stat(path).st_mtime_ns
        r = core.clean_session(self.cfg, st, self.sess('claude', path, sid), deep=True)
        key = core.make_key('claude', path)
        bak = st.record(key)['entries'][0]['backupFile']
        self.assertTrue(os.path.isfile(bak))
        self.assertLess(os.path.getsize(bak), r['beforeBytes'], '백업은 압축되어야 한다')
        out = core.restore_session(self.cfg, st, key)
        self.assertTrue(out['ok'], out)
        self.assertEqual(sha(path), h0)
        self.assertEqual(os.stat(path).st_mtime_ns, m0)
        self.assertFalse(os.path.exists(bak))
        self.assertIsNone(st.record(key))

    def test_restore_keeps_turns_added_after_cleaning(self):
        path, sid, _ = self.claude()
        st = self.store()
        original = open(path, 'rb').read()
        core.clean_session(self.cfg, st, self.sess('claude', path, sid))
        extra = b'{"type":"user","uuid":"new-1","message":{"role":"user","content":"\xec\x9d\xb4\xec\x96\xb4\xec\x84\x9c"}}\n' * 3
        with open(path, 'ab') as f:
            f.write(extra)
        old = time.time() - 86400
        os.utime(path, (old, old))
        out = core.restore_session(self.cfg, st, core.make_key('claude', path))
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['keptNewBytes'], len(extra))
        self.assertEqual(open(path, 'rb').read(), original + extra)

    def test_unexpected_change_stops_restore_unless_forced_and_force_is_undoable(self):
        path, sid, _ = self.claude()
        st = self.store()
        h0 = sha(path)
        core.clean_session(self.cfg, st, self.sess('claude', path, sid))
        key = core.make_key('claude', path)
        with open(path, 'wb') as f:
            f.write(b'{"type":"user","uuid":"x","message":{"role":"user","content":"rewritten by the app"}}\n')
        old = time.time() - 86400
        os.utime(path, (old, old))
        h_mod = sha(path)
        out = core.restore_session(self.cfg, st, key)
        self.assertEqual(out['code'], 'conflict')
        self.assertEqual(sha(path), h_mod, '멈췄으면 파일은 그대로여야 한다')
        out = core.restore_session(self.cfg, st, key, force=True)
        self.assertTrue(out['ok'] and out['forced'])
        self.assertEqual(sha(path), h0)
        out = core.restore_session(self.cfg, st, key)           # 강제로 되돌린 것도 다시 무를 수 있다
        self.assertTrue(out['ok'], out)
        self.assertEqual(sha(path), h_mod)

    def test_corrupt_backup_is_detected(self):
        path, sid, _ = self.claude()
        st = self.store()
        core.clean_session(self.cfg, st, self.sess('claude', path, sid))
        key = core.make_key('claude', path)
        h_clean = sha(path)
        bak = st.record(key)['entries'][0]['backupFile']
        import gzip
        with gzip.open(bak, 'wb') as f:
            f.write(b'garbage\n')
        out = core.restore_session(self.cfg, st, key)
        self.assertFalse(out['ok'])
        self.assertEqual(sha(path), h_clean)
        self.assertIsNotNone(st.record(key), '실패했으면 장부도 그대로')

    def test_same_session_id_in_two_folders_never_collides(self):
        sid = self.ids.new()
        p1, _, _ = self.claude(proj='E--one', sid=sid, rounds=30)
        p2, _, _ = self.claude(proj='E--two', sid=sid, rounds=18, compactions=(12,))
        h1, h2 = sha(p1), sha(p2)
        self.assertNotEqual(h1, h2)
        st = self.store()
        k1, k2 = core.make_key('claude', p1), core.make_key('claude', p2)
        self.assertNotEqual(k1, k2)
        core.clean_session(self.cfg, st, self.sess('claude', p1, sid))
        core.clean_session(self.cfg, st, self.sess('claude', p2, sid))
        self.assertNotEqual(st.record(k1)['entries'][0]['backupFile'], st.record(k2)['entries'][0]['backupFile'])
        self.assertTrue(core.restore_session(self.cfg, st, k2)['ok'])
        self.assertTrue(core.restore_session(self.cfg, st, k1)['ok'])
        self.assertEqual((sha(p1), sha(p2)), (h1, h2))

    def test_backups_stack_and_unwind_in_order(self):
        path, sid, _ = self.claude()
        st = self.store()
        key = core.make_key('claude', path)
        h0 = sha(path)
        core.clean_session(self.cfg, st, self.sess('claude', path, sid))
        h1 = sha(path)
        time.sleep(1.1)
        r = core.clean_session(self.cfg, st, self.sess('claude', path, sid), deep=True)
        self.assertFalse(r.get('nothing'))
        self.assertEqual(len(st.record(key)['entries']), 2)
        self.assertTrue(core.restore_session(self.cfg, st, key)['ok'])
        self.assertEqual(sha(path), h1)
        self.assertTrue(core.restore_session(self.cfg, st, key)['ok'])
        self.assertEqual(sha(path), h0)

    def test_delete_backups_only_inside_backup_folder(self):
        path, sid, _ = self.claude()
        st = self.store()
        core.clean_session(self.cfg, st, self.sess('claude', path, sid))
        key = core.make_key('claude', path)
        bak = st.record(key)['entries'][0]['backupFile']
        precious = os.path.join(self.root, 'precious.txt')
        open(precious, 'w').write('keep me')
        st.record(key)['entries'].append({'id': 'evil', 'backupFile': precious, 'backupBytes': 7})
        freed = core.delete_backups(self.cfg, st, key)
        self.assertGreater(freed, 0)
        self.assertFalse(os.path.exists(bak))
        self.assertTrue(os.path.exists(precious), '보관 폴더 밖의 파일은 장부에 있어도 지우지 않는다')
        self.assertIsNone(st.record(key))

    def test_same_length_edit_in_the_front_is_noticed(self):
        path, sid, _ = self.codex()
        st = self.store()
        core.clean_session(self.cfg, st, self.sess('codex', path, sid))
        key = core.make_key('codex', path)
        data = bytearray(open(path, 'rb').read())
        i = data.index(b'"text":"') + 8
        data[i] = ord('Z') if data[i] != ord('Z') else ord('Y')   # 앞쪽 사용자 글 한 글자만, 길이는 그대로
        with open(path, 'wb') as f:
            f.write(bytes(data))
        old = time.time() - 86400
        os.utime(path, (old, old))
        h_mod = sha(path)
        out = core.restore_session(self.cfg, st, key)
        self.assertEqual(out.get('code'), 'conflict', out)
        self.assertEqual(sha(path), h_mod, '경고 없이 덮어쓰지 않는다')
        out = core.restore_session(self.cfg, st, key, force=True)
        self.assertTrue(out['ok'] and out['forced'], out)
        self.assertTrue(core.restore_session(self.cfg, st, key)['ok'])
        self.assertEqual(sha(path), h_mod, '고친 모습도 다시 꺼낼 수 있다')

    def test_old_version_backups_are_imported_and_restorable(self):
        path, sid, _ = self.codex()
        original = open(path, 'rb').read()
        bak = os.path.join(self.root, 'legacy', 'x.jsonl.bak')
        os.makedirs(os.path.dirname(bak))
        shutil.copy(path, bak)
        with open(path, 'wb') as f:
            f.write(original[:5000].rsplit(b'\n', 1)[0] + b'\n')
        old = time.time() - 86400
        os.utime(path, (old, old))
        json.dump({'k': {'platform': 'codex', 'sessionId': sid, 'logPath': path, 'backupFile': bak,
                         'optimizedAt': '2026-11-07 19:00:00', 'afterKB': 4}},
                  open(self.cfg.legacy_history, 'w', encoding='utf-8'))
        st = self.store()
        key = core.make_key('codex', path)
        self.assertTrue(st.record(key)['entries'][0]['legacy'])
        self.assertEqual(core.restore_session(self.cfg, st, key)['code'], 'conflict')
        out = core.restore_session(self.cfg, st, key, force=True)
        self.assertTrue(out['ok'], out)
        self.assertEqual(open(path, 'rb').read(), original)


class Codex(Base):
    def test_safe_clean(self):
        path, sid, facts = self.codex()
        before = read_lines(path)
        r = core.clean_session(self.cfg, self.store(), self.sess('codex', path, sid))
        after = read_lines(path)
        last = facts['compacted_lines'][-1]
        self.assertEqual(r['dropped'], len(facts['compacted_lines']) - 1)
        self.assertEqual(len(after), len(before) - r['dropped'])
        self.assertEqual(sum(core.codex_is_compacted(l) for l in after), 1)
        self.assertEqual(after[-(len(before) - last):], before[last:], '마지막 요약부터 끝까지는 바이트 하나 안 바뀐다')
        self.assertEqual(sum(b'"item_completed"' in l for l in after), facts['item_completed'])
        self.assertEqual([t for t in texts_of(after) if t in facts['agent_texts']], facts['agent_texts'],
                         'AI 답변 글은 전부 그대로')
        self.assertEqual(r['savedActiveBytes'], 0)
        for l in after:
            json.loads(l)
        self.assertEqual(json.loads(after[0])['type'], 'session_meta')

    def test_deep_clean_replaces_images_and_keeps_tail(self):
        path, sid, facts = self.codex()
        before = read_lines(path)
        r = core.clean_session(self.cfg, self.store(), self.sess('codex', path, sid), deep=True)
        after = read_lines(path)
        self.assertGreater(r['images'], 0)
        self.assertGreater(r['savedActiveBytes'], 0)
        self.assertEqual(before[-15:], after[-15:])
        joined = b''.join(after[:-15])
        self.assertNotIn(b'data:image/png;base64,', joined)
        self.assertIn('이미지 정리됨'.encode('utf-8'), joined)

    def test_analysis_numbers(self):
        path, sid, facts = self.codex(final_tokens=123456)
        a = core.analyze_codex(path)
        self.assertEqual(a['activeTokens'], 123456)
        self.assertEqual(a['contextWindow'], 258400)
        self.assertEqual(a['compactCount'], 3)
        self.assertEqual(a['boundaryIdx'], facts['compacted_lines'][-1])
        self.assertEqual(a['sessionId'], sid)
        dry = core.clean_session(self.cfg, self.store(), self.sess('codex', path, sid), dry_run=True)
        self.assertLess(abs(a['estSafe'] - dry['savedBytes']), dry['savedBytes'] * 0.15, '예상치는 실제의 ±15% 안')


class Antigravity(Base):
    def make(self):
        cid = self.ids.new()
        return cid, demo.build_antigravity_session(self.cfg.roots['antigravity'], cid, '시험', seed=5, steps=12)

    def test_safe_mode_does_nothing_deep_mode_trims_old_outputs_and_restores(self):
        cid, info = self.make()
        tp = info['transcript']
        st = self.store()
        steps_dir = os.path.join(os.path.dirname(os.path.dirname(tp)), 'steps')
        snap = dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in info['step_sizes'])
        r = core.clean_session(self.cfg, st, self.sess('antigravity', tp, cid))
        self.assertTrue(r.get('nothing'))
        dry = core.clean_session(self.cfg, st, self.sess('antigravity', tp, cid), deep=True, dry_run=True)
        self.assertEqual(snap, dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in snap))
        r = core.clean_session(self.cfg, st, self.sess('antigravity', tp, cid), deep=True)
        self.assertEqual(r['savedBytes'], dry['savedBytes'])
        for i, size in info['step_sizes'].items():
            p = os.path.join(steps_dir, str(i), 'output.txt')
            if i > 9 or size <= core.ANTI_MIN_BYTES:
                self.assertEqual(sha(p), snap[i], '최근 3개와 작은 파일은 그대로')
            else:
                self.assertLess(os.path.getsize(p), 1300)
                open(p, 'rb').read().decode('utf-8')          # 한글이 반 토막 나지 않았는지
        out = core.restore_session(self.cfg, st, core.make_key('antigravity', tp))
        self.assertTrue(out['ok'], out)
        self.assertEqual(snap, dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in snap))


    def cleaned(self):
        cid, info = self.make()
        tp = info['transcript']
        st = self.store()
        steps_dir = os.path.join(os.path.dirname(os.path.dirname(tp)), 'steps')
        snap = dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in info['step_sizes'])
        core.clean_session(self.cfg, st, self.sess('antigravity', tp, cid), deep=True)
        after = dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in info['step_sizes'])
        return tp, st, steps_dir, snap, after, core.make_key('antigravity', tp)

    def test_tampered_ledger_never_deletes_outside_the_backup_folder(self):
        tp, st, steps_dir, snap, after, key = self.cleaned()
        victim = os.path.join(self.root, 'precious')
        os.makedirs(victim)
        with open(os.path.join(victim, 'keep.txt'), 'w') as f:
            f.write('지우면 안 됨')
        st.data['backups'][key]['entries'][-1]['backupFile'] = victim
        st.save()
        out = core.restore_session(self.cfg, self.store(), key, force=True)
        self.assertFalse(out['ok'])
        self.assertEqual(out['code'], 'outside')
        self.assertTrue(os.path.isfile(os.path.join(victim, 'keep.txt')), '보관 폴더 밖은 지우지 않는다')
        self.assertEqual(after, dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in snap))

    def test_conflict_writes_nothing_and_force_keeps_the_changed_file(self):
        tp, st, steps_dir, snap, after, key = self.cleaned()
        trimmed = [i for i in snap if snap[i] != after[i]]
        self.assertGreater(len(trimmed), 2)
        changed = os.path.join(steps_dir, str(trimmed[0]), 'output.txt')
        with open(changed, 'ab') as f:
            f.write('정리 뒤에 덧붙은 내용'.encode('utf-8'))
        h_changed = sha(changed)
        now = dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in snap)
        out = core.restore_session(self.cfg, st, key)
        self.assertEqual(out['code'], 'conflict')
        self.assertEqual(now, dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in snap),
                         '멈췄으면 어떤 파일도 바뀌지 않는다')
        out = core.restore_session(self.cfg, st, key, force=True)
        self.assertTrue(out['ok'] and out['forced'], out)
        self.assertEqual(snap, dict((i, sha(os.path.join(steps_dir, str(i), 'output.txt'))) for i in snap))
        self.assertEqual(st.record(key)['entries'][-1]['mode'], '되돌리기 전 모습')
        out = core.restore_session(self.cfg, st, key)            # 보관해 둔 지금 모습을 다시 꺼낸다
        self.assertTrue(out['ok'], out)
        self.assertEqual(sha(changed), h_changed)


class CodexHome(Base):
    def test_codex_home_is_respected(self):
        alt = os.path.join(self.root, 'codex-elsewhere')
        old = os.environ.get('CODEX_HOME')
        os.environ['CODEX_HOME'] = alt
        try:
            cfg = core.Config(data_dir=os.path.join(self.root, 'data2'))
        finally:
            if old is None:
                os.environ.pop('CODEX_HOME', None)
            else:
                os.environ['CODEX_HOME'] = old
        self.assertEqual(core.norm_path(cfg.roots['codex']), core.norm_path(os.path.join(alt, 'sessions')))
        self.assertEqual(core.norm_path(self.cfg.roots['codex']),
                         core.norm_path(os.path.join(self.home, '.codex', 'sessions')), '시험용 home 은 그대로')


class Analysis(Base):
    def test_claude_numbers_and_preserved_segment(self):
        path, sid, facts = self.claude(final_tokens=87654)
        a = core.analyze_claude(path)
        self.assertEqual(a['activeTokens'], 87654)
        self.assertEqual(a['compactCount'], 2)
        self.assertEqual(a['boundaryIdx'], facts['boundary_line'])
        self.assertEqual(a['deadEndIdx'], facts['head_uuid_line'])
        self.assertTrue(a['preservedSegment'])
        self.assertEqual(a['title'], '시험 대화')
        self.assertEqual(a['cwd'], 'E:\\proj')
        self.assertEqual(a['lines'], facts['lines'])
        dry = core.clean_session(self.cfg, self.store(), self.sess('claude', path, sid), dry_run=True)
        self.assertLess(abs(a['estSafe'] - dry['savedBytes']), dry['savedBytes'] * 0.15)

    def test_tokens_right_after_a_summary_are_not_the_old_big_number(self):
        path, sid, _ = self.claude(final_tokens=900000, end_on_boundary=True)
        a = core.analyze_claude(path)
        self.assertEqual(a['activeTokens'], 15500)
        self.assertIn('요약 직후', a['tokensNote'])

    def test_missing_preserved_head_falls_back_to_previous_boundary(self):
        path, sid, facts = self.claude()
        lines = read_lines(path)
        b = json.loads(lines[facts['boundary_line']])
        b['compactMetadata']['preservedSegment']['headUuid'] = '00000000-0000-4000-8000-000000000000'
        lines[facts['boundary_line']] = (json.dumps(b) + '\n').encode()
        open(path, 'wb').writelines(lines)
        a = core.analyze_claude(path)
        self.assertLess(a['deadEndIdx'], facts['head_uuid_line'])
        self.assertGreater(a['deadEndIdx'], 0)

    def test_scanner_finds_everything_and_reuses_cache(self):
        demo.build_demo_home(self.home)
        st = self.store()
        sc = core.Scanner(self.cfg, st)
        sc.start()
        sc.wait(120)
        snap = sc.snapshot()
        self.assertEqual(snap['totals']['claude']['count'], 8)
        self.assertEqual(snap['totals']['codex']['count'], 4)
        self.assertEqual(snap['totals']['antigravity']['count'], 3)
        self.assertEqual(len(set(s['key'] for s in snap['sessions'])), 15)
        self.assertEqual(len(set(s['sessionId'] for s in snap['sessions'])), 14, '같은 번호의 대화가 두 폴더에 있다')
        by = dict((s['title'], s) for s in snap['sessions'])
        self.assertTrue(by['쇼핑몰 홈페이지 개편']['canCompact'])
        self.assertGreaterEqual(len(by['쇼핑몰 홈페이지 개편']['activeDays']), 3, '쓴 날짜를 줄마다 적힌 시각에서 모은다')
        self.assertFalse(by['쇼핑몰 홈페이지 개편 (옮기기 전 폴더)']['canCompact'], '옛 폴더에 남은 사본은 대신 요약하지 않는다')
        self.assertFalse(by['트리코어 전략 점검']['canCompact'], 'Codex 는 대신 요약하지 않는다')
        self.assertTrue(by['트리코어 전략 점검']['activeDays'])
        titles = [s['title'] for s in snap['sessions']]
        self.assertIn('트리코어 전략 점검', titles)
        self.assertIn('쇼핑몰 홈페이지 개편', titles)
        self.assertTrue(any(s['isLive'] for s in snap['sessions']))
        calls = []
        orig = dict(core.ANALYZERS)
        try:
            for k in orig:
                core.ANALYZERS[k] = (lambda f: (lambda p, t=None: (calls.append(p), f(p, t))[1]))(orig[k])
            sc2 = core.Scanner(self.cfg, st)
            sc2.start()
            sc2.wait(120)
            self.assertEqual(calls, [], '바뀌지 않은 파일은 다시 읽지 않는다')
            self.assertEqual(len(sc2.snapshot()['sessions']), 15)
        finally:
            core.ANALYZERS.update(orig)


class Http(Base):
    def setUp(self):
        Base.setUp(self)
        demo.build_demo_home(self.home)
        self.httpd, self.app = server.make_server(self.cfg, port=18790, idle_minutes=0, tries=50)
        self.port = self.app.port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.app.scanner.start()
        self.app.scanner.wait(120)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        Base.tearDown(self)

    def req(self, method, path, body=None, headers=None, token=True, host=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=60)
        h = {'Host': host or '127.0.0.1:%d' % self.port}
        if token:
            h['X-Plumber-Token'] = self.app.token
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            h['Content-Type'] = 'application/json'
        h.update(headers or {})
        conn.putrequest(method, path, skip_host=True)
        for k, v in h.items():
            conn.putheader(k, v)
        if data is not None:
            conn.putheader('Content-Length', str(len(data)))
        conn.endheaders(data)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        try:
            return resp.status, json.loads(raw), resp
        except Exception:
            return resp.status, raw, resp

    def job(self, path, body):
        status, out, _ = self.req('POST', path, body)
        self.assertEqual(status, 200, out)
        for _ in range(600):
            _, j, _ = self.req('GET', '/api/job?id=' + out['job'])
            if j['state'] != 'running':
                return j
            time.sleep(0.05)
        self.fail('작업이 끝나지 않음')

    def test_page_carries_token_and_strict_headers(self):
        status, raw, resp = self.req('GET', '/', token=False)
        self.assertEqual(status, 200)
        self.assertIn(self.app.token.encode(), raw)
        self.assertNotIn(b'__PLUMBER_TOKEN__', raw)
        self.assertIn("frame-ancestors 'none'", resp.getheader('Content-Security-Policy'))
        self.assertEqual(resp.getheader('X-Frame-Options'), 'DENY')
        for needle in (b'https://', b'http://cdn', b'src="//'):
            self.assertNotIn(needle, raw.replace(b'http://127.0.0.1', b''), '화면은 바깥 주소를 하나도 부르지 않는다')

    def test_other_sites_cannot_reach_anything(self):
        evil = {'Origin': 'https://evil.example'}
        self.assertEqual(self.req('GET', '/', token=False, host='evil.example:%d' % self.port)[0], 403, 'DNS 바꿔치기')
        self.assertEqual(self.req('GET', '/', token=False, headers={'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertEqual(self.req('GET', '/api/state', token=False)[0], 403)
        self.assertEqual(self.req('GET', '/api/state', headers={'X-Plumber-Token': 'x' * 43}, token=False)[0], 403)
        self.assertEqual(self.req('GET', '/api/state', headers=evil)[0], 403)
        self.assertEqual(self.req('GET', '/api/state', host='evil.example')[0], 403)
        self.assertEqual(self.req('POST', '/api/clean', {'keys': ['x']}, headers=evil)[0], 403)
        self.assertEqual(self.req('POST', '/api/quit', {}, token=False)[0], 403)
        self.assertEqual(self.req('POST', '/api/scan', None, headers={'Content-Type': 'text/plain',
                                                                    'Content-Length': '2'})[0], 403)
        self.assertEqual(self.req('GET', '/api/state')[0], 200)

    def test_no_file_is_served_except_the_page(self):
        for p in ('/plumber_core.py', '/plumber_data/state.json', '/backups/', '/..%2f..%2fwindows/win.ini',
                  '/index.html.bak', '/favicon.ico', '/_old_v4/index.html'):
            status, raw, _ = self.req('GET', p)
            self.assertEqual(status, 404, p)
            self.assertNotIn(b'import', raw if isinstance(raw, bytes) else b'')

    def test_requests_cannot_name_paths_or_commands(self):
        status, out, _ = self.req('POST', '/api/preview', {'keys': ['../../etc/passwd', 'cl' + '0' * 18, 5, None]})
        self.assertEqual(status, 200)
        for _ in range(100):
            _, j, _ = self.req('GET', '/api/job?id=' + out['job'])
            if j['state'] != 'running':
                break
            time.sleep(0.02)
        self.assertEqual(j['result']['results'], [], '목록에 없는 열쇠는 그냥 무시된다')
        self.assertEqual(self.req('POST', '/api/open', {'key': 'x&calc&', 'mode': 'cli'})[0], 400)
        self.assertEqual(self.req('POST', '/api/open', {'key': 'cl' + '0' * 18, 'mode': 'run'})[0], 400)
        self.assertEqual(self.req('POST', '/api/restore', {'key': '..\\..\\x'})[0], 400)
        self.assertEqual(self.req('POST', '/api/delete-backups', {'keys': ['C:\\Windows']})[0], 400)
        self.assertEqual(self.req('POST', '/api/clean', {'keys': []})[0], 400)
        self.app.demo = True
        key = self.app.scanner.snapshot()['sessions'][0]['key']
        self.assertFalse(self.req('POST', '/api/open', {'key': key, 'mode': 'cli'})[1]['ok'])

    def test_full_flow_preview_clean_state_restore(self):
        _, state, _ = self.req('GET', '/api/state')
        target = max((s for s in state['sessions'] if s['platform'] == 'claude' and not s['isLive']),
                     key=lambda s: s['estSafe'])
        live = [s for s in state['sessions'] if s['isLive']][0]
        h0 = sha(target['path'])
        pre = self.job('/api/preview', {'keys': [target['key'], live['key']], 'deep': False})['result']
        self.assertEqual(sha(target['path']), h0)
        self.assertEqual(pre['skipped'], 1)
        self.assertGreater(pre['savedBytes'], 0)
        done = self.job('/api/clean', {'keys': [target['key'], live['key']], 'deep': False})['result']
        self.assertEqual(done['savedBytes'], pre['savedBytes'], '미리 보기와 실제 결과가 같아야 한다')
        _, state, _ = self.req('GET', '/api/state')
        now = [s for s in state['sessions'] if s['key'] == target['key']][0]
        self.assertEqual(now['size'], target['size'] - done['savedBytes'])
        self.assertEqual(len(now['backups']), 1)
        self.assertEqual(now['activeTokens'], target['activeTokens'], '안전 정리는 AI 가 읽는 양을 바꾸지 않는다')
        self.assertGreater(state['backupBytes'], 0)
        r = self.job('/api/restore', {'key': target['key']})['result']
        self.assertTrue(r['ok'], r)
        self.assertEqual(sha(target['path']), h0)
        _, state, _ = self.req('GET', '/api/state')
        self.assertEqual(state['backupCount'], 0)

    def test_compact_endpoint_in_demo_then_restore(self):
        self.app.demo = True                      # 둘러보기: 진짜 Claude Code 를 부르지 않는다
        _, state, _ = self.req('GET', '/api/state')
        by = dict((s['title'], s) for s in state['sessions'])
        target, copy, codex = by['쇼핑몰 홈페이지 개편'], by['쇼핑몰 홈페이지 개편 (옮기기 전 폴더)'], by['트리코어 전략 점검']
        h0, hc = sha(target['path']), sha(copy['path'])
        self.assertEqual(self.req('POST', '/api/compact', {'keys': ['../../x']})[0], 400)
        r = self.job('/api/compact', {'keys': [target['key'], copy['key'], codex['key']]})['result']
        self.assertTrue(r['ok'])
        self.assertEqual(r['skipped'], 2)
        self.assertEqual(sha(copy['path']), hc)
        ok = [x for x in r['results'] if not x['skipped']][0]
        self.assertEqual(ok['tokensBefore'], target['activeTokens'])
        self.assertLess(ok['tokensAfter'], target['activeTokens'] // 5)
        _, state, _ = self.req('GET', '/api/state')
        now = [s for s in state['sessions'] if s['key'] == target['key']][0]
        self.assertEqual(now['compactCount'], target['compactCount'] + 1)
        self.assertEqual(now['activeTokens'], ok['tokensAfter'])
        self.assertEqual(now['mtime'], target['mtime'], '마지막 사용 시각은 그대로')
        self.assertEqual(now['backups'][-1]['mode'], '요약(/compact)')
        r = self.job('/api/restore', {'key': target['key']})['result']
        self.assertTrue(r['ok'], r)
        self.assertEqual(sha(target['path']), h0)

    def test_delete_backups_endpoint(self):
        _, state, _ = self.req('GET', '/api/state')
        target = [s for s in state['sessions'] if s['platform'] == 'codex' and s['estSafe'] > 0][0]
        self.job('/api/clean', {'keys': [target['key']], 'deep': False})
        status, out, _ = self.req('POST', '/api/delete-backups', {'keys': [target['key']]})
        self.assertTrue(out['ok'] and out['freedBytes'] > 0)
        self.assertEqual(self.req('GET', '/api/state')[1]['backupCount'], 0)
        left = [f for _, _, fs in os.walk(self.cfg.backup_dir) for f in fs]
        self.assertEqual(left, [])


class Compact(Base):
    """요약(/compact) 대신 시키기. 진짜 Claude Code 대신 같은 모양의 줄을 덧붙이는 가짜 실행기를 쓴다."""

    def make(self, proj_suffix='', **kw):
        cwd = os.path.join(self.root, 'work', 'site')
        os.makedirs(cwd, exist_ok=True)
        sid = self.ids.new()
        path = os.path.join(self.cfg.roots['claude'], core.claude_project_dir(cwd) + proj_suffix, sid + '.jsonl')
        args = dict(rounds=30, out_chars=8000, compactions=(12,), final_tokens=180000)
        args.update(kw)
        demo.build_claude_session(path, sid, '시험 대화', cwd, seed=31, **args)
        s = self.sess('claude', path, sid)
        s.update(project=cwd, activeTokens=core.analyze_claude(path)['activeTokens'])
        return path, s

    def test_compact_appends_summary_keeps_backup_and_restores_exactly(self):
        path, s = self.make()
        st, h0, m0 = self.store(), sha(path), os.path.getmtime(path)
        size0 = os.path.getsize(path)
        r = core.compact_session(self.cfg, st, s, 'x', demo.fake_compact_runner)
        self.assertFalse(r['skipped'], r)
        self.assertEqual(r['tokensBefore'], 180000)
        self.assertEqual(r['tokensAfter'], core.analyze_claude(path)['activeTokens'])
        self.assertLess(r['tokensAfter'], 20000)
        with open(path, 'rb') as f:
            self.assertEqual(hashlib.sha256(f.read(size0)).hexdigest(), h0, '원래 내용은 그대로이고 뒤에 덧붙기만 한다')
        self.assertEqual(os.path.getmtime(path), m0)
        self.assertEqual(st.record(s['key'])['entries'][-1]['mode'], '요약(/compact)')
        again = core.compact_session(self.cfg, st, s, 'x', demo.fake_compact_runner)
        self.assertEqual(again['code'], 'light', '방금 요약한 대화는 다시 요약하지 않는다')
        self.assertTrue(core.restore_session(self.cfg, st, s['key'])['ok'])
        self.assertEqual(sha(path), h0)
        self.assertEqual(st.total_bytes(), 0)

    def test_failed_compact_leaves_the_conversation_exactly_as_it_was(self):
        path, s = self.make()
        st, h0 = self.store(), sha(path)

        def crashes(exe, sess, timeout):
            with open(sess['path'], 'ab') as f:
                f.write(b'{"type":"session-owner"}\n')        # 뭔가 덧붙이다가 실패한 경우
            return {'ok': False, 'msg': '로그인이 풀렸습니다'}

        def lies(exe, sess, timeout):
            with open(sess['path'], 'ab') as f:
                f.write(b'{"type":"session-owner"}\n')
            return {'ok': True, 'msg': ''}                      # 성공이라는데 요약 표시가 없다

        def rewrites(exe, sess, timeout):
            with open(sess['path'], 'r+b') as f:                # 앞부분을 고쳐 쓴 경우
                f.write(b'X')
            return demo.fake_compact_runner(exe, sess, timeout)

        def explodes(exe, sess, timeout):
            raise RuntimeError('boom')

        for runner in (crashes, lies, rewrites, explodes):
            r = core.compact_session(self.cfg, st, s, 'x', runner)
            self.assertEqual(r['code'], 'failed', runner.__name__)
            self.assertEqual(sha(path), h0, runner.__name__)
            rec = st.record(s['key'])
            if runner is explodes:                               # 파일을 건드리지 않았으면 남길 것도 없다
                self.assertIsNone(rec)
            else:                                                # 바뀐 모습은 '요약 실패 때 모습'으로만 남는다
                self.assertEqual([e['mode'] for e in rec['entries']], ['요약 실패 때 모습'], runner.__name__)
                core.delete_backups(self.cfg, st, s['key'])
        self.assertIn('로그인이 풀렸습니다', core.compact_session(self.cfg, st, s, 'x', crashes)['reason'])
        core.delete_backups(self.cfg, st, s['key'])
        self.assertEqual([f for _, _, fs in os.walk(self.cfg.backup_dir) for f in fs], [])

    def test_words_typed_while_compact_fails_are_kept(self):
        path, s = self.make()
        st, h0 = self.store(), sha(path)
        said = '요약하는 동안 새로 한 말'

        def user_types_then_fails(exe, sess, timeout):
            with open(sess['path'], 'ab') as f:
                f.write(demo.cl_user(self.ids, None, said, sess['sessionId'], sess['project'])[1])
            return {'ok': False, 'msg': '시간 초과'}

        r = core.compact_session(self.cfg, st, s, 'x', user_types_then_fails)
        self.assertEqual(r['code'], 'failed')
        self.assertEqual(sha(path), h0, '대화 파일은 요약 전 모습')
        self.assertIn('요약 실패 때 모습', r['reason'])
        old = time.time() - 86400
        os.utime(path, (old, old))
        out = core.restore_session(self.cfg, st, s['key'])
        self.assertTrue(out['ok'], out)
        self.assertIn(said, ''.join(t or '' for t in texts_of(read_lines(path))), '새로 한 말은 되찾을 수 있다')

    def test_conversations_it_must_not_compact(self):
        st = self.store()
        called = []

        def runner(exe, sess, timeout):
            called.append(sess['path'])
            return demo.fake_compact_runner(exe, sess, timeout)

        path, s = self.make(proj_suffix='-old')                 # 옛 폴더에 남은 사본
        self.assertEqual(core.compact_session(self.cfg, st, s, 'x', runner)['code'], 'unsupported')
        path, s = self.make()
        gone = dict(s, project=os.path.join(self.root, 'no-such-folder'))
        self.assertEqual(core.compact_session(self.cfg, st, gone, 'x', runner)['code'], 'unsupported')
        self.assertEqual(core.compact_session(self.cfg, st, s, None, runner)['code'], 'noexe')
        os.utime(path, None)                                     # 방금 쓰인 대화
        self.assertEqual(core.compact_session(self.cfg, st, s, 'x', runner)['code'], 'live')
        path, s = self.make(final_tokens=9000)                   # 이미 가벼운 대화
        self.assertEqual(core.compact_session(self.cfg, st, s, 'x', runner)['code'], 'light')
        cpath, csid, _ = self.codex()
        self.assertEqual(core.compact_session(self.cfg, st, self.sess('codex', cpath, csid), 'x', runner)['code'], 'unsupported')
        self.assertEqual(called, [])

    def test_undo_after_more_turns_stops_unless_forced(self):
        path, s = self.make()
        st, h0 = self.store(), sha(path)
        self.assertFalse(core.compact_session(self.cfg, st, s, 'x', demo.fake_compact_runner)['skipped'])
        m = os.path.getmtime(path)
        with open(path, 'ab') as f:                              # 요약 뒤에 이어 쓴 대화
            f.write(demo.cl_user(self.ids, None, '요약 뒤에 이어 한 말', s['sessionId'], s['project'])[1])
        os.utime(path, (m, m))
        h1 = sha(path)
        r = core.restore_session(self.cfg, st, s['key'])
        self.assertEqual(r.get('code'), 'conflict')
        self.assertEqual(sha(path), h1)
        r = core.restore_session(self.cfg, st, s['key'], force=True)
        self.assertTrue(r['ok'] and r['forced'], r)
        self.assertEqual(sha(path), h0, '요약 전 원본만 돌아온다 (이어 쓴 줄을 원본 뒤에 붙이지 않는다)')
        self.assertTrue(core.restore_session(self.cfg, st, s['key'], force=True)['ok'])
        self.assertEqual(sha(path), h1, '되돌리기 전 모습도 다시 꺼낼 수 있다')

    def test_project_folder_name_matches_claude_code(self):
        self.assertEqual(core.claude_project_dir(self.root).lower(),
                         ''.join(c if c.isascii() and c.isalnum() else '-' for c in os.path.realpath(self.root)).lower())
        cwd = os.path.join(self.root, '한글 폴더', 'a.b_c')
        os.makedirs(cwd)
        self.assertTrue(core.claude_project_dir(cwd).endswith('------a-b-c'))


if __name__ == '__main__':
    import warnings
    warnings.simplefilter('ignore', ResourceWarning)
    unittest.main(verbosity=2, warnings='ignore')
