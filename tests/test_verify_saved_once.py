import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.test_harness import du_observer, runner


@pytest.mark.parametrize("failure", [False, True])
def test_verify_only_one_request_and_preserve_checkpoint(tmp_path, monkeypatch, failure):
    harness = object.__new__(runner.Harness)
    harness.root = tmp_path
    harness.data = tmp_path / ".harness"
    harness.data.mkdir()
    harness.python = tmp_path / "python"
    harness.limits = {"total_seconds": 300}
    run, attempt, sha = "a" * 32, 13, "b" * 40
    folder = harness.data / f"{run}-{attempt}"
    folder.mkdir()
    timer = tmp_path / "userdata/logs/korean_stage_timer.json"
    timer.parent.mkdir(parents=True)
    files = {
        timer: {"stage": "2/13|1|event", "retry_attempt": 4},
        harness.data / "result.json": {"state": "BLOCKED", "run": run, "attempt": attempt},
        harness.data / f"{run}-recovery.json": {"room": [2, 13], "attempt": attempt},
        harness.data / f"{run}-source.json": {"branch": "test", "root": str(tmp_path), "content": harness.content.TASK},
    }
    for path, data in files.items():
        runner.put(path, data)
    before = {path: path.read_bytes() for path in files}
    harness.game_lease = nullcontext
    harness.work_branch = lambda: "test"
    harness.existing_gui = lambda: None
    harness.store = Mock()
    harness.launch = Mock()
    harness.monitor = Mock(side_effect=runner.Failure("first failure") if failure else None)
    harness.collect_error_image = Mock()
    harness.close_gui = Mock()
    monkeypatch.setattr(runner, "git", lambda *a, **kw: sha)
    monkeypatch.setattr(runner, "version", lambda *a: {"sha": sha})
    for _ in range(2):
        harness.verify_saved_checkpoint(run, attempt, sha)
    harness.launch.assert_called_once()
    harness.monitor.assert_called_once()
    harness.close_gui.assert_called_once()
    assert harness.collect_error_image.call_count == int(failure)
    assert {path: path.read_bytes() for path in files} == before
    outcome = runner.load(folder / "verify-once/verification.json")
    assert outcome["state"] == ("BLOCKED" if failure else "VERIFIED")
    terminal_states = [call.args[2] for call in harness.store.add.call_args_list]
    assert terminal_states[0] == ("VERIFICATION_BLOCKED" if failure else "VERIFICATION_VERIFIED")
    assert terminal_states[-1] == "VERIFICATION_BLOCKED"
    assert harness.store.add.call_args.kwargs["terminal"] is True


def test_verify_hud_requires_event_then_three(monkeypatch):
    monkeypatch.setattr(du_observer, "verify_room_once", lambda: True)
    emit = Mock()
    monkeypatch.setattr(du_observer, "emit", emit)
    event = SimpleNamespace(progress=(2, 13), station="event")
    target = SimpleNamespace(progress=(3, 13), station="combat")
    with pytest.raises(RuntimeError):
        du_observer.observe_verification_room(target, None, initial=True)
    assert not du_observer.observe_verification_room(event, None, initial=True)
    assert not du_observer.observe_verification_room(None, None)
    assert du_observer.observe_verification_room(target, None)
    assert [call.args[0] for call in emit.call_args_list] == ["verification_start", "verification_transition"]
