"""Replay saved DU frames without creating a game controller or sending input.

Run from the repository root with the same Python environment as the GUI.
The manifest paths refer to local evidence retained by the harness.
"""
import argparse
import importlib
import hashlib
import json
import os
import platform
import statistics
import sys
import time
import traceback
from pathlib import Path
from types import ModuleType

from PIL import Image, ImageDraw


RUN = "4c83f48b70b64ab3a29d0984821593c8"
FRAMES = (
    (f".harness/{RUN}-12/diag-du-00004-1797315858635920800.png", "10/13", True, False),
    (f".harness/{RUN}-11/last-normal.png", "10/13", False, False),
    ("userdata/logs/screenshots/du-00093-1797322357802146100.png", "11/13", True, False),
    ("userdata/logs/screenshots/du-00104-1797322388541666700.png", "11/13", False, True),
    (f".harness/{RUN}-15/last-normal.png", "13/13", False, False),
    (f".harness/{RUN}-15/reward_received.png", None, False, False),
)


def load_offline_runtime():
    # Import the real Automation methods without constructing its global
    # instance, which would otherwise initialize a game input handler.
    package = ModuleType("module.automation")
    package.__path__ = [str(Path("module/automation").resolve())]
    sys.modules[package.__name__] = package
    implementation = importlib.import_module("module.automation.automation")
    automation = object.__new__(implementation.Automation)
    from module.logger import log

    automation.logger = log
    automation.img_cache = {}
    automation._debug_initialized = False
    automation.screenshot_scale_factor = 1
    automation.screenshot_pos = (0, 0)
    automation.ocr_result = []
    automation.take_screenshot = lambda *args, **kwargs: True

    def reject_input(*args, **kwargs):
        raise RuntimeError("Replay attempted to send game input")

    for name in implementation._INPUT_METHODS + ("click_element_with_pos",):
        setattr(automation, name, reject_input)
    package.auto = automation
    from tasks.weekly.divergent_universe import DivergentUniverse
    from module.ocr import ocr

    return automation, DivergentUniverse(), ocr


def instrument(owner, name, records, label):
    original = getattr(owner, name)

    def measured(*args, **kwargs):
        start = time.perf_counter()
        cpu = time.process_time()
        try:
            return original(*args, **kwargs)
        finally:
            records.append({
                "phase": label,
                "wall_ms": round((time.perf_counter() - start) * 1000, 2),
                "process_cpu_ms": round((time.process_time() - cpu) * 1000, 2),
                "caller": sys._getframe(1).f_code.co_name,
                "call_path": [f"{entry.filename}:{entry.lineno}:{entry.name}"
                              for entry in traceback.extract_stack(limit=14)[:-1]
                              if Path(entry.filename).name in
                              {"du_recognition.py", "divergent_universe.py", "automation.py",
                               "ocr.py", "du_latency_replay.py"}],
                "regions": kwargs.get("regions"),
                "shape": list(getattr(args[0], "shape", ())) if args else [],
                "cache": "none",
            })

    setattr(owner, name, measured)


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, __import__("math").ceil(len(ordered) * fraction) - 1))] if ordered else None


class CheckpointMeasured(Exception):
    """Stop before any navigation or input can occur."""


def measure_checkpoint(task, mode):
    original = task.korean_sleeping_door_checkpoint_unchanged
    observed = {}

    def checkpoint(frame, *, observed_stage):
        observed["stage"] = (f"{observed_stage.current}/{observed_stage.total}"
                             if observed_stage else None)
        observed["suppressed"] = (original(frame) if mode == "legacy"
                                  else original(frame, observed_stage=observed_stage))
        raise CheckpointMeasured

    task.korean_sleeping_door_checkpoint_unchanged = checkpoint
    try:
        try:
            # A candidate is supplied so the boundary navigation branch is
            # never entered. The wrapper stops before further processing.
            task.process_random_door(initial_result=((0, 0), (1, 1)))
        except CheckpointMeasured:
            pass
        else:
            raise RuntimeError("Checkpoint was not reached")
    finally:
        task.korean_sleeping_door_checkpoint_unchanged = original
    return observed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--checkpoint-mode", choices=("legacy", "reuse"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    os.environ["M7A_GAME_LANGUAGE"] = "ko_KR"
    automation, task, ocr = load_offline_runtime()
    records = []
    instrument(ocr, "instance_ocr", records, "ocr_init")
    instrument(ocr, "_infer", records, "ocr_inference")
    instrument(ocr, "run", records, "ocr_request_return")
    instrument(automation, "perform_ocr", records, "image_and_ocr")
    from tools.localization import du_recognition as du

    results = []
    cases = [(path, stage, marker, f, False) for path, stage, marker, f in FRAMES]
    if args.checkpoint_mode:
        cases = [case for case in cases if case[1] in ("10/13", "11/13")]
        # Controlled missing-HUD case, derived from a saved frame.
        cases.append((*cases[0][:4], True))
    for repeat in range(args.repeat):
        for path, expected_stage, expected_marker, expected_f, masked in cases:
            records.clear()
            start = time.perf_counter()
            with Image.open(path) as source:
                automation.screenshot = source.convert("RGB")
            if masked:
                image = automation.screenshot
                x, y, w, h = du.area_in_viewport(du.n150_area(0, 0, 500, 100), du.korean_viewport(image))
                width, height = image.size
                ImageDraw.Draw(image).rectangle((int(x * width), int(y * height),
                                                 int((x + w) * width), int((y + h) * height)),
                                                fill="black")
            capture_ms = (time.perf_counter() - start) * 1000
            task.current_stage = f"{expected_stage}|第三位面|事件" if expected_stage else ""
            start = time.perf_counter()
            if args.checkpoint_mode:
                current = int(expected_stage.split("/")[0])
                task._korean_sleeping_door_checkpoint = (((current, 13), 3, "event"), None)
                decision = measure_checkpoint(task, args.checkpoint_mode)
                decision_ms = (time.perf_counter() - start) * 1000
                results.append({"frame": path, "frame_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                                "repeat": repeat, "masked": masked,
                                "mode": args.checkpoint_mode, "decision": decision,
                                "capture_ms": round(capture_ms, 2),
                                "decision_ms": round(decision_ms, 2),
                                "input_requests": 0, "phases": list(records)})
                print(json.dumps({k: v for k, v in results[-1].items() if k != "phases"},
                                 ensure_ascii=False), flush=True)
                continue
            frame = task.korean_frame(capture=True)
            stage = frame.stage()
            marker = bool(frame.unknown_event_boxes())
            prompt = frame.world_event_prompt("f")
            f_visible = bool(task.interact_prompt("f", compact=True, threshold=0.55))
            door = bool(frame.find("world_door", "open"))
            sleeping = frame.has_sleeping_door()
            decision_ms = (time.perf_counter() - start) * 1000
            results.append({
                "frame": path, "frame_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                "repeat": repeat, "expected_stage": expected_stage,
                "expected_marker": expected_marker, "expected_f": expected_f,
                "stage": f"{stage.current}/{stage.total}" if stage else None,
                "marker": marker, "f": f_visible, "event_prompt": prompt,
                "open_door": door, "sleeping_door": sleeping,
                "capture_ms": round(capture_ms, 2),
                "decision_ms": round(decision_ms, 2),
                "input_requests": 0, "phases": list(records),
            })
            print(json.dumps({k: v for k, v in results[-1].items() if k != "phases"},
                             ensure_ascii=False), flush=True)
    for item in results:
        image_ocr_ms = sum(p["wall_ms"] for p in item["phases"] if p["phase"] == "image_and_ocr")
        item["decision_excluding_image_ocr_ms"] = round(item["decision_ms"] - image_ocr_ms, 2)
        item["ocr_request_count"] = sum(p["phase"] == "ocr_request_return" for p in item["phases"])
    timings = [phase["wall_ms"] for item in results for phase in item["phases"]
               if phase["phase"] == "ocr_inference"]
    report = {"frames": results, "ocr_calls": len(timings),
              "runtime": {"platform": platform.platform(), "python": platform.python_version(),
                          "ocr_selected": ocr._selected_mode, "ocr_resolved": ocr._resolved_mode},
              "ocr_p50_ms": statistics.median(timings) if timings else None,
              "ocr_p95_ms": percentile(timings, .95), "ocr_max_ms": max(timings, default=None),
              "limitations": "Saved images; capture_ms is file loading, input is rejected. "
                             "Inference includes RapidOCR output conversion; native queue time is not separately visible. "
                             "No live transitions or YOLO navigation."}
    decisions = [item["decision_ms"] for item in results]
    report.update(decision_p50_ms=statistics.median(decisions),
                  decision_p95_ms=percentile(decisions, .95), decision_max_ms=max(decisions))
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
