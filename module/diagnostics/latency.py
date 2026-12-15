"""Local, opt-in latency tracing. No OCR text or input contents are recorded."""
import contextvars
import functools
import io
import json
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_context = contextvars.ContextVar("latency_context", default={})
_image = contextvars.ContextVar("latency_image", default=None)
_last_frame = contextvars.ContextVar("latency_last_frame", default=None)
_room = contextvars.ContextVar("latency_room", default=None)
_lock = threading.Lock()
_stream = None
_enabled = None
_sequence = 0
_pending_inputs = []
_bytes = 0
_part = 0
_frames = 0
_stored_bytes = None
_stored_frames = None
_writes = 0
_last_flush = 0.0
MAX_LOG_BYTES = 4 * 1024 * 1024
MAX_FRAMES = 6
MAX_STORAGE_BYTES = 32 * 1024 * 1024
SLOW_LOG_RESERVE = 256 * 1024


def request_matches(root, sha, now=None):
    try:
        data = json.loads((Path(root) / ".harness" / "latency-request.json").read_text(encoding="utf-8"))
        return data["sha"] == sha and (time.time() if now is None else now) < float(data["expires_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _load_storage():
    global _stored_bytes, _stored_frames
    if _stored_bytes is None:
        directory = ROOT / ".harness" / "latency"
        files = list(directory.glob("*")) if directory.exists() else []
        _stored_bytes = sum(path.stat().st_size for path in files if path.is_file())
        _stored_frames = sum(path.suffix == ".png" for path in files)


def enabled():
    global _enabled
    if _enabled is None:
        _enabled = os.environ.get("M7A_LATENCY_TRACE") == "1"
        # A dashboard single-run can opt in once, for exactly the committed
        # checkout. An expired or mismatched request never enables tracing.
        request = ROOT / ".harness" / "latency-request.json"
        if not _enabled and os.environ.get("M7A_N150_FRESH_ONCE") == "1":
            try:
                data = json.loads(request.read_text(encoding="utf-8"))
                if time.time() < float(data["expires_at"]):
                    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                                         text=True, timeout=5, check=True).stdout.strip()
                    if sha == data["sha"]:
                        consumed = request.with_name(f"latency-request-{os.getpid()}.consumed")
                        request.rename(consumed)
                        _enabled = True
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                pass
    return _enabled


def _id():
    global _sequence
    with _lock:
        _sequence += 1
        return _sequence


def _write(event):
    global _stream, _bytes, _part, _stored_bytes, _writes, _last_flush
    if not enabled():
        return
    try:
        with _lock:
            _load_storage()
            line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
            size = len(line.encode("utf-8"))
            slow = event.get("phase") == "ocr_inference" and event.get("wall_ns", 0) >= 20_000_000_000
            limit = MAX_STORAGE_BYTES if slow else MAX_STORAGE_BYTES - SLOW_LOG_RESERVE
            if _stored_bytes + size > limit:
                return
            if _stream is None or _bytes >= MAX_LOG_BYTES:
                if _part >= 3:
                    if not slow or _bytes + size > MAX_LOG_BYTES + SLOW_LOG_RESERVE:
                        return
                else:
                    if _stream is not None:
                        _stream.close()
                    directory = ROOT / ".harness" / "latency"
                    directory.mkdir(parents=True, exist_ok=True)
                    _part += 1
                    _stream = (directory / f"{os.getpid()}-{time.time_ns()}-{_part}.jsonl").open("a", encoding="utf-8")
                    _bytes = 0
            _stream.write(line)
            _writes += 1
            now = time.monotonic()
            if slow or _writes >= 32 or now - _last_flush >= 1:
                _stream.flush()
                _writes = 0
                _last_flush = now
            _bytes += size
            _stored_bytes += size
    except (OSError, ValueError, TypeError):
        # Diagnostics must never change game behavior.
        pass


def _resources():
    try:
        import psutil
        process = psutil.Process()
        memory = psutil.virtual_memory()
        return {"rss": process.memory_info().rss, "system_available": memory.available,
                "system_cpu_percent": psutil.cpu_percent(interval=None),
                "process_cpu_seconds": sum(process.cpu_times()[:2]),
                "threads": process.num_threads()}
    except Exception:
        return {}


def _save_frame(image, call):
    global _frames, _stored_bytes, _stored_frames
    if not hasattr(image, "copy") or _frames >= MAX_FRAMES:
        return None
    try:
        from PIL import Image, ImageDraw
        if not isinstance(image, Image.Image):
            return None
        from tools.localization.du_recognition import korean_viewport
        frame = image.convert("RGB")
        # Account identifiers can sit at the bottom of a letterboxed viewport.
        _, top, _, height = korean_viewport(frame)
        redact_from = min(int(frame.height * .85), int((top + height * .88) * frame.height))
        ImageDraw.Draw(frame).rectangle((0, redact_from, frame.width, frame.height), fill="black")
        directory = ROOT / ".harness" / "latency"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"slow-{os.getpid()}-{call}.png"
        buffer = io.BytesIO()
        frame.save(buffer, format="PNG")
        with _lock:
            _load_storage()
            if (_stored_frames >= MAX_FRAMES
                    or _stored_bytes + buffer.tell() > MAX_STORAGE_BYTES - SLOW_LOG_RESERVE):
                return None
            path.write_bytes(buffer.getvalue())
            _stored_bytes += buffer.tell()
            _stored_frames += 1
            _frames += 1
        return path.name
    except Exception:
        return None


@contextmanager
def span(phase, *, frame=None, image=None, **details):
    if not enabled():
        yield details
        return
    parent = _context.get()
    call = _id()
    context = {**parent, "call_id": call, "parent_id": parent.get("call_id")}
    if (frame is None and _last_frame.get() is not None
            and (not parent.get("frame_id") or parent.get("_observed") != _last_frame.get())):
        context["frame_id"] = _last_frame.get()
    context["_observed"] = _last_frame.get()
    room = details.pop("room", None)
    if room is not None:
        context["room"] = room
    elif "room" not in context and _room.get() is not None:
        context["room"] = _room.get()
    if frame is not None:
        context["frame_id"] = frame
    token = _context.set(context)
    start = time.perf_counter_ns()
    cpu = time.process_time_ns()
    try:
        yield details
    finally:
        elapsed = time.perf_counter_ns() - start
        event = {**{key: value for key, value in context.items() if key != "_observed"},
                 "phase": phase, "start_ns": start, "wall_ns": elapsed,
                 "process_cpu_ns": time.process_time_ns() - cpu, **details}
        if _last_frame.get() != context.get("_observed") and _last_frame.get() != context.get("frame_id"):
            event["end_frame_id"] = _last_frame.get()
        if elapsed >= 20_000_000_000:
            event["resources_after"] = _resources()
            if image is not None:
                event["frame_file"] = _save_frame(image, call)
        _write(event)
        _context.reset(token)


def traced(phase):
    def decorate(function):
        @functools.wraps(function)
        def wrapped(*args, **kwargs):
            if not enabled():
                return function(*args, **kwargs)
            import sys
            caller = sys._getframe(1)
            stage = getattr(args[0], "current_stage", None) if args else None
            match = re.match(r"^(\d{1,2}/\d{1,2})(?:\||$)", stage) if isinstance(stage, str) else None
            if args and hasattr(args[0], "current_stage"):
                _room.set(match.group(1) if match else None)
            with span(phase, function=function.__qualname__,
                      room=match.group(1) if match else None,
                      caller=f"{Path(caller.f_code.co_filename).name}:{caller.f_code.co_name}"):
                return function(*args, **kwargs)
        return wrapped
    return decorate


def capture(function):
    @functools.wraps(function)
    def wrapped(self, *args, **kwargs):
        if not enabled():
            return function(self, *args, **kwargs)
        frame = f"{os.getpid()}-{getattr(self, '_screenshot_seq', 0) + 1}"
        with span("capture", frame=frame, crop=kwargs.get("crop", args[0] if args else None)):
            result = function(self, *args, **kwargs)
        if result:
            _last_frame.set(frame)
            observed(frame)
        return result
    return wrapped


def image_request(function):
    @functools.wraps(function)
    def wrapped(self, *args, **kwargs):
        if not enabled():
            return function(self, *args, **kwargs)
        frame = f"{os.getpid()}-{getattr(self, '_screenshot_seq', 0)}"
        _last_frame.set(frame)
        token = _image.set(getattr(self, "screenshot", None))
        try:
            import sys
            caller = sys._getframe(1)
            with span("image_ocr", frame=frame, regions=kwargs.get("regions"), cache="none",
                      caller=f"{Path(caller.f_code.co_filename).name}:{caller.f_code.co_name}"):
                return function(self, *args, **kwargs)
        finally:
            _image.reset(token)
    return wrapped


def inference(function):
    @functools.wraps(function)
    def wrapped(self, img, *args, **kwargs):
        if not enabled():
            return function(self, img, *args, **kwargs)
        shape = getattr(img, "shape", getattr(img, "size", None))
        with span("ocr_inference", image=_image.get(), shape=shape,
                  engine=getattr(self, "_resolved_mode", "unknown"), cache="none"):
            return function(self, img, *args, **kwargs)
    return wrapped


def input_method(name, method):
    @functools.wraps(method)
    def wrapped(*args, **kwargs):
        if not enabled():
            return method(*args, **kwargs)
        with span("input", method=name) as details:
            try:
                result = method(*args, **kwargs)
                details["outcome"] = "returned_false" if result is False else "returned"
                return result
            except Exception:
                details["outcome"] = "raised"
                raise
            finally:
                with _lock:
                    _pending_inputs.append(_context.get().get("call_id"))
                    del _pending_inputs[:-32]
    return wrapped


def observed(frame):
    if enabled() and _pending_inputs:
        with _lock:
            pending = list(_pending_inputs)
            _pending_inputs.clear()
        _write({"phase": "next_observation", "frame_id": frame, "input_call_ids": pending,
                "at_ns": time.perf_counter_ns()})
