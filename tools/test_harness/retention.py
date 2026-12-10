"""Keep only evidence tied to known, terminal harness attempts."""

from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys


ATTEMPT = re.compile(r"[a-f0-9]{32}-[1-9]\d*")
TERMINAL = {"SUCCESS", "BLOCKED"}
TEXT_LIMIT = 64 * 1024
REPAIR_FILES = {"repair.diff", "baseline.log", "validation.log", "candidate.log",
                "validation-status.json", "feedback.txt", "repair-commit.json"}
EVIDENCE = REPAIR_FILES | {"error.png", "last-normal.png", "gui.log", "task-tail.log", "progress.jsonl"}


def retry_totals(events):
    errors = Counter()
    repairs = 0
    for event in events:
        if "retry_totals" in event:
            saved = event["retry_totals"]
            errors.update(saved["errors"])
            return errors, repairs + saved["repairs"]
        if "fingerprint" in event:
            errors[event["fingerprint"]] += 1
        repairs += (event["state"] == "REPAIRING") - (event["state"] == "REPAIR_DEFERRED")
    return errors, repairs


def repair_calls_by_attempt(events):
    calls = Counter()
    for event in events:
        saved = event.get("retry_totals")
        if saved:
            calls.update(saved.get("repairs_by_attempt", {}))
            return calls
        artifact = event.get("artifact")
        if artifact:
            calls[artifact] += (event["state"] == "REPAIRING") - (event["state"] == "REPAIR_DEFERRED")
    return calls


def repair_calls(events, artifact):
    return max(0, repair_calls_by_attempt(events)[artifact])


def safe_entry(path):
    info = path.lstat()
    return not (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def files_under(folder):
    if not folder.exists():
        return []
    if not safe_entry(folder):
        raise OSError(f"Unexpected link: {folder}")
    files = []
    for parent, dirs, names in os.walk(folder, onerror=raise_error):
        for name in dirs + names:
            path = Path(parent) / name
            if not safe_entry(path):
                raise OSError(f"Unexpected link: {path}")
        files.extend(Path(parent) / name for name in names)
    return files


def raise_error(error):
    raise error


def keep_evidence(relative):
    if len(relative.parts) == 1:
        return relative.name in EVIDENCE
    return (len(relative.parts) == 2 and re.fullmatch(r"repair-\d+", relative.parts[0])
            and relative.name in REPAIR_FILES)


def excerpt(path, limit=TEXT_LIMIT):
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        if size <= limit:
            return
        stream.seek(-limit, os.SEEK_END)
        stream.readline()
        tail = stream.read()
    temp = path.with_name(path.name + ".retention-tmp")
    with temp.open("xb") as stream:
        stream.write(tail)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def retain_attempt(folder, files):
    normal = folder / "last-normal.png"
    if not normal.exists():
        samples = [path for path in files if path.parent == folder and path.name in {"sample-0.png", "sample-1.png"}]
        if samples:
            shutil.copyfile(max(samples, key=lambda path: path.stat().st_mtime_ns), normal)
    for path in files:
        if not keep_evidence(path.relative_to(folder)):
            path.unlink(missing_ok=True)
        elif path.suffix in {".log", ".jsonl"}:
            excerpt(path)
    for parent, dirs, _ in os.walk(folder, topdown=False):
        for name in dirs:
            path = Path(parent) / name
            if not any(path.iterdir()):
                path.rmdir()


def clean(store, result, *, report=False):
    """Report or compact only attempts linked to the timeline of a terminal run."""
    with store.lock, store.db:
        rows = store.db.execute("SELECT id, run, attempt, state, data FROM timeline ORDER BY id DESC").fetchall()
        by_run = defaultdict(list)
        by_attempt = defaultdict(list)
        for row in rows:
            row_id, run, attempt, state, data = row
            by_run[run].append(row)
            by_attempt[(run, attempt)].append(row)
        terminal = {run: group[0] for run, group in by_run.items()
                    if group[0][3] in TERMINAL and json.loads(group[0][4]).get("cleanup_safe", True)
                    and (run != result.get("run") or result.get("state") == group[0][3])}
        blocked = [key for key, group in by_attempt.items()
                   if key[0] in terminal and terminal[key[0]][3] == "BLOCKED"
                   and any(row[3] in {"FAILED", "BLOCKED"} for row in group)]
        blocked.sort(key=lambda key: max(row[0] for row in by_attempt[key]
                                         if row[3] in {"FAILED", "BLOCKED"}), reverse=True)
        retained = set(blocked[:3])
        full = set()
        for run, row in terminal.items():
            if row[3] != "BLOCKED" or run != result.get("run"):
                continue
            path = store.root / f"{run}-recovery.json"
            if not re.fullmatch(r"[a-f0-9]{32}", run or ""):
                continue
            try:
                if not safe_entry(path):
                    raise OSError(f"Unexpected link: {path}")
                recovery = json.loads(path.read_text(encoding="utf-8-sig"))
                if recovery.get("phase") == "repair":
                    full.add((run, recovery["attempt"]))
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError):
                full.update(key for key in by_attempt if key[0] == run)

        inventory = []
        deferred = set()
        for key in by_attempt:
            run, attempt = key
            name = f"{run}-{attempt}"
            if not ATTEMPT.fullmatch(name):
                continue
            folder = store.root / name
            action = ("preserve" if run not in terminal or key in full
                      else "trim" if key in retained else "delete")
            try:
                files = files_under(folder)
                size = sum(path.stat().st_size for path in files)
                inventory.append({"attempt": name, "action": action, "files": len(files), "bytes": size})
                if report or action == "preserve" or not folder.exists():
                    continue
                if action == "trim":
                    retain_attempt(folder, files)
                else:
                    shutil.rmtree(folder)
            except OSError as error:
                deferred.add(run)
                print(f"하네스 증거 정리 보류 ({name}): {error}", file=sys.stderr, flush=True)

        keep_ids = {row[0] for row in terminal.values() if row[1] == result.get("run")
                    or any(key[0] == row[1] for key in retained | full)}
        if rows:
            keep_ids.add(rows[0][0])
        for key in retained | full:
            group = by_attempt.get(key, [])
            keep_ids.update(row[0] for row in (group if key in full else group[:120]))
            last_progress = next((row[0] for row in group
                                  if row[3] == "RUNNING" and json.loads(row[4]).get("room")), None)
            keep_ids.add(last_progress)
            keep_ids.update(row[0] for row in group if row[3] in {"FAILED", "BLOCKED"})
        remove = {row[0] for row in rows if row[1] in terminal and row[1] not in deferred
                  and row[0] not in keep_ids}
        if not report:
            for run, row in terminal.items():
                group = by_run[run]
                if run in deferred:
                    continue
                if row[3] == "BLOCKED" and row[0] in keep_ids:
                    event_data = [{"state": event[3], **json.loads(event[4])} for event in group]
                    errors, repairs = retry_totals(event_data)
                    repairs_by_attempt = repair_calls_by_attempt(event_data)
                    data = json.loads(row[4])
                    data["retry_totals"] = {"errors": errors, "repairs": repairs,
                                             "repairs_by_attempt": repairs_by_attempt}
                    store.db.execute("UPDATE timeline SET data = ? WHERE id = ?",
                                     (json.dumps(data, ensure_ascii=False), row[0]))
                success_ids = {event[0] for event in group if event[3] == "SUCCESS"}
                if success_ids and success_ids <= remove:
                    store.db.execute("UPDATE retention_count SET value = value + 1 WHERE id = 1")
            store.db.executemany("DELETE FROM timeline WHERE id = ?", ((row_id,) for row_id in remove))
        return {"attempts": inventory, "events_to_remove": len(remove), "events_total": len(rows),
                "deferred_runs": sorted(deferred)}
