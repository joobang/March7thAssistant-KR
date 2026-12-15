import json
from types import SimpleNamespace

import pytest

from tools.test_harness import retention, runner


def test_run_record_snapshot_permission_error_is_nonfatal(tmp_path, monkeypatch):
    folder = tmp_path / "attempt"
    folder.mkdir()
    run = {"status": "stopped", "exit_code": 6}

    def denied(_path, _value):
        raise PermissionError("transient Windows file lock")

    monkeypatch.setattr(runner, "put", denied)
    error = runner.snapshot_run_record(folder, run)
    assert isinstance(error, PermissionError)
    assert not (folder / "run-record.json").exists()


def test_run_record_snapshot_skips_unchanged_record(tmp_path, monkeypatch):
    folder = tmp_path / "attempt"
    folder.mkdir()
    run = {"status": "running", "pid": 10}
    (folder / "run-record.json").write_text(json.dumps(run), encoding="utf-8")
    monkeypatch.setattr(runner, "put", lambda *_: pytest.fail("unchanged record should not be replaced"))
    assert runner.snapshot_run_record(folder, run) is None


@pytest.mark.parametrize("stop_at", [None, "transition"])
def test_resumed_observer_keeps_gui_until_all_evidence(tmp_path, monkeypatch, stop_at):
    harness = runner.Harness.__new__(runner.Harness)
    harness.data, harness.root = tmp_path, tmp_path
    harness.run, harness.attempt = "a" * 32, 1
    harness.deadline, harness.command = float("inf"), None
    harness.gui = SimpleNamespace(poll=lambda: None)
    harness.limits = {"sample_seconds": 60, "progress_seconds": 60, "combat_seconds": 60}
    folder = tmp_path / "attempt"
    folder.mkdir()
    run_id = "20261209-165350-abcd"
    run_log = tmp_path / "userdata/logs/runs" / (run_id + ".json")
    run_log.parent.mkdir(parents=True)
    runner.put(folder / "status.json", {"run_id": run_id})
    runner.put(run_log, {"pid": 9, "status": "running"})
    progress = runner.Progress(runner.time.monotonic(), [1, 13])
    states = []
    harness.record = lambda state, *args, **kwargs: states.append(state)

    def emit(event, **fields):
        with (folder / "progress.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, "pid": 9, **fields}) + "\n")
        if fields.get("frame"):
            (folder / fields["frame"]).touch()

    emit("room", room=[1, 13])
    steps = iter([{"event": "room", "room": [room, 13]} for room in range(2, 14)] + [
        {"event": "settled", "frame": "settled.png"},
        {"event": "reward_received", "frame": "reward_received.png"},
        {"event": "returned", "success": True, "frame": "returned.png"},
    ])

    def tick(_):
        assert not progress.done()
        if progress.room == [2, 13]:
            assert states.count("CHECKPOINT_VERIFIED") == 1
            if stop_at:
                harness.command = "pause"
                return
        event = next(steps)
        emit(**event)
        if event["event"] == "returned":
            runner.put(run_log, {"pid": 9, "status": "success"})

    monkeypatch.setattr(runner.time, "sleep", tick)
    if stop_at:
        with pytest.raises(InterruptedError):
            harness.observe_attempt(folder, {}, progress)
        assert harness.room == [2, 13]
    else:
        harness.observe_attempt(folder, {}, progress)
        assert progress.done()
    assert states.count("CHECKPOINT_VERIFIED") == 1


def test_retention_preserves_pending_and_keeps_only_three_blocked_attempts(tmp_path):
    store = runner.Store(tmp_path)
    try:
        success, blocked, stopped = ("1" * 32, "2" * 32, "3" * 32)
        for run, attempt, state in [(success, 1, "SUCCESS"), (stopped, 1, "STOPPED"),
                                    *((blocked, i, "FAILED") for i in range(1, 5))]:
            folder = tmp_path / f"{run}-{attempt}"
            folder.mkdir()
            (folder / "gui.log").write_bytes(b"log line\n" * 9000)
            (folder / "fresh_ready.png").touch()
            store.add(run, attempt, "RUNNING", "observed", room=[attempt, 13])
            if run == blocked and attempt in {1, 3}:
                for _ in range(2 if attempt == 1 else 1):
                    store.add(run, attempt, "REPAIRING", "repair started", artifact=folder.name)
                    store.add(run, attempt, "REPAIR_FAILED", "repair failed", artifact=folder.name)
            store.add(run, attempt, state, "outcome")
        store.add(blocked, 4, "BLOCKED", "blocked")
        result = {"run": blocked, "state": "BLOCKED"}
        checkpoint = tmp_path / f"{stopped}-recovery.json"
        checkpoint.write_text('{"room":[1,13]}', encoding="utf-8")
        runner.put(tmp_path / f"{blocked}-recovery.json", {"phase": "repair", "attempt": 4})
        report = retention.clean(store, result, report=True)
        assert report["events_to_remove"] > 0
        assert (tmp_path / f"{success}-1").exists()
        retention.clean(store, result)
        assert not (tmp_path / f"{success}-1").exists()
        assert not (tmp_path / f"{blocked}-1").exists()
        assert (tmp_path / f"{blocked}-2/gui.log").stat().st_size <= retention.TEXT_LIMIT
        assert not (tmp_path / f"{blocked}-2/fresh_ready.png").exists()
        assert (tmp_path / f"{blocked}-4/gui.log").stat().st_size > retention.TEXT_LIMIT
        assert (tmp_path / f"{stopped}-1/fresh_ready.png").exists()
        assert json.loads(checkpoint.read_text(encoding="utf-8")) == {"room": [1, 13]}
        assert store.latest()[0]["state"] == "BLOCKED"
        assert retention.repair_calls(store.history(blocked), f"{blocked}-1") == 2
        assert retention.repair_calls(store.history(blocked), f"{blocked}-3") == 1
        assert store.completed_runs() == 1
        assert retention.clean(store, result)["events_to_remove"] == 0
        assert store.completed_runs() == 1
    finally:
        store.db.close()
