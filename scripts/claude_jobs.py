"""Local async job primitives for claude_delegate.py."""
from __future__ import annotations

import argparse
import csv
import json
import os
import threading
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from claude_bridge import (
    _augment_path_env,
    _build_command,
    _extract_result_json,
    _partial_text_from_stream_event,
    _resolve_executable,
    _rewrite_npm_wrapper,
)

DEFAULT_JOB_STORE = SCRIPT_DIR.parent / ".claude-delegate-jobs"
STARTUP_BARRIER_TIMEOUT_SECONDS = 120.0
STOP_GRACE_SECONDS = 5.0
STOP_FORCE_SECONDS = 10.0
TERMINAL_STATES = {"succeeded", "failed", "stopped"}
ACTIVE_STATES = {"queued", "starting", "running", "stopping"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def stable_job_store(value: str = "") -> Path:
    return Path(value).expanduser().resolve() if value else DEFAULT_JOB_STORE


def job_dir(job_store: Path, job_id: str) -> Path:
    return job_store / job_id


def record_path(job_store: Path, job_id: str) -> Path:
    return job_dir(job_store, job_id) / "record.json"


def lock_dir(job_store: Path) -> Path:
    return job_store / "locks"


def session_lock_path(job_store: Path, session_id: str) -> Path:
    digest = sha256(session_id.encode("utf-8")).hexdigest()
    return lock_dir(job_store) / f"session-{digest}.lock"


@contextmanager
def _record_lock(job_store: Path, job_id: str):
    lock_path = job_dir(job_store, job_id) / "record.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp_path.write_text(content, encoding="utf-8")
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def write_record(job_store: Path, job_id: str, record: Dict[str, Any]) -> None:
    record = dict(record)
    record["updated_at"] = utc_now()
    _atomic_write_text(record_path(job_store, job_id), json.dumps(record, ensure_ascii=False, indent=2))


def _notification_payload(record: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": record.get("job_id", ""),
        "state": record.get("state", ""),
        "success": bool(record.get("success", False)),
        "SESSION_ID": record.get("SESSION_ID", ""),
        "requested_SESSION_ID": record.get("requested_SESSION_ID", ""),
        "agent_messages": record.get("agent_messages", ""),
        "agent_messages_partial": bool(record.get("agent_messages_partial", False)),
        "error": record.get("error", ""),
        "paths": record.get("paths", {}),
        "finished_at": record.get("finished_at") or record.get("stopped_at", ""),
        "options": record.get("options", {}),
    }


def _parse_notify_command(value: str) -> List[str]:
    stripped = value.strip()
    if not stripped:
        return []
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return shlex.split(stripped, posix=os.name != "nt")
    if not isinstance(parsed, list) or not parsed or not all(isinstance(item, str) and item for item in parsed):
        raise ValueError("--notify-command JSON form must be a non-empty string array")
    return parsed


def _claim_notification_locked(record: Dict[str, Any]) -> bool:
    if record.get("notification_claimed_at") or record.get("notification_sent_at"):
        return False
    if not record.get("notify_file") and not record.get("notify_command"):
        return False
    record["notification_claimed_at"] = utc_now()
    return True


def _emit_completion_notification(
    job_store: Path, job_id: str, record: Dict[str, Any], *, claimed: bool = False
) -> None:
    with _record_lock(job_store, job_id):
        current = _read_record_file(job_store, job_id)
        if claimed:
            if not current.get("notification_claimed_at") or current.get("notification_sent_at"):
                return
        elif not _claim_notification_locked(current):
            return
        else:
            write_record(job_store, job_id, current)
        record = current

    payload = _notification_payload(record)
    notify_file = str(record.get("notify_file", ""))
    notify_command = str(record.get("notify_command", ""))
    notification_errors: List[str] = []
    if notify_file:
        try:
            _atomic_write_text(Path(notify_file).expanduser(), json.dumps(payload, ensure_ascii=False, indent=2))
        except OSError as error:
            notification_errors.append(f"notify_file failed: {error}")

    if notify_command:
        try:
            command = _parse_notify_command(notify_command)
            if command:
                completed = subprocess.run(
                    command,
                    input=json.dumps(payload, ensure_ascii=False),
                    cwd=record.get("cd") or None,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    check=False,
                    timeout=int(record.get("notify_timeout_seconds") or 30),
                )
                if completed.returncode != 0:
                    notification_errors.append(f"notify_command exit {completed.returncode}: {completed.stderr.strip()}")
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            notification_errors.append(f"notify_command failed: {error}")

    with _record_lock(job_store, job_id):
        updated = _read_record_file(job_store, job_id)
        updated["notification_sent_at"] = utc_now()
        if notification_errors:
            updated["notification_errors"] = notification_errors
        else:
            updated.pop("notification_errors", None)
        write_record(job_store, job_id, updated)


def _read_record_file(job_store: Path, job_id: str) -> Dict[str, Any]:
    path = record_path(job_store, job_id)
    if not path.is_file():
        raise FileNotFoundError(f"Unknown delegate job: {job_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def read_record(job_store: Path, job_id: str, *, refresh_stale: bool = True) -> Dict[str, Any]:
    record = _read_record_file(job_store, job_id)
    if record.get("state") in ACTIVE_STATES:
        with _record_lock(job_store, job_id):
            record = _read_record_file(job_store, job_id)
            _reconcile_stream_output_locked(job_store, job_id, record)
    if not refresh_stale:
        return record
    return _refresh_record_if_stale(job_store, job_id, record)


def list_records(job_store: Path, *, refresh_stale: bool = True) -> List[Dict[str, Any]]:
    if not job_store.is_dir():
        return []
    records: List[Dict[str, Any]] = []
    for path in sorted(job_store.glob("*/record.json")):
        try:
            job_id = path.parent.name
            records.append(read_record(job_store, job_id, refresh_stale=refresh_stale))
        except (OSError, json.JSONDecodeError):
            continue
    records.sort(key=lambda item: item.get("created_at", ""))
    return records


def local_status(job_store: Path, job_id: str = "") -> Dict[str, Any]:
    if job_id:
        return read_record(job_store, job_id, refresh_stale=False)
    return {"jobs": list_records(job_store, refresh_stale=False)}


def _job_paths(job_store: Path, job_id: str) -> Dict[str, str]:
    directory = job_dir(job_store, job_id)
    return {
        "job_dir": str(directory),
        "record": str(directory / "record.json"),
        "prompt": str(directory / "prompt.txt"),
        "handoff": str(directory / "handoff.txt"),
        "stdout": str(directory / "stdout.txt"),
        "stderr": str(directory / "stderr.txt"),
        "worker_log": str(directory / "worker.log"),
    }


def _running_records_for_session(job_store: Path, session_id: str) -> List[Dict[str, Any]]:
    if not session_id:
        return []
    matches: List[Dict[str, Any]] = []
    for record in list_records(job_store, refresh_stale=True):
        if record.get("state") in TERMINAL_STATES:
            continue
        if session_id in {record.get("SESSION_ID"), record.get("requested_SESSION_ID")}:
            matches.append(record)
    return matches


def ensure_session_available(job_store: Path, session_id: str) -> None:
    matches = _running_records_for_session(job_store, session_id)
    if matches:
        job_ids = ", ".join(str(record.get("job_id", "")) for record in matches)
        raise RuntimeError(f"SESSION_ID {session_id!r} already has a running delegate job: {job_ids}")


def _read_lock(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _lock_blocks_session(job_store: Path, path: Path, session_id: str) -> bool:
    lock = _read_lock(path)
    job_id = str(lock.get("job_id", ""))
    if not job_id:
        return True
    try:
        record = read_record(job_store, job_id, refresh_stale=True)
    except FileNotFoundError:
        return True
    if record.get("state") in TERMINAL_STATES:
        path.unlink(missing_ok=True)
        return False
    if session_id in {record.get("SESSION_ID"), record.get("requested_SESSION_ID")}:
        return True
    return True


def acquire_session_lock(job_store: Path, session_id: str, job_id: str) -> Optional[Path]:
    if not session_id:
        return None
    lock_path = session_lock_path(job_store, session_id)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": session_id,
        "job_id": job_id,
        "created_at": utc_now(),
    }
    while True:
        try:
            with lock_path.open("x", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            return lock_path
        except FileExistsError:
            if _lock_blocks_session(job_store, lock_path, session_id):
                lock = _read_lock(lock_path)
                blocker = lock.get("job_id", "unknown")
                raise RuntimeError(f"SESSION_ID {session_id!r} already has a running delegate job: {blocker}")


def release_session_lock(job_store: Path, session_id: str, job_id: str) -> None:
    if not session_id:
        return
    path = session_lock_path(job_store, session_id)
    lock = _read_lock(path)
    if lock.get("job_id") == job_id:
        path.unlink(missing_ok=True)


def _spawn_worker(job_store: Path, job_id: str, worker_log_path: Path) -> int:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_worker",
        "--job-store",
        str(job_store),
        "--job-id",
        job_id,
    ]
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    worker_log_path.parent.mkdir(parents=True, exist_ok=True)
    worker_log = worker_log_path.open("a", encoding="utf-8", errors="replace")
    try:
        process = subprocess.Popen(
            command,
            cwd=str(SCRIPT_DIR.parent),
            stdin=subprocess.DEVNULL,
            stdout=worker_log,
            stderr=worker_log,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            close_fds=True,
        )
    finally:
        worker_log.close()
    return int(process.pid)


def _pid_status(pid: int) -> str:
    """Return alive, exited, or unknown; uncertainty must not permit finalization."""
    if pid <= 0:
        return "exited"
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "exited"
        except PermissionError:
            return "alive"
        except OSError:
            return "unknown"
        return "alive"

    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    output = result.stdout.strip()
    if not output:
        return "unknown"
    if "No tasks are running" in output:
        return "exited"
    try:
        rows = list(csv.reader(output.splitlines()))
        pids = {int(row[1]) for row in rows if len(row) > 1 and row[1].isdigit()}
    except (csv.Error, ValueError):
        return "unknown"
    if pid in pids:
        return "alive"
    if pids:
        return "exited"
    return "unknown"


def _pid_alive(pid: int) -> bool:
    # Conservative compatibility wrapper: unknown is treated as potentially alive.
    return _pid_status(pid) != "exited"


def _record_has_live_process(record: Dict[str, Any]) -> bool:
    if record.get("state") in TERMINAL_STATES:
        return False
    for key in ("worker_pid", "child_pid"):
        try:
            pid = int(record.get(key) or 0)
        except (TypeError, ValueError):
            pid = 0
        if _pid_alive(pid):
            return True
    return False


def _refresh_record_if_stale(job_store: Path, job_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
    if record.get("state") not in ACTIVE_STATES:
        return record
    with _record_lock(job_store, job_id):
        current = _read_record_file(job_store, job_id)
        if current.get("state") not in ACTIVE_STATES:
            return current
        # Queued means the parent has not yet registered the worker PID. It is a
        # startup barrier, not evidence that the job has gone stale.
        if not current.get("worker_pid"):
            return current
        process_states = [
            _pid_status(int(current.get(key) or 0))
            for key in ("worker_pid", "child_pid")
            if current.get(key)
        ]
        if any(state != "exited" for state in process_states):
            return current
        current = _reconcile_stream_output_locked(job_store, job_id, current, force=True)
        current["finished_at"] = current.get("finished_at") or utc_now()
        current["stale_detected"] = True
        if current.get("stop_requested"):
            current.update({"state": "stopped", "success": False,
                            "error": "Delegate job stopped or lost before a clean shutdown completed."})
        elif current.get("stream_result"):
            current.update({
                "state": "failed", "success": False,
                "error": "Claude emitted a final result, but the worker exited before recording its exit status; completion status is unknown.",
            })
        else:
            current.update({"state": "failed", "success": False,
                            "error": "Delegate job record is stale; no live process was found."})
        notification_claimed = _claim_notification_locked(current)
        write_record(job_store, job_id, current)
        final_record = _read_record_file(job_store, job_id)
    release_session_lock(job_store, final_record.get("requested_SESSION_ID", ""), job_id)
    release_session_lock(job_store, final_record.get("SESSION_ID", ""), job_id)
    _emit_completion_notification(job_store, job_id, final_record, claimed=notification_claimed)
    return final_record


@contextmanager
def _session_lock_for_job(job_store: Path, session_id: str, job_id: str):
    acquired = acquire_session_lock(job_store, session_id, job_id)
    try:
        yield acquired
    except Exception:
        release_session_lock(job_store, session_id, job_id)
        raise


def start_job(
    args: argparse.Namespace,
    prompt_to_send: str,
    handoff: str,
    *,
    require_session_lock: bool = False,
) -> Dict[str, Any]:
    job_store = stable_job_store(getattr(args, "job_store", ""))
    requested_session_id = getattr(args, "SESSION_ID", "")
    job_id = uuid.uuid4().hex
    directory = job_dir(job_store, job_id)
    paths = _job_paths(job_store, job_id)
    should_lock = require_session_lock or bool(requested_session_id)
    with _session_lock_for_job(job_store, requested_session_id if should_lock else "", job_id):
        if should_lock:
            ensure_session_available(job_store, requested_session_id)
        directory.mkdir(parents=True, exist_ok=False)
        Path(paths["prompt"]).write_text(prompt_to_send, encoding="utf-8")
        Path(paths["handoff"]).write_text(handoff, encoding="utf-8")

        now = utc_now()
        record: Dict[str, Any] = {
            "job_id": job_id,
            "state": "queued",
            "launcher_pid": os.getpid(),
            "created_at": now,
            "updated_at": now,
            "cd": str(Path(args.cd).expanduser().resolve()),
            "requested_SESSION_ID": requested_session_id,
            "SESSION_ID": "",
            "handoff_used": bool(getattr(args, "handoff_used", False)),
            "notify_file": str(Path(args.notify_file).expanduser().resolve()) if getattr(args, "notify_file", "") else "",
            "notify_command": getattr(args, "notify_command", ""),
            "notify_timeout_seconds": int(getattr(args, "notify_timeout_seconds", 30) or 30),
            "paths": paths,
            "options": {
                "permission_mode": args.permission_mode,
                "add_dir": list(args.add_dir),
                "model": args.model,
                "effort": args.effort or "",
                "return_raw_result": bool(args.return_raw_result),
            },
        }
        write_record(job_store, job_id, record)

        worker_pid = _spawn_worker(job_store, job_id, Path(paths["worker_log"]))
        with _record_lock(job_store, job_id):
            record = _read_record_file(job_store, job_id)
            record["worker_pid"] = worker_pid
            if record.get("state") == "queued":
                record["state"] = "starting"
            write_record(job_store, job_id, record)
        return read_record(job_store, job_id, refresh_stale=False)


def _build_error(stdout: str, stderr: str, parsed: Optional[Dict[str, Any]], returncode: int) -> str:
    parts: List[str] = []
    if parsed:
        if parsed.get("result"):
            parts.append(str(parsed.get("result")))
        if parsed.get("message"):
            parts.append(str(parsed.get("message")))
    if stdout.strip():
        parts.append(stdout.strip())
    if stderr.strip():
        parts.append(stderr.strip())
    if returncode != 0:
        parts.append(f"Claude exit code: {returncode}")
    return "\n\n".join(part for part in parts if part).strip() or "Unknown Claude job failure."


def _request_pid_termination(pid: int) -> None:
    """Request graceful termination where supported; force is a separate step."""
    if pid <= 0:
        return
    if os.name == "nt":
        # Without /F, taskkill requests normal termination first. The caller
        # polls for exit and escalates explicitly if the process stays alive.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.kill(pid, 15)
    except ProcessLookupError:
        pass


def _force_terminate_pid(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.kill(pid, 9)
    except ProcessLookupError:
        pass


def _wait_pid_exit(pid: int, timeout_seconds: float) -> bool:
    if pid <= 0:
        return True
    deadline = time.monotonic() + timeout_seconds
    while _pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def stop_job(job_store: Path, job_id: str) -> Dict[str, Any]:
    with _record_lock(job_store, job_id):
        record = _read_record_file(job_store, job_id)
        if record.get("state") in TERMINAL_STATES:
            return record
        record["stop_requested"] = True
        record["state"] = "stopping"
        write_record(job_store, job_id, record)

    child_pid = int(record.get("child_pid") or 0)
    worker_pid = int(record.get("worker_pid") or 0)

    # Stop only the registered CLI child. The worker remains responsible for
    # reading the stable output tail, committing state, and delivering hooks.
    if child_pid:
        _request_pid_termination(child_pid)
        if not _wait_pid_exit(child_pid, STOP_GRACE_SECONDS):
            _force_terminate_pid(child_pid)
            if not _wait_pid_exit(child_pid, STOP_FORCE_SECONDS):
                return _read_record_file(job_store, job_id)

    if not worker_pid:
        # The launcher may still be creating/registering the worker. Do not
        # finalize while that startup barrier is unresolved.
        return _read_record_file(job_store, job_id)

    current = _read_record_file(job_store, job_id)
    hook_timeout = max(1, int(current.get("notify_timeout_seconds") or 30))
    wait_seconds = hook_timeout + 5 if current.get("notification_claimed_at") else STARTUP_BARRIER_TIMEOUT_SECONDS + hook_timeout + 5
    if not _wait_pid_exit(worker_pid, wait_seconds):
        return _read_record_file(job_store, job_id)

    # Recheck both process identities immediately before stable-tail recovery.
    for pid in (child_pid, worker_pid):
        if pid and _pid_status(pid) != "exited":
            return _read_record_file(job_store, job_id)

    # Both CLI and worker are confirmed gone. The caller becomes the fallback
    # arbiter, replays the stable stdout tail, then commits stopped + claim once.
    with _record_lock(job_store, job_id):
        current = _read_record_file(job_store, job_id)
        if current.get("state") not in TERMINAL_STATES:
            current = _reconcile_stream_output_locked(job_store, job_id, current, force=True)
            current.update({
                "state": "stopped",
                "stop_requested": True,
                "stopped_at": utc_now(),
                "finished_at": current.get("finished_at") or utc_now(),
                "success": False,
                "error": "Delegate job stopped by explicit stop command.",
            })
            notification_claimed = _claim_notification_locked(current)
            write_record(job_store, job_id, current)
        else:
            notification_claimed = False
        final_record = _read_record_file(job_store, job_id)
    release_session_lock(job_store, final_record.get("requested_SESSION_ID", ""), job_id)
    release_session_lock(job_store, final_record.get("SESSION_ID", ""), job_id)
    _emit_completion_notification(job_store, job_id, final_record, claimed=notification_claimed)
    return final_record


def wait_job(job_store: Path, job_id: str, timeout_seconds: Optional[float], poll_interval: float) -> Dict[str, Any]:
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    while True:
        record = read_record(job_store, job_id)
        if record.get("state") in TERMINAL_STATES:
            return record
        if deadline is not None and time.monotonic() >= deadline:
            return {
                "success": False,
                "timed_out": True,
                "job_id": job_id,
                "state": record.get("state", "unknown"),
                "message": "Wait timed out; job is still running. Use stop to terminate it.",
                "paths": record.get("paths", {}),
            }
        time.sleep(max(0.05, poll_interval))


def _worker_update(job_store: Path, job_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    with _record_lock(job_store, job_id):
        record = _read_record_file(job_store, job_id)
        if record.get("state") in TERMINAL_STATES:
            return record
        updates = dict(updates)
        if record.get("stop_requested"):
            if updates.get("state") in {"succeeded", "failed"}:
                updates.update({"state": "stopped", "success": False,
                                "error": "Delegate job stopped by explicit stop command."})
            elif record.get("state") == "stopping":
                updates.pop("state", None)
        record.update(updates)
        write_record(job_store, job_id, record)
        return record


def _apply_stream_line(record: Dict[str, Any], line: str) -> bool:
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        return False
    if not isinstance(message, dict):
        return False
    if message.get("type") == "result":
        if message.get("is_error"):
            record["stream_diagnostic"] = message.get("result") or message.get("message") or message
            record["stream_state"] = "error"
            record["stream_result"] = message
            record["agent_messages_partial"] = bool(record.get("agent_messages"))
        else:
            result_text = message.get("result")
            if isinstance(result_text, str):
                record["agent_messages"] = result_text
            record["agent_messages_partial"] = False
            record["stream_state"] = "complete"
            record["stream_result"] = message
        if message.get("session_id"):
            record["SESSION_ID"] = message["session_id"]
        record["stream_result_at"] = utc_now()
        return True
    partial = _partial_text_from_stream_event(line)
    if partial:
        record["agent_messages"] = str(record.get("agent_messages", "")) + partial
        record["agent_messages_partial"] = True
        record["stream_state"] = "streaming"
        record["partial_updated_at"] = utc_now()
        return True
    return False


def _reconcile_stream_output_locked(
    job_store: Path, job_id: str, record: Dict[str, Any], *, force: bool = False
) -> Dict[str, Any]:
    if record.get("stream_result"):
        return record
    stdout_path = Path(record.get("paths", {}).get("stdout", ""))
    if not stdout_path.is_file():
        return record
    previous_offset = int(record.get("stream_stdout_offset", 0) or 0)
    offset = previous_offset
    changed = False
    with stdout_path.open("r", encoding="utf-8", errors="replace", newline="") as stream:
        stream.seek(offset)
        while True:
            line_start = stream.tell()
            line = stream.readline()
            if not line:
                break
            if not line.endswith("\n"):
                if not force:
                    stream.seek(line_start)
                    break
                try:
                    json.loads(line)
                except json.JSONDecodeError:
                    stream.seek(line_start)
                    break
            offset = stream.tell()
            changed = _apply_stream_line(record, line) or changed
    record["stream_stdout_offset"] = offset
    now = time.monotonic()
    last_update = float(record.get("_stream_record_write_monotonic", 0) or 0)
    if (changed or offset != previous_offset) and (force or now - last_update >= 1.0 or record.get("stream_result")):
        record["_stream_record_write_monotonic"] = now
        write_record(job_store, job_id, record)
    return record


def _stream_follower(job_store: Path, job_id: str, process: subprocess.Popen[str]) -> None:
    while process.poll() is None:
        with _record_lock(job_store, job_id):
            record = _read_record_file(job_store, job_id)
            if record.get("state") in TERMINAL_STATES:
                return
            _reconcile_stream_output_locked(job_store, job_id, record)
        time.sleep(0.1)
    with _record_lock(job_store, job_id):
        record = _read_record_file(job_store, job_id)
        _reconcile_stream_output_locked(job_store, job_id, record, force=True)


def _finish_worker_launch_failure(job_store: Path, job_id: str, error: str) -> Dict[str, Any]:
    with _record_lock(job_store, job_id):
        record = _read_record_file(job_store, job_id)
        if record.get("state") not in TERMINAL_STATES:
            if record.get("stop_requested"):
                record.update({"state": "stopped", "success": False,
                               "error": "Delegate job stopped by explicit stop command."})
            else:
                record.update({"state": "failed", "success": False, "error": error})
            record["finished_at"] = utc_now()
            notification_claimed = _claim_notification_locked(record)
            write_record(job_store, job_id, record)
        else:
            notification_claimed = False
        final_record = _read_record_file(job_store, job_id)
    release_session_lock(job_store, final_record.get("requested_SESSION_ID", ""), job_id)
    release_session_lock(job_store, final_record.get("SESSION_ID", ""), job_id)
    _emit_completion_notification(job_store, job_id, final_record, claimed=notification_claimed)
    return final_record


def run_worker(job_store: Path, job_id: str) -> None:
    own_pid = os.getpid()
    startup_deadline = time.monotonic() + STARTUP_BARRIER_TIMEOUT_SECONDS
    while True:
        stop_before_start = False
        with _record_lock(job_store, job_id):
            record = _read_record_file(job_store, job_id)
            if record.get("state") in TERMINAL_STATES:
                return
            if record.get("stop_requested"):
                stop_before_start = True
            elif record.get("worker_pid") == own_pid and record.get("state") == "starting":
                break
            elif time.monotonic() >= startup_deadline:
                # Recheck under the record lock so a slow but successful parent
                # registration cannot be mistaken for a failed startup.
                record = _read_record_file(job_store, job_id)
                if record.get("worker_pid") == own_pid and record.get("state") == "starting":
                    break
                if record.get("state") in TERMINAL_STATES or record.get("stop_requested"):
                    return
                launcher_pid = int(record.get("launcher_pid") or 0)
                launcher_alive = _pid_alive(launcher_pid)
                reason = (
                    "Launcher remained alive but did not register the worker before the 120-second startup deadline."
                    if launcher_alive else
                    "Launcher exited before registering the worker within the 120-second startup deadline."
                )
                record.update({
                    "state": "failed", "success": False, "error": f"Worker startup failed: {reason}",
                    "finished_at": utc_now(), "stale_detected": True,
                })
                notification_claimed = _claim_notification_locked(record)
                write_record(job_store, job_id, record)
                final_record = _read_record_file(job_store, job_id)
                break
        if stop_before_start:
            _finish_worker_launch_failure(job_store, job_id, "Worker stopped before Claude CLI launch.")
            return
        time.sleep(0.05)
    if record.get("state") == "failed" and record.get("worker_pid") != own_pid:
        release_session_lock(job_store, record.get("requested_SESSION_ID", ""), job_id)
        release_session_lock(job_store, record.get("SESSION_ID", ""), job_id)
        _emit_completion_notification(job_store, job_id, final_record, claimed=notification_claimed)
        return
    paths = record["paths"]
    options = record["options"]
    prompt = Path(paths["prompt"]).read_text(encoding="utf-8")

    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    _augment_path_env(env)

    stdout_path = Path(paths["stdout"])
    stderr_path = Path(paths["stderr"])
    try:
        bridge_args = SimpleNamespace(
            permission_mode=options["permission_mode"],
            SESSION_ID=record.get("requested_SESSION_ID", ""),
            add_dir=options["add_dir"],
            model=options["model"],
            effort=options.get("effort", ""),
            system_prompt="",
            append_system_prompt="",
        )
        command = _build_command(bridge_args)
        command[0] = _resolve_executable(command[0], env)
        command = _rewrite_npm_wrapper(command, env)
        with stdout_path.open("w", encoding="utf-8", errors="replace") as stdout_file:
            with stderr_path.open("w", encoding="utf-8", errors="replace") as stderr_file:
                with _record_lock(job_store, job_id):
                    latest = _read_record_file(job_store, job_id)
                    if latest.get("stop_requested") or latest.get("state") in TERMINAL_STATES:
                        process = None
                    else:
                        process = subprocess.Popen(
                            command,
                            cwd=record["cd"],
                            stdin=subprocess.PIPE,
                            stdout=stdout_file,
                            stderr=stderr_file,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env=env,
                        )
                        latest.update({
                            "state": "running",
                            "child_pid": int(process.pid),
                            "command": command,
                            "started_at": utc_now(),
                        })
                        write_record(job_store, job_id, latest)
                if process is None:
                    _finish_worker_launch_failure(job_store, job_id, "Worker stopped before Claude CLI launch.")
                    return
                follower = threading.Thread(
                    target=_stream_follower, args=(job_store, job_id, process), daemon=True
                )
                follower.start()
                assert process.stdin is not None
                try:
                    process.stdin.write(prompt)
                    process.stdin.flush()
                finally:
                    process.stdin.close()
                returncode = process.wait()
                follower.join()
                stdout_file.flush()
    except FileNotFoundError as error:
        _finish_worker_launch_failure(job_store, job_id, f"Claude executable not found: {error}")
        return
    except OSError as error:
        _finish_worker_launch_failure(job_store, job_id, f"Failed to launch Claude: {error}")
        return

    stdout = stdout_path.read_text(encoding="utf-8", errors="replace")
    stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
    parsed = _extract_result_json(stdout)
    record = read_record(job_store, job_id)
    notification_claimed = False
    with _record_lock(job_store, job_id):
        latest = _read_record_file(job_store, job_id)
        if latest.get("state") in TERMINAL_STATES:
            final_record = latest
        else:
            latest = _reconcile_stream_output_locked(job_store, job_id, latest, force=True)
            stream_result = latest.get("stream_result")
            if isinstance(stream_result, dict):
                parsed = stream_result
            stopped = bool(latest.get("stop_requested"))
            has_stream_result = isinstance(parsed, dict) and parsed.get("type") == "result"
            has_legacy_result = isinstance(parsed, dict) and "type" not in parsed and "result" in parsed
            success = returncode == 0 and (has_stream_result or has_legacy_result) and not parsed.get("is_error", False)
            latest.update({"returncode": returncode, "finished_at": utc_now()})
            if isinstance(parsed, dict) and parsed.get("session_id"):
                latest["SESSION_ID"] = parsed["session_id"]
            if stopped:
                latest.update({"state": "stopped", "success": False,
                               "error": "Delegate job stopped by explicit stop command."})
            elif success:
                latest.update({
                    "state": "succeeded", "success": True,
                    "agent_messages": parsed.get("result") if isinstance(parsed.get("result"), str) else latest.get("agent_messages", ""),
                    "agent_messages_partial": False, "stream_state": "complete",
                })
                if options.get("return_raw_result"):
                    latest["raw_result"] = parsed
            else:
                latest.update({"state": "failed", "success": False})
                if stream_result and stream_result.get("is_error"):
                    latest["stream_diagnostic"] = stream_result.get("result") or stream_result.get("message") or stream_result
                    latest["error"] = str(latest["stream_diagnostic"])
                    latest["agent_messages_partial"] = bool(latest.get("agent_messages"))
                else:
                    latest["error"] = _build_error(stdout, stderr, parsed, returncode)
                    if stream_result:
                        latest["agent_messages_partial"] = False
                    elif latest.get("agent_messages"):
                        latest["agent_messages_partial"] = True
                if isinstance(parsed, dict) and options.get("return_raw_result"):
                    latest["raw_result"] = parsed
            notification_claimed = _claim_notification_locked(latest)
            write_record(job_store, job_id, latest)
            final_record = _read_record_file(job_store, job_id)
    release_session_lock(job_store, final_record.get("requested_SESSION_ID", ""), job_id)
    release_session_lock(job_store, final_record.get("SESSION_ID", ""), job_id)
    _emit_completion_notification(job_store, job_id, final_record, claimed=notification_claimed)


def _build_worker_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Internal Claude delegate job worker")
    parser.add_argument("command", choices=["_worker"])
    parser.add_argument("--job-store", required=True)
    parser.add_argument("--job-id", required=True)
    return parser


def main(argv: Optional[Iterable[str]] = None) -> None:
    parser = _build_worker_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    run_worker(stable_job_store(args.job_store), args.job_id)


if __name__ == "__main__":
    main()
