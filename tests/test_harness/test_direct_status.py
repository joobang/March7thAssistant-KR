import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.test_harness import direct_status, runner
from tools.test_harness.runner import Store


RUN = "20261214-143730-1122"


def write_run(root, *, status="running", active=True, pid=9876, stage="1/13|第一位面|战斗",
              log_time=None, started_at="2026-12-14T14:37:35+09:00"):
    run_dir = root / "userdata/logs/runs"
    screenshots = root / "userdata/logs/screenshots"
    run_dir.mkdir(parents=True, exist_ok=True)
    screenshots.mkdir(parents=True, exist_ok=True)
    shot = screenshots / "du-00001.png"
    shot.write_bytes(b"synthetic screenshot")
    if log_time is None:
        log_time = (datetime.now().astimezone() - timedelta(seconds=30)).strftime(
            "%Y-%m-%d %H:%M:%S,%f",
        )[:-3]
    created = 1797226651.804316
    record = {
        "run_id": RUN,
        "status": status,
        "task": "divergenttemp",
        "invoker": "entry",
        "pid": pid,
        "pid_create_time": created,
        "started_at": started_at,
        "ended_at": None if status == "running" else "2026-12-14T14:44:00+09:00",
        "error": "synthetic failure" if status == "failed" else None,
        "log_file": str(run_dir / f"{RUN}.log"),
    }
    (run_dir / f"{RUN}.json").write_text(json.dumps(record), encoding="utf-8")
    if active:
        (run_dir / "active.json").write_text(json.dumps({
            "run_id": RUN, "pid": pid, "pid_create_time": created,
        }), encoding="utf-8")
    payload = {"event": "battle_perception", "stage": stage, "screenshot": str(shot)}
    (run_dir / f"{RUN}.log").write_text(f"{log_time} | INFO | DU_NAV_DIAG {json.dumps(payload)}\n",
                                         encoding="utf-8")


def dashboard_for(root, events, store, monkeypatch):
    real_status = direct_status.direct_run_status
    monkeypatch.setattr(
        direct_status, "direct_run_status",
        lambda path, **kwargs: real_status(
            path, process_alive=kwargs.pop("process_alive", lambda _pid, _created: True), **kwargs,
        ),
    )
    dashboard = object.__new__(runner.Dashboard)
    dashboard.harness = SimpleNamespace(
        root=root, data=root / ".harness", limits={"progress_seconds": 900}, store=store,
        codex_settings=SimpleNamespace(current=lambda: ("", "")),
        validation_progress=lambda _event: "",
    )
    dashboard.credentials = {"csrf": "nonce"}
    dashboard.allowed = lambda: True
    dashboard.harness.store.latest = lambda _limit: events
    return dashboard


def test_external_run_is_separate_from_prior_blocked_harness_history(tmp_path, monkeypatch):
    write_run(tmp_path)
    harness_dir = tmp_path / ".harness"
    harness_dir.mkdir()
    store = Store(harness_dir)
    store.add("a" * 32, 1, "BLOCKED", "이전 하네스 실행 중단")
    before = store.completed_runs()
    dashboard = dashboard_for(tmp_path, store.latest(20), store, monkeypatch)
    probe = direct_status.direct_run_status(tmp_path, process_alive=lambda _pid, _created: True)
    assert probe["state"] == "running"
    captured = {}
    dashboard.path = "/"
    dashboard.respond = lambda body, _mime: captured.update(page=body.decode())
    try:
        dashboard.do_GET()
        page = captured["page"]
        assert "BLOCKED · 누적 완주 0회" in page
        assert "삼칠이 직접 실행 · 하네스 이력과 분리" in page
        assert "진행 중</strong> · 1/13" in page
        assert RUN in page
        assert store.completed_runs() == before == 0

        api = {}
        dashboard.path = "/api/status"
        dashboard.respond = lambda body, _mime: api.update(body=json.loads(body))
        dashboard.do_GET()
        assert [row["state"] for row in api["body"]] == ["BLOCKED"]

        direct_api = {}
        dashboard.path = "/api/direct-run"
        dashboard.respond = lambda body, _mime: direct_api.update(body=json.loads(body))
        dashboard.do_GET()
        assert direct_api["body"]["state"] == "running"
        assert direct_api["body"]["room"] == [1, 13]
    finally:
        store.db.close()


def test_current_harness_state_remains_primary_when_direct_run_is_active(tmp_path, monkeypatch):
    write_run(tmp_path)
    harness_dir = tmp_path / ".harness"
    harness_dir.mkdir()
    store = Store(harness_dir)
    store.add("b" * 32, 2, "PAUSED", "현재 하네스 작업 일시정지")
    dashboard = dashboard_for(tmp_path, store.latest(20), store, monkeypatch)
    probe = direct_status.direct_run_status(tmp_path, process_alive=lambda _pid, _created: True)
    assert probe["state"] == "running"
    captured = {}
    dashboard.path = "/"
    dashboard.respond = lambda body, _mime: captured.update(page=body.decode())
    try:
        dashboard.do_GET()
        assert "PAUSED · 누적 완주 0회 · 시도 2회" in captured["page"]
        assert "진행 중</strong> · 1/13" in captured["page"]
    finally:
        store.db.close()


@pytest.mark.parametrize(("recorded", "active", "alive", "log_time", "expected"), [
    ("failed", False, False, "2026-12-14 14:42:06,000", "failed"),
    ("running", True, False, "2026-12-14 14:42:06,000", "aborted"),
    ("running", True, True, "2026-12-14 14:00:00,000", "stalled"),
])
def test_direct_run_failure_dead_pid_and_stall_are_never_reported_running(
        tmp_path, recorded, active, alive, log_time, expected):
    write_run(tmp_path, status=recorded, active=active, log_time=log_time)
    status = direct_status.direct_run_status(
        tmp_path, now=datetime(2026, 12, 14, 15, 0).astimezone().timestamp(), stale_after=900,
        process_alive=lambda _pid, _created: alive,
    )
    assert status["state"] == expected
    if expected != "running":
        assert status["state"] != "running"
    if expected == "stalled":
        assert status["room"] == [1, 13]


def test_only_verified_room_screenshot_is_exposed_as_progress(tmp_path):
    write_run(tmp_path, stage="13/13|最终位面|战斗")
    status = direct_status.direct_run_status(
        tmp_path, now=datetime(2026, 12, 14, 14, 43).astimezone().timestamp(),
        process_alive=lambda _pid, _created: True,
    )
    assert status["room"] == [13, 13]

    write_run(tmp_path, stage="91/13|未知|战斗")
    status = direct_status.direct_run_status(
        tmp_path, now=datetime(2026, 12, 14, 14, 43).astimezone().timestamp(),
        process_alive=lambda _pid, _created: True,
    )
    assert status["room"] is None
    assert status["state"] == "starting"


def test_recent_direct_run_without_room_evidence_is_starting_not_running(tmp_path):
    started_at = datetime.now().astimezone().isoformat()
    write_run(tmp_path, stage="unknown stage", started_at=started_at)
    status = direct_status.direct_run_status(
        tmp_path, stale_after=900, process_alive=lambda _pid, _created: True,
    )
    assert status["state"] == "starting"
    assert status["room"] is None
