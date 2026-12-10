import base64
from functools import partial
from ipaddress import ip_network
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from tools.test_harness import du_observer, runner
from tools.test_harness.runner import Progress, Store, valid_patch


LIMITS = {"sample_seconds": 300, "combat_seconds": 900, "progress_seconds": 120}


def test_completed_runs_count_successful_explorations_once(tmp_path):
    store = Store(tmp_path)
    try:
        store.add("first", 1, "BLOCKED", "GUI 실행 불가")
        store.add("first", 2, "FAILED", "탐사 중단")
        assert store.completed_runs() == 0
        store.add("first", 3, "SUCCESS", "완주와 보상 확인")
        store.add("first", 3, "SUCCESS", "기록 재처리")
        store.add("second", 1, "SUCCESS", "완주와 보상 확인")
        assert store.completed_runs() == 2
    finally:
        store.db.close()


def observe(progress, now, event, **fields):
    progress.update({"event": event, **fields}, now)


def launch(progress):
    observe(progress, 1, "fresh_ready")
    observe(progress, 2, "launch", mode="normal")


def test_reentering_room_without_objective_progress_expires():
    progress = Progress(0)
    launch(progress)
    observe(progress, 3, "room", room=[1, 13])
    observe(progress, 4, "room", room=[5, 13], objective=[0, 3])
    observe(progress, 70, "room", room=None)
    observe(progress, 121, "room", room=[5, 13], objective=[0, 3])
    assert progress.stalled(124, LIMITS) == "구역 또는 전투 목표 진행 정지"


def test_navigation_heartbeat_prevents_false_screen_timeout_but_keeps_progress_bound():
    progress = Progress(0)
    limits = {"sample_seconds": 360, "combat_seconds": 1080, "progress_seconds": 900}
    observe(progress, 720, "heartbeat")
    assert progress.stalled(720, limits) is None
    observe(progress, 899, "heartbeat")
    assert progress.stalled(899, limits) is None
    assert progress.stalled(900, limits) == "구역 또는 전투 목표 진행 정지"


def test_confirmed_navigation_recovery_resets_bounded_progress_timeout():
    progress = Progress(0)
    limits = {"sample_seconds": 360, "combat_seconds": 1080, "progress_seconds": 900}
    observe(progress, 900, "navigation_recovered", stage="3/13|第一位面|奖励")
    assert progress.last == 900
    observe(progress, 1799, "heartbeat")
    assert progress.stalled(1799, limits) is None
    assert progress.stalled(1800, limits) == "구역 또는 전투 목표 진행 정지"


def test_navigation_heartbeat_is_rate_limited_and_nonfatal(tmp_path, monkeypatch):
    monkeypatch.setenv("M7A_N150_GUI_SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(du_observer, "_last_heartbeat", -15)
    moments = iter((100, 101, 105, 116, 117))
    monkeypatch.setattr(du_observer.time, "monotonic", lambda: next(moments))
    monkeypatch.setattr(du_observer.time, "time", lambda: 1000)

    du_observer.heartbeat()
    du_observer.heartbeat()
    du_observer.heartbeat()

    rows = [line for line in (tmp_path / "progress.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert all('"event": "heartbeat"' in row for row in rows)
    monkeypatch.setattr(du_observer, "_last_heartbeat", 0)
    monkeypatch.setattr(du_observer.time, "monotonic", lambda: 200)
    monkeypatch.setattr(du_observer, "emit", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()))
    du_observer.heartbeat()


def test_navigation_recovery_observation_is_nonfatal_and_records_stage(tmp_path, monkeypatch):
    monkeypatch.setenv("M7A_N150_GUI_SESSION_DIR", str(tmp_path))
    du_observer.navigation_recovered("3/13|第一位面|奖励")
    row = (tmp_path / "progress.jsonl").read_text(encoding="utf-8")
    assert '"event": "navigation_recovered"' in row
    assert '"stage": "3/13|第一位面|奖励"' in row

    monkeypatch.setattr(du_observer, "emit", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()))
    du_observer.navigation_recovered("3/13|第一位面|奖励")


def test_extended_combat_and_actual_objective_advancement():
    progress = Progress(0)
    launch(progress)
    observe(progress, 3, "room", room=[1, 13], objective=[0, 3])
    observe(progress, 10, "combat")
    observe(progress, 400, "combat")
    assert progress.stalled(421, LIMITS) is None
    observe(progress, 430, "room", room=[1, 13], objective=[1, 3])
    observe(progress, 440, "room", room=[1, 13], objective=[0, 3])
    assert progress.objective == [1, 3]
    assert progress.last == 430


def test_success_requires_each_room_and_reward_evidence():
    progress = Progress(0)
    launch(progress)
    observe(progress, 3, "room", room=[1, 13])
    observe(progress, 4, "room", room=[3, 13])
    assert not progress.done()
    for room in range(2, 14):
        observe(progress, 6, "room", room=[room, 13])
    observe(progress, 7, "settled", frame="settled.png")
    assert not progress.done()
    observe(progress, 8, "reward_received", frame="reward_received.png")
    assert not progress.done()
    observe(progress, 9, "returned", success=True, frame="returned.png")
    assert progress.done()


def test_repair_scope_guards_evidence_and_result_processing():
    assert not valid_patch("diff --git a/tools/test_harness/runner.py b/tools/test_harness/runner.py\n+x")
    header = "diff --git a/tasks/weekly/divergent_universe.py b/tasks/weekly/divergent_universe.py\n"
    assert not valid_patch(header + '+du_observer.emit("settled")')
    assert valid_patch(header + "-search_radius = 8\n+search_radius = 10")
    test_patch = ("diff --git a/tests/test_tasks/test_divergent_stage_recovery.py "
                  "b/tests/test_tasks/test_divergent_stage_recovery.py\n+def test_regression(): pass")
    assert valid_patch(test_patch)
    assert not valid_patch(test_patch.replace("test_divergent_stage_recovery.py", "test_unrelated.py"))


def test_codex_environment_prefers_normal_msi_shell_path(tmp_path):
    executable = tmp_path / "PowerShell/7/pwsh.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    environment = runner.codex_environment([executable])

    assert environment["M7_CODEX_PWSH"] == str(executable)
    assert environment["PATH"].split(";")[0] == str(executable.parent)


@pytest.mark.parametrize(("log", "code", "category"), [
    ("CreateProcess blocked by policy", 1, "execution_environment_blocked"),
    ("You have hit your usage limit", 1, "codex_usage_limited"),
    ("agent process exited", 2, "codex_cli_failed"),
    ("", 0, "model_declined_or_unspecified"),
])
def test_codex_execution_failure_categories(log, code, category):
    assert runner.codex_failure_category(log, code) == category


def test_git_apply_recounts_inaccurate_hunk_lengths(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_text("before\nafter\n", encoding="utf-8")
    patch = tmp_path / "repair.diff"
    patch.write_text(
        "diff --git a/sample.txt b/sample.txt\n"
        "--- a/sample.txt\n"
        "+++ b/sample.txt\n"
        "@@ -2,4 +2,4 @@\n"
        "-after\n"
        "+fixed\n",
        encoding="utf-8",
    )

    runner.Harness.git_apply(patch, tmp_path, "--check")


def test_repair_source_includes_korean_navigation_context_with_line_numbers(tmp_path):
    path = tmp_path / "divergent_universe.py"
    lines = [f"line_{index}" for index in range(1801)]
    lines[500] = "def check_korean_navigation_watchdog(self):"
    lines[900] = "def process_event_stage(self):"
    path.write_text("\n".join(lines), encoding="utf-8")

    excerpt = runner.repair_source(path, "화면 관측 중단", 0, room=[3, 13])

    assert "501: def check_korean_navigation_watchdog(self):" in excerpt
    assert "901: def process_event_stage(self):" in excerpt


def test_repair_source_prioritizes_door_implementations_with_line_numbers(tmp_path):
    path = tmp_path / "divergent_universe.py"
    lines = [f"line_{index}" for index in range(2200)]
    lines[1700] = "    def detect_random_door(self, threshold=0.01):"
    lines[1710] = "        detect_door_body()"
    lines[1800] = "    def open_korean_door(self, frame, stage):"
    lines[1810] = "        open_door_body()"
    lines[1950] = "    def process_random_door(self, stable_mode=False):"
    lines[1960] = "        process_door_body()"
    path.write_text("\n".join(lines), encoding="utf-8")

    excerpt = runner.repair_source(path, "구역 또는 전투 목표 진행 정지", 4, room=[3, 13])

    assert "1701:     def detect_random_door(self, threshold=0.01):" in excerpt
    assert "1711:         detect_door_body()" in excerpt
    assert "1801:     def open_korean_door(self, frame, stage):" in excerpt
    assert "1811:         open_door_body()" in excerpt
    assert "1951:     def process_random_door(self, stable_mode=False):" in excerpt
    assert "1961:         process_door_body()" in excerpt


def test_repair_source_includes_battle_stage_implementation(tmp_path):
    path = tmp_path / "divergent_universe.py"
    lines = [f"line_{index}" for index in range(2200)]
    lines[1750] = "    def process_battle_stage(self, *, station_override=None):"
    lines[1760] = "        battle_stage_body()"
    lines[1900] = "    def process_korean_battle_approach(self, window, turn):"
    lines[1910] = "        korean_battle_body()"
    path.write_text("\n".join(lines), encoding="utf-8")

    excerpt = runner.repair_source(path, "구역 또는 전투 목표 진행 정지", 4, room=[5, 13])

    assert "1751:     def process_battle_stage(self, *, station_override=None):" in excerpt
    assert "1761:         battle_stage_body()" in excerpt
    assert "1901:     def process_korean_battle_approach(self, window, turn):" in excerpt
    assert "1911:         korean_battle_body()" in excerpt


@pytest.mark.parametrize(("detail", "category"), [
    ("本地仓库读取命令被策略拦截", "execution_environment_blocked"),
    ("缺少 process_battle_stage 实现及调用方", "source_context_unavailable"),
    ("缺少错误截图和最终日志", "runtime_evidence_insufficient"),
    ("无法生成范围内的安全修复", "repair_scope_rejected"),
    ("NO_PATCH", "model_declined_or_unspecified"),
])
def test_no_patch_failure_categories(detail, category):
    assert runner.no_patch_category(detail) == category


def test_blocked_handoff_preserves_resume_context_and_evidence(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = tmp_path
    harness.root = tmp_path / "checkout"
    harness.run = "a" * 32
    harness.attempt = 20
    harness.room = [5, 13]
    harness.objective = [0, 3]
    (harness.data / f"{harness.run}-20").mkdir()
    (harness.data / f"{harness.run}-20/task-tail.log").write_text("watchdog stopped", encoding="utf-8")
    harness.save_recovery({"phase": "repair", "attempt": 20, "room": [5, 13], "objective": [0, 3]})
    monkeypatch.setattr(runner, "git", lambda *args, **_kwargs: {
        "branch": "fix/isolated-check", "rev-parse": "a1b2c3d4",
    }[args[0]])

    harness.save_blocked_handoff("Codex execution was blocked")

    handoff = runner.load(harness.data / f"{harness.run}-handoff.json")
    assert handoff["attempt"] == 20
    assert handoff["room"] == [5, 13]
    assert handoff["objective"] == [0, 3]
    assert handoff["recovery"]["phase"] == "repair"
    assert handoff["evidence"] == ["task-tail.log"]
    assert handoff["sha"] == "a1b2c3d4"


def test_repair_prompt_supports_autonomous_repository_investigation():
    prompt = (runner.ROOT / "tools/test_harness/repair_prompt.txt").read_text(encoding="utf-8")

    assert "grant workspace-write only for approved operations" in prompt
    assert "Inspect the complete repository" in prompt
    assert "Read the full relevant failure logs" in prompt
    assert "modify only" in prompt
    assert "Do not stage or commit" in prompt


def make_git_checkout(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.invalid"], check=True)
    (path / ".gitignore").write_text(".harness/\n", encoding="utf-8")
    for name in runner.divergent.REPAIR_FILES:
        source = path / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("search_radius = 8\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "base"], check=True)


def test_repair_retries_no_patch_and_failed_validation_with_evidence(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    make_git_checkout(root)
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = root
    harness.data = root / ".harness"
    harness.run = "r" * 32
    harness.limits = {"codex_seconds": 30}
    harness.codex_settings = make_codex_settings(tmp_path)
    harness.codex_settings.save("test/model", "high")
    harness.room = harness.objective = None
    harness.python = Path(sys.executable)
    harness.check = lambda: None
    events = []
    harness.record = lambda state, message, **fields: events.append((state, message, fields))
    monkeypatch.setattr(runner.shutil, "which", lambda _name: "codex")
    folder = harness.data / "first-attempt"
    folder.mkdir(parents=True)
    (folder / "task-tail.log").write_text("observed error", encoding="utf-8")
    (folder / "error.png").touch()
    prompts = []
    calls = 0

    def generate(command, logfile, _timeout, *, stdin, env):
        nonlocal calls
        calls += 1
        prompts.append(stdin.read().decode("utf-8"))
        if len(prompts) == 1:
            assert command[command.index("--model") + 1] == "test/model"
            assert command[command.index("-c") + 1] == 'model_reasoning_effort="high"'
            harness.codex_settings.save("", "")
        else:
            assert "--model" not in command and "-c" not in command
        agent_root = Path(command[command.index("-C") + 1])
        assert "--approve-for-me" in command
        assert "--sandbox" not in command and "-a" not in command
        assert "PATH" in env
        assert command[-4:] == ["--image", str(agent_root / ".harness/codex-evidence/error.png"), "--", "-"]
        summary = Path(command[command.index("-o") + 1])
        if calls == 1:
            summary.write_text("NO_PATCH: no mode evidence", encoding="utf-8")
        else:
            (agent_root / "tasks/weekly/divergent_universe.py").write_text(
                "search_radius = 10\n", encoding="utf-8")
            summary.write_text("Fixed based on the saved evidence; tests passed.", encoding="utf-8")
        logfile.write_text("Codex run completed", encoding="utf-8")
        return 0

    def validate(_folder, trial, patch_file, _base):
        assert patch_file.read_bytes().endswith(b"\n")
        assert runner.valid_patch(patch_file.read_text(encoding="utf-8"))
        if trial.name == "repair-02":
            (trial / "validation.log").write_text("OCR regression detail", encoding="utf-8")
            raise runner.RepairRetry("OCR regression")

    harness.run_command = generate
    harness.validate_repair = validate

    assert harness.repair(folder, "failed to select mode", 3) == 3
    assert all("observed error" in prompt and "search_radius = 8" in prompt for prompt in prompts)
    assert all("workspace-write" in prompt and "Python interpreter" in prompt for prompt in prompts)
    assert "no mode evidence" in prompts[1]
    assert "OCR regression detail" in prompts[2]
    assert [state for state, _, _ in events] == [
        "REPAIRING", "REPAIR_FAILED", "REPAIRING", "REPAIR_FAILED", "REPAIRING"]
    assert "실제 파일 변경을 만들지 않았습니다" in events[1][1]
    assert events[1][2]["repair_failure"] == "runtime_evidence_insufficient"
    assert not (folder / "repair-01/repair.diff").exists()
    assert not list(Path(tempfile.gettempdir()).glob("march7th-codex-rrrrrrrr-*"))


def test_repair_blocks_after_remaining_budget_without_validating_missing_patch(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    make_git_checkout(root)
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = root
    harness.data = root / ".harness"
    harness.run = "s" * 32
    harness.limits = {"codex_seconds": 30}
    harness.codex_settings = runner.CodexSettings(tmp_path)
    harness.check = lambda: None
    harness.record = lambda *_args, **_kwargs: None
    harness.repair_prompt = lambda *_args, **_kwargs: "diagnose the failure"
    monkeypatch.setattr(runner.shutil, "which", lambda _name: "codex")
    def no_patch(command, logfile, _timeout, *, stdin, env):
        stdin.read()
        assert "PATH" in env
        Path(command[command.index("-o") + 1]).write_text("NO_PATCH: still missing runtime evidence", encoding="utf-8")
        logfile.write_text("Codex run completed", encoding="utf-8")
        return 0

    harness.run_command = no_patch
    harness.validate_repair = lambda *_args: pytest.fail("unexpected validation")

    with pytest.raises(runner.Blocked, match="Codex 복구 한도 도달"):
        harness.repair(tmp_path, "failed to select mode", 2)
    assert sorted(path.name for path in tmp_path.glob("repair-*")) == ["repair-01", "repair-02"]
    assert not list(Path(tempfile.gettempdir()).glob("march7th-codex-ssssssss-*"))


@pytest.mark.parametrize("current", [1, 5, 11, 12, 13])
def test_takeover_starts_at_live_room_and_requires_completion(current):
    progress = Progress(0, checkpoint=[11, 13])
    observe(progress, 1, "room", room=None)
    assert not progress.checkpoint_verified()
    observe(progress, 2, "room", room=[current, 13])
    assert progress.checkpoint_verified()
    assert progress.takeover_room == (current, 13)
    assert not progress.done()
    for room in range(current + 1, 14):
        observe(progress, room + 2, "room", room=[room, 13])
    observe(progress, 20, "settled", frame="settled.png")
    observe(progress, 21, "returned", success=True, frame="returned.png")
    assert not progress.done()
    observe(progress, 22, "reward_received", frame="reward_received.png")
    observe(progress, 23, "returned", success=True, frame="returned.png")
    assert progress.done()


def test_resume_repairs_from_existing_evidence_before_starting_saved_gui(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = harness.root = tmp_path
    harness.run = "a" * 32
    harness.attempt = 0
    harness.continuing = False
    harness.command = None
    harness.limits = {"total_seconds": 30, "max_attempts": 5, "max_repairs": 2, "same_failure_limit": 3}
    harness.store = Store(tmp_path)
    harness.psutil = type("ProcessErrors", (), {"Error": RuntimeError, "process_iter": staticmethod(lambda *_: ())})
    actions = []

    def run_attempt(folder, checkpoint):
        folder.mkdir()
        actions.append(("gui", harness.attempt, checkpoint))
        if harness.attempt == 1:
            harness.room, harness.objective = [11, 13], None
            raise runner.Failure("stopped at exit")

    def repair(folder, reason, remaining):
        actions.append(("repair", folder.name, reason, remaining))
        if not harness.continuing:
            harness.record("REPAIRING", "submitted", artifact=folder.name)
            harness.record("REPAIR_DEFERRED", "usage limit", artifact=folder.name)
            raise runner.Blocked("usage limit")
        return 1

    harness.run_attempt = run_attempt
    harness.repair = repair
    try:
        harness.campaign()
        assert runner.load(tmp_path / "result.json")["state"] == "BLOCKED"
        assert runner.load(harness.recovery_path())["phase"] == "repair"
        harness.continuing = True
        harness.campaign()
        artifact = f"{harness.run}-1"
        assert actions == [("gui", 1, None), ("repair", artifact, "stopped at exit", 2),
                           ("repair", artifact, "stopped at exit", 2),
                           ("gui", 2, [11, 13])]
        assert harness.store.completed_runs() == 1
        assert runner.load(tmp_path / "result.json")["state"] == "SUCCESS"
    finally:
        harness.store.db.close()


def test_new_failed_attempt_gets_fresh_repair_budget(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = harness.root = tmp_path
    harness.run = "d" * 32
    harness.attempt = 2
    harness.continuing = True
    harness.command = None
    harness.limits = {"total_seconds": 30, "max_attempts": 5, "max_repairs": 2,
                      "same_failure_limit": 3}
    harness.store = Store(tmp_path)
    harness.psutil = type("ProcessErrors", (), {"Error": RuntimeError,
                                                  "process_iter": staticmethod(lambda *_: ())})
    harness.store.add(harness.run, 1, "FAILED", "old failure", artifact=f"{harness.run}-1")
    for _ in range(2):
        harness.store.add(harness.run, 1, "REPAIRING", "repair started", artifact=f"{harness.run}-1")
        harness.store.add(harness.run, 1, "REPAIR_FAILED", "repair failed", artifact=f"{harness.run}-1")
    (tmp_path / f"{harness.run}-2").mkdir()
    runner.put(harness.recovery_path(), {"phase": "repair", "attempt": 2,
                                         "reason": "new game error", "room": [5, 13],
                                         "objective": None})
    budgets = []
    harness.repair = lambda folder, reason, remaining: budgets.append(remaining) or 1
    resumed = []
    harness.run_attempt = lambda folder, checkpoint: resumed.append((folder.name, checkpoint))
    try:
        harness.campaign()
        assert budgets == [2]
        assert resumed == [(f"{harness.run}-3", [5, 13])]
        assert runner.load(tmp_path / "result.json")["state"] == "SUCCESS"
    finally:
        harness.store.db.close()


def test_resume_does_not_start_fresh_if_no_exploration_is_available(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = tmp_path
    harness.root = tmp_path
    monkeypatch.setattr(runner, "git", lambda *args, **_kwargs: "test-value")
    harness.run = "b" * 32
    harness.attempt = 1
    harness.continuing = True
    harness.command = None
    harness.limits = {"total_seconds": 30, "max_attempts": 4, "max_repairs": 2}
    harness.store = Store(tmp_path)
    harness.psutil = type("ProcessErrors", (), {"Error": RuntimeError, "process_iter": staticmethod(lambda *_: ())})
    harness.save_recovery({"phase": "verify", "room": [11, 13]})
    modes = []

    def run_attempt(_folder, checkpoint):
        modes.append(checkpoint)
        if checkpoint:
            raise runner.CheckpointUnavailable("saved run absent")

    harness.run_attempt = run_attempt
    try:
        harness.campaign()
        assert modes == [[11, 13]]
        assert harness.store.completed_runs() == 0
        assert runner.load(tmp_path / "result.json")["state"] == "BLOCKED"
    finally:
        harness.store.db.close()


def test_recovery_uses_committed_source_update_without_spending_codex_retries(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = tmp_path
    harness.root = tmp_path
    harness.run = "c" * 32
    harness.attempt = 4
    harness.room = harness.objective = None
    harness.store = Store(tmp_path)
    folder = tmp_path / f"{harness.run}-4"
    folder.mkdir()
    runner.put(folder / "deployment.json", {"sha": "old-source"})
    monkeypatch.setattr(runner, "git", lambda *args, **kwargs: "new-source" if args[0] == "rev-parse" else "")
    monkeypatch.setattr(harness, "repair", lambda *args: pytest.fail("Codex repair should be skipped"))
    try:
        recovery = {"phase": "repair", "attempt": 4, "reason": "fixed",
                    "room": None, "objective": None}
        assert harness.recover_failed_attempt(recovery, 5) == 0
        assert runner.load(harness.recovery_path()) == {**recovery, "phase": "verify"}
        assert any(row["state"] == "SOURCE_UPDATED" for row in harness.store.latest())
    finally:
        harness.store.db.close()


def make_codex_settings(tmp_path):
    cache = tmp_path / "mock-model-cache.json"
    runner.put(cache, {"models": [
        {"slug": "test/model", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}]},
        {"slug": "hidden", "visibility": "hide", "supported_reasoning_levels": [{"effort": "high"}]},
    ]})
    return runner.CodexSettings(tmp_path, cache)


def test_dashboard_saves_codex_model_and_reasoning(tmp_path):
    settings = make_codex_settings(tmp_path)
    credentials = {"username": "test", "token": "test", "csrf": "nonce"}
    handler = partial(runner.Dashboard, harness=SimpleNamespace(codex_settings=settings),
                      credentials=credentials, networks=[ip_network("127.0.0.0/8")])
    auth = "Basic " + base64.b64encode(b"test:test").decode()
    with runner.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        address = f"http://127.0.0.1:{server.server_port}/codex-settings"
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def save(model, effort, csrf="nonce"):
            body = urlencode({"csrf": csrf, "model": model, "reasoning_effort": effort}).encode()
            return urlopen(Request(address, data=body, headers={"Authorization": auth, "Accept": "application/json"}),
                           timeout=3)

        try:
            with urlopen(Request(address, headers={"Authorization": auth}), timeout=3) as response:
                page = response.read().decode()
            assert 'value="test/model" data-efforts="high"' in page
            assert 'value="hidden"' not in page
            with pytest.raises(HTTPError) as invalid:
                save("test/model", "low")
            assert invalid.value.code == 400
            with pytest.raises(HTTPError) as unauthorized:
                save("test/model", "high", csrf="bad")
            assert unauthorized.value.code == 400
            with save("test/model", "high") as response:
                assert response.status == 200
            reloaded = runner.CodexSettings(tmp_path, settings.cache)
            assert reloaded.current() == ("test/model", "high")
            with save("", "") as response:
                assert response.status == 200
            assert reloaded.current() == ("", "")
        finally:
            server.shutdown()
            worker.join(timeout=3)


def test_validation_progress_reports_active_test_and_freshness(tmp_path):
    folder = tmp_path / f"{'a' * 32}-1" / "repair-02"
    folder.mkdir(parents=True)
    log = folder / "candidate.log"
    log.write_text("tests/test_localization/test_du_replay.py::test_one PASSED [ 56%]\n"
                   "tests/test_localization/test_du_replay.py::test_two ", encoding="utf-8")
    length, percent, name = runner.validation_output(log)
    assert length == len(log.read_bytes()) and percent == 56 and name.endswith("::test_two")
    now = runner.time.time()
    runner.put(folder / "validation-status.json", {"phase": "후보 패치 OCR 재생", "started_at": now - 120,
               "timeout": 600, "heartbeat_at": now - 1, "output_at": now - 40, "percent": percent, "test": name})
    dashboard = runner.Dashboard.__new__(runner.Dashboard)
    dashboard.harness = SimpleNamespace(data=tmp_path)
    event = {"state": "VALIDATING", "artifact": folder.parent.name, "validation_trial": folder.name}
    status = dashboard.validation_progress(event)
    assert "후보 패치 OCR 재생" in status and "프로세스 실행 중" in status and "56%" in status
    assert "test_two" in status and "마지막 테스트 출력" in status
    assert not dashboard.validation_progress({**event, "state": "REPAIRING"})


def test_timeout_closing_gui_preserves_original_error_for_resume(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = harness.data = tmp_path
    harness.run = "a" * 32
    harness.attempt = 1
    harness.python = tmp_path / "python.exe"
    harness.python.touch()
    events = []
    harness.record = lambda state, message, **fields: events.append((state, message, fields))
    harness.branch = "fix/du"
    harness.work_branch = lambda _expected: harness.branch
    harness.launch = lambda *_args, **_kwargs: {}
    harness.collect_error_image = lambda _folder: None
    monkeypatch.setattr(runner, "version", lambda *_args: {"sha": "tested"})

    def observe_failure(*_args):
        harness.room = [1, 13]
        raise runner.Failure("battle progress stalled")

    def close_timeout(_folder):
        raise runner.Blocked("GUI exit timed out")

    harness.monitor = observe_failure
    harness.close_gui = close_timeout
    with pytest.raises(runner.Blocked, match="battle progress stalled.*GUI exit timed out"):
        harness.run_attempt(tmp_path / "attempt", None)
    recovery = runner.load(harness.recovery_path())
    assert recovery["phase"] == "repair" and recovery["room"] == [1, 13]
    assert recovery["reason"] == "battle progress stalled"
    assert events[-1][2]["original_error"] == "battle progress stalled"


@pytest.mark.parametrize("branch,dirty,expected,allowed", [
    ("", "", None, False),
    ("main", "", None, False),
    ("develop", "", None, False),
    ("fix/du", "?? local.py", None, False),
    ("fix/other", "", "fix/du", False),
    ("fix/du", "", "fix/du", True),
])
def test_work_branch_guard(tmp_path, monkeypatch, branch, dirty, expected, allowed):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    monkeypatch.setattr(runner, "git", lambda *args, **kwargs: branch if args[0] == "branch" else dirty)
    if allowed:
        assert harness.work_branch(expected) == branch
    else:
        with pytest.raises(runner.Blocked):
            harness.work_branch(expected)
