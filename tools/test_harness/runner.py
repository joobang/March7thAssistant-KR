"""Supervise the real N150 GUI and validate each new normal exploration."""

import argparse
import base64
from collections import Counter
import ctypes
from datetime import datetime
from functools import partial
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import sys
from threading import Lock, Thread
import time
import uuid
from xml.etree import ElementTree

from tools.test_harness import retention

ROOT = Path(__file__).resolve().parents[2]
RUN_ID = re.compile(r"\d{8}-\d{6}-[a-f0-9]{4}\Z")
ERROR = re.compile(r"Traceback \(most recent call last\)|\| (?:ERROR|CRITICAL) \|.*|차분화 우주 중지[^\r\n]*")
REPAIR_FILES = {"tasks/weekly/divergent_universe.py", "tools/localization/du_recognition.py"}
PROTECTED = ("du_observer", "prepare_korean_fresh_exploration", "def check_korean_settlement",
             "def finish_korean_run", "self.result =", "record_completed_run", "M7A_N150_VERIFY_SAVED")
PYTEST = ["tests/test_tasks/test_divergent_stage_recovery.py",
          "tests/test_tasks/test_divergent_stale_cycle.py", "tests/test_harness"]
REPLAY = "tests/test_localization/test_du_replay.py"
TITLE = "차분화 우주 일반 연산"
VALIDATION_PHASES = {
    "baseline.log": "기준본 OCR 재생",
    "validation.log": "하네스·구역 복구 테스트",
    "candidate.log": "후보 패치 OCR 재생",
}


class Failure(Exception):
    pass


class Blocked(Exception):
    pass


class CheckpointUnavailable(Exception):
    """The saved exploration cannot reproduce the interrupted room."""


class RepairRetry(Exception):
    """A failed candidate that can be revised without restarting the GUI."""


class CommandTimeout(Blocked):
    pass


def repairable(reason):
    return not any(word in reason for word in ("연결 끊", "로그인", "서버와", "보상 수령 증거 불충분"))


def read_tail(path, limit=6000):
    if not path.is_file():
        return ""
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - limit))
        return stream.read(limit).decode("utf-8", errors="replace")


def validation_output(path):
    try:
        with path.open("rb") as stream:
            length = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, length - 8192))
            tail = stream.read().decode("utf-8", errors="replace")
    except OSError:
        return None, None, None
    percentages = re.findall(r"\[\s*(\d{1,3})%\]", tail)
    tests = re.findall(r"(?m)^(tests[\\/]\S+::\S+)", tail)
    return length, int(percentages[-1]) if percentages else None, tests[-1] if tests else None


def repair_source(path, reason, retry, room=None):
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) <= 1800:
        return "\n".join(f"{index + 1}: {line}" for index, line in enumerate(lines))
    message = reason.rsplit("|", 1)[-1].split("중지.", 1)[-1].strip().rstrip(".")
    terms = set(re.findall(r"[가-힣]{2,}|[a-zA-Z_]{4,}", message.casefold()))
    matches = [index for index, line in enumerate(lines) if message and message in line]
    radius = min(180, 70 + 35 * retry)
    selected = set(range(min(140, len(lines))))
    if path.name == "divergent_universe.py" and room:
        anchors = (
            "def loop(", "du_observer.observe(frame, stage, auto.screenshot)",
            "def check_korean_navigation_watchdog(", "def recover_korean_navigation(",
            "def process_event_stage(", "open_korean_door(frame, stage)",
            "process_event_stage(last_progress=last_progress)", "incomplete_world_objective",
        )
        matches.extend(index for index, line in enumerate(lines)
                       if any(anchor in line for anchor in anchors))
        # Door stalls need the implementations, not just the call sites. Keep
        # these excerpts ahead of generic matches so the context budget cannot
        # accidentally omit them on a late repair attempt.
        door_methods = ("detect_random_door", "open_korean_door", "process_random_door")
        for index, line in enumerate(lines):
            if any(line.startswith(f"    def {name}(") for name in door_methods):
                selected_start = max(0, index - 20)
                selected_end = min(len(lines), index + 241)
                selected.update(range(selected_start, selected_end))
                matches.append(index)
    related = sorted(((sum(term in line.casefold() for term in terms), index)
                      for index, line in enumerate(lines)), reverse=True)
    matches.extend(index for score, index in related[:16] if score >= 2)
    for index in matches:
        selected.update(range(max(0, index - radius), min(len(lines), index + radius + 1)))
        if len(selected) >= 1500:
            break
    if not matches:
        selected.update(range(140, min(850 + 140 * retry, len(lines))))
    excerpts = []
    previous = -1
    for index in sorted(selected):
        if index != previous + 1:
            excerpts.append(f"[resumes at source line {index + 1}]")
        excerpts.append(f"{index + 1}: {lines[index]}")
        previous = index
    excerpts.append("[End of excerpts. Omitted lines are unchanged.]")
    return "\n".join(excerpts)


def load(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, PermissionError, ValueError):
        return default


def put(path, value):
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    scratch.replace(path)


def git(*args, root=ROOT):
    return subprocess.check_output(["git", *args], cwd=root).decode("utf-8").strip()


def stamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def version(root, python):
    paths = git("ls-files", "-z", "--", "app.py", "main.py", "app", "module", "tasks",
                "tools", "utils", "assets", "localization", root=root).split("\0")
    fingerprint = hashlib.sha256()
    for name in paths:
        if name and (root / name).is_file():
            fingerprint.update(name.encode() + b"\0")
            with (root / name).open("rb") as stream:
                fingerprint.update(hashlib.file_digest(stream, "sha256").digest())
    with python.open("rb") as executable:
        fingerprint.update(hashlib.file_digest(executable, "sha256").digest())
    return {"sha": git("rev-parse", "HEAD", root=root), "runtime": fingerprint.hexdigest()}


class Progress:
    def __init__(self, now, checkpoint=None):
        self.checkpoint = tuple(checkpoint) if checkpoint else None
        if self.checkpoint and not (len(self.checkpoint) == 2
                                    and all(type(value) is int for value in self.checkpoint)
                                    and 1 <= self.checkpoint[0] <= self.checkpoint[1] == 13):
            raise CheckpointUnavailable("저장 구역 정보가 13구역 일반 연산과 일치하지 않습니다.")
        self.checkpoint_seen = False
        self.checkpoint_advanced = False
        self.phase = "startup"
        self.last = self.sample = now
        self.first_combat = None
        self.room = self.objective = None
        self.fresh = self.launched = self.settled = self.reward = self.returned = False
        self.visited = set()
        self.goals = {}
        self.total = 13

    def update(self, event, now):
        name = event["event"]
        self.sample = now
        if name == "fresh_ready":
            self.fresh = True
        elif name == "navigation_recovered":
            self.phase = "room"
            self.last = now
        elif name == "launch":
            self.launched = self.fresh and event["mode"] == "normal"
            self.last = now
        elif name == "combat":
            if self.first_combat is None:
                self.first_combat = now
            self.phase = name
        elif name == "room":
            self.phase = name
            room, goal = event.get("room"), event.get("objective")
            if not self.settled and room and 1 <= room[0] <= room[1]:
                if self.checkpoint:
                    previous, total = self.checkpoint
                    if not self.checkpoint_seen:
                        if room[1] != total or room[0] < previous:
                            raise CheckpointUnavailable(f"저장 구역 {previous}/{total}보다 앞선 진행을 확인할 수 없습니다 ({room[0]}/{room[1]}).")
                        self.checkpoint_seen = True
                        self.visited.update(range(1, room[0]))
                        self.checkpoint_advanced = room[0] > previous
                        self.last = now
                    elif room[1] == total and room[0] > previous:
                        self.checkpoint_advanced = True
                if ((self.launched or self.checkpoint_seen)
                        and room[1] == self.total and room[0] == len(self.visited) + 1):
                    self.visited.add(room[0])
                    self.last = now
                    self.first_combat = None
                self.room = room
                self.objective = self.goals.get(tuple(room))
                if goal and 0 <= goal[0] <= goal[1]:
                    if self.objective is None or goal[0] > self.objective[0]:
                        self.last = now if goal[0] > 0 else self.last
                        self.objective = goal
                        self.goals[tuple(room)] = goal
                        if goal[0] > 0:
                            self.first_combat = None
        elif name == "settled":
            self.phase = name
            self.settled = len(self.visited) == self.total and bool(event.get("frame"))
            self.last = now
        elif name == "reward_received":
            self.reward = self.settled and not self.returned and bool(event.get("frame"))
        elif name == "returned":
            self.returned = self.reward and event["success"] and bool(event.get("frame"))

    def checkpoint_verified(self):
        if not self.checkpoint_seen:
            return False
        previous, total = self.checkpoint
        return self.checkpoint_advanced or (previous == total and self.returned)

    def done(self):
        return ((self.launched or self.checkpoint_verified())
                and self.visited == set(range(1, self.total + 1)) and self.settled
                and self.reward and self.returned)

    def stalled(self, now, limits):
        if now - self.sample >= limits["sample_seconds"]:
            return "화면 관측 중단"
        if self.phase == "combat" and self.first_combat is not None:
            if now - self.first_combat >= limits["combat_seconds"]:
                return "전투 목표 진행 정지"
        elif now - self.last >= limits["progress_seconds"]:
            return "구역 또는 전투 목표 진행 정지"
        return None


class Store:
    def __init__(self, root):
        self.root = root
        self.lock = Lock()
        self.db = sqlite3.connect(root / "history.sqlite3", check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS timeline "
                        "(id INTEGER PRIMARY KEY, run TEXT, attempt INTEGER, at TEXT, state TEXT, data TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS retention_count (id INTEGER PRIMARY KEY, value INTEGER)")
        self.db.execute("INSERT OR IGNORE INTO retention_count VALUES (1, 0)")
        self.db.commit()

    def add(self, run, attempt, state, message, **info):
        at = stamp()
        row = {"message": message, **info}
        with self.lock, self.db:
            self.db.execute("INSERT INTO timeline(run, attempt, at, state, data) VALUES (?, ?, ?, ?, ?)",
                            (run, attempt, at, state, json.dumps(row, ensure_ascii=False)))
        print(f"{at} {state} {message}", flush=True)

    def latest(self, limit=60):
        with self.lock:
            rows = self.db.execute("SELECT run, attempt, at, state, data FROM timeline "
                                   "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"run": run, "attempt": attempt, "at": at, "state": state, **json.loads(data)}
                for run, attempt, at, state, data in rows]

    def history(self, run):
        with self.lock:
            rows = self.db.execute("SELECT attempt, at, state, data FROM timeline "
                                   "WHERE run = ? ORDER BY id DESC", (run,)).fetchall()
        return [{"run": run, "attempt": attempt, "at": at, "state": state, **json.loads(data)}
                for attempt, at, state, data in rows]

    def completed_runs(self):
        with self.lock:
            return self.db.execute(
                "SELECT COUNT(DISTINCT run) + (SELECT value FROM retention_count WHERE id = 1) "
                "FROM timeline WHERE state = 'SUCCESS'"
            ).fetchone()[0]


def valid_patch(patch):
    names = set()
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            header = re.fullmatch(r"diff --git a/(\S+) b/(\S+)", line)
            if not header or header[1] != header[2] or header[1] not in REPAIR_FILES:
                return False
            names.add(header[1])
        elif line.startswith(("new file mode", "deleted file mode", "rename ", "copy ", "GIT binary patch",
                              "old mode", "new mode")):
            return False
        elif line[:1] in {"+", "-"} and not line.startswith(("+++", "---")):
            if any(mark in line for mark in PROTECTED):
                return False
    return bool(names)


def replay_report(report):
    entries = {}
    for case in ElementTree.parse(report).iter("testcase"):
        key = case.attrib["classname"], case.attrib["name"]
        if case.find("error") is not None:
            raise Blocked("OCR 재생 테스트 수집 또는 실행 오류")
        entries[key] = ("failed" if case.find("failure") is not None
                        else "skipped" if case.find("skipped") is not None else "passed")
    if not entries:
        raise Blocked("OCR 재생 테스트 결과가 비어 있습니다.")
    return entries


REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,95}\Z")


class CodexSettings:
    def __init__(self, data, cache=None):
        self.path = data / "codex-settings.json"
        self.cache = cache if cache is not None else (
            Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "models_cache.json")
        self.lock = Lock()

    def models(self):
        cache = load(self.cache, {})
        catalog = {}
        entries = cache.get("models", ()) if isinstance(cache, dict) else ()
        for entry in entries if isinstance(entries, list) else ():
            if not isinstance(entry, dict):
                continue
            slug = entry.get("slug", "")
            if entry.get("visibility") == "list" and isinstance(slug, str) and MODEL_ID.fullmatch(slug):
                levels = entry.get("supported_reasoning_levels") or ()
                catalog[slug] = {level.get("effort") for level in levels if isinstance(level, dict)}
        return catalog

    def current(self):
        with self.lock:
            stored = load(self.path, {})
        if not isinstance(stored, dict):
            return "", ""
        model = stored.get("model", "")
        effort = stored.get("reasoning_effort", "")
        return (model if isinstance(model, str) and MODEL_ID.fullmatch(model) else "",
                effort if effort in REASONING_EFFORTS else "")

    def save(self, model, effort):
        catalog = self.models()
        if model and model not in catalog:
            raise ValueError("Codex CLI에서 제공하는 모델을 선택해 주세요.")
        if effort and (effort not in REASONING_EFFORTS or (model and effort not in catalog[model])):
            raise ValueError("선택한 모델에서 지원하는 추론 강도를 선택해 주세요.")
        with self.lock:
            put(self.path, {"model": model, "reasoning_effort": effort})


class Harness:
    def __init__(self, limits):
        import psutil

        self.psutil = psutil
        self.limits = limits
        self.root = Path(limits.get("install") or ROOT).resolve()
        self.python = Path(limits.get("python") or self.root / ".venv/Scripts/python.exe").resolve()
        self.data = self.root / ".harness"
        self.data.mkdir(exist_ok=True)
        self.codex_settings = CodexSettings(self.data)
        self.lease = (self.data / "runner.lock").open("a+b")
        if sys.platform == "win32":
            import msvcrt
            try:
                self.lease.seek(0)
                msvcrt.locking(self.lease.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise SystemExit("이 설치 경로에서 이미 하네스가 실행 중입니다.") from error
        self.store = Store(self.data)
        self.run = None
        self.attempt = 0
        self.control = Lock()
        self.thread = None
        self.command = None

    def record(self, state, message, **fields):
        self.store.add(self.run, self.attempt, state, message, **fields)

    def request(self, action):
        with self.control:
            active = self.thread and self.thread.is_alive()
            if action in {"start", "resume"} and not active:
                previous = load(self.data / "result.json", {})
                continuing = action == "resume" and previous.get("state") in {
                    "RUNNING", "PAUSED", "BLOCKED", "STOPPED",
                }
                self.run = previous["run"] if continuing else uuid.uuid4().hex
                self.attempt = previous["attempt"] if continuing else 0
                self.continuing = continuing
                self.command = None
                self.thread = Thread(target=self.campaign, daemon=True)
                self.thread.start()
            elif active and action in {"pause", "stop"}:
                self.command = action

    def check(self):
        if self.command:
            raise InterruptedError(self.command)
        if time.monotonic() >= self.deadline:
            raise Blocked("전체 실행 시간 한도에 도달했습니다.")

    def existing_gui(self):
        for process in self.psutil.process_iter(["cmdline"]):
            command = process.info["cmdline"] or []
            if any(arg.lower() == str(self.root / "app.py").lower() for arg in command):
                return process.pid
        return None

    def launch(self, folder, *, verify_saved=False):
        if not self.python.is_file() or not (self.root / "app.py").is_file():
            raise Blocked("실제 N150의 Python 또는 app.py 경로를 확인할 수 없습니다.")
        if sys.platform == "win32" and not ctypes.windll.shell32.IsUserAnAdmin():
            raise Blocked("실제 GUI 재시작에 Windows 관리자 토큰이 필요합니다. 관리자 권한으로 하네스를 실행해 주세요.")
        if pid := self.existing_gui():
            self.record("RESTARTING", f"이전 삼칠이 GUI(PID {pid}) 종료 대기")
            deadline = time.monotonic() + self.limits["startup_seconds"]
            while self.existing_gui():
                self.check()
                if time.monotonic() >= deadline:
                    raise Blocked(f"기존 삼칠이 GUI(PID {pid})가 열려 있습니다. 종료한 뒤 재개해 주세요.")
                time.sleep(1)
        outfile = (folder / "gui.log").open("wb")
        try:
            env = {**os.environ, "M7A_N150_GUI_SESSION_DIR": str(folder), "PYTHONUTF8": "1"}
            env["M7A_N150_VERIFY_SAVED"] = "1" if verify_saved else "0"
            self.gui = subprocess.Popen([str(self.python), str(self.root / "app.py"), "--no-silent"],
                                        cwd=self.root, stdout=outfile, stderr=subprocess.STDOUT, env=env)
        finally:
            outfile.close()
        self.gui_pid = None
        deadline = time.monotonic() + self.limits["startup_seconds"]
        while time.monotonic() < deadline:
            self.check()
            status = load(folder / "status.json", {})
            if status.get("state") == "ready":
                for key, path in {"cwd": self.root, "app": self.root / "app.py",
                                  "executable": self.python,
                                  "task_interface": self.root / "app/task_interface.py"}.items():
                    if Path(status[key]).resolve() != path.resolve():
                        raise Blocked(f"실제 GUI 로드 경로가 일치하지 않습니다 ({key}).")
                self.gui_pid = status["pid"]
                process = self.psutil.Process(self.gui_pid)
                status["command_line"] = process.cmdline()
                status["process_cwd"] = process.cwd()
                return status
            if self.gui.poll() is not None:
                break
            time.sleep(0.5)
        raise Blocked("실제 삼칠이 GUI의 시작 확인을 받지 못했습니다. gui.log를 확인하세요.")

    def close_gui(self, folder):
        if not self.gui:
            return
        (folder / "shutdown").touch()
        try:
            self.gui.wait(timeout=self.limits.get("shutdown_seconds", 90))
        except subprocess.TimeoutExpired as error:
            raise Blocked("삼칠이 GUI의 정상 종료가 확인되지 않았습니다.") from error
        if self.gui_pid and self.psutil.pid_exists(self.gui_pid):
            raise Blocked("이전 실제 GUI 프로세스가 아직 실행 중입니다.")

    def monitor(self, folder, status, checkpoint=None):
        progress = Progress(time.monotonic(), checkpoint)
        put(folder / "request.json", {"session": status["session"], "task": "divergent"})
        try:
            self.observe_attempt(folder, status, progress)
        except Failure as error:
            if (checkpoint and not progress.checkpoint_seen
                    and "이어갈 탐사 진도가 표시되지 않았습니다" in str(error)):
                raise CheckpointUnavailable(str(error)) from error
            raise

    def observe_attempt(self, folder, status, progress):
        history = folder / "progress.jsonl"
        offset = 0
        run_log = None
        last_view = None
        verified = False
        self.room = self.objective = None
        while True:
            now = time.monotonic()
            current = load(folder / "status.json", {})
            if self.gui.poll() is not None:
                raise Failure("GUI 비정상 종료")
            if current.get("state") in {"busy", "unavailable", "no_run_record", "expired"}:
                raise Blocked(f"GUI 단일 실행 요청 실패 ({current['state']}).")
            run = None
            if RUN_ID.fullmatch(current.get("run_id", "")):
                run_log = self.root / "userdata/logs/runs" / (current["run_id"] + ".log")
                run = load(run_log.with_suffix(".json"), {})
                if run:
                    put(folder / "run-record.json", run)
            if run and history.exists():
                with history.open("rb") as source:
                    source.seek(offset)
                    while (line := source.readline()).endswith(b"\n"):
                        offset = source.tell()
                        event = json.loads(line)
                        if run and event["pid"] != run["pid"]:
                            raise Blocked("GUI 작업자 PID와 탐사 관측 PID가 일치하지 않습니다.")
                        if event["event"] == "launch":
                            if Path(event["module"]).resolve() != self.root / "tasks/weekly/divergent_universe.py":
                                raise Blocked("차분화 우주 작업 모듈의 로드 경로가 일치하지 않습니다.")
                        before = (progress.room, progress.objective)
                        progress.update(event, now)
                        if (event["event"] == "room" and progress.room
                                and before != (progress.room, progress.objective)
                                and event.get("frame") in {"sample-0.png", "sample-1.png"}):
                            try:
                                shutil.copyfile(folder / event["frame"], folder / "last-normal.png")
                            except OSError:
                                pass
            self.room, self.objective = progress.room, progress.objective
            self.check()
            if progress.checkpoint_verified() and not verified:
                verified = True
                self.record("CHECKPOINT_VERIFIED", "저장 구역을 확인했습니다. 같은 탐사를 계속합니다.",
                            room=progress.room, artifact=folder.name)
            view = progress.phase, progress.room, progress.objective, progress.last
            if view != last_view:
                self.record("RUNNING", "실제 GUI 탐사 진행", room=self.room, objective=self.objective,
                            phase=progress.phase, last_progress=stamp() if last_view is None or view[3] != last_view[3]
                            else self.last_progress, artifact=folder.name)
                if last_view is None or view[3] != last_view[3]:
                    self.last_progress = stamp()
                last_view = view
            if run_log and run_log.is_file():
                with run_log.open("rb") as stream:
                    stream.seek(max(0, run_log.stat().st_size - 65536))
                    tail = stream.read().decode("utf-8", "replace")
                (folder / "task-tail.log").write_text(tail, encoding="utf-8")
                if match := ERROR.search(tail):
                    raise Failure(match.group(0)[-500:])
            if run and run.get("status") == "success":
                if not progress.done():
                    raise Failure("13구역 완주 및 보상 수령 증거 불충분")
                evidence = ("settled", "reward_received", "returned")
                if not progress.checkpoint:
                    evidence += ("launch",)
                if not all((folder / (file + ".png")).is_file() for file in evidence):
                    raise Failure("완주 확인 캡처 누락")
                return
            if run and run.get("status") not in {"running", "success"}:
                raise Failure(run.get("error") or f"작업 종료 ({run.get('status')})")
            if warning := progress.stalled(now, self.limits):
                raise Failure(warning)
            time.sleep(1)

    def run_command(self, command, output, timeout, *, cwd=None, stdin=None):
        deadline = time.monotonic() + timeout
        phase = VALIDATION_PHASES.get(output.name)
        progress = {"phase": phase, "started_at": time.time(), "timeout": timeout}
        heartbeat = 0
        last_length = None
        env = {**os.environ, "PYTHONUTF8": "1", "QT_QPA_PLATFORM": "offscreen"}
        if phase:
            env["PYTHONUNBUFFERED"] = "1"
        with output.open("wb") as destination:
            process = subprocess.Popen(command, cwd=cwd or self.root, stdout=destination,
                                       stderr=subprocess.STDOUT, stdin=stdin, env=env)
            try:
                while process.poll() is None:
                    self.check()
                    now = time.monotonic()
                    if now >= deadline:
                        raise CommandTimeout(f"명령 제한 시간 초과 ({command[0]})")
                    if phase and now >= heartbeat:
                        heartbeat = now + 5
                        progress["heartbeat_at"] = time.time()
                        length, percent, test = validation_output(output)
                        if length is not None and length > 0 and length != last_length:
                            last_length = length
                            progress["output_at"] = progress["heartbeat_at"]
                        if percent is not None:
                            progress["percent"] = percent
                        if test:
                            progress["test"] = test
                        try:
                            put(output.parent / "validation-status.json", progress)
                        except OSError:
                            # Dashboard telemetry must not interrupt the running test.
                            pass
                    time.sleep(1)
                return process.returncode
            finally:
                if process.poll() is None:
                    descendants = self.psutil.Process(process.pid).children(recursive=True)
                    for child in reversed(descendants):
                        try:
                            child.terminate()
                        except self.psutil.NoSuchProcess:
                            pass
                    process.terminate()
                    process.wait(timeout=10)

    def repair_prompt(self, folder, reason, base, retry, feedback):
        prompt = (ROOT / "tools/test_harness/repair_prompt.txt").read_text(encoding="utf-8")
        sections = [prompt, f"Failure: {reason}\nRoom: {self.room} Objective: {self.objective}\nBase: {base}"]
        for name in ("task-tail.log", "gui.log", "progress.jsonl"):
            if excerpt := read_tail(folder / name):
                sections.append(f"--- {name} ---\n{excerpt}")
        for name in sorted(REPAIR_FILES):
            sections.append(f"--- {name} ---\n{repair_source(self.root / name, reason, retry, self.room)}")
        if feedback:
            sections.append(f"--- Previous candidate and validation feedback ---\n{feedback}")
        return "\n\n".join(sections)

    def repair(self, folder, reason, remaining):
        codex = shutil.which(self.limits.get("codex", "codex"))
        if not codex:
            raise Blocked("Codex CLI를 찾을 수 없습니다.")
        base = git("rev-parse", "HEAD", root=self.root)
        if git("status", "--porcelain", "--untracked-files=no", root=self.root):
            raise Blocked("검증 기준에 미커밋 소스가 있어 자동 패치를 중지합니다.")
        images = [folder / name for name in ("error.png", "sample-1.png", "sample-0.png", "fresh_ready.png", "launch.png")
                  if (folder / name).is_file()][:2]
        previous = sorted(folder.glob("repair-[0-9][0-9]"))
        first = max((int(trial.name.rsplit("-", 1)[-1]) for trial in previous), default=0)
        feedback = ""
        for trial in reversed(previous):
            if feedback := read_tail(trial / "feedback.txt", 15000):
                break
        failure = "남은 자동 수정 요청이 없습니다."
        for retry in range(remaining):
            self.check()
            if git("rev-parse", "HEAD", root=self.root) != base or git("status", "--porcelain",
                    "--untracked-files=no", root=self.root):
                raise Blocked("자동 수정 도중 실제 소스가 바뀌었습니다.")
            trial = folder / f"repair-{first + retry + 1:02d}"
            trial.mkdir()
            request = trial / "repair-request.txt"
            request.write_text(self.repair_prompt(folder, reason, base, retry, feedback), encoding="utf-8")
            patch = trial / "repair.diff"
            command = [codex, "-a", "never", "exec", "--sandbox", "read-only", "--ignore-user-config",
                       "--ephemeral", "-C", str(self.root), "-o", str(patch)]
            model, effort = self.codex_settings.current()
            if model:
                command.extend(("--model", model))
            if effort:
                command.extend(("-c", f"model_reasoning_effort={json.dumps(effort)}"))
            if images:
                command.extend(("--image", *map(str, images)))
            command.extend(("--", "-"))
            self.record("REPAIRING", f"Codex에 근본 원인과 패치 요청 ({retry + 1}/{remaining})", artifact=folder.name,
                        model=model or "CLI 기본 모델", reasoning_effort=effort or "CLI 기본 추론")
            try:
                with request.open("rb") as input_file:
                    code = self.run_command(command, trial / "codex.log", self.limits["codex_seconds"], stdin=input_file)
                log = read_tail(trial / "codex.log", 12000).casefold()
                if "you’ve hit your usage limit" in log or "you've hit your usage limit" in log:
                    reason = "Codex 사용량 한도에 도달했습니다. 한도가 풀리면 저장된 오류에서 재개할 수 있습니다."
                    self.record("REPAIR_DEFERRED", reason, artifact=folder.name)
                    raise Blocked(reason)
                if code:
                    raise RepairRetry(f"Codex CLI 종료 코드 {code}")
                response = patch.read_text(encoding="utf-8") if patch.is_file() else ""
                candidate = response.strip()
                if not candidate:
                    raise RepairRetry("Codex가 패치 파일을 반환하지 않았습니다.")
                if candidate == "NO_PATCH" or candidate.startswith("NO_PATCH:"):
                    detail = candidate.partition(":")[2].strip()[:500]
                    raise RepairRetry(f"Codex가 NO_PATCH를 반환했습니다. {detail}".rstrip())
                if not valid_patch(candidate):
                    raise RepairRetry("diff 형식 또는 허용 수정 범위 검증 실패")
                if not response.endswith("\n"):
                    with patch.open("ab") as stream:
                        stream.write(b"\n")
                self.validate_repair(folder, trial, patch, base)
                return retry + 1
            except (RepairRetry, CommandTimeout) as error:
                failure = str(error)
                self.record("REPAIR_FAILED", failure, artifact=folder.name)
                diagnostics = [f"Previous repair failed: {failure}"]
                for name in ("repair.diff", "validation.log", "candidate.log"):
                    if excerpt := read_tail(trial / name, 4500):
                        diagnostics.append(f"{name}:\n{excerpt}")
                feedback = "\n\n".join(diagnostics)
                (trial / "feedback.txt").write_text(feedback, encoding="utf-8")
        raise Blocked(f"Codex 복구 한도 도달: {failure}")

    def validate_repair(self, folder, trial, patch, base):
        self.record("VALIDATING", "패치 및 회귀 테스트 검사", artifact=folder.name, validation_trial=trial.name)
        validator = Path.home() / ".codex/worktrees" / f"du-{folder.name}-{trial.name}" / self.root.name
        git("worktree", "add", "--detach", str(validator), base, root=self.root)
        try:
            self.apply_validated_repair(folder, trial, patch, base, validator)
        finally:
            git("worktree", "remove", "--force", str(validator), root=self.root)

    @staticmethod
    def git_apply(patch, validator, *options):
        result = subprocess.run(["git", "apply", "--recount", *options, str(patch)], cwd=validator,
                                capture_output=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise RepairRetry(f"git apply 검증 실패: {result.stderr.strip()}")

    def apply_validated_repair(self, folder, trial, patch, base, validator):
        self.git_apply(patch, validator, "--check")
        baseline = trial / "baseline.xml"
        if self.run_command([str(self.python), "-m", "pytest", "-v", REPLAY, "--junitxml", str(baseline)],
                            trial / "baseline.log", self.limits["validation_seconds"], cwd=validator) not in (0, 1):
            raise Blocked("OCR 재생 기준 검사가 실행되지 않았습니다.")
        old = replay_report(baseline)
        self.git_apply(patch, validator)
        files = git("diff", "--name-only", root=validator).splitlines()
        if not files or not set(files) <= REPAIR_FILES:
            raise RepairRetry("패치의 실제 변경 파일이 허용 범위를 벗어났습니다.")
        try:
            git("diff", "--check", root=validator)
        except subprocess.CalledProcessError as error:
            raise RepairRetry(f"git diff --check 실패: {error.output.decode('utf-8', errors='replace')}") from error
        if self.run_command([str(self.python), "-m", "pytest", "-v", *PYTEST],
                            trial / "validation.log", self.limits["validation_seconds"], cwd=validator):
            raise RepairRetry("후보 패치가 회귀 테스트를 통과하지 못했습니다.")
        self.check()
        candidate = trial / "candidate.xml"
        if self.run_command([str(self.python), "-m", "pytest", "-v", REPLAY, "--junitxml", str(candidate)],
                            trial / "candidate.log", self.limits["validation_seconds"], cwd=validator) not in (0, 1):
            raise RepairRetry("후보 OCR 재생 검사가 실행되지 않았습니다.")
        try:
            new = replay_report(candidate)
        except (Blocked, ElementTree.ParseError, OSError) as error:
            raise RepairRetry(f"후보 OCR 결과를 검증할 수 없습니다: {error}") from error
        if new.keys() != old.keys() or any(
                new[key] != outcome and new[key] != "passed" for key, outcome in old.items()):
            raise RepairRetry("후보 패치에 새 OCR 재생 회귀가 있습니다.")
        if git("rev-parse", "HEAD", root=self.root) != base or git("status", "--porcelain",
                "--untracked-files=no", root=self.root):
            raise Blocked("검증 도중 실제 소스가 바뀌었습니다.")
        git("add", "--", *files, root=validator)
        git("-c", "user.name=Codex", "-c", "user.email=codex@users.noreply.github.com",
            "commit", "-m", f"Repair Korean DU after attempt {self.attempt}", root=validator)
        commit = git("rev-parse", "HEAD", root=validator)
        self.check()
        shutil.copyfile(patch, folder / "repair.diff")
        put(folder / "repair-commit.json", {"sha": commit})
        self.record("APPLYING", "검증된 패치를 실제 GUI 소스에 반영", artifact=folder.name)
        git("merge", "--ff-only", commit, root=self.root)
        self.record("RESTARTING", "수정 커밋 완료", files=files, **version(self.root, self.python))

    def collect_error_image(self, folder):
        record = load(folder / "run-record.json", {})
        candidates = [record.get("error_screenshot"), record.get("screenshot")]
        # The worker sometimes logs an error screenshot without setting the run-record field.
        candidates.extend(reversed(re.findall(r"(?im)([a-z]:[^\r\n]*[\\/]error_[^\r\n]+\.png)\s*$",
                                             read_tail(folder / "task-tail.log", 65536))))
        directory = (self.root / "userdata/logs/screenshots").resolve()
        for candidate in candidates:
            if isinstance(candidate, str):
                image = Path(candidate).resolve()
                if image.is_relative_to(directory) and image.is_file():
                    shutil.copyfile(image, folder / "error.png")
                    return

    def recovery_path(self):
        return self.data / f"{self.run}-recovery.json"

    def save_recovery(self, recovery):
        put(self.recovery_path(), recovery)

    def previous_recovery(self, previous):
        if not self.continuing:
            return {}
        persisted = load(self.recovery_path(), {})
        if persisted and persisted.get("phase") != "verify":
            return persisted
        # An earlier monitor may have rejected a forward room before writing it
        # to dashboard history. Recover the newest room directly from attempt evidence.
        observed_room = None
        for attempt in range(self.attempt, 0, -1):
            progress_path = self.data / f"{self.run}-{attempt}" / "progress.jsonl"
            try:
                lines = progress_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                try:
                    event = json.loads(line)
                    room = event.get("room")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if (event.get("event") == "room" and isinstance(room, list) and len(room) == 2
                        and all(type(value) is int for value in room)
                        and room[1] == 13 and 1 <= room[0] <= 13):
                    observed_room = event
                    break
            if observed_room:
                break
        if observed_room and (not persisted or
                              observed_room["room"][0] >= persisted.get("room", [0])[0]):
            recovery = {"phase": "verify", "attempt": self.attempt,
                        "room": observed_room["room"], "objective": observed_room.get("objective")}
            self.save_recovery(recovery)
            return recovery
        if persisted:
            return persisted
        # Older campaigns persisted the failure only in the dashboard history.
        failed = next((event for event in previous if event["attempt"] == self.attempt
                       and event["state"] == "FAILED"), None)
        if not self.recovery_path().exists() and failed and repairable(failed["message"]):
            recovery = {"phase": "repair", "attempt": self.attempt, "reason": failed["message"],
                        "room": failed.get("room"), "objective": failed.get("objective")}
            self.save_recovery(recovery)
            return recovery
        result = load(self.data / "result.json", {})
        if result.get("state") in {"RUNNING", "PAUSED", "STOPPED"}:
            # A resumed GUI may advance beyond its checkpoint before the
            # observer's first room sample. Keep the newest verified room from
            # any prior attempt in this campaign instead of losing that progress.
            observed = next((event for event in previous if event["attempt"] <= self.attempt
                             and event["state"] == "RUNNING" and event.get("room")), None)
            if observed:
                recovery = {"phase": "verify", "attempt": self.attempt, "room": observed["room"],
                            "objective": observed.get("objective")}
                self.save_recovery(recovery)
                return recovery
        return {}

    def recover_failed_attempt(self, recovery, remaining):
        folder = self.data / f"{self.run}-{recovery['attempt']}"
        if not folder.is_dir():
            raise Blocked("중단된 시도의 오류 증거 폴더를 찾을 수 없습니다.")
        self.room, self.objective = recovery["room"], recovery["objective"]
        deployed = load(folder / "deployment.json", {}).get("sha")
        current = git("rev-parse", "HEAD", root=self.root) if deployed else None
        dirty = git("status", "--porcelain", "--untracked-files=no", root=self.root) if deployed else None
        if deployed and current != deployed and not dirty:
            self.record("SOURCE_UPDATED", "실행 이후 검증된 소스 커밋이 적용되어 Codex 재패치를 건너뜁니다.",
                        artifact=folder.name, deployed=deployed, current=current)
            if self.room:
                self.save_recovery({**recovery, "phase": "verify"})
            else:
                self.record("CHECKPOINT_UNAVAILABLE", "저장 구역이 없어 수정된 소스에서 신규 탐사를 검증합니다.",
                            artifact=folder.name)
                self.save_recovery({})
            return 0
        applied = load(folder / "repair-commit.json", {}).get("sha")
        calls = 0
        if not applied or git("rev-parse", "HEAD", root=self.root) != applied:
            if remaining <= 0:
                raise Blocked("Codex 호출 한도 도달")
            calls = self.repair(folder, recovery["reason"], remaining)
        if self.room:
            self.save_recovery({**recovery, "phase": "verify"})
        else:
            self.record("CHECKPOINT_UNAVAILABLE", "실패 구역을 확인할 수 없어 새 탐사로 검증합니다.", artifact=folder.name)
            self.save_recovery({})
        return calls

    def run_attempt(self, folder, checkpoint):
        self.gui = self.gui_pid = None
        self.cleanup_safe = False
        self.room = self.objective = None
        folder.mkdir()
        put(self.data / "result.json", {"run": self.run, "attempt": self.attempt,
                                        "state": "RUNNING", "at": stamp()})
        if checkpoint:
            self.record("VERIFYING", f"저장된 {checkpoint[0]}/{checkpoint[1]} 구역부터 재검증", artifact=folder.name)
        else:
            self.record("RUNNING", f"{TITLE} {self.attempt}번째 시도 준비", artifact=folder.name)
        first = version(self.root, self.python) if self.python.is_file() else None
        failure = None
        try:
            status = self.launch(folder, verify_saved=bool(checkpoint))
            put(folder / "deployment.json", {**status, **first})
            self.record("RUNNING", "실제 GUI 실행 경로와 빌드 기준 확인", **first, artifact=folder.name)
            self.monitor(folder, status, checkpoint)
            if version(self.root, self.python) != first:
                raise Blocked("탐사 중 실제 소스 버전이 변경되었습니다.")
        except Failure as error:
            failure = str(error)
            if repairable(failure):
                self.save_recovery({"phase": "repair", "attempt": self.attempt, "reason": failure,
                                    "room": self.room, "objective": self.objective})
            try:
                self.collect_error_image(folder)
            except OSError as capture_error:
                self.record("EVIDENCE_UNAVAILABLE", str(capture_error), artifact=folder.name)
            raise
        except InterruptedError:
            if self.room:
                self.save_recovery({"phase": "verify", "attempt": self.attempt,
                                    "room": self.room, "objective": self.objective})
            raise
        finally:
            try:
                self.close_gui(folder)
                self.cleanup_safe = True
            except Blocked as error:
                if failure:
                    self.record("CLEANUP_BLOCKED", "GUI 종료가 늦어 최초 오류를 저장했습니다.",
                                original_error=failure, artifact=folder.name)
                    raise Blocked(f"{failure} · {error}") from error
                raise

    def campaign(self):
        self.deadline = time.monotonic() + self.limits["total_seconds"]
        state, reason = "BLOCKED", "최대 시도 횟수에 도달했습니다."
        previous = self.store.history(self.run)
        errors, _ = retention.retry_totals(previous)
        self.cleanup_safe = True
        self.room = self.objective = self.last_progress = None
        try:
            self.previous_recovery(previous)
            paused = previous and previous[0]["state"] in {"PAUSED", "STOPPED"}
            max_attempts = self.limits["max_attempts"]
            if paused and load(self.recovery_path(), {}).get("room"):
                max_attempts = max(max_attempts, self.attempt + 1)
            while self.attempt < max_attempts:
                self.check()
                recovery = load(self.recovery_path(), {})
                if recovery.get("phase") == "hold":
                    raise Blocked(recovery["reason"])
                if recovery.get("phase") == "repair":
                    artifact = f"{self.run}-{recovery['attempt']}"
                    used = retention.repair_calls(self.store.history(self.run), artifact)
                    remaining = max(0, self.limits["max_repairs"] - used)
                    self.recover_failed_attempt(recovery, remaining)
                    recovery = load(self.recovery_path(), {})
                checkpoint = recovery.get("room") if recovery.get("phase") == "verify" else None
                self.attempt += 1
                folder = self.data / f"{self.run}-{self.attempt}"
                try:
                    self.run_attempt(folder, checkpoint)
                except CheckpointUnavailable as error:
                    self.record("CHECKPOINT_UNAVAILABLE", f"{error} 새 탐사를 시작하지 않고 저장 위치 확인을 중단합니다.", artifact=folder.name)
                    if checkpoint:
                        self.save_recovery({"phase": "verify", "attempt": self.attempt,
                                            "room": checkpoint, "objective": self.objective})
                    else:
                        self.save_recovery({})
                    raise Blocked(f"저장된 탐사 위치를 확인하지 못해 안전하게 중지했습니다: {error}") from error
                except Failure as error:
                    failure = str(error)
                else:
                    self.save_recovery({})
                    state, reason = "SUCCESS", "13구역 완료, 정산, 보상 수령 및 복귀 확인"
                    break
                normalized = re.sub(r"\d+(?=회|번째|초|분)", "#", failure)
                fingerprint = hashlib.sha256(f"{normalized}|{self.room}|{self.objective}".encode()).hexdigest()[:16]
                errors[fingerprint] += 1
                self.record("FAILED", failure, fingerprint=fingerprint, repeat=errors[fingerprint],
                            room=self.room, objective=self.objective, artifact=folder.name)
                self.save_recovery({})
                if not repairable(failure):
                    raise Blocked(failure)
                if errors[fingerprint] >= self.limits["same_failure_limit"]:
                    limit_reason = "동일 오류 반복 한도 도달"
                    self.save_recovery({"phase": "hold", "reason": limit_reason})
                    raise Blocked(limit_reason)
                self.save_recovery({"phase": "repair", "attempt": self.attempt, "reason": failure,
                                    "room": self.room, "objective": self.objective})
        except InterruptedError:
            state, reason = ("PAUSED", "사용자가 일시정지했습니다.") if self.command == "pause" else (
                "STOPPED", "사용자가 중지했습니다.")
        except (Blocked, OSError, subprocess.SubprocessError, ValueError, KeyError,
                ElementTree.ParseError, self.psutil.Error) as error:
            state, reason = "BLOCKED", str(error)
        result = {"state": state, "reason": reason, "run": self.run, "attempt": self.attempt, "at": stamp()}
        put(self.data / "result.json", result)
        self.record(state, reason, room=getattr(self, "room", None),
                    objective=getattr(self, "objective", None),
                    last_progress=getattr(self, "last_progress", None),
                    cleanup_safe=self.cleanup_safe)
        if self.cleanup_safe and state in {"SUCCESS", "BLOCKED"}:
            try:
                if not self.existing_gui():
                    retention.clean(self.store, result)
            except (OSError, sqlite3.Error, ValueError, self.psutil.Error) as error:
                print(f"하네스 로그 정리 보류: {error}", file=sys.stderr, flush=True)


class Dashboard(BaseHTTPRequestHandler):
    def __init__(self, request, client_address, server, *, harness, credentials, networks):
        self.harness, self.credentials, self.networks = harness, credentials, networks
        super().__init__(request, client_address, server)

    def allowed(self):
        address = ipaddress.ip_address(self.client_address[0])
        if not any(address in network for network in self.networks):
            self.send_error(403)
            return False
        username = self.credentials["username"]
        password = self.credentials["token"]
        expected = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
        if hmac.compare_digest(self.headers.get("Authorization", ""), expected):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="March7th N150"')
        self.end_headers()
        return False

    def respond(self, body, mime):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def validation_progress(self, event):
        directory, trial = event.get("artifact", ""), event.get("validation_trial", "")
        if (event.get("state") != "VALIDATING" or not re.fullmatch(r"[a-f0-9]{32}-\d+", directory)
                or not re.fullmatch(r"repair-\d+", trial)):
            return ""
        status = load(self.harness.data / directory / trial / "validation-status.json", {})
        if not status:
            return '<p role="status">패치 적용 여부 확인 및 검증용 작업 복사본 준비 중</p>'
        now = time.time()
        elapsed = max(0, int(now - status["started_at"]))
        remaining = max(0, status["timeout"] - elapsed)
        heartbeat_age = max(0, int(now - status["heartbeat_at"]))
        output = status.get("output_at")
        latest = f"마지막 테스트 출력 {max(0, int(now - output))}초 전" if output else "첫 테스트 출력 대기 중"
        heartbeat = "프로세스 실행 중" if heartbeat_age <= 15 else f"상태 갱신 지연 ({heartbeat_age}초 전)"
        meter = f' <progress value="{status["percent"]}" max="100"></progress> {status["percent"]}%' if "percent" in status else ""
        test = f'<p><code>{html.escape(status["test"])}</code></p>' if status.get("test") else ""
        return (f'<section aria-label="패치 검증 진행"><p><strong>{html.escape(status["phase"])}</strong>{meter}'
                f' · {heartbeat}</p><p>경과 {elapsed // 60}분 {elapsed % 60}초 · 제한까지 '
                f'{remaining // 60}분 {remaining % 60}초 · {latest}</p>{test}</section>')

    def codex_settings_page(self, *, saved=False, error=""):
        settings = self.harness.codex_settings
        model, effort = settings.current()
        catalog = settings.models()
        if model and model not in catalog:
            catalog[model] = {effort} if effort else set()
        options = ['<option value="">CLI 기본 모델</option>']
        for slug, supported in catalog.items():
            selected = " selected" if model == slug else ""
            values = ",".join(level for level in REASONING_EFFORTS if level in supported)
            options.append(f'<option value="{html.escape(slug)}" data-efforts="{values}"{selected}>'
                           f'{html.escape(slug)}</option>')
        levels = ['<option value="">CLI 기본 추론</option>']
        for level in REASONING_EFFORTS:
            selected = " selected" if effort == level else ""
            levels.append(f'<option value="{level}"{selected}>{level}</option>')
        notice = (f'<p role="alert">{html.escape(error)}</p>' if error else
                  '<p role="status">저장했습니다. 다음 Codex 요청부터 적용합니다.</p>' if saved else '')
        csrf = html.escape(self.credentials["csrf"], quote=True)
        script = """<script>
const model = document.getElementById('model');
const effort = document.getElementById('reasoning');
function updateEffort() {
  const supported = model.selectedOptions[0].dataset.efforts?.split(',') || [];
  for (const option of effort.options) {
    option.disabled = Boolean(model.value && option.value && !supported.includes(option.value));
  }
  if (effort.selectedOptions[0].disabled) effort.value = '';
}
model.addEventListener('change', updateEffort);
updateEffort();
</script>"""
        return ('<!DOCTYPE html><html lang="ko"><meta charset="utf-8"><title>Codex 설정</title>'
                '<style>body{font:16px system-ui;max-width:40rem;margin:2rem auto;padding:0 1rem}'
                'label{display:block;margin:1rem 0}select,button{font:inherit}</style>'
                '<a href="/">대시보드로 돌아가기</a><h1>Codex 설정</h1>'
                f'{notice}<form method="post" action="/codex-settings">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                f'<label>모델 <select id="model" name="model">{"".join(options)}</select></label>'
                f'<label>추론 강도 <select id="reasoning" name="reasoning_effort">{"".join(levels)}</select></label>'
                f'<button type="submit">저장</button></form>{script}').encode()

    def do_GET(self):
        if not self.allowed():
            return
        if self.path in {"/codex-settings", "/codex-settings?saved=1"}:
            self.respond(self.codex_settings_page(saved=self.path.endswith("?saved=1")), "text/html; charset=utf-8")
            return
        events = self.harness.store.latest(250)
        artifact = re.fullmatch(r"/files/([a-f0-9]{32}-\d+)/(sample-[01]\.png|error\.png|"
                                r"last-normal\.png|launch\.png|settled\.png|reward_received\.png|returned\.png|"
                                r"task-tail\.log|gui\.log|validation\.log|deployment\.json|repair\.diff)", self.path)
        if artifact:
            path = self.harness.data / artifact[1] / artifact[2]
            try:
                body = path.read_bytes()
            except OSError:
                pass
            else:
                self.respond(body, "image/png" if path.suffix == ".png" else "text/plain; charset=utf-8")
                return
        elif self.path == "/api/status":
            self.respond(json.dumps(events, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            return
        elif self.path == "/":
            rows = []
            for event in events:
                directory = event.get("artifact")
                links = " ".join(f'<a href="/files/{directory}/{file.name}">{label}</a>'
                                 for pattern, label in (("last-normal.png", "마지막 정상 화면"), ("sample-*.png", "화면"), ("error.png", "오류 화면"), ("settled.png", "정산"),
                                 ("reward_received.png", "보상"), ("gui.log", "GUI 로그"),
                                 ("task-tail.log", "작업 로그"), ("repair.diff", "수정"), ("deployment.json", "실행본"))
                                 for file in (self.harness.data / directory).glob(pattern)) if directory else ""
                detail = " · ".join(str(event[key]) for key in ("room", "objective", "last_progress", "sha",
                                  "runtime", "files", "repeat", "model", "reasoning_effort", "original_error") if event.get(key) is not None)
                message = re.sub(r"(\d+)회차 GUI 실행 준비$", r"\1번째 시도 준비", event["message"])
                rows.append(f"<tr><td>{html.escape(event['at'][11:19])}</td><td>{event['attempt']}</td>"
                            f"<td>{html.escape(event['state'])}</td><td>{html.escape(message)} "
                            f"{html.escape(detail)} {links}</td></tr>")
            actions = "".join(f'<button name="action" value="{action}">{label}</button>'
                              for action, label in (("start", "시작"), ("pause", "일시정지"),
                                                    ("resume", "재개"), ("stop", "중지")))
            current = events[0] if events else {}
            run = current.get("run")
            counts = Counter(row["state"] for row in events if row["run"] == run)
            status = html.escape(current.get("state", "대기"))
            completed = self.harness.store.completed_runs()
            first = next((row for row in reversed(events) if row["run"] == run), None)
            ended = status in {"SUCCESS", "BLOCKED", "STOPPED", "PAUSED"}
            elapsed = 0
            if first:
                end = datetime.fromisoformat(current["at"]) if ended else datetime.now().astimezone()
                elapsed = max(0, int((end - datetime.fromisoformat(first["at"])).total_seconds()))
            model, effort = self.harness.codex_settings.current()
            configured = html.escape(f"{model or 'CLI 기본 모델'} · {effort or 'CLI 기본 추론'}")
            self.respond((f'<!DOCTYPE html><html lang="ko"><meta charset="utf-8"><meta http-equiv="refresh" content="5">'
                          f'<title>{TITLE}</title><style>body{{font:16px system-ui;max-width:1200px;margin:2rem auto;'
                          'padding:0 1rem}td,th{padding:.45rem;text-align:left}button{margin-right:.5rem}'
                          'tr:nth-child(even){background:#eff4f8}td{overflow-wrap:anywhere}</style>'
                          f'<h1>{TITLE}</h1><p>{status} · 누적 완주 {completed}회 · 시도 {current.get("attempt", 0)}회 · '
                          f'경과 {elapsed // 60}분 · 실패 {counts["FAILED"]} · 수정 {counts["APPLYING"]}</p>'
                          f'<form method="post" action="/control"><input type="hidden" name="csrf" '
                          f'value="{html.escape(self.credentials["csrf"], quote=True)}">'
                          f'{actions}</form><p><a href="/codex-settings">Codex 설정</a> · {configured}</p>'
                          f'{self.validation_progress(current)}<table><thead><tr><th>시각</th><th>시도</th><th>상태</th><th>내역</th>'
                          f'</tr></thead><tbody>{"".join(rows)}</tbody></table></html>').encode(), "text/html; charset=utf-8")
            return
        self.send_error(404)

    def do_POST(self):
        from urllib.parse import parse_qs

        if not self.allowed():
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.path not in {"/control", "/codex-settings"} or not 0 < size < 1024:
                raise ValueError()
            fields = parse_qs(self.rfile.read(size).decode(), keep_blank_values=True)
            if not hmac.compare_digest(fields.get("csrf", [""])[0], self.credentials["csrf"]):
                raise ValueError()
            if self.path == "/control" and fields["action"][0] not in {"start", "pause", "resume", "stop"}:
                raise ValueError()
        except (ValueError, KeyError):
            self.send_error(400)
            return
        if self.path == "/codex-settings":
            try:
                self.harness.codex_settings.save(fields["model"][0], fields["reasoning_effort"][0])
            except (ValueError, KeyError):
                self.send_error(400, "Invalid Codex model or reasoning effort")
                return
            except OSError:
                self.send_error(500, "Could not save Codex settings")
                return
        else:
            self.harness.request(fields["action"][0])
        if self.headers.get("Accept") == "application/json":
            self.respond(b'{"accepted":true}', "application/json; charset=utf-8")
            return
        self.send_response(303)
        self.send_header("Location", "/codex-settings?saved=1" if self.path == "/codex-settings" else "/")
        self.end_headers()


def main():
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--config", type=Path, default=ROOT / "tools/test_harness/config.example.json")
    parser.add_argument("--start", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--retention", choices=("report", "apply"))
    args = parser.parse_args()
    limits = load(ROOT / "tools/test_harness/config.example.json")
    limits.update(load(args.config) if args.config.is_file() else {})
    bind = ipaddress.IPv4Address(limits["bind"])
    networks = [ipaddress.ip_network(value) for value in limits["allow"]]
    private = tuple(ipaddress.ip_network(value) for value in ("127.0.0.0/8", "10.0.0.0/8",
                                                            "172.16.0.0/12", "192.168.0.0/16"))
    if not any(bind in network for network in private) or any(
            net.version != 4 or not any(net.subnet_of(space) for space in private) for net in networks):
        parser.error("대시보드는 루프백 또는 사설 IPv4 주소에서만 실행할 수 있습니다.")
    if not bind.is_loopback and not (limits.get("certificate") and limits.get("private_key")):
        parser.error("LAN 연결에는 TLS 인증서와 키가 필요합니다.")
    harness = Harness(limits)
    if args.retention:
        if args.start or args.resume or harness.existing_gui():
            parser.error("정리는 게임 작업자가 없는 유휴 상태에서만 가능합니다.")
        result = load(harness.data / "result.json", {})
        if result.get("state") == "RUNNING":
            parser.error("실행 중으로 기록된 작업은 정리할 수 없습니다.")
        print(json.dumps(retention.clean(harness.store, result, report=args.retention == "report"),
                         ensure_ascii=False, indent=2))
        return
    auth_file = harness.data / "dashboard-auth.json"
    saved = load(auth_file) or {}
    credentials = {
        "username": saved.get("username") or "harness",
        "token": saved.get("token") or secrets.token_urlsafe(32),
        "csrf": saved.get("csrf") or secrets.token_urlsafe(32),
    }
    put(auth_file, credentials)
    server = ThreadingHTTPServer((str(bind), limits["port"]),
                                 partial(Dashboard, harness=harness, credentials=credentials, networks=networks))
    scheme = "http"
    if not bind.is_loopback:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(limits["certificate"], limits["private_key"])
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    print(f"{scheme}://{bind}:{limits['port']} ({credentials['username']} / {auth_file})", flush=True)
    if args.resume:
        harness.request("resume")
    elif args.start:
        harness.request("start")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        harness.request("stop")
        if harness.thread:
            harness.thread.join()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
