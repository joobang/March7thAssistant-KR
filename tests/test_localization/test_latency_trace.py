import json
from types import SimpleNamespace

from module.diagnostics import latency
from module.diagnostics.latency_report import summarize


def setup_trace(monkeypatch, tmp_path, enabled=True):
    monkeypatch.setattr(latency, "ROOT", tmp_path)
    monkeypatch.setattr(latency, "_enabled", enabled)
    monkeypatch.setattr(latency, "_stream", None)
    monkeypatch.setattr(latency, "_bytes", 0)
    monkeypatch.setattr(latency, "_part", 0)
    monkeypatch.setattr(latency, "_frames", 0)
    monkeypatch.setattr(latency, "_stored_bytes", None)
    monkeypatch.setattr(latency, "_stored_frames", None)
    monkeypatch.setattr(latency, "_pending_inputs", [])


def events(tmp_path):
    if latency._stream is not None and not latency._stream.closed:
        latency._stream.flush()
    return [json.loads(line) for path in (tmp_path / ".harness/latency").glob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()]


def test_trace_disabled_does_not_write(monkeypatch, tmp_path):
    setup_trace(monkeypatch, tmp_path, False)
    with latency.span("test"):
        pass
    assert not (tmp_path / ".harness").exists()


def test_capture_input_and_ocr_are_linked(monkeypatch, tmp_path):
    setup_trace(monkeypatch, tmp_path)
    screen = SimpleNamespace(_screenshot_seq=0, screenshot=object())

    @latency.capture
    def capture(self):
        self._screenshot_seq += 1
        return True

    @latency.image_request
    def request(self, **kwargs):
        return "result"

    send = latency.input_method("press_key", lambda key: key)
    assert capture(screen)
    assert request(screen, regions=[(1, 2, 3, 4)]) == "result"
    assert send("private text") == "private text"
    assert capture(screen)
    rows = events(tmp_path)
    image = next(row for row in rows if row["phase"] == "image_ocr")
    first = next(row for row in rows if row["phase"] == "capture")
    sent = next(row for row in rows if row["phase"] == "input")
    observed = next(row for row in rows if row["phase"] == "next_observation")
    assert image["frame_id"] == first["frame_id"]
    assert observed["input_call_ids"] == [sent["call_id"]]
    assert observed["frame_id"] != first["frame_id"]
    assert "private text" not in json.dumps(rows)
    latency._stream.close()


def test_nested_spans_and_slow_evidence(monkeypatch, tmp_path):
    setup_trace(monkeypatch, tmp_path)
    ticks = iter([0, 1, 21_000_000_001, 21_000_000_002])
    monkeypatch.setattr(latency.time, "perf_counter_ns", lambda: next(ticks))
    monkeypatch.setattr(latency, "_resources", lambda: {"rss": 123})
    monkeypatch.setattr(latency, "_save_frame", lambda image, call: "redacted.png")
    with latency.span("decision", frame="frame-1"):
        with latency.span("ocr_inference", image=object()):
            pass
    rows = events(tmp_path)
    inference, decision = rows
    assert inference["parent_id"] == decision["call_id"]
    assert inference["frame_id"] == "frame-1"
    assert inference["frame_file"] == "redacted.png"
    assert inference["resources_after"]["rss"] == 123
    latency._stream.close()


def test_log_volume_is_bounded(monkeypatch, tmp_path):
    setup_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(latency, "MAX_LOG_BYTES", 1)
    for _ in range(10):
        with latency.span("test"):
            pass
    assert len(list((tmp_path / ".harness/latency").glob("*.jsonl"))) == 3
    latency._write({"phase": "ocr_inference", "wall_ns": 21_000_000_000})
    assert any(row["phase"] == "ocr_inference" for row in events(tmp_path))
    latency._stream.close()


def test_request_requires_matching_commit_and_expires(monkeypatch, tmp_path):
    setup_trace(monkeypatch, tmp_path)
    monkeypatch.setattr(latency, "_enabled", None)
    monkeypatch.setenv("M7A_N150_FRESH_ONCE", "1")
    monkeypatch.delenv("M7A_LATENCY_TRACE", raising=False)
    request = tmp_path / ".harness/latency-request.json"
    request.parent.mkdir()
    request.write_text(json.dumps({"sha": "expected", "expires_at": latency.time.time() + 60}))
    monkeypatch.setattr(latency.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="other"))
    assert not latency.enabled()
    assert request.exists()
    monkeypatch.setattr(latency, "_enabled", None)
    monkeypatch.setattr(latency.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="expected"))
    assert latency.enabled()
    assert not request.exists()
    monkeypatch.setattr(latency, "_enabled", None)
    request.write_text(json.dumps({"sha": "expected", "expires_at": latency.time.time() - 1}))
    assert not latency.enabled()


def test_report_separates_slow_inference_from_parent_spans():
    report = summarize([
        {"phase": "ocr_inference", "wall_ns": 21_000_000_000, "call_id": 2},
        {"phase": "runtime_call", "wall_ns": 21_000_000_000, "call_id": 3},
        {"phase": "next_observation", "frame_id": "next"},
    ])
    assert report["phases"]["ocr_inference"]["count"] == 1
    assert [row["call_id"] for row in report["slow_inference"]] == [2]


def test_slow_frames_are_redacted_and_limited(monkeypatch, tmp_path):
    from PIL import Image

    setup_trace(monkeypatch, tmp_path)
    image = Image.new("RGB", (400, 500), "white")
    names = [latency._save_frame(image, i) for i in range(7)]
    assert names[-1] is None
    with Image.open(tmp_path / ".harness/latency" / names[0]) as saved:
        assert saved.getpixel((0, 499)) == (0, 0, 0)
    assert image.getpixel((0, 499)) == (255, 255, 255)
