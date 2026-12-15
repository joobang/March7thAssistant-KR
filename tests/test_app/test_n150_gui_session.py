import json

from app.common import n150_gui_session


class Signal:
    def connect(self, callback):
        self.callback = callback


class Timer:
    def __init__(self, _window, *, interval):
        self.interval = interval
        self.timeout = Signal()
        self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True


def test_shutdown_publishes_closed_after_the_task_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("M7A_N150_GUI_SESSION_DIR", str(tmp_path))
    timers = []

    def make_timer(window, *, interval):
        timer = Timer(window, interval=interval)
        timers.append(timer)
        return timer

    monkeypatch.setattr(n150_gui_session, "QTimer", make_timer)
    running = iter((False,))

    class Controller:
        def __init__(self):
            self.stopped = False

        def isTaskRunning(self):
            return next(running)

        def stopTask(self, *, user_initiated):
            self.stopped = user_initiated

    class Window:
        def __init__(self):
            self.runController = Controller()
            self.quit = False

        def quitApp(self):
            self.quit = True

    window = Window()
    n150_gui_session.install(window)
    timer = timers[0]
    assert json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))["state"] == "ready"

    (tmp_path / "shutdown").touch()
    timer.timeout.callback()
    closing = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert closing["state"] == "closing"
    assert window.runController.stopped is True
    assert not timer.stopped

    timer.timeout.callback()
    closed = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert closed["state"] == "closed"
    assert timer.stopped
    assert window.quit
