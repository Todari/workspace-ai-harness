#!/usr/bin/env python3
"""하네스 자가 진단. 사용: python3 doctor.py

등록 스크립트·매니페스트·실제 설정 사이의 드리프트를 한 번에 잡는다.
문제가 하나라도 있으면 exit 1.
"""
import json
import os
import subprocess
import sys
import time

try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None

import harness_lib as lib
import hooks_manifest as manifest
import register_orchestration
import repo_map
import repos
import sync_context

CLAUDE_SETTINGS = os.path.expanduser("~/.claude/settings.json")
CODEX_CONFIG = os.path.join(sync_context.CODEX_HOME, "config.toml")
PROBLEM = "✗"
OK = "✓"
WARN = "△"


class Report:
    def __init__(self):
        self.problems = 0

    def ok(self, msg):
        print("  %s %s" % (OK, msg))

    def warn(self, msg):
        print("  %s %s" % (WARN, msg))

    def bad(self, msg):
        self.problems += 1
        print("  %s %s" % (PROBLEM, msg))


def check_python(r):
    print("[python]")
    version = sys.version_info
    if version < (3, 8):
        r.bad("python3 %d.%d — 3.8 이상 필요" % version[:2])
    else:
        r.ok("python3 %d.%d (%s)" % (version[0], version[1], sys.executable))


def check_claude(r):
    print("[claude hooks] %s" % CLAUDE_SETTINGS)
    try:
        with open(CLAUDE_SETTINGS, encoding="utf-8") as f:
            hooks = json.load(f).get("hooks", {})
    except (OSError, ValueError) as exc:
        r.bad("settings.json 읽기 실패: %s" % exc)
        return
    registered = {}
    for event, entries in hooks.items():
        for entry in entries:
            for handler in entry.get("hooks", []):
                command = handler.get("command", "")
                if manifest.is_owned_command(command):
                    registered[(event, command, entry.get("matcher"))] = True
    expected = set()
    for spec in manifest.claude_hooks():
        key = (spec["event"], manifest.claude_command(spec["script"]), spec.get("claude_matcher"))
        expected.add(key)
        if key in registered:
            r.ok("%s %s" % (spec["event"], spec["script"]))
        else:
            r.bad("%s %s 미등록 — python3 register_hooks.py" % (spec["event"], spec["script"]))
    for key in registered:
        if key not in expected:
            r.bad("낡은 등록 %s %s — python3 register_hooks.py 로 정리" % (key[0], os.path.basename(key[1])))


def codex_commands(entries, matcher):
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("matcher") != matcher:
            continue
        handlers = entry.get("hooks")
        if isinstance(handlers, list):
            for handler in handlers:
                if isinstance(handler, dict) and handler.get("type") == "command":
                    command = handler.get("command")
                    if isinstance(command, str):
                        yield command


def check_codex(r):
    print("[codex hooks] %s" % CODEX_CONFIG)
    try:
        with open(CODEX_CONFIG, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        r.warn("config.toml 없음 — Codex 미사용이면 정상")
        return
    if "# BEGIN workspace-harness" not in text:
        r.bad("관리 블록 없음 — python3 register_codex.py")
        return
    if tomllib is None:
        r.bad("Codex 훅 진단에는 Python 3.11 이상 또는 tomli가 필요합니다.")
        return
    try:
        hooks = tomllib.loads(text).get("hooks", {})
    except ValueError:
        r.bad("config.toml의 TOML 구문을 확인하세요.")
        return
    if not isinstance(hooks, dict):
        r.bad("config.toml의 [hooks] 테이블을 확인하세요.")
        return
    for spec in manifest.codex_hooks():
        event = spec["event"]
        commands = set(codex_commands(hooks.get(event), spec.get("codex_matcher")))
        command = manifest.codex_command(spec["script"])
        if command in commands:
            r.ok("%s %s (rev 일치)" % (event, spec["script"]))
        else:
            prefix = command.partition("--harness-rev=")[0]
            if any(candidate.startswith(prefix) for candidate in commands):
                r.bad("%s %s rev 불일치 — python3 register_codex.py 후 Codex에서 재승인" % (
                    event, spec["script"]))
            else:
                r.bad("%s %s 미등록 또는 matcher 불일치 — python3 register_codex.py" % (event, spec["script"]))
    if not sync_context.is_synced(sync_context.CODEX_GLOBAL):
        r.bad("~/.codex/AGENTS.md 가 원본과 다름 — python3 sync_context.py")
    else:
        r.ok("~/.codex/AGENTS.md 동기화됨")


def check_sync(r):
    print("[instruction sync] source=%s" % sync_context.SOURCE)
    try:
        content = sync_context.rendered_source()
    except OSError as exc:
        r.bad("원본 읽기 실패: %s" % exc)
        return
    for target in sync_context.TARGETS:
        if sync_context.is_synced(target, content):
            r.ok(target)
        else:
            r.bad("%s 어긋남 — python3 sync_context.py" % target)


def check_assets(r):
    print("[Claude command assets] %s" % register_orchestration.TARGET_ROOT)
    for source, target in register_orchestration.asset_paths():
        if register_orchestration.is_synced(source, target):
            r.ok("Claude asset %s" % os.path.relpath(target, register_orchestration.TARGET_ROOT))
        else:
            r.bad("Claude asset 어긋남: %s — python3 register_orchestration.py" % target)


def check_hooks_run(r):
    """각 훅을 빈 입력으로 실행해 fail-open(exit 0, 출력 없음)을 확인한다."""
    print("[hook smoke]")
    for script in sorted({spec["script"] for spec in manifest.HOOKS}):
        try:
            proc = subprocess.run([sys.executable, manifest.script_path(script)],
                                  input="{}", capture_output=True, text=True, timeout=15)
        except (subprocess.SubprocessError, OSError) as exc:
            r.bad("%s 실행 실패: %s" % (script, exc))
            continue
        if proc.returncode != 0 or proc.stdout.strip():
            r.bad("%s exit=%d stdout=%r" % (script, proc.returncode, proc.stdout[:80]))
        else:
            r.ok(script)


def check_context(r):
    print("[repo registry & context] %s" % repos.REGISTRY)
    registry = repos.load()
    reported_worktrees = set()
    if not registry:
        r.warn("repos.json 없음 — 레포 표·볼트 매핑 비활성")
    for repo in registry:
        root = repos.abs_path(repo)
        if not os.path.isdir(root):
            r.bad("%s 경로 없음: %s" % (repo["name"], repo["path"]))
            continue
        listing = repos.git(root, "worktree", "list", "--porcelain", "-z")
        for entry in listing.split("\0\0"):
            fields = entry.split("\0")
            if fields[0].startswith("worktree ") and any(
                    field.partition(" ")[0] == "prunable" for field in fields[1:]):
                path = fields[0][len("worktree "):]
                if path not in reported_worktrees:
                    r.warn("Git 워크트리 정리 후보: %s" % path)
                    reported_worktrees.add(path)
        doc = repo_map.deep_context_path(root)
        if os.path.exists(doc):
            warning = repo_map.staleness_warning(root, doc)
            if warning:
                r.warn("%s 심층 문서 노후: %s" % (repo["name"], warning.split(" — ")[0].lstrip("⚠️ ")))
        note = repo.get("vault_note")
        if note and not os.path.exists(os.path.join(lib.VAULT_ROOT, note)):
            r.warn("%s 볼트 노트 없음: %s" % (repo["name"], note))
    unregistered = [row for row in repos.active(30) if not row["registered"]]
    for row in unregistered[:8]:
        r.warn("최근 30일 활동 %d커밋인데 미등록: %s" % (row["commits"], row["path"]))
    if registry and not unregistered:
        r.ok("활동 중인 레포는 모두 등록됨")


def check_logs(r):
    print("[logs]")
    cutoff = time.time() - 7 * 86400
    recent = 0
    try:
        with open(lib.LOG_PATH, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    ts = time.mktime(time.strptime(line[:19], "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    continue
                if ts >= cutoff and "fail-open" in line:
                    recent += 1
    except OSError:
        pass
    if recent:
        r.warn("최근 7일 fail-open %d회 — tail %s" % (recent, lib.LOG_PATH))
    else:
        r.ok("최근 7일 fail-open 없음")


def check_repo(r):
    """하네스 자체의 미커밋·미푸시 변경. 2026-09-17~10-22에 푸시가 5주 밀린 것을 아무도 보지 못했다."""
    print("[harness repo] %s" % manifest.HARNESS)

    def git(*args):
        proc = subprocess.run(["git", "-C", manifest.HARNESS, *args],
                              capture_output=True, text=True, timeout=15)
        return proc.stdout.strip() if proc.returncode == 0 else None

    try:
        dirty = git("status", "--porcelain")
        ahead = git("rev-list", "--count", "@{u}..HEAD")
    except (OSError, subprocess.SubprocessError):
        dirty = ahead = None
    if dirty is None or ahead is None:
        r.warn("git 상태를 확인할 수 없음")
        return
    if dirty:
        r.warn("미커밋 변경 %d개 파일" % len(dirty.splitlines()))
    if ahead != "0":
        r.warn("미푸시 커밋 %s개 — git push" % ahead)
    if not dirty and ahead == "0":
        r.ok("커밋·푸시 모두 반영")


def main():
    r = Report()
    check_python(r)
    check_claude(r)
    check_codex(r)
    check_sync(r)
    check_assets(r)
    check_hooks_run(r)
    check_context(r)
    check_logs(r)
    check_repo(r)
    print("문제 %d개" % r.problems)
    return 1 if r.problems else 0


if __name__ == "__main__":
    sys.exit(main())
