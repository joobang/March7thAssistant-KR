import json
import time
from unittest.mock import Mock

import pytest

from tools.test_harness import runner


def test_diagnostic_single_run_has_graceful_stop_limit(tmp_path, monkeypatch):
    harness = object.__new__(runner.Harness)
    harness.root = tmp_path
    harness.single_attempt = True
    harness.resume_once = False
    harness.deadline = time.monotonic() + 10000
    harness.command = None
    harness.record = Mock()
    request = tmp_path / ".harness/latency-request.json"
    request.parent.mkdir()
    request.write_text(json.dumps({"sha": "abc", "expires_at": time.time() + 60}))
    monkeypatch.setattr(runner, "git", lambda *a, **k: "abc")

    before = time.monotonic()
    harness.diagnostic_deadline = harness.diagnostic_limit()
    assert before + 900 <= harness.diagnostic_deadline <= time.monotonic() + 900
    harness.diagnostic_deadline = time.monotonic() - 1
    with pytest.raises(InterruptedError, match="stop"):
        harness.check()
    assert harness.command == "stop"
    harness.record.assert_called_once()

    harness.resume_once = True
    assert harness.diagnostic_limit() is None
    harness.resume_once = False
    monkeypatch.setattr(runner, "git", lambda *a, **k: "different")
    assert harness.diagnostic_limit() is None
