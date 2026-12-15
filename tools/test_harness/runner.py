"""Supervise the real N150 GUI and validate each new normal exploration."""

import argparse
import base64
from collections import Counter
from contextlib import contextmanager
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
import tempfile
from threading import Lock, Thread
import time
import uuid
from xml.etree import ElementTree

from tools.test_harness import direct_status, divergent, retention
from module.diagnostics import latency
from tools.test_harness.divergent import CheckpointUnavailable, Progress

ROOT = Path(__file__).resolve().parents[2]
RUN_ID = re.compile(r"\d{8}-\d{6}-[a-f0-9]{4}\Z")
VALIDATION_PHASES = {
    "baseline.log": "기준본 OCR 재생",
    "validation.log": "하네스·구역 복구 테스트",
    "candidate.log": "후보 패치 OCR 재생",
}


class Failure(Exception):
    pass


class Blocked(Exception):
    pass


class RepairRetry(Exception):
    """A failed candidate that can be revised without restarting the GUI."""

    def __init__(self, message, *, category=None):
        super().__init__(message)
        self.category = category


class CommandTimeout(Blocked):
    pass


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
        door_methods = (
            "detect_random_door", "open_korean_door", "process_random_door",
            "process_battle_stage", "process_battle_stage_finish", "process_korean_battle_approach",
        )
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


def no_patch_category(detail):
    text = detail.casefold()
    if any(term in text for term in ("blocked by policy", "sandbox", "createprocess", "execution policy",
                                     "沙箱拒绝", "策略拦截", "执行策略")):
        return "execution_environment_blocked"
    if any(term in text for term in ("source", "function", "caller", "implementation", "实现", "调用方")):
        return "source_context_unavailable"
    if any(term in text for term in ("screenshot", "log", "traceback", "evidence", "截图", "日志", "证据")):
        return "runtime_evidence_insufficient"
    if any(term in text for term in ("scope", "allowed", "safe patch", "范围", "安全修复")):
        return "repair_scope_rejected"
    return "model_declined_or_unspecified"


def codex_failure_category(log, exit_code):
    if any(term in log for term in ("blocked by policy", "createprocess", "sandbox", "실행 정책")):
        return "execution_environment_blocked"
    if "usage limit" in log or "rate limit" in log:
        return "codex_usage_limited"
    if exit_code:
        return "codex_cli_failed"
    return "model_declined_or_unspecified"


def codex_environment(powershell_candidates=None):
    environment = os.environ.copy()
    if os.name == "nt":
        candidates = powershell_candidates or (
            Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "PowerShell/7/pwsh.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/PowerShell/7/pwsh.exe",
        )
        for executable in candidates:
            if executable.is_file():
                environment["PATH"] = f"{executable.parent};{environment.get('PATH', '')}"
                environment["M7_CODEX_PWSH"] = str(executable)
                break
    return environment


def load(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, PermissionError, ValueError):
        return default


def put(path, value):
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    scratch.replace(path)


def snapshot_run_record(folder, run):
    """Copy the GUI record for evidence without making observation depend on it."""
    path = folder / "run-record.json"
    if load(path, {}) == run:
        return None
    try:
        put(path, run)
    except OSError as error:
        return error
    return None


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


def repair_files_for(content=divergent):
    return content.REPAIR_FILES | getattr(content, "REPAIR_TEST_FILES", set())


def repair_scope_report(files, content=divergent):
    actual = sorted(set(files))
    allowed = sorted(repair_files_for(content))
    unexpected = sorted(set(actual) - set(allowed))
    return {
        "changed_paths": actual,
        "allowed_paths": allowed,
        "unexpected_paths": unexpected,
        "accepted": bool(actual) and not unexpected,
    }


def valid_patch(patch, content=divergent):
    names = set()
    current_path = None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            header = re.fullmatch(r"diff --git a/(\S+) b/(\S+)", line)
            if not header or header[1] != header[2] or header[1] not in repair_files_for(content):
                return False
            current_path = header[1]
            names.add(current_path)
        elif line.startswith(("new file mode", "deleted file mode", "rename ", "copy ", "GIT binary patch",
                              "old mode", "new mode")):
            return False
        elif line[:1] in {"+", "-"} and not line.startswith(("+++", "---")):
            # Protected identifiers guard production behavior, not test code
            # that must name the protected dependency in its test double.
            if current_path not in content.REPAIR_TEST_FILES and any(
                    mark in line for mark in content.PROTECTED):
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


def replay_has_regression(baseline, candidate):
    """Reject missing or worsened tests, while allowing new passing cases."""
    if not baseline.keys() <= candidate.keys():
        return True
    if any(candidate[key] not in (outcome, "passed")
           for key, outcome in baseline.items()):
        return True
    return any(outcome != "passed"
               for key, outcome in candidate.items() if key not in baseline)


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
    content = divergent

    def __init__(self, limits):
        import psutil

        self.psutil = psutil
        self.limits = limits
        self.root = Path(limits.get("install") or ROOT).resolve()
        self.python = Path(limits.get("python") or sys.executable).resolve()
        if self.root != ROOT or Path(sys.executable).resolve() != self.python:
            raise SystemExit("하네스와 GUI는 같은 체크아웃 및 Python에서 실행해야 합니다.")
        self.common_dir = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", root=self.root))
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
        self.single_attempt = False
        self.resume_once = False

    def record(self, state, message, **fields):
        self.store.add(self.run, self.attempt, state, message, **fields)

    def current_result_path(self):
        isolated = getattr(self, "single_attempt", False) and not getattr(self, "resume_once", False)
        name = f"{self.run}-result.json" if isolated else "result.json"
        return self.data / name

    def verify_once(self, run, attempt, sha):
        if not re.fullmatch(r"[0-9a-f]{32}", run) or not re.fullmatch(r"[0-9a-f]{40}", sha) or attempt < 1:
            raise ValueError("Invalid verification target")
        with self.control:
            if self.thread and self.thread.is_alive():
                raise Blocked("Harness worker is active")
            self.thread = Thread(target=self.verify_saved_checkpoint, args=(run, attempt, sha), daemon=True)
            self.thread.start()

    def verify_saved_checkpoint(self, run, attempt, sha):
        attempt_folder = self.data / f"{run}-{attempt}"
        folder = attempt_folder / "verify-once"
        try:
            with self.game_lease():
                self.branch = self.work_branch()
                self.run, self.attempt = run, attempt
                result = load(self.data / "result.json", {})
                recovery = load(self.recovery_path(), {})
                source = load(self.data / f"{run}-source.json", {})
                timer = load(self.root / "userdata/logs/korean_stage_timer.json", {})
                if (result.get("state") != "BLOCKED" or result.get("run") != run
                        or result.get("attempt") != attempt or recovery.get("attempt") != attempt
                        or recovery.get("room") != [2, 13] or timer.get("stage") != "2/13|1|event"
                        or timer.get("retry_attempt") != 4 or not attempt_folder.is_dir()
                        or source != {"branch": self.branch, "root": str(self.root), "content": self.content.TASK}
                        or git("rev-parse", "HEAD", root=self.root) != sha or self.existing_gui()):
                    raise Blocked("Verification target or live worker state has changed")
                folder.mkdir()
                self.verification_folder = folder
                self.command = self.gui = self.gui_pid = self.last_progress = None
                self.deadline = time.monotonic() + min(300, self.limits["total_seconds"])
                try:
                    status = self.launch(folder, verify_saved=True)
                    deployed = version(self.root, self.python)
                    if deployed["sha"] != sha:
                        raise Blocked("Verification SHA changed")
                    put(folder / "deployment.json", deployed)
                    self.monitor(folder, status, [2, 13])
                except Exception as error:
                    self.collect_error_image(folder)
                    put(folder / "verification.json", {"state": "BLOCKED", "reason": str(error)})
                else:
                    put(folder / "verification.json", {"state": "VERIFIED", "room": [3, 13]})
                finally:
                    try:
                        self.close_gui(folder)
                    finally:
                        self.verification_folder = None
                outcome = load(folder / "verification.json", {})
                verified = outcome.get("state") == "VERIFIED"
                self.record("VERIFICATION_VERIFIED" if verified else "VERIFICATION_BLOCKED",
                            "저장 탐사 1회 검증 완료" if verified else
                            f"저장 탐사 1회 검증 중단: {outcome.get('reason', '원인 기록 없음')}",
                            artifact=folder.name, terminal=True, verification=outcome.get("state"), sha=sha)
        except Exception as error:
            # Every verification worker exit must be terminal in dashboard history.
            # Failures before the inner launch block used to leave RUNNING on top.
            outcome_file = folder / "verification.json"
            if folder.is_dir() and not outcome_file.exists():
                put(outcome_file, {"state": "BLOCKED", "reason": str(error)})
            self.verification_folder = None
            self.store.add(run, attempt, "VERIFICATION_BLOCKED", str(error), terminal=True,
                           artifact=f"{folder.name if folder.is_dir() else attempt_folder.name}",
                           verification="BLOCKED", sha=sha)

    def request(self, action):
        with self.control:
            active = self.thread and self.thread.is_alive()
            if action in {"start", "start-once", "resume", "resume-once", "takeover-current"} and not active:
                previous = load(self.data / "result.json", {})
                if action == "resume-once" and previous.get("state") not in {"PAUSED", "BLOCKED", "STOPPED"}:
                    raise Blocked("재개할 저장 탐사가 없습니다.")
                takeover = action == "takeover-current"
                continuing = takeover or (action in {"resume", "resume-once"} and previous.get("state") in {
                    "RUNNING", "PAUSED", "BLOCKED", "STOPPED",
                })
                self.run = (previous["run"] if continuing and not takeover else uuid.uuid4().hex)
                self.attempt = previous["attempt"] if continuing and not takeover else 0
                self.continuing = continuing
                self.single_attempt = action in {"start-once", "resume-once"}
                self.resume_once = action == "resume-once"
                self.command = None
                if takeover:
                    self.save_recovery({"phase": "verify", "attempt": 0, "room": [1, 13]})
                self.thread = Thread(target=self.run_on_work_branch, daemon=True)
                self.thread.start()
            elif active and action in {"pause", "stop"}:
                self.command = action

    def work_branch(self, expected=None):
        branch = git("branch", "--show-current", root=self.root)
        if not branch or branch in {"main", "develop"}:
            raise Blocked("작업 브랜치에서만 하네스를 실행할 수 있습니다.")
        if expected is not None and branch != expected:
            raise Blocked(f"하네스 작업 브랜치가 바뀌었습니다 ({expected} → {branch}).")
        if git("status", "--porcelain", "--untracked-files=normal", root=self.root):
            raise Blocked("작업 트리에 커밋되지 않은 변경이 있습니다.")
        return branch

    @contextmanager
    def game_lease(self):
        with (self.common_dir / "harness-game.lock").open("a+b") as lease:
            if sys.platform == "win32":
                import msvcrt

                lease.seek(0)
                try:
                    msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as error:
                    raise Blocked("다른 KR 작업 브랜치에서 게임 하네스를 실행 중입니다.") from error
            yield

    def run_on_work_branch(self):
        try:
            self.branch = self.work_branch()
            with self.game_lease():
                manifest = self.data / f"{self.run}-source.json"
                source = {"branch": self.branch, "root": str(self.root), "content": self.content.TASK}
                saved = load(manifest)
                if saved is not None and saved != source:
                    raise Blocked("저장된 실행의 작업 브랜치 또는 경로가 현재 환경과 다릅니다.")
                put(manifest, source)
                self.campaign()
        except (Blocked, OSError, subprocess.SubprocessError) as error:
            result_path = self.data / "result.json"
            previous = load(result_path, {})
            if not previous or previous.get("run") == self.run:
                put(result_path, {"state": "BLOCKED", "reason": str(error),
                                  "run": self.run, "attempt": self.attempt, "at": stamp()})
            self.record("BLOCKED", str(error))

    def check(self):
        if (getattr(self, "diagnostic_deadline", None) is not None
                and time.monotonic() >= self.diagnostic_deadline and not self.command):
            self.command = "stop"
            self.record("DIAGNOSTIC_LIMIT", "15분 진단 한도에 도달해 정상 중지합니다.")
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

    def verify_gui_process(self, status):
        """Verify the spawned GUI from its OS command line and self-reported cwd.

        Querying another process's current directory can be denied by Windows
        even when its command line is readable. The GUI session status is
        published by the GUI process itself from os.getcwd(), so use that
        value after validating the actual process command line.
        """
        process = self.psutil.Process(self.gui_pid)
        self.gui_pid_create_time = process.create_time()
        command = process.cmdline()
        expected = [str(self.python), str(self.root / "app.py")]
        if len(command) < 2 or any(
                Path(command[index]).resolve() != Path(expected[index]).resolve()
                for index in range(2)):
            raise Blocked("실제 GUI 프로세스의 실행 경로가 일치하지 않습니다.")
        if Path(status["cwd"]).resolve() != self.root:
            raise Blocked("GUI 프로세스가 보고한 작업 디렉터리가 다릅니다.")
        status["command_line"] = command
        status["process_cwd"] = status["cwd"]
        status["process_cwd_source"] = "gui_status_os_getcwd"
        return status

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
            env.pop("PYTHONPATH", None)
            env["M7A_N150_VERIFY_ROOM_ONCE"] = "1" if getattr(self, "verification_folder", None) == folder else "0"
            env["M7A_N150_VERIFY_SAVED"] = "1" if verify_saved else "0"
            env["M7A_N150_FRESH_ONCE"] = "1" if (getattr(self, "single_attempt", False)
                                                and not getattr(self, "resume_once", False)) else "0"
            self.gui = subprocess.Popen([str(self.python), str(self.root / "app.py"), "--no-silent"],
                                        cwd=self.root, stdout=outfile, stderr=subprocess.STDOUT, env=env)
        finally:
            outfile.close()
        self.gui_pid = None
        ready_seconds = self.limits.get("gui_ready_seconds", self.limits["startup_seconds"])
        deadline = time.monotonic() + ready_seconds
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
                return self.verify_gui_process(status)
            if (code := self.gui.poll()) is not None:
                raise Blocked(f"삼칠이 GUI가 시작 확인 전에 종료됐습니다 (종료 코드 {code}). gui.log를 확인하세요.")
            time.sleep(0.5)
        raise Blocked(f"삼칠이 GUI가 {ready_seconds}초 안에 시작 응답을 보내지 않았습니다. gui.log를 확인하세요.")

    def close_gui(self, folder):
        if not self.gui:
            return
        (folder / "shutdown").touch()
        try:
            self.gui.wait(timeout=self.limits.get("shutdown_seconds", 90))
        except subprocess.TimeoutExpired as error:
            raise Blocked("삼칠이 GUI의 정상 종료가 확인되지 않았습니다.") from error
        if self.gui_pid and self.psutil.pid_exists(self.gui_pid):
            try:
                process = self.psutil.Process(self.gui_pid)
                current_create_time = process.create_time()
            except self.psutil.NoSuchProcess:
                current_create_time = None
            except self.psutil.Error as error:
                raise Blocked("실제 GUI 프로세스 종료 여부를 확인할 수 없습니다.") from error
            expected_create_time = getattr(self, "gui_pid_create_time", None)
            if (current_create_time is not None
                    and (expected_create_time is None
                         or abs(current_create_time - expected_create_time) < 0.01)):
                raise Blocked("이전 실제 GUI 프로세스가 아직 실행 중입니다.")
        status_path = folder / "status.json"
        status = load(status_path, {})
        if status.get("state") == "closing":
            status["state"] = "closed"
            status["closed_at"] = stamp()
            put(status_path, status)

    def monitor(self, folder, status, checkpoint=None):
        self.work_branch(self.branch)
        progress = self.content.Progress(time.monotonic(), checkpoint)
        put(folder / "request.json", {"session": status["session"], "task": self.content.TASK})
        try:
            self.observe_attempt(folder, status, progress)
        except Failure as error:
            if progress.takeover and not progress.checkpoint_verified():
                raise CheckpointUnavailable(str(error)) from error
            raise

    def observe_attempt(self, folder, status, progress):
        history = folder / "progress.jsonl"
        offset = 0
        run_log = None
        last_view = None
        verified = False
        snapshot_warnings = set()
        self.room = self.objective = self.equations = None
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
                self.run_log_path = run_log
                run = load(run_log.with_suffix(".json"), {})
                if run:
                    error = snapshot_run_record(folder, run)
                    if error:
                        warning = str(error)
                        if warning not in snapshot_warnings:
                            self.record(
                                "ARTIFACT_WRITE_WARNING",
                                "GUI 원본 실행 기록은 유지하고 하네스 복사본 저장을 건너뜁니다.",
                                artifact=folder.name, error=warning,
                            )
                            snapshot_warnings.add(warning)
            if run and history.exists():
                with history.open("rb") as source:
                    source.seek(offset)
                    while (line := source.readline()).endswith(b"\n"):
                        offset = source.tell()
                        event = json.loads(line)
                        if run and event["pid"] != run["pid"]:
                            raise Blocked("GUI 작업자 PID와 탐사 관측 PID가 일치하지 않습니다.")
                        if event["event"] == "launch":
                            if Path(event["module"]).resolve() != self.root / self.content.MODULE:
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
            self.room, self.objective, self.equations = progress.room, progress.objective, progress.equations
            self.check()
            if progress.checkpoint_verified() and not verified:
                verified = True
                live_room = progress.takeover_room
                message = (f"현재 {live_room[0]}/{live_room[1]} 구역에서 중간 인수"
                           if live_room else "현재 성공 정산 화면에서 중간 인수")
                self.record("CHECKPOINT_VERIFIED", message, room=live_room, artifact=folder.name)
            view = progress.phase, progress.room, progress.objective, progress.equations, progress.last
            if view != last_view:
                self.record("RUNNING", "실제 GUI 탐사 진행", room=self.room, objective=self.objective,
                            equations=self.equations,
                            phase=progress.phase, last_progress=stamp() if last_view is None or view[4] != last_view[4]
                            else self.last_progress, artifact=folder.name)
                if last_view is None or view[4] != last_view[4]:
                    self.last_progress = stamp()
                last_view = view
            tail = ""
            if run_log and run_log.is_file():
                with run_log.open("rb") as stream:
                    stream.seek(max(0, run_log.stat().st_size - 65536))
                    tail = stream.read().decode("utf-8", "replace")
                (folder / "task-tail.log").write_text(tail, encoding="utf-8")
            if getattr(self, "verification_folder", None) == folder and run and run.get("status") != "running":
                if ((folder / "verification_start.png").is_file()
                        and (folder / "verification_transition.png").is_file()
                        and "Checkpoint verification observed the room transition 2/13 -> 3/13." in tail):
                    return
                raise Failure(run.get("error") or "Checkpoint verification ended before the confirmed transition.")
            if run and run.get("status") == "success":
                if not progress.done():
                    raise Failure("13구역 완주 및 보상 수령 증거 불충분")
                evidence = self.content.EVIDENCE
                if not progress.takeover:
                    evidence += ("launch",)
                if not all((folder / (file + ".png")).is_file() for file in evidence):
                    raise Failure("완주 확인 캡처 누락")
                return
            if run and run.get("status") not in {"running", "success"}:
                match = self.content.ERROR.search(tail)
                diagnostic = match.group(0)[-500:] if match else f"작업 종료 ({run.get('status')})"
                raise Failure(run.get("error") or diagnostic)
            if warning := progress.stalled(now, self.limits):
                raise Failure(warning)
            time.sleep(1)

    def run_command(self, command, output, timeout, *, cwd=None, stdin=None, env=None):
        deadline = time.monotonic() + timeout
        phase = VALIDATION_PHASES.get(output.name)
        progress = {"phase": phase, "started_at": time.time(), "timeout": timeout}
        heartbeat = 0
        last_length = None
        env = {**os.environ, **(env or {}), "PYTHONUTF8": "1", "QT_QPA_PLATFORM": "offscreen"}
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

    def repair_prompt(self, folder, reason, base, retry, feedback, *, workspace=None, evidence=None):
        prompt = (ROOT / self.content.PROMPT).read_text(encoding="utf-8")
        sections = [prompt, (f"Failure: {reason}\nRoom: {getattr(self, 'room', None)}\n"
                             f"Actual objective signal: {getattr(self, 'objective', None)}\n"
                             f"Activated equations (count/total, not an objective): {getattr(self, 'equations', None)}\n"
                             f"Base: {base}")]
        if workspace:
            sections.append(
                f"Agent workspace: {workspace}\nEvidence directory: {evidence}\nPython interpreter: {self.python}\n"
                "Inspect and edit the repository directly in the agent workspace. Run relevant pytest files "
                "with the exact Python interpreter above. Do not stage or commit. The supervisor collects "
                "your real Git diff and independently validates it before applying anything."
            )
        for name in ("task-tail.log", "gui.log", "progress.jsonl", "diagnostic-frames.json"):
            if excerpt := read_tail(folder / name):
                sections.append(f"--- {name} ---\n{excerpt}")
        for name in sorted(self.content.REPAIR_FILES):
            sections.append(f"--- {name} ---\n{repair_source(self.root / name, reason, retry, self.room)}")
        if feedback:
            sections.append(f"--- Previous candidate and validation feedback ---\n{feedback}")
        return "\n\n".join(sections)

    def collect_navigation_diagnostic_frames(self, folder, *, limit=12):
        """Copy a bounded, path-checked set of navigation frames beside the attempt logs."""
        log_path = folder / "task-tail.log"
        run_log = getattr(self, "run_log_path", None)
        if run_log is not None:
            run_root = (self.root / "userdata/logs/runs").resolve()
            try:
                candidate = Path(run_log).resolve(strict=True)
                candidate.relative_to(run_root)
            except (OSError, ValueError, TypeError):
                pass
            else:
                log_path = candidate
        screenshots = (self.root / "userdata/logs/screenshots").resolve()
        if not log_path.is_file() or not screenshots.is_dir():
            return []
        parsed = []
        input_results = {}
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for line in lines:
            marker = "DU_NAV_DIAG "
            if marker not in line:
                continue
            try:
                row = json.loads(line.split(marker, 1)[1])
            except (json.JSONDecodeError, IndexError):
                continue
            event = row.get("event")
            frame_id = row.get("frame_id")
            if event in {"wall_escape_input_result", "door_interaction_result",
                         "event_interaction_input_result", "event_approach_input_result"} and isinstance(frame_id, str):
                input_results[frame_id] = {"dispatched": row.get("dispatched"),
                                           "time_ns": row.get("time_ns")}
                if event in {"wall_escape_input_result", "event_approach_input_result"}:
                    continue
            if event not in {"event_marker_detected", "event_interaction_result", "wall_escape_input",
                             "wall_escape_input_result", "wall_escape_observation", "door_candidate",
                             "door_candidate_rejected", "battle_perception", "f_prompt",
                             "door_prompt_decision", "door_interaction_input",
                             "door_interaction_result", "door_interaction_observation",
                             "event_interaction_input", "event_interaction_input_result",
                             "event_approach_input", "event_approach_observation",
                             "event_prompt_decision", "event_prompt_ocr",
                             "camera_input", "movement_input"}:
                continue
            raw = row.get("screenshot")
            if not isinstance(raw, str):
                continue
            try:
                image = Path(raw).resolve(strict=True)
                image.relative_to(screenshots)
            except (OSError, ValueError):
                continue
            if image.suffix.casefold() != ".png" or not image.is_file():
                continue
            frame_id = row.get("frame_id")
            if not isinstance(frame_id, str) or not re.fullmatch(r"du-[0-9]{5}-[0-9]+", frame_id):
                continue
            timestamp = row.get("time_ns")
            if not isinstance(timestamp, int):
                timestamp = 0
            parsed.append({"event": event, "frame_id": frame_id, "screenshot": image,
                           "time_ns": timestamp, "candidate": row.get("candidate"),
                           "candidate_image": row.get("candidate_image"),
                           "candidate_screen": row.get("candidate_screen"),
                           "coordinate_space": row.get("coordinate_space"),
                           "screenshot_pos": row.get("screenshot_pos"),
                           "screenshot_scale_factor": row.get("screenshot_scale_factor"),
                           "screenshot_size": row.get("screenshot_size"),
                           "marker_source": row.get("marker_source"),
                           "interaction_prompt": row.get("interaction_prompt"),
                           "key": row.get("key"), "input_frame_id": row.get("input_frame_id"),
                           "dispatched": row.get("dispatched"),
                           "sleeping_door_visual": row.get("sleeping_door_visual"),
                           "visible": row.get("visible"), "result": row.get("result"),
                           "progress": row.get("progress"), "purpose": row.get("purpose"),
                           "press_args": row.get("press_args"), "stage_after": row.get("stage_after"),
                           "enemy": row.get("enemy"), "objective": row.get("objective"),
                           "stage_detected": row.get("stage_detected"),
                           "station": row.get("station"),
                           "candidate_near_center": row.get("candidate_near_center"),
                           "visual_prompt_used": row.get("visual_prompt_used"),
                           "event_screen": row.get("event_screen"),
                           "close_popup": row.get("close_popup"),
                           "investigation_prompt": row.get("investigation_prompt"),
                           "target": row.get("target"), "threshold": row.get("threshold"),
                           "key_visible": row.get("key_visible"), "world_prompt": row.get("world_prompt"),
                           "elapsed_ms": row.get("elapsed_ms"), "duration": row.get("duration"),
                           "stage": row.get("stage")})
        for row in parsed:
            result = input_results.get(row["frame_id"])
            if result is not None:
                row["input_dispatched"] = result["dispatched"]
                row["input_result_time_ns"] = result["time_ns"]
        if not parsed:
            return []
        chosen = []
        def add(row):
            if row not in chosen and len(chosen) < limit:
                chosen.append(row)
        failed_room = getattr(self, "room", None)
        if isinstance(failed_room, (list, tuple)) and len(failed_room) >= 2:
            failed_progress = f"{failed_room[0]}/{failed_room[1]}"
            failed_rows = [row for row in parsed
                           if isinstance(row.get("stage"), str)
                           and row["stage"].startswith(failed_progress)]
        else:
            failed_rows = parsed
        # Preserve the semantic event timeline before filling the bounded bundle
        # with recent repeated navigation samples. A long run can otherwise leave
        # only its final log tail, losing the first interaction and bad marker.
        failed_marker_times = [row["time_ns"] for row in failed_rows
                               if row["event"] == "event_marker_detected"]
        failed_row_ids = {id(row) for row in failed_rows}
        interaction_rows = [row for row in parsed if row["event"] == "event_interaction_result"
                            and (id(row) in failed_row_ids or not failed_marker_times
                                 or min(abs(row["time_ns"] - value)
                                        for value in failed_marker_times) <= 300_000_000_000)]
        for row in interaction_rows[:1] + interaction_rows[-1:]:
            add(row)
        event_input_rows = [row for row in failed_rows
                            if row["event"] in {"event_interaction_input", "event_interaction_input_result"}]
        for row in event_input_rows[:1] + event_input_rows[-1:]:
            add(row)
        for event in ("event_approach_input", "event_approach_observation",
                      "event_prompt_decision", "event_prompt_ocr"):
            trace_rows = [row for row in failed_rows if row["event"] == event]
            for row in trace_rows[:1] + trace_rows[-1:]:
                add(row)
        marker_rows = [row for row in failed_rows if row["event"] == "event_marker_detected"]
        for row in marker_rows:
            if row["interaction_prompt"]:
                add(row)
        if marker_rows:
            add(marker_rows[0])
            add(marker_rows[-1])
            if interaction_rows:
                last_interaction = interaction_rows[-1]["time_ns"]
                preceding_marker = next((row for row in reversed(marker_rows)
                                         if row["time_ns"] < last_interaction), None)
                following_marker = next((row for row in marker_rows if row["time_ns"] > last_interaction), None)
                if preceding_marker:
                    add(preceding_marker)
                if following_marker:
                    add(following_marker)
        for row in sorted(failed_rows, key=lambda item: (item["time_ns"], item["frame_id"]))[-limit:]:
            add(row)
        for row in parsed:
            if row["event"] == "wall_escape_observation" and row["candidate"] is not None:
                add(row)
        for row in parsed:
            if row["event"] == "door_candidate" and row["sleeping_door_visual"]:
                add(row)
        inputs = {}
        for row in parsed:
            if row["event"] == "wall_escape_input":
                inputs.setdefault(row["key"], []).append(row)
        for key_rows in inputs.values():
            add(key_rows[0])
            add(key_rows[-1])
        for row in parsed:
            add(row)
        chosen.sort(key=lambda row: (row.get("time_ns") or 0, row["frame_id"]))
        manifest = []
        files = []
        for row in chosen:
            target = folder / f"diag-{row['frame_id']}.png"
            try:
                shutil.copyfile(row["screenshot"], target)
            except OSError:
                continue
            files.append(target)
            manifest.append({key: value for key, value in row.items() if key != "screenshot"} |
                            {"screenshot": target.name})
        if manifest:
            put(folder / "diagnostic-frames.json", manifest)
        return files

    def repair(self, folder, reason, remaining):
        if hasattr(self, "branch"):
            self.work_branch(self.branch)
        codex = shutil.which(self.limits.get("codex", "codex"))
        if not codex:
            raise Blocked("Codex CLI를 찾을 수 없습니다.")
        base = git("rev-parse", "HEAD", root=self.root)
        if git("status", "--porcelain", "--untracked-files=no", root=self.root):
            raise Blocked("검증 기준에 미커밋 소스가 있어 자동 패치를 중지합니다.")
        diagnostic_images = self.collect_navigation_diagnostic_frames(folder)
        images = [folder / name for name in ("error.png", "sample-1.png", "sample-0.png", "fresh_ready.png", "launch.png")
                  if (folder / name).is_file()] + diagnostic_images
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
            agent_root = Path(tempfile.gettempdir()) / f"march7th-codex-{self.run[:8]}-{trial.name}"
            git("worktree", "add", "--detach", str(agent_root), base, root=self.root)
            evidence = agent_root / ".harness" / "codex-evidence"
            evidence.mkdir(parents=True, exist_ok=True)
            for name in ("task-tail.log", "gui.log", "progress.jsonl", "diagnostic-frames.json",
                         *[image.name for image in images]):
                source = folder / name
                if source.is_file():
                    shutil.copyfile(source, evidence / name)
            request.write_text(self.repair_prompt(
                folder, reason, base, retry, feedback, workspace=agent_root, evidence=evidence), encoding="utf-8")
            patch = trial / "repair.diff"
            summary = trial / "agent-summary.txt"
            command = [codex, "exec", "--approve-for-me", "--ignore-user-config", "--ephemeral",
                       "-C", str(agent_root), "-o", str(summary)]
            model, effort = self.codex_settings.current()
            if model:
                command.extend(("--model", model))
            if effort:
                command.extend(("-c", f"model_reasoning_effort={json.dumps(effort)}"))
            copied_images = [evidence / image.name for image in images]
            if copied_images:
                command.extend(("--image", *map(str, copied_images)))
            command.extend(("--", "-"))
            environment = codex_environment()
            self.record("REPAIRING", f"Codex에 근본 원인과 패치 요청 ({retry + 1}/{remaining})", artifact=folder.name,
                        model=model or "CLI 기본 모델", reasoning_effort=effort or "CLI 기본 추론",
                        codex_pwsh=environment.get("M7_CODEX_PWSH", "Codex PATH 기본값"))
            try:
                with request.open("rb") as input_file:
                    code = self.run_command(command, trial / "codex.log", self.limits["codex_seconds"], stdin=input_file,
                                            env=environment)
                log = read_tail(trial / "codex.log", 12000).casefold()
                if "you’ve hit your usage limit" in log or "you've hit your usage limit" in log:
                    reason = "Codex 사용량 한도에 도달했습니다. 한도가 풀리면 저장된 오류에서 재개할 수 있습니다."
                    self.record("REPAIR_DEFERRED", reason, artifact=folder.name)
                    raise Blocked(reason)
                if code:
                    raise RepairRetry(f"Codex CLI 종료 코드 {code}: {log[-700:]}",
                                      category=codex_failure_category(log, code))
                staged = git("diff", "--cached", "--name-only", root=agent_root)
                untracked = git("ls-files", "--others", "--exclude-standard", root=agent_root)
                changed = git("diff", "HEAD", "--name-only", root=agent_root).splitlines()
                allowed = repair_files_for(self.content)
                if staged or untracked or not set(changed) <= allowed:
                    raise RepairRetry("Codex가 허용 목록 밖 파일을 만들거나 수정했습니다.",
                                      category="repair_scope_rejected")
                candidate = subprocess.check_output(
                    ["git", "diff", "--binary", "HEAD"], cwd=agent_root).decode("utf-8")
                if not candidate.strip():
                    detail = read_tail(summary, 2000).strip() or "Codex가 실제 소스 변경을 만들지 않았습니다."
                    if detail.startswith("NO_PATCH:"):
                        detail = detail.partition(":")[2].strip()
                    raise RepairRetry(f"Codex가 실제 파일 변경을 만들지 않았습니다. {detail}".rstrip(),
                                      category=no_patch_category(detail))
                patch.write_text(candidate, encoding="utf-8")
                if not valid_patch(candidate, self.content):
                    raise RepairRetry("diff 형식 또는 허용 수정 범위 검증 실패")
                self.validate_repair(folder, trial, patch, base)
                return retry + 1
            except (RepairRetry, CommandTimeout) as error:
                failure = str(error)
                category = getattr(error, "category", None) or (
                    "codex_timeout" if isinstance(error, CommandTimeout) else None)
                self.record("REPAIR_FAILED", failure, artifact=folder.name, repair_failure=category)
                diagnostics = [f"Previous repair failed: {failure}"]
                if category:
                    diagnostics.append(f"Failure category: {category}")
                for name in ("repair.diff", "validation.log", "candidate.log"):
                    if excerpt := read_tail(trial / name, 4500):
                        diagnostics.append(f"{name}:\n{excerpt}")
                feedback = "\n\n".join(diagnostics)
                (trial / "feedback.txt").write_text(feedback, encoding="utf-8")
            finally:
                try:
                    git("worktree", "remove", "--force", str(agent_root), root=self.root)
                except (OSError, subprocess.SubprocessError):
                    self.record("REPAIR_WORKTREE_CLEANUP_FAILED", "Codex 임시 작업본 정리에 실패했습니다.",
                                artifact=folder.name, repair_workspace=str(agent_root))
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
        if self.run_command([str(self.python), "-m", "pytest", "-v", self.content.REPLAY, "--junitxml", str(baseline)],
                            trial / "baseline.log", self.limits["validation_seconds"], cwd=validator) not in (0, 1):
            raise Blocked("OCR 재생 기준 검사가 실행되지 않았습니다.")
        old = replay_report(baseline)
        self.git_apply(patch, validator)
        worktree_files = git("diff", "--name-only", root=validator).splitlines()
        staged_files = git("diff", "--cached", "--name-only", root=validator).splitlines()
        untracked_files = git("ls-files", "--others", "--exclude-standard", root=validator).splitlines()
        files = sorted(set(worktree_files) | set(staged_files) | set(untracked_files))
        scope = repair_scope_report(files, self.content)
        content_path = Path(self.content.__file__).resolve()
        validator_runner = validator / "tools" / "test_harness" / "runner.py"
        validator_content = validator / "tools" / "test_harness" / Path(content_path).name
        scope.update({
            "base_sha": base,
            "validation_head": git("rev-parse", "HEAD", root=validator),
            "validator_root": str(validator.resolve()),
            "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "validator_runner_sha256": hashlib.sha256(validator_runner.read_bytes()).hexdigest(),
            "content_module": str(content_path),
            "content_sha256": hashlib.sha256(content_path.read_bytes()).hexdigest(),
            "validator_content_sha256": hashlib.sha256(validator_content.read_bytes()).hexdigest(),
            "patch_sha256": hashlib.sha256(patch.read_bytes()).hexdigest(),
            "worktree_paths": sorted(set(worktree_files)),
            "staged_paths": sorted(set(staged_files)),
            "untracked_paths": sorted(set(untracked_files)),
            "git_status": git("status", "--porcelain", "--untracked-files=all", root=validator).splitlines(),
        })
        put(trial / "scope-validation.json", scope)
        if not scope["accepted"]:
            raise RepairRetry(
                "패치의 실제 변경 파일이 허용 범위를 벗어났습니다. "
                f"actual={scope['changed_paths']}; unexpected={scope['unexpected_paths']}; "
                f"allowed={scope['allowed_paths']}; runner={scope['runner_sha256']}"
            )
        try:
            git("diff", "--check", root=validator)
        except subprocess.CalledProcessError as error:
            raise RepairRetry(f"git diff --check 실패: {error.output.decode('utf-8', errors='replace')}") from error
        if self.run_command([str(self.python), "-m", "pytest", "-v", *self.content.PYTEST],
                            trial / "validation.log", self.limits["validation_seconds"], cwd=validator):
            raise RepairRetry("후보 패치가 회귀 테스트를 통과하지 못했습니다.")
        self.check()
        candidate = trial / "candidate.xml"
        if self.run_command([str(self.python), "-m", "pytest", "-v", self.content.REPLAY, "--junitxml", str(candidate)],
                            trial / "candidate.log", self.limits["validation_seconds"], cwd=validator) not in (0, 1):
            raise RepairRetry("후보 OCR 재생 검사가 실행되지 않았습니다.")
        try:
            new = replay_report(candidate)
        except (Blocked, ElementTree.ParseError, OSError) as error:
            raise RepairRetry(f"후보 OCR 결과를 검증할 수 없습니다: {error}") from error
        if replay_has_regression(old, new):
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
        if hasattr(self, "branch"):
            self.work_branch(self.branch)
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
        if recovery and getattr(self, "equations", None) is not None:
            recovery = {**recovery, "equations": self.equations}
        put(self.recovery_path(), recovery)

    def save_blocked_handoff(self, reason):
        recovery = load(self.recovery_path(), {})
        folder = self.data / f"{self.run}-{self.attempt}"
        self.collect_navigation_diagnostic_frames(folder)
        evidence = [name for name in ("task-tail.log", "gui.log", "error.png", "sample-0.png",
                                      "sample-1.png", "progress.jsonl", "diagnostic-frames.json")
                   if (folder / name).is_file()]
        evidence.extend(path.name for path in sorted(folder.glob("diag-du-*.png")))
        put(self.data / f"{self.run}-handoff.json", {
            "state": "BLOCKED",
            "run": self.run,
            "attempt": self.attempt,
            "root": str(self.root),
            "branch": git("branch", "--show-current", root=self.root),
            "sha": git("rev-parse", "HEAD", root=self.root),
            "reason": reason,
            "room": getattr(self, "room", None),
            "objective": getattr(self, "objective", None),
            "equations": getattr(self, "equations", None),
            "stage_retry_attempt": load(self.root / "userdata/logs/korean_stage_timer.json", {}).get("retry_attempt"),
            "recovery": recovery,
            "evidence": evidence,
            "next_action": "Resolve the recorded blocker, inspect the listed evidence, then resume this saved run.",
        })

    def previous_recovery(self, previous):
        if not self.continuing:
            return {}
        persisted = load(self.recovery_path(), {})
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
                if event.get("event") == "room" and self.content.valid_room(room):
                    observed_room = event
                    break
            if observed_room:
                break
        observed_progress = observed_room["room"][0] if observed_room else 0
        persisted_progress = (persisted.get("room") or [0])[0]
        observed_is_newer = bool(observed_room and (
            not persisted
            or observed_progress > persisted_progress
            or (persisted.get("phase") == "verify" and observed_progress >= persisted_progress)
        ))
        if observed_is_newer:
            recovery = {"phase": "verify", "attempt": self.attempt,
                        "room": observed_room["room"], "objective": observed_room.get("objective")}
            if "equations" in observed_room:
                recovery["equations"] = observed_room["equations"]
            self.save_recovery(recovery)
            return recovery
        if persisted:
            return persisted
        # Older campaigns persisted the failure only in the dashboard history.
        failed = next((event for event in previous if event["attempt"] == self.attempt
                       and event["state"] == "FAILED"), None)
        if not self.recovery_path().exists() and failed and self.content.repairable(failed["message"]):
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
        self.equations = recovery.get("equations")
        deployed = load(folder / "deployment.json", {}).get("sha")
        current = git("rev-parse", "HEAD", root=self.root) if deployed else None
        dirty = git("status", "--porcelain", "--untracked-files=no", root=self.root) if deployed else None
        if deployed and current != deployed and not dirty:
            self.record("SOURCE_UPDATED", "실행 이후 검증된 소스 커밋이 적용되어 Codex 재패치를 건너뜁니다.",
                        artifact=folder.name, deployed=deployed, current=current)
            self.save_recovery({**recovery, "phase": "verify"})
            return 0
        applied = load(folder / "repair-commit.json", {}).get("sha")
        calls = 0
        if not applied or git("rev-parse", "HEAD", root=self.root) != applied:
            if remaining <= 0:
                raise Blocked("Codex 호출 한도 도달")
            calls = self.repair(folder, recovery["reason"], remaining)
        self.save_recovery({**recovery, "phase": "verify"})
        return calls

    def run_attempt(self, folder, checkpoint):
        self.gui = self.gui_pid = None
        self.cleanup_safe = False
        self.room = self.objective = self.equations = None
        folder.mkdir()
        put(self.current_result_path(), {"run": self.run, "attempt": self.attempt,
                                         "state": "RUNNING", "at": stamp()})
        if checkpoint is not None:
            self.record("VERIFYING", "현재 게임 화면에서 중간 인수", artifact=folder.name)
        else:
            self.record("RUNNING", f"{self.content.TITLE} {self.attempt}번째 시도 준비", artifact=folder.name)
        first = version(self.root, self.python) if self.python.is_file() else None
        failure = None
        try:
            self.work_branch(self.branch)
            status = self.launch(folder, verify_saved=checkpoint is not None)
            put(folder / "deployment.json", {**status, **first})
            self.record("RUNNING", "실제 GUI 실행 경로와 빌드 기준 확인", **first,
                        branch=self.branch, root=str(self.root), content=self.content.TASK, artifact=folder.name)
            if version(self.root, self.python) != first:
                raise Blocked("GUI 시작 중 실제 소스가 변경되었습니다.")
            self.monitor(folder, status, checkpoint)
            if version(self.root, self.python) != first:
                raise Blocked("탐사 중 실제 소스 버전이 변경되었습니다.")
        except Failure as error:
            failure = str(error)
            if self.content.repairable(failure) and not getattr(self, "single_attempt", False):
                self.save_recovery({"phase": "repair", "attempt": self.attempt, "reason": failure,
                                    "room": self.room, "objective": self.objective})
            try:
                self.collect_error_image(folder)
            except OSError as capture_error:
                self.record("EVIDENCE_UNAVAILABLE", str(capture_error), artifact=folder.name)
            raise
        except InterruptedError:
            if self.room or checkpoint is not None:
                saved = load(self.recovery_path(), {})
                self.save_recovery({"phase": "verify", "attempt": self.attempt,
                                    "room": self.room or checkpoint,
                                    "objective": (self.objective if self.objective is not None
                                                  else saved.get("objective"))})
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

    def diagnostic_limit(self):
        if (getattr(self, "single_attempt", False) and not getattr(self, "resume_once", False)
                and (self.root / ".harness" / "latency-request.json").is_file()
                and latency.request_matches(self.root, git("rev-parse", "HEAD", root=self.root))):
            return min(self.deadline, time.monotonic() + 15 * 60)
        return None

    def campaign(self):
        self.deadline = time.monotonic() + self.limits["total_seconds"]
        self.diagnostic_deadline = self.diagnostic_limit()
        state, reason = "BLOCKED", "최대 시도 횟수에 도달했습니다."
        previous = self.store.history(self.run)
        errors, _ = retention.retry_totals(previous)
        self.cleanup_safe = True
        self.room = self.objective = self.equations = self.last_progress = None
        try:
            self.previous_recovery(previous)
            single_attempt = getattr(self, "single_attempt", False)
            max_attempts = self.attempt + (1 if single_attempt else self.limits["max_attempts"])
            # The extra iteration can repair the last failure before applying
            # the GUI launch limit. A manual resume can then take over again.
            while self.attempt <= max_attempts:
                self.check()
                recovery = load(self.recovery_path(), {})
                if self.continuing and not self.content.valid_room(recovery.get("room")):
                    raise Blocked("저장 인수에 필요한 구역을 확인하지 못했습니다.")
                if recovery.get("phase") == "repair":
                    artifact = f"{self.run}-{recovery['attempt']}"
                    used = retention.repair_calls(self.store.history(self.run), artifact)
                    remaining = 0 if single_attempt else max(0, self.limits["max_repairs"] - used)
                    self.recover_failed_attempt(recovery, remaining)
                    recovery = load(self.recovery_path(), {})
                takeover = self.continuing or recovery.get("phase") == "verify"
                checkpoint = (recovery.get("room") or None) if takeover else None
                if self.continuing and not self.content.valid_room(checkpoint):
                    raise Blocked("복구 후 저장 인수 구역을 확인하지 못했습니다.")
                if self.attempt >= max_attempts:
                    break
                self.attempt += 1
                folder = self.data / f"{self.run}-{self.attempt}"
                try:
                    self.run_attempt(folder, checkpoint)
                except CheckpointUnavailable as error:
                    self.record("CHECKPOINT_UNAVAILABLE", f"{error} 새 탐사를 시작하지 않고 저장 위치 확인을 중단합니다.", artifact=folder.name)
                    self.save_recovery({"phase": "verify", "attempt": self.attempt,
                                        "room": self.room or recovery.get("room") or checkpoint,
                                        "objective": (self.objective if self.objective is not None
                                                      else recovery.get("objective"))})
                    raise Blocked(f"저장된 탐사 위치를 확인하지 못해 안전하게 중지했습니다: {error}") from error
                except Failure as error:
                    failure = str(error)
                else:
                    self.save_recovery({})
                    state, reason = "SUCCESS", self.content.SUCCESS
                    break
                normalized = re.sub(r"\d+(?=회|번째|초|분)", "#", failure)
                fingerprint = hashlib.sha256(f"{normalized}|{self.room}|{self.objective}".encode()).hexdigest()[:16]
                errors[fingerprint] += 1
                self.record("FAILED", failure, fingerprint=fingerprint, repeat=errors[fingerprint],
                            room=self.room, objective=self.objective, artifact=folder.name)
                if not self.content.repairable(failure):
                    self.save_recovery({"phase": "verify", "attempt": self.attempt,
                                        "room": self.room, "objective": self.objective})
                    raise Blocked(failure)
                if single_attempt:
                    if self.continuing:
                        self.save_recovery({"phase": "verify", "attempt": self.attempt,
                                            "room": self.room, "objective": self.objective})
                    raise Blocked(f"단독 검증 1회가 실패했습니다. 자동 수정이나 재시도 없이 중지합니다: {failure}")
                self.save_recovery({"phase": "repair", "attempt": self.attempt, "reason": failure,
                                    "room": self.room, "objective": self.objective})
        except InterruptedError:
            state, reason = ("PAUSED", "사용자가 일시정지했습니다.") if self.command == "pause" else (
                "STOPPED", "사용자가 중지했습니다.")
        except (Blocked, OSError, subprocess.SubprocessError, ValueError, KeyError,
                ElementTree.ParseError, self.psutil.Error) as error:
            state, reason = "BLOCKED", str(error)
        result = {"state": state, "reason": reason, "run": self.run, "attempt": self.attempt, "at": stamp()}
        put(self.current_result_path(), result)
        if state == "BLOCKED":
            try:
                self.save_blocked_handoff(reason)
            except (OSError, subprocess.SubprocessError) as error:
                self.record("HANDOFF_SAVE_FAILED", str(error))
        self.record(state, reason, room=getattr(self, "room", None),
                    objective=getattr(self, "objective", None),
                    last_progress=getattr(self, "last_progress", None),
                    cleanup_safe=self.cleanup_safe)
        if self.cleanup_safe and state in {"SUCCESS", "BLOCKED"} and not getattr(self, "single_attempt", False):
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
        artifact = re.fullmatch(r"/files/([a-f0-9]{32}-\d+)/(sample-[01]\.png|diag-du-[0-9]{5}-[0-9]+\.png|"
                                r"last-normal\.png|launch\.png|settled\.png|reward_received\.png|returned\.png|"
                                r"task-tail\.log|gui\.log|validation\.log|deployment\.json|repair\.diff|"
                                r"diagnostic-frames\.json)", self.path)
        if artifact:
            path = self.harness.data / artifact[1] / artifact[2]
            try:
                body = path.read_bytes()
            except OSError:
                pass
            else:
                mime = "image/png" if path.suffix == ".png" else (
                    "application/json; charset=utf-8" if path.suffix == ".json" else "text/plain; charset=utf-8")
                self.respond(body, mime)
                return
        elif self.path == "/api/status":
            self.respond(json.dumps(events, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            return
        elif self.path == "/api/direct-run":
            status = direct_status.direct_run_status(
                getattr(self.harness, "root", ROOT),
                stale_after=getattr(self.harness, "limits", {}).get("progress_seconds", 900),
            )
            self.respond(json.dumps(status, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            return
        elif self.path == "/":
            external = direct_status.direct_run_status(
                getattr(self.harness, "root", ROOT),
                stale_after=getattr(self.harness, "limits", {}).get("progress_seconds", 900),
            )
            rows = []
            for event in events:
                directory = event.get("artifact")
                links = " ".join(f'<a href="/files/{directory}/{file.name}">{label}</a>'
                                 for pattern, label in (("last-normal.png", "마지막 정상 화면"), ("sample-*.png", "화면"), ("error.png", "오류 화면"), ("settled.png", "정산"),
                                 ("reward_received.png", "보상"), ("gui.log", "GUI 로그"),
                                 ("task-tail.log", "작업 로그"), ("repair.diff", "수정"),
                                 ("deployment.json", "실행본"), ("diag-du-*.png", "진단 프레임"),
                                 ("diagnostic-frames.json", "프레임 기록"))
                                 for file in (self.harness.data / directory).glob(pattern)) if directory else ""
                detail = " · ".join(str(event[key]) for key in ("room", "objective", "equations", "last_progress", "sha",
                                  "runtime", "files", "repeat", "model", "reasoning_effort", "original_error") if event.get(key) is not None)
                message = re.sub(r"(\d+)회차 GUI 실행 준비$", r"\1번째 시도 준비", event["message"])
                rows.append(f"<tr><td data-label=\"시각\">{html.escape(event['at'][11:19])}</td>"
                            f"<td data-label=\"시도\">{event['attempt']}</td>"
                            f"<td data-label=\"상태\">{html.escape(event['state'])}</td>"
                            f"<td data-label=\"내역\"><details><summary>{html.escape(message)}</summary>"
                            f"<p>{html.escape(detail)}</p><details><summary>증거 보기</summary>{links}</details>"
                            f"</details></td></tr>")
            actions = "".join(f'<button name="action" value="{action}">{label}</button>'
                              for action, label in (("start", "시작"), ("start-once", "단독 검증 1회"),
                                                    ("resume-once", "저장 재개 검증 1회"),
                                                    ("takeover-current", "현재 탐사 인수"), ("pause", "일시정지"),
                                                    ("resume", "재개"), ("stop", "중지")))
            current = events[0] if events else {}
            run = current.get("run")
            counts = Counter(row["state"] for row in events if row["run"] == run)
            status = html.escape(current.get("state", "대기"))
            completed = self.harness.store.completed_runs()
            first = next((row for row in reversed(events) if row["run"] == run), None)
            ended = status in {"SUCCESS", "BLOCKED", "STOPPED", "PAUSED", "VERIFICATION_BLOCKED",
                               "VERIFICATION_FAILED", "VERIFICATION_VERIFIED"}
            elapsed = 0
            if first:
                end = datetime.fromisoformat(current["at"]) if ended else datetime.now().astimezone()
                elapsed = max(0, int((end - datetime.fromisoformat(first["at"])).total_seconds()))
            model, effort = self.harness.codex_settings.current()
            configured = html.escape(f"{model or 'CLI 기본 모델'} · {effort or 'CLI 기본 추론'}")
            self.respond((f'<!DOCTYPE html><html lang="ko"><meta charset="utf-8"><meta http-equiv="refresh" content="5">'
                          f'<title>{divergent.TITLE}</title><style>body{{font:16px system-ui;max-width:1200px;margin:2rem auto;'
                          'padding:0 1rem}td,th{padding:.45rem;text-align:left;vertical-align:top}button{margin-right:.5rem}'
                          'tr:nth-child(even){background:#eff4f8}td{overflow-wrap:anywhere}'
                           '.direct-run{border:1px solid #94a3b8;border-radius:.5rem;padding:.4rem 1rem;margin:1rem 0}'
                          '.table-wrap{overflow-x:auto}table{min-width:44rem;border-collapse:collapse;width:100%}'
                          'th:nth-child(-n+3),td:nth-child(-n+3){white-space:nowrap}'
                          'th:first-child,td:first-child{width:5.5rem}th:nth-child(2),td:nth-child(2){width:3.5rem}'
                          'th:nth-child(3),td:nth-child(3){width:9rem}'
                          'details summary{cursor:pointer;color:#075985}details a{display:inline-block;margin:.25rem .5rem .25rem 0}'
                          '@media(max-width:600px){body{margin:.75rem auto;padding:0 .5rem}button{margin:.25rem .25rem .25rem 0}'
                          '.table-wrap{overflow:visible}table,tbody,tr,td{display:block;width:100%;min-width:0}'
                          'table{border:0}thead{display:none}tr{border:1px solid #cbd5e1;border-radius:.5rem;'
                          'margin:.6rem 0;overflow:hidden}td{display:grid;grid-template-columns:3.8rem minmax(0,1fr);'
                          'gap:.4rem;padding:.5rem;border-bottom:1px solid #e2e8f0;white-space:normal}'
                          'td:last-child{border-bottom:0}td:before{content:attr(data-label);font-weight:600;color:#475569}'
                          'td:nth-child(-n+3){white-space:nowrap}details a{overflow-wrap:anywhere}}'
                          '</style>'
                          f'<h1>{divergent.TITLE}</h1>{direct_status.render_direct_run(external)}'
                          f'<p>{status} · 누적 완주 {completed}회 · 시도 {current.get("attempt", 0)}회 · '
                          f'경과 {elapsed // 60}분 · 실패 {counts["FAILED"]} · 수정 {counts["APPLYING"]}</p>'
                          f'<form method="post" action="/control"><input type="hidden" name="csrf" '
                          f'value="{html.escape(self.credentials["csrf"], quote=True)}">'
                          f'{actions}</form><p><a href="/codex-settings">Codex 설정</a> · {configured}</p>'
                          f'{self.validation_progress(current)}<div class="table-wrap"><table><thead><tr><th>시각</th><th>시도</th><th>상태</th><th>내역</th>'
                          f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div></html>').encode(), "text/html; charset=utf-8")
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
            if self.path == "/control" and fields["action"][0] not in {"start", "start-once", "resume-once", "takeover-current", "pause", "resume", "stop", "verify-once"}:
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
        elif fields["action"][0] == "verify-once":
            try:
                self.harness.verify_once(fields["run"][0], int(fields["attempt"][0]), fields["sha"][0])
            except (ValueError, KeyError, Blocked):
                self.send_error(409, "Invalid verification target or active worker")
                return
        else:
            try:
                self.harness.request(fields["action"][0])
            except Blocked as error:
                self.send_error(409, str(error))
                return
        if self.headers.get("Accept") == "application/json":
            self.respond(b'{"accepted":true}', "application/json; charset=utf-8")
            return
        self.send_response(303)
        self.send_header("Location", "/codex-settings?saved=1" if self.path == "/codex-settings" else "/")
        self.end_headers()


def main():
    parser = argparse.ArgumentParser(description=divergent.TITLE)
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
