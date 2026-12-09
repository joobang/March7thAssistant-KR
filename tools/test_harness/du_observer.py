"""Opt-in observations from the same Korean DU worker used by the GUI."""

import json
import os
import time
from pathlib import Path

_state = None
_last_sample = 0
_last_heartbeat = 0
_frames = 0


def enabled():
    return bool(os.environ.get("M7A_N150_GUI_SESSION_DIR"))


def verify_saved():
    return os.environ.get("M7A_N150_VERIFY_SAVED") == "1"


def emit(event, *, image=None, **fields):
    global _state, _last_sample, _frames
    folder = os.environ.get("M7A_N150_GUI_SESSION_DIR")
    if not folder:
        return
    now = time.monotonic()
    state = event, fields
    if event in {"combat", "room"} and state == _state and now - _last_sample < 15:
        return
    _state, _last_sample = state, now
    root = Path(folder)
    receipt = None
    if image is not None:
        _frames += 1
        name = f"{event}.png" if event not in {"room", "combat"} else f"sample-{_frames % 2}.png"
        try:
            scratch = (root / name).with_suffix(".tmp")
            image.save(scratch, format="PNG")
            scratch.replace(root / name)
            receipt = name
        except OSError:
            pass
    row = {"event": event, "at": time.time(), "pid": os.getpid(), "frame": receipt, **fields}
    with (root / "progress.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def observe(frame, stage, image):
    objective = frame.world_event_progress() if stage else None
    emit("room", image=image, room=stage.progress if stage else None,
         station=stage.station if stage else None, objective=objective)


def heartbeat():
    """Keep the supervisor informed during long synchronous navigation scans."""
    global _last_heartbeat
    if not enabled():
        return
    now = time.monotonic()
    if now - _last_heartbeat < 15:
        return
    _last_heartbeat = now
    try:
        emit("heartbeat")
    except OSError:
        # Telemetry must never interrupt the game task.
        pass


def navigation_recovered(stage):
    """Report a confirmed save-and-reenter recovery without masking task errors."""
    try:
        emit("navigation_recovered", stage=stage)
    except OSError:
        # Recovery has already happened; a missing observer file must not undo it.
        pass
