import io
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import harness_lib as lib
import handoff_extract
import session_handoff as sh

CWD = os.path.join(lib.WORKSPACE_ROOT, "projects", "todari")


def _transcript(total):
    f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    f.write(json.dumps({"type": "assistant", "message": {"usage": {
        "input_tokens": total, "cache_read_input_tokens": 0}}}) + "\n")
    f.close()
    return f.name


class Handoff(unittest.TestCase):
    def test_registered_revision_argument_uses_hook_mode(self):
        with mock.patch("sys.argv", ["session_handoff.py", "--harness-rev=fixture"]), \
                mock.patch.object(sh.lib, "read_hook_input", return_value={}), \
                mock.patch.object(sh, "hook_main") as hook, \
                mock.patch.object(sh, "cli_main") as cli:
            sh.main()
        hook.assert_called_once_with({})
        cli.assert_not_called()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.tmp = directory.name
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.object(sh, "HANDOFF_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        event_patch = mock.patch.object(lib, "event", lambda *a, **k: None)
        event_patch.start()
        self.addCleanup(event_patch.stop)

    def test_stop_blocks_once_when_context_is_huge(self):
        path = _transcript(600_000)
        data = {"hook_event_name": "Stop", "cwd": CWD, "session_id": "s1", "transcript_path": path}
        first = sh.handle(data)
        self.assertEqual(first["decision"], "block")
        self.assertIn("session_handoff.py write", first["reason"])
        self.assertIn("--session s1", first["reason"])
        self.assertIsNone(sh.handle(data))  # 같은 세션은 다시 막지 않는다
        self.assertIsNone(sh.handle(dict(data, stop_hook_active=True, session_id="s2")))

    def test_stop_is_quiet_below_threshold_or_after_note(self):
        path = _transcript(100_000)
        data = {"hook_event_name": "Stop", "cwd": CWD, "session_id": "s1", "transcript_path": path}
        self.assertIsNone(sh.handle(data))
        sh.write(CWD, "## 목표\nx", session_id="s3")
        big = dict(data, session_id="s3", transcript_path=_transcript(700_000))
        self.assertIsNone(sh.handle(big))

    def test_session_start_injects_once_per_new_session(self):
        sh.write(CWD, "## 목표\n인계 테스트", session_id="old")
        start = {"hook_event_name": "SessionStart", "cwd": CWD, "session_id": "new", "source": "startup"}
        text = sh.handle(start)
        self.assertIn("인계 테스트", text)
        self.assertIn("session_handoff.py done", text)
        self.assertIsNone(sh.handle(start))  # 같은 세션 재주입 없음
        self.assertIsNone(sh.handle(dict(start, session_id="new2", source="compact")))
        self.assertIn("인계 테스트", sh.handle(dict(start, session_id="new2")))
        self.assertIsNone(sh.handle(dict(start, session_id="old")))  # 작성자 세션

    def test_done_and_ttl(self):
        path = sh.write(CWD, "## 목표\nx", session_id="old")
        with mock.patch.object(sh.time, "time", return_value=sh.time.time() + sh.HANDOFF_TTL_SECONDS + 10):
            self.assertEqual(sh.load(CWD), (None, {}))
        self.assertTrue(sh.done(CWD, Path(path).stem))
        self.assertFalse(sh.done(CWD, Path(path).stem))

    def test_preview_selects_only_latest_note_in_focused_checkout(self):
        base = Path(self.tmp).resolve()
        repo, linked = base / "main", base / "연결 체크아웃"
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=test", "-c", "user.email=test@local",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "initial", "--allow-empty"], check=True)
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "--detach", linked], check=True)
        sub = linked / "apps" / "api"
        sub.mkdir(parents=True)
        nested = linked / "nested"
        subprocess.run(["git", "init", "-q", nested], check=True)
        with mock.patch.object(lib, "WORKSPACE_ROOT", str(base)):
            for folder in (repo, linked, sub, nested, base):
                sh.write(str(folder), folder.name)
            self.assertEqual(sh.preview(linked)["cwd"], str(sub))
            self.assertEqual(sh.preview(sub.parent)["body"].strip(), sub.name)
            self.assertEqual(sh.preview(repo)["cwd"], str(repo))
            self.assertEqual(sh.preview(base)["cwd"], str(base))
            self.assertEqual(sh.load(str(sub))[1]["consumed_by"], [])
            with mock.patch.object(sh.time, "time", return_value=sh.time.time() + sh.HANDOFF_TTL_SECONDS + 1):
                self.assertIsNone(sh.preview(linked))

    def test_move_primary_work_to_another_checkout(self):
        start = str(Path(self.tmp).resolve())
        target = os.path.join(start, "linked checkout")
        os.mkdir(target)
        Path(target, ".git").write_text("gitdir: fixture")
        data = {"cwd": start, "thread_id": "moving"}
        transcript = Path(start, "fixture.jsonl")
        transcript.write_text(json.dumps({"type": "user", "message": {"content": "작업 계속"}}))
        with mock.patch.object(lib, "WORKSPACE_ROOT", start), \
                mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "moving", "CLAUDE_CODE_SESSION_ID": ""}), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            sh.cli_main(["target", target])
            with mock.patch.object(handoff_extract, "git_status", return_value=[]) as status:
                sh.handle(dict(data, hook_event_name="PreCompact", transcript_path=str(transcript)))
            status.assert_called_once_with(target)
            self.assertIn("작업 계속", sh.load(target)[0])
            self.assertIsNone(sh.load(start)[0])
            with mock.patch.object(sh, "stop_reason", return_value=("codex", 200000, "fixture")):
                self.assertIn(target, sh.handle(dict(data, hook_event_name="Stop"))["reason"])
            with mock.patch("sys.stdin", io.StringIO("수동 인계")):
                sh.cli_main(["write", "--client", "codex"])
            other = {"thread_id": "other", "hook_event_name": "SessionStart"}
            self.assertIsNone(sh.handle(dict(other, cwd=start)))
            self.assertIn("수동 인계", sh.handle(dict(other, cwd=target)))
            with mock.patch("sys.stdin", io.StringIO("원래 경로")):
                sh.cli_main(["write", "--cwd", start])
            self.assertEqual(sh.load(start)[0].strip(), "원래 경로")
            with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
                sh.cli_main(["target", str(Path(start).parent)])
            self.assertEqual(sh.handoff_cwd("moving", start), target)
            sh.cli_main(["target", "--clear"])
            self.assertEqual(sh.handoff_cwd("moving", start), start)

    def test_concurrent_notes_and_stale_done(self):
        old_path = sh.write(CWD, "manual a", session_id="a")
        sh.write(CWD, "manual b", session_id="b")
        start = {"hook_event_name": "SessionStart", "cwd": CWD, "session_id": "b"}
        self.assertIn("manual a", sh.handle(start))
        sh.write(CWD, "updated a", session_id="a")
        self.assertFalse(sh.done(CWD, Path(old_path).stem))
        self.assertIsNone(sh.handle(start))  # same reader already received a note
        self.assertEqual(sh.load(CWD, session_id="a")[0].strip(), "updated a")
        _, b = sh.load(CWD, session_id="b")
        self.assertTrue(sh.done(CWD, b["note_id"]))
        self.assertEqual(sh.load(CWD)[0].strip(), "updated a")

    def test_legacy_note_stays_available_and_migrates_on_origin_write(self):
        base = Path(self.tmp) / sh.key_for(CWD)
        base.with_suffix(".md").write_text("legacy body")
        base.with_suffix(".json").write_text(json.dumps({
            "cwd": CWD, "session_id": "legacy", "written_at": sh.time.time(), "consumed_by": [],
        }))
        sh.write(CWD, "parallel", session_id="other")
        start = {"hook_event_name": "SessionStart", "cwd": CWD, "session_id": "other"}
        text = sh.handle(start)
        self.assertIn("legacy body", text)
        self.assertIn("--note", text)
        _, meta = sh.load(CWD, session_id="legacy")
        self.assertIn("other", meta["consumed_by"])
        sh.write(CWD, "migrated", session_id="legacy")
        self.assertFalse(sh.done(CWD, meta["note_id"]))
        self.assertEqual(sh.load(CWD, session_id="legacy")[0].strip(), "migrated")
        self.assertEqual(sh.load(CWD, session_id="other")[0].strip(), "parallel")

    def _codex_rollout(self, ctx, total):
        f = tempfile.NamedTemporaryFile("w", prefix="rollout-2026-09-17T00-00-00-abc-", suffix=".jsonl",
                                        delete=False)
        f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None}}) + "\n")
        f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": total},
            "last_token_usage": {"input_tokens": ctx - 100, "output_tokens": 100}}}}) + "\n")
        f.close()
        return f.name

    def test_codex_stop_blocks_on_context_or_cumulative_input(self):
        data = {"hook_event_name": "Stop", "cwd": CWD, "session_id": "c1",
                "transcript_path": self._codex_rollout(120_000, 1_000_000)}
        self.assertIsNone(sh.handle(data))
        big = dict(data, session_id="c2", transcript_path=self._codex_rollout(200_000, 1_000_000))
        res = sh.handle(big)
        self.assertEqual(res["decision"], "block")
        self.assertIn("--client codex", res["reason"])
        self.assertIn("직전 턴 문맥 200k", res["reason"])
        heavy = dict(data, session_id="c3", transcript_path=self._codex_rollout(100_000, 50_000_000))
        self.assertIn("누적 입력 50M", sh.handle(heavy)["reason"])

    def test_codex_transcript_lookup_by_session_id(self):
        with mock.patch.object(sh.context_watch, "CODEX_SESSIONS_DIR", self.tmp):
            d = os.path.join(self.tmp, "2026", "09", "17")
            os.makedirs(d)
            path = os.path.join(d, "rollout-2026-09-17T00-00-00-thread-xyz.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 1}, "last_token_usage": {"input_tokens": 190_000}}}}) + "\n")
            data = {"hook_event_name": "Stop", "cwd": CWD, "thread_id": "thread-xyz"}
            self.assertEqual(sh.handle(data)["decision"], "block")

    def test_precompact_writes_auto_note_but_keeps_manual(self):
        t = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        t.write(json.dumps({"type": "user", "message": {"content": "자동 노트 확인"}}) + "\n"); t.close()
        data = {"hook_event_name": "PreCompact", "cwd": CWD, "session_id": "p1", "transcript_path": t.name}
        self.assertIsNone(sh.handle(data))
        body, meta = sh.load(CWD)
        self.assertTrue(meta["auto"]); self.assertIn("자동 노트 확인", body)
        # 자동 노트만 있으면 Stop은 여전히 수동 노트를 요구한다
        stop = {"hook_event_name": "Stop", "cwd": CWD, "session_id": "p1", "transcript_path": _transcript(600_000)}
        self.assertEqual(sh.handle(stop)["decision"], "block")
        sh.write(CWD, "## 목표\n수동", session_id="p1")
        sh.handle(data)
        body, meta = sh.load(CWD)
        self.assertFalse(meta.get("auto")); self.assertIn("수동", body)
        self.assertIn("자동 생성", sh.inject_text("x", {"auto": True, "written_at": 0}))

    def test_outside_workspace_is_ignored(self):
        self.assertIsNone(sh.handle({"hook_event_name": "SessionStart", "cwd": "/tmp", "source": "startup"}))

    def test_precompact_finds_codex_rollout_without_transcript_path(self):
        path = os.path.join(self.tmp, "rollout-thread-compact.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "압축 전 요청 보존"}]}}) + "\n")
        with mock.patch.object(sh.context_watch, "find_codex_transcript", return_value=path) as lookup:
            sh.handle({"hook_event_name": "PreCompact", "cwd": CWD,
                       "thread_id": "thread-compact"})
        lookup.assert_called_once_with("thread-compact")
        body, meta = sh.load(CWD)
        self.assertIn("압축 전 요청 보존", body)
        self.assertEqual(meta["client"], "codex")
        self.assertTrue(meta["auto"])

    def test_list_json_returns_current_notes_with_body(self):
        sh.write(CWD, "## 목표\n목록 테스트", session_id="s-list")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            sh.cli_main(["list", "--json"])
        notes = json.loads(out.getvalue())
        self.assertEqual([n["cwd"] for n in notes], [os.path.realpath(CWD)])
        self.assertIn("목록 테스트", notes[0]["body"])

    def test_missing_sections(self):
        self.assertEqual(sh.missing_sections("## 목표\n## 결정\n## 진행\n## 검증 상태\n## 다음 할 일\n## 주의"), [])
        self.assertIn("주의", sh.missing_sections("## 목표"))


if __name__ == "__main__":
    unittest.main()
