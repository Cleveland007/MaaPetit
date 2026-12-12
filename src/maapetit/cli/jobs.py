"""Detached job store, lifecycle tracking, stall detection, and graceful cancellation.

Modeled after blender-cli's detached job contract so AI agents can start long
runs asynchronously, inspect idle_s / live events, wait with --stall-after,
and cancel cleanly (calling tasker.post_stop() to release held keys).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from maapetit.cli.backends import LocalMaafwBackend, RemoteHostBackend, deliver_webhook, format_run_summary
from maapetit.cli.compiler import CliError, load_project_interface, resolve_root


TERMINAL_STATUSES = {"completed", "failed", "cancelled", "timed_out"}


def jobs_root() -> Path:
    configured = os.environ.get("MAAPETIT_CLI_JOBS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.home() / ".cache" / "maapetit-cli" / "jobs").resolve()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(ts: str | None) -> float:
    if not ts:
        return time.time()
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _validate_job_id(job_id: str) -> Path:
    if not job_id or "/" in job_id or "\\" in job_id or ".." in job_id:
        raise CliError(f"invalid job id: {job_id!r}", code="invalid_job_id")
    return jobs_root() / job_id


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_events(events_path: Path) -> list[dict[str, Any]]:
    if not events_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    events.append(item)
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return events


def spawn_detached_job(
    *,
    root: Path,
    plan: dict[str, Any],
    host: str | None = None,
    instance_id: str | None = None,
    window: str | int | None = None,
    timeout: float | None = None,
    webhook: str | None = None,
) -> dict[str, Any]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    job_id = f"{stamp}-{secrets.token_hex(2)}"
    jdir = jobs_root() / job_id
    jdir.mkdir(parents=True, exist_ok=True)

    plan_path = jdir / "plan.json"
    stdout_path = jdir / "stdout.log"
    stderr_path = jdir / "stderr.log"
    events_path = jdir / "events.jsonl"
    result_path = jdir / "result.json"

    _atomic_write_json(plan_path, plan)

    started_iso = _utc_now_iso()
    now_epoch = time.time()
    meta: dict[str, Any] = {
        "id": job_id,
        "pid": None,
        "status": "running",
        "started": started_iso,
        "finished": None,
        "root": str(root),
        "backend": "host" if host else "local",
        "host": host,
        "instance_id": instance_id or "cli",
        "window": window,
        "webhook": webhook,
        "controller": plan.get("controller"),
        "source": plan.get("source"),
        "plan_sha256": plan.get("plan_sha256"),
        "tasks": [t["name"] for t in plan.get("tasks", [])],
        "tasks_total": len(plan.get("tasks", [])),
        "timeout_s": timeout,
        "timeout_at": (now_epoch + timeout) if timeout and timeout > 0 else None,
        "stdout": str(stdout_path),
        "stderr": str(stderr_path),
        "events": str(events_path),
        "result_file": str(result_path),
    }
    _atomic_write_json(jdir / "job.json", meta)

    pid: int | None = None
    dispatch_url = os.environ.get("MAAPETIT_CLI_DISPATCH_URL", "").strip()
    if dispatch_url:
        pid = _try_remote_dispatch_worker(
            dispatch_url,
            jdir,
            token=os.environ.get("MAAPETIT_CLI_DISPATCH_TOKEN", "").strip(),
        )
    if pid is None:
        try:
            pid = spawn_worker_for_job_dir(jdir, root=root)
        except OSError as exc:
            meta["status"] = "failed"
            meta["finished"] = _utc_now_iso()
            meta["error"] = f"failed to spawn worker: {exc}"
            _atomic_write_json(jdir / "job.json", meta)
            raise CliError(f"failed to start detached worker: {exc}", code="spawn_failed") from exc

    meta["pid"] = pid
    _atomic_write_json(jdir / "job.json", meta)

    return {
        "ok": True,
        "job": job_id,
        "pid": pid,
        "status": "running",
        "backend": meta["backend"],
        "controller": meta["controller"],
        "tasks": meta["tasks"],
        "plan_sha256": meta["plan_sha256"],
        **({"webhook": webhook} if webhook else {}),
        "log": str(stdout_path),
        "events": str(events_path),
        "hint": f"maapetit-cli job status {job_id}   (or: maapetit-cli job wait {job_id} --stall-after 120; maapetit-cli job cancel {job_id})",
    }


def spawn_worker_for_job_dir(jdir: Path, *, root: Path | None = None) -> int:
    """Spawn a detached ``maapetit.cli _worker <jdir>`` subprocess and return its PID."""
    jdir = Path(jdir).resolve()
    meta = _read_json_safe(jdir / "job.json")
    if meta is None:
        raise FileNotFoundError(f"job.json not found in {jdir}")
    effective_root = root if root is not None else resolve_root(meta.get("root"))
    stdout_path = Path(meta.get("stdout") or (jdir / "stdout.log"))
    stderr_path = Path(meta.get("stderr") or (jdir / "stderr.log"))

    env = os.environ.copy()
    env["MAAPETIT_ROOT"] = str(effective_root)
    env["MAAPETIT_CLI_JOBS_DIR"] = str(jdir.parent)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # Prevent worker from inheriting dispatch vars.
    env.pop("MAAPETIT_CLI_DISPATCH_URL", None)
    env.pop("MAAPETIT_CLI_DISPATCH_TOKEN", None)
    src_dir = effective_root / "src"
    if src_dir.is_dir():
        existing_pp = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pp.split(os.pathsep) if p]
        if str(src_dir) not in parts:
            env["PYTHONPATH"] = os.pathsep.join([str(src_dir), *parts])

    if src_dir.is_dir():
        # Windows embeddable python (python312._pth) ignores PYTHONPATH; inject src explicitly.
        boot = (
            "import os,sys; "
            "sys.path.insert(0, os.path.join(os.environ['MAAPETIT_ROOT'], 'src')); "
            "from maapetit.cli.main import main; raise SystemExit(main())"
        )
        cmd = [sys.executable, "-u", "-c", boot, "_worker", str(jdir)]
    else:
        cmd = [sys.executable, "-u", "-m", "maapetit.cli", "_worker", str(jdir)]

    popen_kwargs: dict[str, Any] = {
        "cwd": str(effective_root),
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        base_flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        flag_attempts = [base_flags | breakaway_flag, base_flags]
    else:
        popen_kwargs["start_new_session"] = True
        flag_attempts = [None]

    proc: subprocess.Popen[Any] | None = None
    last_exc: OSError | None = None
    with open(stdout_path, "a", encoding="utf-8") as fo, open(stderr_path, "a", encoding="utf-8") as fe:
        for flags in flag_attempts:
            kwargs = dict(popen_kwargs)
            if flags is not None:
                kwargs["creationflags"] = flags
            try:
                proc = subprocess.Popen(cmd, stdout=fo, stderr=fe, **kwargs)
                break
            except OSError as exc:
                last_exc = exc
                # Retry without CREATE_BREAKAWAY_FROM_JOB when parent Job Object forbids breakaway (WinError 5).
                if getattr(exc, "winerror", None) == 5 and flags is not None and len(flag_attempts) > 1:
                    continue
                raise
    if proc is None:
        assert last_exc is not None
        raise last_exc

    pid = proc.pid
    # Detached worker intentionally outlives parent; suppress GC ResourceWarning.
    setattr(proc, "_child_created", False)
    return pid


def _try_remote_dispatch_worker(dispatch_url: str, jdir: Path, *, token: str = "") -> int | None:
    """Ask a long-lived local daemon (e.g. maapetit-qq) to spawn ``_worker`` outside short-lived agent Job Objects."""
    body = json.dumps({"job_dir": str(jdir.resolve())}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["X-MaaPetit-Token"] = token
    req = urllib.request.Request(dispatch_url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("ok") and isinstance(data.get("pid"), int):
                return int(data["pid"])
    except Exception:
        return None
    return None


def job_status(job_id: str) -> dict[str, Any]:
    jdir = _validate_job_id(job_id)
    meta = _read_json_safe(jdir / "job.json")
    if meta is None:
        raise CliError(f"unknown job: {job_id}", code="unknown_job")

    result_data = _read_json_safe(Path(meta["result_file"])) if meta.get("result_file") else None
    stop_flag = jdir / "stop.flag"
    alive = pid_alive(meta.get("pid"))

    if result_data is not None:
        status = str(result_data.get("status") or ("completed" if result_data.get("ok") else "failed"))
    elif meta.get("status") == "cancelled" and not alive:
        status = "cancelled"
    elif meta.get("timeout_at") and time.time() > float(meta["timeout_at"]) and alive:
        status = "timed_out"
    elif not alive:
        if stop_flag.exists():
            status = "cancelled"
        elif meta.get("status") in TERMINAL_STATUSES:
            status = str(meta["status"])
        else:
            status = "failed"
    else:
        status = "running"

    if status != meta.get("status"):
        meta["status"] = status
        if status in TERMINAL_STATUSES and not meta.get("finished"):
            meta["finished"] = _utc_now_iso()
        _atomic_write_json(jdir / "job.json", meta)

    events_path = Path(meta["events"]) if meta.get("events") else jdir / "events.jsonl"
    stdout_path = Path(meta["stdout"]) if meta.get("stdout") else jdir / "stdout.log"
    stderr_path = Path(meta["stderr"]) if meta.get("stderr") else jdir / "stderr.log"

    events = _read_events(events_path)
    done_count = sum(1 for ev in events if ev.get("event") == "task_finished")
    current_task = None
    for ev in reversed(events):
        if ev.get("event") == "task_started":
            current_task = ev.get("name")
            break
        if ev.get("event") in ("task_finished", "plan_finished"):
            break

    started_ts = _parse_iso(meta.get("started"))
    end_ts = _parse_iso(meta.get("finished")) if meta.get("finished") else time.time()
    elapsed_s = max(0, int(round(end_ts - started_ts)))

    out_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
    err_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
    non_empty_lines = [ln for ln in (out_text + "\n" + err_text).splitlines() if ln.strip()]

    resp: dict[str, Any] = {
        "ok": status not in ("failed", "timed_out"),
        "job": job_id,
        "status": status,
        "summary": (
            result_data.get("summary")
            if result_data and result_data.get("summary")
            else format_run_summary(
                status=status,
                tasks_completed=result_data.get("tasks_completed", done_count) if result_data else done_count,
                tasks_total=meta.get("tasks_total", len(meta.get("tasks", []))),
                elapsed_s=elapsed_s,
                task_names=list(meta.get("tasks") or []),
                error=meta.get("error"),
            )
        ),
        "pid": meta.get("pid"),
        "alive": alive,
        "backend": meta.get("backend"),
        "controller": meta.get("controller"),
        "source": meta.get("source"),
        "plan_sha256": meta.get("plan_sha256"),
        "started": meta.get("started"),
        "finished": meta.get("finished"),
        "elapsed_s": elapsed_s,
        "progress": {
            "tasks_done": result_data.get("tasks_completed", done_count) if result_data else done_count,
            "tasks_total": meta.get("tasks_total", len(meta.get("tasks", []))),
            "current_task": current_task if status == "running" else None,
        },
        "log": str(stdout_path),
        "events_file": str(events_path),
    }

    if result_data is not None:
        resp["result"] = result_data
        if result_data.get("error"):
            resp["error"] = result_data["error"]
    elif status == "running":
        resp["last_line"] = non_empty_lines[-1] if non_empty_lines else None
        resp["last_event"] = events[-1] if events else None
        mtimes = [started_ts]
        for p in (stdout_path, stderr_path, events_path):
            if p.is_file():
                try:
                    mtimes.append(p.stat().st_mtime)
                except OSError:
                    pass
        resp["idle_s"] = max(0, int(round(time.time() - max(mtimes))))
    elif status == "failed":
        resp["error"] = meta.get("error") or "worker exited without writing a result"
        if err_text:
            resp["stderr_tail"] = err_text[-800:]
        if out_text:
            resp["stdout_tail"] = out_text[-400:]
    elif status == "timed_out":
        resp["error"] = "job exceeded --timeout and was stopped"

    return resp


def list_jobs(*, status_filter: str | None = None, limit: int = 20) -> dict[str, Any]:
    root = jobs_root()
    if not root.is_dir():
        return {"ok": True, "jobs_dir": str(root), "jobs": []}
    dirs = sorted(
        (p for p in root.iterdir() if p.is_dir() and (p / "job.json").is_file()),
        key=lambda p: p.name,
        reverse=True,
    )
    items: list[dict[str, Any]] = []
    for p in dirs:
        try:
            st = job_status(p.name)
        except CliError:
            continue
        if status_filter and st.get("status") != status_filter:
            continue
        items.append({
            "job": st["job"],
            "status": st["status"],
            "backend": st["backend"],
            "source": st["source"],
            "started": st["started"],
            "elapsed_s": st["elapsed_s"],
            "idle_s": st.get("idle_s"),
            "progress": st["progress"],
        })
        if len(items) >= max(1, limit):
            break
    return {"ok": True, "jobs_dir": str(root), "jobs": items}


def job_logs(job_id: str, *, stream: str = "stdout", tail: int = 50) -> dict[str, Any]:
    jdir = _validate_job_id(job_id)
    meta = _read_json_safe(jdir / "job.json")
    if meta is None:
        raise CliError(f"unknown job: {job_id}", code="unknown_job")
    if stream not in ("stdout", "stderr", "events"):
        raise CliError(f"invalid --stream '{stream}': expected stdout, stderr, or events", code="invalid_arguments")

    if stream == "events":
        events_path = Path(meta.get("events") or (jdir / "events.jsonl"))
        events = _read_events(events_path)
        sliced = events[-tail:] if tail > 0 else events
        return {
            "ok": True,
            "job": job_id,
            "stream": "events",
            "total": len(events),
            "events": sliced,
        }

    path = Path(meta.get(stream) or (jdir / f"{stream}.log"))
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else []
    sliced_lines = lines[-tail:] if tail > 0 else lines
    return {
        "ok": True,
        "job": job_id,
        "stream": stream,
        "path": str(path),
        "total_lines": len(lines),
        "lines": sliced_lines,
    }


def job_wait(
    job_id: str,
    *,
    timeout: float | None = None,
    stall_after: float | None = None,
    poll: float = 1.0,
) -> dict[str, Any]:
    poll_s = max(0.1, float(poll))
    deadline = (time.monotonic() + timeout) if timeout and timeout > 0 else None
    st = job_status(job_id)
    while st["status"] == "running":
        if stall_after and stall_after > 0 and (st.get("idle_s") or 0) >= stall_after:
            st["ok"] = False
            st["stalled"] = True
            st["error"] = (
                f"no output for {st['idle_s']}s "
                f"(left running; maapetit-cli job cancel {job_id} stops it)"
            )
            return st
        if deadline and time.monotonic() >= deadline:
            st["ok"] = False
            st["error"] = (
                f"still running after {timeout}s "
                f"(left running; maapetit-cli job cancel {job_id} stops it)"
            )
            return st
        time.sleep(poll_s)
        st = job_status(job_id)
    return st


def _terminate_pid(pid: int, *, force: bool) -> None:
    if os.name == "nt":
        if force:
            subprocess.run(
                ["taskkill", "/pid", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            try:
                os.kill(pid, signal.CTRL_BREAK_EVENT)
            except Exception:
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    pass
    else:
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(os.getpgid(pid), sig)
        except Exception:
            try:
                os.kill(pid, sig)
            except Exception:
                pass


def job_cancel(job_id: str, *, force: bool = False, wait_s: float = 5.0) -> dict[str, Any]:
    jdir = _validate_job_id(job_id)
    before = job_status(job_id)
    meta = _read_json_safe(jdir / "job.json")
    assert meta is not None

    was = before["status"]
    if was != "running":
        return {"ok": True, "job": job_id, "status": was, "was": was, "graceful": True}

    # 1. Signal graceful stop via stop.flag so worker calls tasker.post_stop() cleanly.
    (jdir / "stop.flag").write_text(_utc_now_iso() + "\n", encoding="utf-8")

    # 2. If targeting a remote Rust host, also issue direct HTTP stop immediately.
    if meta.get("backend") == "host" and meta.get("host"):
        try:
            RemoteHostBackend(meta["host"]).stop(meta.get("instance_id") or "cli")
        except Exception:
            pass

    pid = meta.get("pid")
    forced = False
    if pid and pid_alive(pid):
        _terminate_pid(int(pid), force=force)
        if force:
            forced = True
        else:
            grace_deadline = time.monotonic() + max(0.2, float(wait_s))
            while pid_alive(int(pid)) and time.monotonic() < grace_deadline:
                time.sleep(0.1)
            if pid_alive(int(pid)):
                _terminate_pid(int(pid), force=True)
                forced = True

    meta["status"] = "cancelled"
    meta["finished"] = meta.get("finished") or _utc_now_iso()
    _atomic_write_json(jdir / "job.json", meta)

    return {
        "ok": True,
        "job": job_id,
        "status": "cancelled",
        "was": was,
        "graceful": not forced,
        "forced": forced,
    }


def stop_all_jobs(
    *,
    force: bool = False,
    wait_s: float = 5.0,
    host: str | None = None,
    instance_id: str | None = None,
) -> dict[str, Any]:
    running_list = list_jobs(status_filter="running", limit=100)["jobs"]
    cancelled: list[dict[str, Any]] = []
    for item in running_list:
        cancelled.append(job_cancel(item["job"], force=force, wait_s=wait_s))

    remote_stopped = None
    if host:
        target_instance = instance_id or "cli"
        remote_stopped = RemoteHostBackend(host).stop(target_instance)

    return {
        "ok": True,
        "stopped_jobs": cancelled,
        "count": len(cancelled),
        **({"host_stopped": remote_stopped, "host": host, "instance_id": instance_id or "cli"} if host else {}),
    }


def run_worker_entrypoint(job_dir_str: str) -> int:
    """Internal supervised worker launched by ``run --detach``."""
    jdir = Path(job_dir_str).resolve()
    meta = _read_json_safe(jdir / "job.json")
    plan = _read_json_safe(jdir / "plan.json")
    if meta is None or plan is None:
        sys.stderr.write(f"missing job.json or plan.json in {jdir}\n")
        return 1

    events_path = Path(meta.get("events") or (jdir / "events.jsonl"))
    result_path = Path(meta.get("result_file") or (jdir / "result.json"))
    stop_flag_path = jdir / "stop.flag"
    stop_event = threading.Event()
    event_lock = threading.Lock()

    def _emit(event: dict[str, Any]) -> None:
        payload = {"ts": _utc_now_iso(), **event}
        line = json.dumps(payload, ensure_ascii=False)
        with event_lock:
            with open(events_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (OSError, ValueError):
                pass

    stop_watcher_done = threading.Event()

    def _watch_stop_flag() -> None:
        while not stop_watcher_done.is_set():
            if stop_flag_path.exists():
                stop_event.set()
                return
            stop_watcher_done.wait(0.1)

    watcher = threading.Thread(target=_watch_stop_flag, daemon=True)
    watcher.start()

    root = resolve_root(meta.get("root"))
    result: dict[str, Any]
    try:
        interface = load_project_interface(root)
        if meta.get("backend") == "host" and meta.get("host"):
            backend = RemoteHostBackend(meta["host"])
            result = backend.run_plan(
                root,
                interface,
                plan,
                instance_id=meta.get("instance_id") or "cli",
                window_selector=meta.get("window"),
                timeout=meta.get("timeout_s"),
                stop_event=stop_event,
                on_event=_emit,
            )
        else:
            backend_local = LocalMaafwBackend(root)
            result = backend_local.run_plan(
                interface,
                plan,
                window_selector=meta.get("window"),
                timeout=meta.get("timeout_s"),
                stop_event=stop_event,
                on_event=_emit,
            )
    except CliError as exc:
        result = {
            "ok": False,
            "status": "failed",
            "error": str(exc),
            "code": exc.code,
            **({"details": exc.details} if exc.details else {}),
        }
        _emit({"event": "worker_error", "error": str(exc), "code": exc.code})
    except Exception as exc:
        result = {
            "ok": False,
            "status": "failed",
            "error": str(exc),
            "code": "worker_exception",
        }
        _emit({"event": "worker_error", "error": str(exc)})
    finally:
        stop_watcher_done.set()
        watcher.join(timeout=1.0)

    webhook_url = meta.get("webhook")
    if webhook_url:
        hook_payload = {
            "event": "maapetit.job.finished",
            "job": meta.get("id"),
            "status": result.get("status", "failed"),
            "ok": bool(result.get("ok")),
            "summary": result.get("summary") or format_run_summary(
                status=str(result.get("status", "failed")),
                tasks_completed=int(result.get("tasks_completed", 0)),
                tasks_total=int(meta.get("tasks_total", 0)),
                elapsed_s=float(result.get("elapsed_s", 0.0)),
                task_names=list(meta.get("tasks") or []),
                error=result.get("error"),
            ),
            "elapsed_s": result.get("elapsed_s"),
            "tasks_total": meta.get("tasks_total"),
            "tasks_completed": result.get("tasks_completed", 0),
            "results": result.get("results", []),
            "error": result.get("error"),
            "finished": _utc_now_iso(),
        }
        delivery = deliver_webhook(str(webhook_url), hook_payload)
        result["webhook_delivery"] = delivery
        _emit({"event": "webhook_delivered", **delivery})

    _atomic_write_json(result_path, result)
    meta["status"] = result.get("status", "failed")
    meta["finished"] = _utc_now_iso()
    if result.get("error"):
        meta["error"] = result["error"]
    _atomic_write_json(jdir / "job.json", meta)
    return 0 if result.get("ok") else 1
