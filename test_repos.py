import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import doctor
import harness_lib as lib
import obsidian_bridge
import repo_map
import repos
import session_handoff
import verify_gate

SAMPLE = [
    {"name": "todari", "path": "projects/todari", "rule": "main 직접 푸시 가능",
     "vault_note": "프로젝트/todari.md"},
    {"name": "포크레터", "path": "linkive/forcletter", "rule": "dev 통합",
     "vault_note": "포크레터/포크레터.md"},
    {"name": "이정표", "path": "projects/basetie", "aliases": ["jeongpyo"],
     "vault_note": "이정표/이정표.md"},
    {"name": "jujinmo", "path": "projects/jujinmo"},
]


class RegistryTest(unittest.TestCase):
    def test_herdr_worktrees_share_context_and_keep_checkout_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            main = ws / "linkive" / "forcletter"
            main.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(main)], check=True)
            subprocess.run(["git", "-C", str(main), "-c", "user.name=test", "-c", "user.email=t@t",
                            "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
            trees = [ws / ".worktrees" / "forcletter" / slug for slug in ("branch", "other")]
            config = dict(SAMPLE[1], verify=["make check"])
            with mock.patch.object(lib, "WORKSPACE_ROOT", str(ws)), \
                    mock.patch.object(repos, "load", return_value=[config]):
                for checkout in trees:
                    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "--detach",
                                    str(checkout)], check=True)
                    (checkout / "src").mkdir()
                    base = obsidian_bridge.repo_basename(str(checkout / "src"))
                    self.assertEqual(obsidian_bridge.note_path_for(base), config["vault_note"])
                    self.assertEqual(repo_map.deep_context_path(checkout), repo_map.deep_context_path(main))
                    self.assertEqual(verify_gate.suggest_verify_commands(checkout), ["make check"])
                    self.assertIn("make check", repo_map.verify_lines(checkout, {})[0])
                    self.assertEqual(verify_gate.repo_root_of(checkout / "src"), str(checkout))
                left, right = map(str, trees)
                self.assertNotEqual(repo_map.cache_path(left), repo_map.cache_path(right))
                self.assertNotEqual(session_handoff.key_for(left), session_handoff.key_for(right))

    def test_load_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "repos.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"repos": SAMPLE + [{"name": "broken"}]}, f)
            loaded = repos.load(path)
        self.assertEqual([r["name"] for r in loaded], ["todari", "포크레터", "이정표", "jujinmo"])

    def test_doctor_reports_only_prunable_worktrees_once(self):
        with tempfile.TemporaryDirectory() as root:
            config = {"name": "fixture", "path": root}
            listing = ("worktree live\0branch refs/heads/prunable\0\0"
                       "worktree parked\0locked prunable\0\0"
                       "worktree gone path\0prunable gitdir file points to non-existent location\0\0")
            report = mock.Mock()
            with mock.patch.object(repos, "load", return_value=[config, config]), \
                    mock.patch.object(repos, "git", return_value=listing), \
                    mock.patch.object(repos, "active", return_value=[]), mock.patch("builtins.print"):
                doctor.check_context(report)
            report.warn.assert_called_once_with("Git 워크트리 정리 후보: gone path")

    def test_missing_file_is_empty(self):
        self.assertEqual(repos.load("/nonexistent/repos.json"), [])

    def test_vault_note_direct_alias_and_worktree(self):
        self.assertEqual(repos.vault_note_for("todari", SAMPLE), "프로젝트/todari.md")
        self.assertEqual(repos.vault_note_for("jeongpyo", SAMPLE), "이정표/이정표.md")
        self.assertEqual(repos.vault_note_for("forcletter-seo", SAMPLE), "포크레터/포크레터.md")
        self.assertEqual(repos.vault_note_for("unknown", SAMPLE), "")
        self.assertEqual(repos.vault_note_for("jujinmo", SAMPLE), "")

    def test_markdown_table_lists_only_repos_with_rules(self):
        table = repos.markdown_table(SAMPLE)
        self.assertIn("| todari | `projects/todari` | main 직접 푸시 가능 |", table)
        self.assertIn("포크레터", table)
        self.assertNotIn("jujinmo", table)
        self.assertEqual(repos.markdown_table([]), "")


class ActiveTest(unittest.TestCase):
    def test_active_counts_recent_commits_and_marks_unregistered(self):
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.realpath(d)
            repo = os.path.join(ws, "projects", "fresh")
            os.makedirs(repo)
            subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
            subprocess.run(["git", "-C", repo, "-c", "user.email=t@t", "-c", "user.name=t",
                            "commit", "--allow-empty", "-q", "-m", "c"], check=True)
            os.makedirs(os.path.join(ws, "projects", "plain"))
            orig_ws, orig_reg = lib.WORKSPACE_ROOT, repos.REGISTRY
            lib.WORKSPACE_ROOT, repos.REGISTRY = ws, "/nonexistent/repos.json"
            try:
                rows = repos.active(7)
            finally:
                lib.WORKSPACE_ROOT, repos.REGISTRY = orig_ws, orig_reg
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["path"], "projects/fresh")
        self.assertEqual(rows[0]["commits"], 1)
        self.assertFalse(rows[0]["registered"])

    def test_worktree_of_same_repo_is_counted_once(self):
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.realpath(d)
            repo = os.path.join(ws, "linkive", "main-repo")
            os.makedirs(repo)
            subprocess.run(["git", "-C", repo, "init", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", repo, "-c", "user.email=t@t", "-c", "user.name=t",
                            "commit", "--allow-empty", "-q", "-m", "c"], check=True)
            derived = os.path.join(ws, "linkive", "main-repo-feat")
            detached = os.path.join(ws, "elsewhere with spaces")
            subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", "feat", derived], check=True)
            subprocess.run(["git", "-C", derived, "-c", "user.email=t@t", "-c", "user.name=t",
                            "commit", "--allow-empty", "-q", "-m", "worktree only"], check=True)
            subprocess.run(["git", "-C", derived, "worktree", "add", "-q", "--detach", detached], check=True)
            subprocess.run(["git", "-C", detached, "-c", "user.email=t@t", "-c", "user.name=t",
                            "commit", "--allow-empty", "-q", "-m", "detached only"], check=True)
            orig_ws, orig_reg = lib.WORKSPACE_ROOT, repos.REGISTRY
            lib.WORKSPACE_ROOT, repos.REGISTRY = ws, "/nonexistent/repos.json"
            try:
                rows = repos.active(7, include_log=True)
            finally:
                lib.WORKSPACE_ROOT, repos.REGISTRY = orig_ws, orig_reg
        self.assertEqual([row["path"] for row in rows], ["linkive/main-repo"])
        self.assertEqual(rows[0]["commits"], 3)
        entries = [line.split("\t", 1) for line in rows[0]["log"]]
        self.assertEqual(len({sha for sha, _ in entries}), 3)
        self.assertEqual({subject for _, subject in entries}, {"c", "worktree only", "detached only"})


if __name__ == "__main__":
    unittest.main()
