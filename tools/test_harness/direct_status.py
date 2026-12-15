"""Read-only status for official 삼칠이 CLI runs outside the harness worker."""
import json
import html
import re
import time
from datetime import datetime
from pathlib import Path


RUN_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
ROOM = re.compile(r"^(\d+)/13\|")
LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s")
LOG_LIMIT = 2 * 1024 * 1024
DIRECT_TASKS = frozenset(("divergent", "divergenttemp"))


def _json(path):
    try:
        with path.open(encoding="utf-8-sig") as stream:
            value = json.load(stream)
    except (OSError, ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _same_process(lock, record):
    try:
        return bool(
            lock and record
            and lock.get("run_id") == record.get("run_id")
            and lock.get("pid") == record.get("pid")
            and lock.get("pid_create_time") is not None
            and record.get("pid_create_time") is not None
            and abs(float(lock["pid_create_time"]) - float(record["pid_create_time"])) < 1.0
        )
    except (TypeError, ValueError):
        return False


def _valid_progress(root, run_id, record):
    run_dir = (root / "userdata/logs/runs").resolve()
    screenshots_dir = (root / "userdata/logs/screenshots").resolve()
    raw_log_path = record.get("log_file")
    if raw_log_path is not None and not isinstance(raw_log_path, str):
        return None
    log_path = Path(raw_log_path or run_dir / f"{run_id}.log").resolve()
    if not log_path.is_relative_to(run_dir) or log_path.name != f"{run_id}.log":
        return None
    try:
        with log_path.open("rb") as stream:
            stream.seek(max(0, log_path.stat().st_size - LOG_LIMIT))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None

    for line in reversed(lines):
        marker = "DU_NAV_DIAG "
        if marker not in line:
            continue
        prefix, payload = line.split(marker, 1)
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        match = ROOM.match(str(event.get("stage") or ""))
        if event.get("event") != "battle_perception" or not match:
            continue
        room = int(match.group(1))
        if not 1 <= room <= 13:
            continue
        screenshot = event.get("screenshot")
        if not screenshot:
            continue
        if not isinstance(screenshot, str):
            continue
        screenshot_path = Path(screenshot)
        if not screenshot_path.is_absolute():
            screenshot_path = root / screenshot_path
        screenshot_path = screenshot_path.resolve()
        try:
            valid_screenshot = (screenshot_path.is_relative_to(screenshots_dir)
                                and screenshot_path.is_file() and screenshot_path.stat().st_size > 0)
        except OSError:
            valid_screenshot = False
        if not valid_screenshot:
            continue
        stamp = LOG_TIME.match(prefix)
        if not stamp:
            continue
        try:
            updated = datetime.strptime(stamp.group(1), "%Y-%m-%d %H:%M:%S,%f").astimezone()
        except ValueError:
            continue
        return {"room": [room, 13], "updated_at": updated.isoformat()}
    return None


def direct_run_status(root, *, now=None, stale_after=900, process_alive=None):
    """Return a separate dashboard view; never writes run history or control files."""
    root = Path(root).resolve()
    run_dir = root / "userdata/logs/runs"
    if process_alive is None:
        from utils.runs import is_process_alive
        process_alive = is_process_alive
    now = time.time() if now is None else now

    lock = _json(run_dir / "active.json")
    active_id = lock.get("run_id") if lock else None
    candidates = []
    if isinstance(active_id, str) and RUN_ID.fullmatch(active_id):
        candidates.append(active_id)
    try:
        recent_ids = sorted(
            (path.stem for path in run_dir.glob("*.json") if RUN_ID.fullmatch(path.stem)),
            reverse=True,
        )[:20]
    except OSError:
        recent_ids = []
    candidates.extend(run_id for run_id in recent_ids if run_id not in candidates)

    for run_id in candidates:
        record = _json(run_dir / f"{run_id}.json")
        if (not record or record.get("run_id") != run_id
                or record.get("task") not in DIRECT_TASKS
                or record.get("invoker") != "entry"):
            continue

        try:
            alive = bool(process_alive(record.get("pid"), record.get("pid_create_time")))
        except Exception:
            alive = False
        official_active = _same_process(lock, record) and alive
        recorded = record.get("status")
        if recorded == "running":
            state = "running" if official_active else "aborted" if not alive else "unverified"
        else:
            state = recorded or "unknown"

        progress = _valid_progress(root, run_id, record)
        age = max(0, now - datetime.fromisoformat(progress["updated_at"]).timestamp()) if progress else None
        started_age = None
        if progress is None and record.get("started_at"):
            try:
                started_age = max(0, int(now - datetime.fromisoformat(record["started_at"]).timestamp()))
            except (TypeError, ValueError):
                pass
        if state == "running":
            if progress is not None and age > stale_after:
                state = "stalled"
            elif progress is None:
                state = "stalled" if started_age is not None and started_age > stale_after else "starting"
        return {
            "run_id": run_id,
            "task": record.get("task"),
            "state": state,
            "official_active": official_active,
            "pid_alive": alive,
            "started_at": record.get("started_at"),
            "room": progress["room"] if progress else None,
            "updated_at": progress["updated_at"] if progress else None,
            "progress_age_seconds": int(age) if age is not None else None,
            "run_age_seconds": started_age,
            "stale_after_seconds": stale_after,
            "error": record.get("error"),
            "reason": record.get("reason"),
        }
    return None


def render_direct_run(status):
    if not status:
        return ""
    labels = {
        "running": "진행 중",
        "starting": "구역 인수 대기",
        "stalled": "진행 갱신 정체",
        "aborted": "프로세스 종료, 결과 미완료",
        "success": "완료",
        "failed": "실패",
        "stopped": "중지됨",
        "unverified": "실행 상태 확인 불가",
    }
    state = labels.get(status["state"], status["state"])
    room = f'{status["room"][0]}/{status["room"][1]}' if status.get("room") else "구역 증거 대기"
    updated = status.get("updated_at") or status.get("started_at") or "시각 정보 없음"
    age = status.get("progress_age_seconds")
    run_age = status.get("run_age_seconds")
    age_text = (f" · 마지막 구역 증거 {age // 60}분 전" if age is not None else
                f" · 시작 후 {run_age // 60}분 경과" if run_age is not None else "")
    detail = status.get("error") or status.get("reason") or ""
    return (
        '<section aria-label="삼칠이 직접 실행 상태" class="direct-run">'
        '<h2>삼칠이 직접 실행 · 하네스 이력과 분리</h2>'
        f'<p><strong>{html.escape(state)}</strong> · {html.escape(room)} · {html.escape(str(updated))}{age_text}</p>'
        f'<p>실행 ID <code>{html.escape(str(status["run_id"]))}</code></p>'
        f'<p>{html.escape(str(detail))}</p></section>'
    )
