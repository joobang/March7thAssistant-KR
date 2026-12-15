"""Opt-in N150 test controls for the two existing GUI shortcuts."""
import json
import os
import time
import uuid
import sys
from pathlib import Path

from PySide6.QtCore import QTimer

from utils.runs import recent_runs

RUNTIME = 4 * 60 * 60
TASKS = frozenset(("divergenttemp", "divergent"))


def report(status, session, state, **details):
    tmp = status.with_suffix(".tmp")
    tmp.write_text(json.dumps({"session": session, "state": state, **details}), encoding="utf-8")
    try:
        tmp.replace(status)
    except PermissionError:
        return False
    return True


def read_request(request, session):
    # The client publishes one request via an atomic rename.
    try:
        with request.open(encoding="utf-8-sig") as file:
            data = json.loads(file.read(1024))
        request.unlink()
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError):
        request.unlink(missing_ok=True)
        return None
    except PermissionError:
        return None

    if not isinstance(data, dict) or data.get("session") != session:
        return None
    task = data.get("task")
    return task if isinstance(task, str) and task in TASKS else None


def install(window):
    folder = os.environ.get("M7A_N150_GUI_SESSION_DIR")
    if not folder:
        return
    control = Path(folder)
    if not control.is_dir():
        return
    request = control / "request.json"
    status = control / "status.json"
    request.unlink(missing_ok=True)
    session = uuid.uuid4().hex
    deadline = time.monotonic() + RUNTIME
    pending = None
    closing = False
    timer = QTimer(window, interval=500)

    def publish(state, **details):
        report(status, session, state, pid=os.getpid(), **details)

    def tick():
        nonlocal pending, closing
        now = time.monotonic()
        if closing:
            if not window.runController.isTaskRunning():
                publish("closed")
                timer.stop()
                window.quitApp()
            return
        if (control / "shutdown").exists():
            closing = True
            window.runController.stopTask(user_initiated=True)
            publish("closing")
            return
        if now >= deadline:
            publish("expired")
            timer.stop()
            return
        if pending:
            task, previous_ids, expires = pending
            current = next((row for row in recent_runs(20)
                            if row["run_id"] not in previous_ids and row.get("task") == task), None)
            if current:
                publish("started", task=task, run_id=current["run_id"])
            elif now >= expires:
                publish("no_run_record", task=task)
            else:
                return
            pending = None
            return
        task = read_request(request, session)
        if not task:
            return
        before = recent_runs(20)
        if (window.runController.isTaskRunning()
                or any(row["effective_status"] == "running" for row in before)):
            publish("busy", task=task)
            return
        if not window.homeInterface.model.launch_shortcut(task):
            publish("unavailable", task=task)
            return
        pending = task, {row["run_id"] for row in before}, now + 90
        publish("sent", task=task)

    timer.timeout.connect(tick)
    from app.task_interface import __file__ as task_interface
    publish("ready", cwd=os.getcwd(), executable=sys.executable,
            app=str(Path(sys.argv[0]).resolve()), task_interface=task_interface)
    timer.start()
