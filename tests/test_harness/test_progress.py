import base64
import json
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
from unittest.mock import Mock

import pytest

from tools.test_harness import du_observer, runner
from tools.test_harness.runner import Progress, Store, repair_scope_report, valid_patch


LIMITS = {"sample_seconds": 300, "combat_seconds": 900, "progress_seconds": 120}


def test_du_observer_labels_hud_count_as_equations_not_objective(tmp_path, monkeypatch):
    monkeypatch.setenv("M7A_N150_GUI_SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(du_observer, "_state", None)
    monkeypatch.setattr(du_observer, "_last_sample", 0)
    monkeypatch.setattr(du_observer.time, "time", lambda: 1000)
    frame = SimpleNamespace(equation_activation_progress=lambda **_kwargs: (1, 3))
    stage = SimpleNamespace(station="reward", progress=(8, 13))

    du_observer.observe(frame, stage, None)

    row = json.loads((tmp_path / "progress.jsonl").read_text(encoding="utf-8"))
    assert row["equations"] == [1, 3]
    assert "objective" not in row

    progress = Progress(0)
    progress.update({"event": "room", "room": [8, 13], "equations": [1, 3]}, 1)
    assert progress.equations == [1, 3]
    assert progress.objective is None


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


def test_reward_room_observer_excludes_sidebar_page_counter(tmp_path, monkeypatch):
    monkeypatch.setenv("M7A_N150_GUI_SESSION_DIR", str(tmp_path))
    monkeypatch.setattr(du_observer, "_state", None)
    monkeypatch.setattr(du_observer, "_last_sample", 0)
    monkeypatch.setattr(du_observer.time, "monotonic", lambda: 100)
    calls = []
    frame = SimpleNamespace(
        equation_activation_progress=lambda **kwargs: calls.append(kwargs) or (1, 3)
    )
    stage = SimpleNamespace(progress=[8, 13], station="reward")

    du_observer.observe(frame, stage, None)

    row = (tmp_path / "progress.jsonl").read_text(encoding="utf-8")
    assert calls == [{"reward_room": True}]
    assert '"equations": [1, 3]' in row
    assert '"objective"' not in row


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
    protected_test_reference = ("diff --git a/tests/test_tasks/test_divergent_stage_recovery.py "
                                "b/tests/test_tasks/test_divergent_stage_recovery.py\n"
                                "+monkeypatch.setattr(module, 'du_observer', fake)")
    assert valid_patch(protected_test_reference)
    assert not valid_patch(test_patch.replace("test_divergent_stage_recovery.py", "test_unrelated.py"))
    assert runner.repair_files_for() == runner.divergent.REPAIR_FILES | runner.divergent.REPAIR_TEST_FILES


@pytest.mark.parametrize(("baseline", "candidate", "regression"), [
    ({("replay", "old"): "passed"},
     {("replay", "old"): "passed", ("replay", "new"): "passed"}, False),
    ({("replay", "old"): "passed"},
     {("replay", "old"): "passed", ("replay", "new"): "failed"}, True),
    ({("replay", "old"): "passed", ("replay", "removed"): "passed"},
     {("replay", "old"): "passed"}, True),
    ({("replay", "old"): "passed"},
     {("replay", "old"): "failed"}, True),
    ({("replay", "old"): "failed"},
     {("replay", "old"): "passed"}, False),
])
def test_replay_comparison_allows_new_passing_tests_but_rejects_regressions(
        baseline, candidate, regression):
    assert runner.replay_has_regression(baseline, candidate) is regression


def test_repair_scope_report_accepts_repair_05_paths_and_names_unexpected_paths():
    repair_05_paths = {
        "tools/localization/du_recognition.py",
        "tests/test_localization/test_du_replay.py",
    }

    report = repair_scope_report(repair_05_paths)

    assert report["accepted"] is True
    assert report["unexpected_paths"] == []
    assert report["changed_paths"] == sorted(repair_05_paths)
    assert "tools/localization/du_recognition.py" in report["allowed_paths"]
    assert "tests/test_localization/test_du_replay.py" in report["allowed_paths"]

    rejected = repair_scope_report(repair_05_paths | {"tools/test_harness/runner.py"})
    assert rejected["accepted"] is False
    assert rejected["unexpected_paths"] == ["tools/test_harness/runner.py"]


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
    harness.equations = [1, 3]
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
    assert handoff["equations"] == [1, 3]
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
    assert "activated equations out of the total equations" in prompt
    assert "never event/combat objectives" in prompt
    assert "sleeping door means the room has not been handled" in prompt


def test_repair_prompt_labels_equations_separately_from_objective(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.content = runner.divergent
    harness.root = runner.ROOT
    harness.room = [2, 13]
    harness.objective = None
    harness.equations = [0, 3]

    prompt = harness.repair_prompt(tmp_path, "event stalled", "a" * 40, 0, "")

    assert "Actual objective signal: None" in prompt
    assert "Activated equations (count/total, not an objective): [0, 3]" in prompt


def test_navigation_diagnostic_frames_are_bounded_and_reject_paths_outside_screenshot_root(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    folder = tmp_path / ".harness" / ("a" * 32 + "-1")
    folder.mkdir(parents=True)
    screenshots = tmp_path / "userdata/logs/screenshots"
    screenshots.mkdir(parents=True)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not a screenshot")
    rows = []
    for index in range(20):
        frame_id = f"du-{index:05d}-{index + 1000}"
        image = screenshots / f"{frame_id}.png"
        image.write_bytes(f"frame-{index}".encode())
        payload = {"event": "wall_escape_input", "frame_id": frame_id, "key": "s",
                   "screenshot": str(image), "time_ns": index + 1}
        rows.append("DU_NAV_DIAG " + json.dumps(payload))
        rows.append("DU_NAV_DIAG " + json.dumps({"event": "wall_escape_input_result",
                                                  "frame_id": frame_id, "dispatched": True,
                                                  "time_ns": index + 2}))
    marker_image = screenshots / "du-90001-10.png"
    marker_image.write_bytes(b"marker-frame")
    rows.append("DU_NAV_DIAG " + json.dumps({
        "event": "event_marker_detected", "frame_id": "du-90001-10",
        "time_ns": 10, "screenshot": str(marker_image),
        "candidate": [[710, 777], [1150, 1190]],
        "candidate_image": [[610, 577], [1050, 990]],
        "candidate_screen": [[710, 777], [1150, 1190]],
        "coordinate_space": "candidate=screen; candidate_image=screenshot_pixels",
        "screenshot_pos": [100, 200, 1050, 1680], "screenshot_scale_factor": 1,
        "screenshot_size": [1050, 1680], "marker_source": "color_question_marker",
        "interaction_prompt": "F",
    }))
    rows.append("DU_NAV_DIAG " + json.dumps({"event": "event_interaction_result",
                                             "frame_id": "du-90000-9", "screenshot": str(outside)}))
    (folder / "task-tail.log").write_text("\n".join(rows), encoding="utf-8")

    copied = harness.collect_navigation_diagnostic_frames(folder, limit=6)

    assert len(copied) == 6
    assert all(path.parent == folder and path.is_file() for path in copied)
    manifest = runner.load(folder / "diagnostic-frames.json")
    assert len(manifest) == 6
    assert all(item["screenshot"].startswith("diag-du-") for item in manifest)
    assert all(item["frame_id"] != "du-90000-9" for item in manifest)
    input_frames = [item for item in manifest if item["event"] == "wall_escape_input"]
    assert all(item["input_dispatched"] is True for item in input_frames)
    assert all(item["input_result_time_ns"] == item["time_ns"] + 1 for item in input_frames)
    marker = next(item for item in manifest if item["event"] == "event_marker_detected")
    assert marker["candidate_image"] == [[610, 577], [1050, 990]]
    assert marker["candidate_screen"] == marker["candidate"]
    assert marker["screenshot_pos"] == [100, 200, 1050, 1680]
    assert marker["coordinate_space"].startswith("candidate=screen")


def test_navigation_diagnostics_read_full_run_log_and_keep_event_timeline(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    harness.room = [8, 13]
    folder = tmp_path / ".harness" / ("c" * 32 + "-28")
    folder.mkdir(parents=True)
    screenshots = tmp_path / "userdata/logs/screenshots"
    screenshots.mkdir(parents=True)
    run_logs = tmp_path / "userdata/logs/runs"
    run_logs.mkdir(parents=True)
    full_rows = []

    def add(event, frame_id, timestamp, **details):
        image = screenshots / f"{frame_id}.png"
        image.write_bytes(frame_id.encode())
        stage = details.pop("stage", "8/13|第二位面|事件")
        full_rows.append("DU_NAV_DIAG " + json.dumps({
            "event": event, "frame_id": frame_id, "time_ns": timestamp,
            "stage": stage, "screenshot": str(image), **details,
        }))

    add("event_marker_detected", "du-00001-1001", 1, interaction_prompt=None,
        marker_source="ocr_unknown_event")
    add("event_interaction_result", "du-00002-1002", 2, stage=None, event_screen=True)
    add("event_interaction_input", "du-00003-1003", 3, key="f", prompt="label")
    add("event_interaction_input_result", "du-00003-1003", 4, key="f",
        input_frame_id="du-00003-1003", dispatched=True)
    add("event_marker_detected", "du-00051-1051", 5, interaction_prompt=None,
        marker_source="color_question_marker", candidate=[[349, 117], [403, 189]])
    add("event_interaction_result", "du-00060-1060", 6, stage=None, event_screen=False)
    add("event_marker_detected", "du-00061-1061", 7, interaction_prompt=None,
        marker_source="color_question_marker", candidate=[[617, 71], [688, 165]])
    for index in range(20):
        add("door_candidate", f"du-{200 + index:05d}-{1200 + index}", 100 + index,
            candidate=None, sleeping_door_visual=False)
    full_log = run_logs / "run.log"
    full_log.write_text("\n".join(full_rows), encoding="utf-8")
    harness.run_log_path = full_log
    (folder / "task-tail.log").write_text("\n".join(full_rows[-20:]), encoding="utf-8")

    copied = harness.collect_navigation_diagnostic_frames(folder, limit=8)

    manifest = runner.load(folder / "diagnostic-frames.json")
    selected = {item["frame_id"] for item in manifest}
    assert len(copied) == 8
    assert {"du-00001-1001", "du-00002-1002", "du-00003-1003",
            "du-00051-1051", "du-00060-1060", "du-00061-1061"} <= selected
    assert all(item["stage"] is None or item["stage"].startswith("8/13") for item in manifest)
    assert sum(item["event"] == "event_interaction_result" for item in manifest) == 2
    assert next(item for item in manifest if item["event"] == "event_interaction_result"
                and item["event_screen"] is False)
    input_row = next(item for item in manifest if item["event"] == "event_interaction_input")
    assert input_row["input_dispatched"] is True


def test_navigation_diagnostics_keep_linked_event_approach_frames(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    harness.room = [10, 13]
    folder = tmp_path / ".harness" / ("d" * 32 + "-12")
    folder.mkdir(parents=True)
    screenshots = tmp_path / "userdata/logs/screenshots"
    screenshots.mkdir(parents=True)
    rows = []
    for index, (event, frame_id, details) in enumerate([
        ("event_approach_input", "du-00001-1001", {"key": "w", "target": {"source": "ocr"}}),
        ("event_approach_input_result", "du-00001-1001", {"dispatched": True}),
        ("event_approach_observation", "du-00002-1002", {"input_frame_id": "du-00001-1001"}),
        ("event_prompt_decision", "du-00003-1003", {"key_visible": False, "elapsed_ms": 100}),
    ]):
        image = screenshots / f"{frame_id}.png"
        image.write_bytes(b"frame")
        rows.append("DU_NAV_DIAG " + json.dumps({"event": event, "frame_id": frame_id,
                    "time_ns": index + 1, "stage": "10/13|第三位面|事件",
                    "screenshot": str(image), **details}))
    (folder / "task-tail.log").write_text("\n".join(rows), encoding="utf-8")
    harness.collect_navigation_diagnostic_frames(folder)
    manifest = runner.load(folder / "diagnostic-frames.json")
    by_event = {row["event"]: row for row in manifest}
    assert by_event["event_approach_input"]["input_dispatched"] is True
    assert by_event["event_approach_observation"]["input_frame_id"] == "du-00001-1001"
    assert by_event["event_prompt_decision"]["key_visible"] is False
    assert by_event["event_prompt_decision"]["elapsed_ms"] == 100


def test_navigation_diagnostics_prioritize_the_failed_room_and_keep_prompt_input_frames(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    harness.room = [6, 13]
    folder = tmp_path / ".harness" / ("b" * 32 + "-23")
    folder.mkdir(parents=True)
    screenshots = tmp_path / "userdata/logs/screenshots"
    screenshots.mkdir(parents=True)
    rows = []

    def add(event, frame_id, timestamp, stage, **details):
        image = screenshots / f"{frame_id}.png"
        image.write_bytes(frame_id.encode())
        rows.append("DU_NAV_DIAG " + json.dumps({
            "event": event, "frame_id": frame_id, "time_ns": timestamp,
            "stage": stage, "screenshot": str(image), **details,
        }))

    for index in range(18):
        add("battle_perception", f"du-{index:05d}-{index + 1000}", index + 1,
            "5/13|第一位面|战斗", enemy=None)
    add("battle_perception", "du-90001-2001", 2001, "6/13|第二位面|战斗", enemy=None)
    add("f_prompt", "du-90002-2002", 2002, "6/13|第二位面|战斗", visible=True)
    add("door_interaction_input", "du-90003-2003", 2003, "6/13|第二位面|战斗",
        key="f", purpose="door_prompt")
    add("door_interaction_result", "du-90003-2003", 2004, "6/13|第二位面|战斗",
        input_frame_id="du-90003-2003", key="f", dispatched=True)
    add("door_interaction_observation", "du-90004-2005", 2005,
        "6/13|第二位面|战斗", input_frame_id="du-90003-2003", stage_after="6/13")
    (folder / "task-tail.log").write_text("\n".join(rows), encoding="utf-8")

    copied = harness.collect_navigation_diagnostic_frames(folder, limit=5)

    manifest = runner.load(folder / "diagnostic-frames.json")
    assert len(copied) == 5
    assert all(item["stage"].startswith("6/13") for item in manifest)
    assert {item["event"] for item in manifest} >= {
        "f_prompt", "door_interaction_input", "door_interaction_result",
        "door_interaction_observation",
    }
    prompt = next(item for item in manifest if item["event"] == "f_prompt")
    assert prompt["visible"] is True
    input_row = next(item for item in manifest if item["event"] == "door_interaction_input")
    assert input_row["purpose"] == "door_prompt"
    assert input_row["input_dispatched"] is True
    assert input_row["input_result_time_ns"] == 2004
    observation = next(item for item in manifest if item["event"] == "door_interaction_observation")
    assert observation["input_frame_id"] == "du-90003-2003"


@pytest.mark.parametrize(("current_create_time", "should_block"), [(200.0, False), (100.0, True)])
def test_close_gui_distinguishes_reused_pid_and_finalizes_session_status(
        tmp_path, current_create_time, should_block):
    class FakeProcess:
        def create_time(self):
            return current_create_time

    class FakePsutil:
        class NoSuchProcess(Exception):
            pass

        class Error(Exception):
            pass

        @staticmethod
        def pid_exists(_pid):
            return True

        @staticmethod
        def Process(_pid):
            return FakeProcess()

    harness = object.__new__(runner.Harness)
    harness.gui = SimpleNamespace(wait=Mock())
    harness.gui_pid = 37252
    harness.gui_pid_create_time = 100.0
    harness.psutil = FakePsutil
    harness.limits = {}
    folder = tmp_path / "attempt"
    folder.mkdir()
    runner.put(folder / "status.json", {"state": "closing", "pid": 37252})

    if should_block:
        with pytest.raises(runner.Blocked, match="GUI 프로세스가 아직 실행 중"):
            harness.close_gui(folder)
        assert runner.load(folder / "status.json")["state"] == "closing"
    else:
        harness.close_gui(folder)
        status = runner.load(folder / "status.json")
        assert status["state"] == "closed"
        assert status["closed_at"]


def test_verify_once_records_terminal_state_when_setup_raises(tmp_path):
    harness = object.__new__(runner.Harness)
    harness.data = tmp_path / ".harness"
    harness.data.mkdir()
    harness.store = Mock()
    harness.game_lease = lambda: (_ for _ in ()).throw(RuntimeError("lease setup failed"))

    harness.verify_saved_checkpoint("a" * 32, 7, "b" * 40)

    harness.store.add.assert_called_once()
    args, kwargs = harness.store.add.call_args
    assert args[2] == "VERIFICATION_BLOCKED"
    assert args[3] == "lease setup failed"
    assert kwargs["terminal"] is True


def test_dashboard_reports_verification_terminal_state_and_collapsible_evidence(tmp_path):
    store = Store(tmp_path)
    run = "a" * 32
    artifact = f"{run}-1"
    (tmp_path / artifact).mkdir()
    (tmp_path / artifact / "task-tail.log").write_text("diagnostic", encoding="utf-8")
    store.add(run, 1, "RUNNING", "실제 GUI 탐사 진행", room=[2, 13], equations=[0, 3], artifact=artifact)
    store.add(run, 1, "VERIFICATION_BLOCKED", "저장 탐사 1회 검증 중단", terminal=True, artifact=artifact)
    settings = SimpleNamespace(current=lambda: ("", ""))
    harness = SimpleNamespace(store=store, data=tmp_path, codex_settings=settings,
                              validation_progress=lambda _event: "")
    credentials = {"username": "test", "token": "test", "csrf": "nonce"}
    dashboard = object.__new__(runner.Dashboard)
    dashboard.harness, dashboard.credentials, dashboard.path = harness, credentials, "/"
    dashboard.allowed = lambda: True
    captured = {}
    dashboard.respond = lambda body, _mime: captured.update(page=body.decode())

    try:
        dashboard.do_GET()
        page = captured["page"]
        assert "VERIFICATION_BLOCKED" in page
        assert 'value="start-once">단독 검증 1회</button>' in page
        assert 'value="resume-once">저장 재개 검증 1회</button>' in page
        assert 'value="takeover-current">현재 탐사 인수</button>' in page
        assert '<summary>증거 보기</summary>' in page
        assert "overflow-x:auto" in page
        assert "@media(max-width:600px)" in page
        assert 'data-label="시각"' in page
        assert 'data-label="내역"' in page
        assert "grid-template-columns:3.8rem minmax(0,1fr)" in page
        assert "RUNNING · 누적 완주" not in page
    finally:
        store.db.close()


def test_takeover_current_creates_new_campaign_with_live_room_checkpoint(tmp_path, monkeypatch):
    previous = {"state": "BLOCKED", "run": "b" * 32, "attempt": 1}
    (tmp_path / "result.json").write_text(json.dumps(previous), encoding="utf-8")
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = tmp_path
    harness.control = runner.Lock()
    harness.thread = None
    harness.continuing = False
    harness.command = None

    class DeferredThread:
        def __init__(self, target, daemon):
            self.target, self.daemon, self.started = target, daemon, False

        def is_alive(self):
            return False

        def start(self):
            self.started = True

    monkeypatch.setattr(runner, "Thread", DeferredThread)
    harness.request("takeover-current")

    recovery = json.loads((tmp_path / f"{harness.run}-recovery.json").read_text(encoding="utf-8"))
    assert harness.run != previous["run"]
    assert harness.attempt == 0
    assert harness.continuing
    assert recovery == {"phase": "verify", "attempt": 0, "room": [1, 13]}
    assert harness.thread.started


def test_resume_once_keeps_run_and_attempt_and_rejects_missing_save(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = tmp_path
    harness.control = runner.Lock()
    harness.thread = None
    with pytest.raises(runner.Blocked):
        harness.request("resume-once")

    class DeferredThread:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(runner, "Thread", DeferredThread)
    runner.put(tmp_path / "result.json", {"state": "BLOCKED", "run": "b" * 32, "attempt": 12})
    harness.request("resume-once")
    assert (harness.run, harness.attempt) == ("b" * 32, 12)
    assert harness.continuing and harness.single_attempt and harness.resume_once
    assert harness.current_result_path() == tmp_path / "result.json"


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
    (folder / "sample-1.png").touch()
    (folder / "sample-0.png").touch()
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
        evidence_images = [
            agent_root / ".harness/codex-evidence" / name
            for name in ("error.png", "sample-1.png", "sample-0.png")
        ]
        assert command[command.index("--image") + 1:command.index("--")] == list(map(str, evidence_images))
        assert all(path.is_file() for path in evidence_images)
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


@pytest.mark.parametrize("room", [[1, 13], [11, 17]])
def test_takeover_rejects_incompatible_first_hud(room):
    progress = Progress(0, checkpoint=[11, 13])
    with pytest.raises(runner.CheckpointUnavailable):
        observe(progress, 1, "room", room=room)
    assert not progress.checkpoint_verified()


@pytest.mark.parametrize("current", [11, 12, 13])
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


def test_single_attempt_failure_is_terminal_without_repair_or_retry(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = harness.root = tmp_path
    harness.run = "e" * 32
    harness.attempt = 0
    harness.continuing = False
    harness.single_attempt = True
    harness.command = None
    harness.limits = {"total_seconds": 30, "max_attempts": 8, "max_repairs": 5,
                      "same_failure_limit": 3}
    harness.store = Store(tmp_path)
    runner.put(tmp_path / "result.json", {"state": "SUCCESS", "run": "f" * 32, "attempt": 15})
    harness.psutil = type("ProcessErrors", (), {"Error": RuntimeError,
                                                  "process_iter": staticmethod(lambda *_: ())})
    attempts = []

    def fail_once(folder, checkpoint):
        attempts.append((folder.name, checkpoint))
        raise runner.Failure("복구 가능한 GUI 오류")

    harness.run_attempt = fail_once
    harness.repair = lambda *_args: pytest.fail("single attempt must not invoke repair")
    harness.save_blocked_handoff = lambda _reason: None
    try:
        harness.campaign()
        result = runner.load(tmp_path / f"{harness.run}-result.json")
        assert attempts == [(f"{harness.run}-1", None)]
        assert result["state"] == "BLOCKED"
        assert result["attempt"] == 1
        assert "자동 수정이나 재시도 없이" in result["reason"]
        assert runner.load(tmp_path / "result.json")["run"] == "f" * 32
        assert runner.load(harness.recovery_path(), {}) == {}
        assert harness.store.latest(1)[0]["state"] == "BLOCKED"
    finally:
        harness.store.db.close()


def test_hud_failure_after_continue_preserves_takeover(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.branch = "test"
    harness.work_branch = lambda _: None

    def failed(_folder, _status, progress):
        assert progress.checkpoint == (2, 13)
        raise runner.Failure("진도 계속하기 후 저장된 구역을 확인하지 못했습니다.")

    harness.observe_attempt = failed
    with pytest.raises(runner.CheckpointUnavailable):
        harness.monitor(tmp_path, {"session": "test"}, [2, 13])


def test_resume_once_failure_preserves_latest_checkpoint_without_repair(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = harness.root = tmp_path
    harness.run = "e" * 32
    harness.attempt = 12
    harness.continuing = harness.single_attempt = harness.resume_once = True
    harness.command = None
    harness.content = runner.divergent
    harness.limits = {"total_seconds": 30, "max_attempts": 8, "max_repairs": 5}
    harness.store = Store(tmp_path)
    harness.psutil = type("ProcessErrors", (), {"Error": RuntimeError})
    harness.save_recovery({"phase": "verify", "attempt": 12, "room": [10, 13], "objective": None})
    harness.save_blocked_handoff = lambda _reason: None
    harness.repair = lambda *_args: pytest.fail("diagnostic resume must not repair")
    attempts = []

    def fail(folder, checkpoint):
        attempts.append((folder.name, checkpoint))
        harness.room, harness.objective = [11, 13], None
        raise runner.Failure("구역 또는 전투 목표 진행 정지")

    harness.run_attempt = fail
    try:
        harness.campaign()
        assert attempts == [(f"{harness.run}-13", [10, 13])]
        assert runner.load(tmp_path / "result.json")["state"] == "BLOCKED"
        assert runner.load(harness.recovery_path())["room"] == [11, 13]
        assert runner.load(harness.recovery_path())["phase"] == "verify"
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


def test_newer_room_evidence_supersedes_stale_repair_checkpoint(tmp_path):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = tmp_path
    harness.run = "e" * 32
    harness.attempt = 11
    harness.continuing = True
    harness.content = runner.divergent
    harness.equations = None
    folder = tmp_path / f"{harness.run}-11"
    folder.mkdir()
    (folder / "progress.jsonl").write_text(
        json.dumps({"event": "room", "room": [11, 13], "station": "event",
                    "objective": None, "equations": [2, 4]}) + "\n",
        encoding="utf-8",
    )
    harness.save_recovery({"phase": "repair", "attempt": 11, "reason": "stalled at 10/13",
                           "room": [10, 13], "objective": None, "equations": [2, 4]})

    recovery = harness.previous_recovery([])

    assert recovery == {"phase": "verify", "attempt": 11, "room": [11, 13],
                        "objective": None, "equations": [2, 4]}
    assert runner.load(harness.recovery_path()) == recovery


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
    harness.save_recovery({"phase": "verify", "attempt": 1, "room": [11, 13],
                           "objective": [0, 3]})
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
        assert runner.load(harness.recovery_path()) == {
            "phase": "verify", "attempt": 2, "room": [11, 13], "objective": [0, 3],
        }
    finally:
        harness.store.db.close()


@pytest.mark.parametrize("room", [None, []])
def test_resume_without_confirmed_room_blocks_before_gui(tmp_path, monkeypatch, room):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data = harness.root = tmp_path
    monkeypatch.setattr(runner, "git", lambda *args, **_kwargs: "test-value")
    harness.run = "f" * 32
    harness.attempt = 1
    harness.continuing = True
    harness.command = None
    harness.limits = {"total_seconds": 30, "max_attempts": 4, "max_repairs": 2}
    harness.store = Store(tmp_path)
    harness.psutil = type("ProcessErrors", (), {"Error": RuntimeError, "process_iter": staticmethod(lambda *_: ())})
    harness.save_recovery({"phase": "verify", "attempt": 1, "room": room, "objective": None})
    checkpoints = []
    harness.run_attempt = lambda _folder, checkpoint: checkpoints.append(checkpoint)

    try:
        harness.campaign()

        assert checkpoints == []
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


def test_stopping_before_first_resume_sample_preserves_saved_checkpoint(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = harness.data = tmp_path
    harness.run = "e" * 32
    harness.attempt = 29
    harness.python = tmp_path / "python.exe"
    harness.python.touch()
    harness.branch = "fix/du"
    harness.record = lambda *_args, **_kwargs: None
    harness.work_branch = lambda _expected: harness.branch
    harness.launch = lambda *_args, **_kwargs: {}
    harness.monitor = lambda *_args: (_ for _ in ()).throw(InterruptedError("stop"))
    harness.close_gui = lambda _folder: None
    runner.put(harness.recovery_path(), {"phase": "verify", "attempt": 28,
                                        "room": [4, 13], "objective": [0, 3]})
    monkeypatch.setattr(runner, "version", lambda *_args: {"sha": "tested"})

    with pytest.raises(InterruptedError, match="stop"):
        harness.run_attempt(tmp_path / "attempt-29", [4, 13])

    assert runner.load(harness.recovery_path()) == {
        "phase": "verify", "attempt": 29, "room": [4, 13], "objective": [0, 3],
    }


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
