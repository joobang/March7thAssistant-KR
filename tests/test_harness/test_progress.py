import pytest

from tools.test_harness import runner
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
    observe(progress, 3, "room", room=[1, 3])
    observe(progress, 4, "room", room=[3, 3])
    assert not progress.done()
    observe(progress, 5, "room", room=[2, 3])
    observe(progress, 6, "room", room=[3, 3])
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


def test_repair_retries_no_patch_and_failed_validation_with_evidence(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    harness.limits = {"codex_seconds": 30}
    harness.room = harness.objective = None
    harness.check = lambda: None
    events = []
    harness.record = lambda state, message, **_fields: events.append((state, message))
    monkeypatch.setattr(runner.shutil, "which", lambda _name: "codex")
    monkeypatch.setattr(runner, "git", lambda *args, **_kwargs: "commit" if args[0] == "rev-parse" else "")
    for name in runner.REPAIR_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("source context", encoding="utf-8")
    folder = tmp_path / "first-attempt"
    folder.mkdir()
    (folder / "task-tail.log").write_text("observed error", encoding="utf-8")
    (folder / "error.png").touch()
    patch = ("diff --git a/tasks/weekly/divergent_universe.py b/tasks/weekly/divergent_universe.py\n"
             "-search_radius = 8\n+search_radius = 10\n")
    prompts = []

    def generate(command, output, _timeout, *, stdin):
        prompts.append(stdin.read().decode("utf-8"))
        assert command[-4:] == ["--image", str(folder / "error.png"), "--", "-"]
        (output.parent / "repair.diff").write_text(
            "NO_PATCH: no mode evidence" if len(prompts) == 1 else patch.rstrip("\n"), encoding="utf-8")
        return 0

    def validate(_folder, trial, patch_file, _base):
        assert patch_file.read_bytes().endswith(b"\n")
        if trial.name == "repair-02":
            (trial / "validation.log").write_text("OCR regression detail", encoding="utf-8")
            raise runner.RepairRetry("OCR regression")

    harness.run_command = generate
    harness.validate_repair = validate

    assert harness.repair(folder, "failed to select mode", 3) == 3
    assert all("observed error" in prompt and "source context" in prompt for prompt in prompts)
    assert "no mode evidence" in prompts[1]
    assert "OCR regression detail" in prompts[2]
    assert [state for state, _ in events] == [
        "REPAIRING", "REPAIR_FAILED", "REPAIRING", "REPAIR_FAILED", "REPAIRING"]
    assert (folder / "repair-01/repair.diff").read_text(encoding="utf-8").startswith("NO_PATCH")


def test_repair_blocks_after_remaining_budget_without_validating_missing_patch(tmp_path, monkeypatch):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    harness.limits = {"codex_seconds": 30}
    harness.check = lambda: None
    harness.record = lambda *_args, **_kwargs: None
    harness.repair_prompt = lambda *_args: "diagnose the failure"
    monkeypatch.setattr(runner.shutil, "which", lambda _name: "codex")
    monkeypatch.setattr(runner, "git", lambda *args, **_kwargs: "commit" if args[0] == "rev-parse" else "")
    harness.run_command = lambda *_args, **_kwargs: 0
    harness.validate_repair = lambda *_args: pytest.fail("unexpected validation")

    with pytest.raises(runner.Blocked, match="Codex 복구 한도 도달"):
        harness.repair(tmp_path, "failed to select mode", 2)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["repair-01", "repair-02"]
