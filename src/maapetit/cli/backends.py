"""Execution backends for MaaPetit CLI: local in-process maafw and remote Rust web_server.rs."""
from __future__ import annotations

from contextlib import redirect_stdout
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from maapetit.cli.compiler import CliError, default_controller_name

EventCallback = Callable[[dict[str, Any]], None]


def format_run_summary(
    *,
    status: str,
    tasks_completed: int,
    tasks_total: int,
    elapsed_s: float,
    task_names: list[str],
    error: str | None = None,
) -> str:
    names_text = ", ".join(task_names[:4]) + (f" (+{len(task_names) - 4})" if len(task_names) > 4 else "")
    base = f"{status}: {tasks_completed}/{tasks_total} tasks in {elapsed_s}s"
    if names_text:
        base += f" ({names_text})"
    if error:
        base += f" — {error}"
    return base


def deliver_webhook(url: str, payload: dict[str, Any], *, timeout: float = 5.0) -> dict[str, Any]:
    """Best-effort HTTP POST notification for QQ bots / external orchestrators."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "maapetit-cli"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"delivered": True, "url": url, "status_code": resp.status}
    except urllib.error.HTTPError as exc:
        return {"delivered": False, "url": url, "status_code": exc.code, "error": str(exc)}
    except Exception as exc:
        return {"delivered": False, "url": url, "status_code": None, "error": str(exc)}

# Maps interface.json win32 screencap / input method names to MaaFramework enum attribute names
_WIN32_SCREENCAP_BITS: dict[str, int] = {
    "GDI": 1,
    "FramePool": 1 << 1,
    "DXGI_DesktopDup": 1 << 2,
    "DXGI_DesktopDup_Window": 1 << 3,
    "PrintWindow": 1 << 4,
    "ScreenDC": 1 << 5,
}
_WIN32_INPUT_BITS: dict[str, int] = {
    "Seize": 1,
    "SendMessage": 1 << 1,
    "PostMessage": 1 << 2,
    "LegacyEvent": 1 << 3,
    "PostThreadMessage": 1 << 4,
    "SendMessageWithCursorPos": 1 << 5,
    "PostMessageWithCursorPos": 1 << 6,
    "SendMessageWithWindowPos": 1 << 7,
    "PostMessageWithWindowPos": 1 << 8,
}
_LINUX_SCREENCAP_BITS: dict[str, int] = {
    "Wlr": 1,
    "PipeWire": 1 << 1,
}
_LINUX_INPUT_BITS: dict[str, int] = {
    "Wlr": 1,
    "UInput": 1 << 1,
    "Libei": 1 << 2,
}


def ensure_maafw_binary_path(root: Path) -> Path | None:
    """Locate bundled maafw binary directory and export MAAFW_BINARY_PATH if unset."""
    configured = os.environ.get("MAAFW_BINARY_PATH", "").strip()
    if configured and Path(configured).is_dir():
        return Path(configured)
    for candidate in (root / "maafw", Path.cwd() / "maafw"):
        if candidate.is_dir():
            os.environ["MAAFW_BINARY_PATH"] = str(candidate)
            return candidate
    return None


def probe_maafw(root: Path) -> dict[str, Any]:
    """Check whether maafw Python bindings & native library are importable."""
    binary_dir = ensure_maafw_binary_path(root)
    info: dict[str, Any] = {
        "available": False,
        "binary_dir": str(binary_dir) if binary_dir else None,
        "version": None,
        "error": None,
    }
    try:
        from maa.library import Library  # type: ignore[import-not-found]
        if binary_dir:
            Library.open(binary_dir)
        version = None
        if hasattr(Library, "version"):
            try:
                version = Library.version()
            except Exception:
                version = None
        info["available"] = True
        info["version"] = str(version) if version is not None else None
    except Exception as exc:
        info["error"] = str(exc)
    return info


def is_elevated() -> bool:
    if os.name == "nt":
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    try:
        return os.geteuid() == 0
    except AttributeError:
        return False


def _controller_def(interface: dict[str, Any], controller_name: str | None) -> dict[str, Any]:
    wanted = controller_name or default_controller_name(interface)
    for ctrl in interface.get("controllers", []):
        if ctrl.get("name") == wanted:
            return ctrl
    raise CliError(
        f"controller '{wanted}' not declared in interface.json",
        code="unknown_controller",
        details={"available_controllers": [c.get("name") for c in interface.get("controllers", [])]},
    )


def _import_all_agent_modules() -> None:
    """Import all MaaPetit custom action & recognition modules for local_registration."""
    import maapetit.agent.action.bazaar_bridge_fishing  # noqa: F401
    import maapetit.agent.action.claim_tasks  # noqa: F401
    import maapetit.agent.action.close_game  # noqa: F401
    import maapetit.agent.action.coastal_fishing  # noqa: F401
    import maapetit.agent.action.cooking  # noqa: F401
    import maapetit.agent.action.daily_config  # noqa: F401
    import maapetit.agent.action.daily_tasks  # noqa: F401
    import maapetit.agent.action.exploration  # noqa: F401
    import maapetit.agent.action.fishing  # noqa: F401
    import maapetit.agent.action.game_key  # noqa: F401
    import maapetit.agent.action.portable_appliance  # noqa: F401
    import maapetit.agent.action.shop_bulk_buy  # noqa: F401
    import maapetit.agent.action.start_game  # noqa: F401
    import maapetit.agent.recognition.ui_template  # noqa: F401


def _parse_window_selector(value: str | int | None) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    try:
        return int(text, 0)
    except ValueError as exc:
        raise CliError(f"invalid --window value '{value}': expected integer or 0x hex", code="invalid_window") from exc


def _resolve_win32_screencap_enum(enum_cls: Any, name: str) -> Any:
    if hasattr(enum_cls, name):
        return getattr(enum_cls, name)
    return _WIN32_SCREENCAP_BITS.get(name, _WIN32_SCREENCAP_BITS["FramePool"])


def _resolve_win32_input_enum(enum_cls: Any, name: str) -> Any:
    if hasattr(enum_cls, name):
        return getattr(enum_cls, name)
    return _WIN32_INPUT_BITS.get(name, _WIN32_INPUT_BITS["Seize"])


class LocalMaafwBackend:
    """In-process MaaFramework execution backend (no Tauri / WebView2 required)."""

    def __init__(self, root: Path):
        self.root = root

    def discover_windows(
        self,
        interface: dict[str, Any],
        *,
        controller_name: str | None = None,
    ) -> dict[str, Any]:
        ctrl = _controller_def(interface, controller_name)
        ctrl_type = ctrl.get("type")
        ensure_maafw_binary_path(self.root)
        try:
            from maa.library import Library  # type: ignore[import-not-found]
            from maa.toolkit import Toolkit  # type: ignore[import-not-found]
        except Exception as exc:
            raise CliError(f"maafw Python bindings unavailable: {exc}", code="maafw_unavailable") from exc

        binary_dir = ensure_maafw_binary_path(self.root)
        if binary_dir:
            Library.open(binary_dir)

        if ctrl_type == "Win32":
            win_cfg = ctrl.get("win32") or {}
            class_re = re.compile(win_cfg.get("class_regex", ".*"))
            title_re = re.compile(win_cfg.get("window_regex", ".*"))
            all_windows = Toolkit.find_desktop_windows()
            matched: list[dict[str, Any]] = []
            for win in all_windows:
                hwnd = int(getattr(win, "hwnd", 0))
                cname = str(getattr(win, "class_name", "") or "")
                wname = str(getattr(win, "window_name", "") or "")
                if class_re.search(cname) and title_re.search(wname):
                    matched.append({
                        "handle": hwnd,
                        "handle_hex": f"0x{hwnd:X}",
                        "class_name": cname,
                        "window_name": wname,
                    })
            return {
                "backend": "local",
                "controller": ctrl["name"],
                "controller_type": "Win32",
                "windows": matched,
                "total_desktop_windows": len(all_windows),
            }

        if ctrl_type == "Linux":
            linux_cfg = ctrl.get("linux") or {}
            source = linux_cfg.get("pipewire_source")
            instances: list[dict[str, Any]] = []
            finder = getattr(Toolkit, "find_gamescope_instances", None)
            if callable(finder):
                for inst in finder():
                    instances.append({
                        "display_no": getattr(inst, "display_no", None),
                        "pipewire_node_id": getattr(inst, "pipewire_node_id", None),
                        "eis_socket_path": getattr(inst, "eis_socket_path", None),
                    })
            return {
                "backend": "local",
                "controller": ctrl["name"],
                "controller_type": "Linux",
                "pipewire_source": source,
                "gamescope_instances": instances,
            }

        raise CliError(f"unsupported local controller type: {ctrl_type}", code="unsupported_controller")

    def _connect_controller(
        self,
        ctrl: dict[str, Any],
        *,
        window_selector: int | None,
    ) -> tuple[Any, dict[str, Any]]:
        from maa.controller import Win32Controller  # type: ignore[import-not-found]
        from maa.define import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum  # type: ignore[import-not-found]
        from maa.toolkit import Toolkit  # type: ignore[import-not-found]

        ctrl_type = ctrl.get("type")
        short_side = int(ctrl.get("display_short_side") or 720)

        if ctrl_type == "Win32":
            win_cfg = ctrl.get("win32") or {}
            hwnd = window_selector
            matched_title = None
            if hwnd is None:
                class_re = re.compile(win_cfg.get("class_regex", ".*"))
                title_re = re.compile(win_cfg.get("window_regex", ".*"))
                for win in Toolkit.find_desktop_windows():
                    cname = str(getattr(win, "class_name", "") or "")
                    wname = str(getattr(win, "window_name", "") or "")
                    if class_re.search(cname) and title_re.search(wname):
                        hwnd = int(getattr(win, "hwnd", 0))
                        matched_title = wname
                        break
            if not hwnd:
                raise CliError(
                    "no matching Petit Planet / 星布谷地 game window found (launch the game or pass --window <hwnd>)",
                    code="window_not_found",
                )
            cap_names = [win_cfg.get("screencap", "FramePool"), *(win_cfg.get("screencap_fallbacks") or [])]
            mouse_enum = _resolve_win32_input_enum(MaaWin32InputMethodEnum, win_cfg.get("mouse", "Seize"))
            kbd_enum = _resolve_win32_input_enum(MaaWin32InputMethodEnum, win_cfg.get("keyboard", "Seize"))
            last_error = "controller connection failed"
            for cap_name in cap_names:
                cap_enum = _resolve_win32_screencap_enum(MaaWin32ScreencapMethodEnum, cap_name)
                try:
                    controller = Win32Controller(hwnd, cap_enum, mouse_enum, kbd_enum)
                    controller.set_screenshot_target_short_side(short_side)
                    if controller.post_connection().wait().succeeded:
                        return controller, {
                            "controller": ctrl["name"],
                            "type": "Win32",
                            "hwnd": hwnd,
                            "hwnd_hex": f"0x{hwnd:X}",
                            "window_name": matched_title,
                            "screencap": cap_name,
                        }
                except Exception as exc:
                    last_error = str(exc)
            raise CliError(
                f"failed to connect Win32Controller for hwnd 0x{hwnd:X}: {last_error}",
                code="connect_failed",
            )

        raise CliError(
            f"local in-process backend does not yet support controller type '{ctrl_type}'; "
            "use --host http://127.0.0.1:12701 to drive MaaPetit's Rust host controller",
            code="unsupported_controller",
        )

    def _run_pretask(
        self,
        task_item: dict[str, Any],
        *,
        timeout: float | None,
        stop_event: threading.Event,
    ) -> dict[str, Any]:
        pretask_meta = task_item.get("pretask") or {}
        args = list(pretask_meta.get("args") or [])
        cmd = [sys.executable, *args]
        t0 = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = (t0 + timeout) if timeout and timeout > 0 else None
        cancelled = False
        timed_out = False
        while proc.poll() is None:
            if stop_event.is_set():
                cancelled = True
                proc.terminate()
                break
            if deadline and time.monotonic() >= deadline:
                timed_out = True
                proc.terminate()
                break
            time.sleep(0.1)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        elapsed = round(time.monotonic() - t0, 3)
        if cancelled:
            status = "cancelled"
        elif timed_out:
            status = "timed_out"
        elif proc.returncode == 0:
            status = "succeeded"
        else:
            status = "failed"
        return {
            "name": task_item["name"],
            "entry": task_item.get("entry"),
            "status": status,
            "elapsed_s": elapsed,
            "returncode": proc.returncode,
            **({"error": (err or out).strip()[-400:]} if status != "succeeded" else {}),
        }

    def run_plan(
        self,
        interface: dict[str, Any],
        plan: dict[str, Any],
        *,
        window_selector: str | int | None = None,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        on_event: EventCallback | None = None,
    ) -> dict[str, Any]:
        stop_flag = stop_event or threading.Event()
        emit = on_event or (lambda _ev: None)
        started_monotonic = time.monotonic()
        deadline = (started_monotonic + timeout) if timeout and timeout > 0 else None

        tasks = list(plan.get("tasks") or [])
        stop_on_error = bool(plan.get("stop_on_error"))
        hwnd_val = _parse_window_selector(window_selector)
        ctrl_def = _controller_def(interface, plan.get("controller"))

        # Check if we need MaaFramework (non-pretask entries exist)
        has_maa_tasks = any(not t.get("is_pretask") for t in tasks)
        results: list[dict[str, Any]] = []
        connection_info: dict[str, Any] | None = None
        timed_out = False

        emit({"event": "plan_started", "tasks_total": len(tasks), "controller": ctrl_def["name"]})

        # Keep stdout strictly isolated so print() inside agent code never corrupts JSON envelopes.
        with redirect_stdout(sys.stderr):
            resource = None
            controller = None
            tasker = None
            handlers: dict[str, Any] = {}
            watchdog_stop = threading.Event()
            watchdog_thread: threading.Thread | None = None

            try:
                # Run leading pretasks before attaching to the game window (e.g. start_game)
                idx = 0
                while idx < len(tasks) and tasks[idx].get("is_pretask"):
                    if stop_flag.is_set():
                        break
                    item = tasks[idx]
                    emit({"event": "task_started", "index": idx, "name": item["name"], "entry": item.get("entry")})
                    rem = max(1.0, deadline - time.monotonic()) if deadline else None
                    res = self._run_pretask(item, timeout=rem, stop_event=stop_flag)
                    results.append(res)
                    emit({"event": "task_finished", "index": idx, **res})
                    if res["status"] == "timed_out":
                        timed_out = True
                        break
                    if res["status"] != "succeeded" and (stop_on_error or item["name"].endswith("start_game")):
                        break
                    idx += 1

                if has_maa_tasks and idx < len(tasks) and not stop_flag.is_set() and not timed_out:
                    binary_dir = ensure_maafw_binary_path(self.root)
                    try:
                        from maa.library import Library  # type: ignore[import-not-found]
                        from maa.resource import Resource  # type: ignore[import-not-found]
                        from maa.tasker import Tasker  # type: ignore[import-not-found]
                    except Exception as exc:
                        raise CliError(f"maafw Python bindings unavailable: {exc}", code="maafw_unavailable") from exc

                    if binary_dir:
                        Library.open(binary_dir)

                    log_dir = self.root / "debug" / "cli"
                    log_dir.mkdir(parents=True, exist_ok=True)
                    Tasker.set_log_dir(str(log_dir))

                    resource = Resource()
                    if not resource.post_bundle(self.root / "resource").wait().succeeded:
                        raise CliError(f"failed to load resource bundle at {self.root / 'resource'}", code="resource_load_failed")

                    from maapetit.agent.registration import local_registration
                    with local_registration(resource) as local_handlers:
                        _import_all_agent_modules()
                    handlers = local_handlers

                    controller, connection_info = self._connect_controller(ctrl_def, window_selector=hwnd_val)
                    tasker = Tasker()
                    if not tasker.bind(resource, controller):
                        raise CliError("failed to bind MaaFramework Tasker to resource and controller", code="tasker_bind_failed")

                    def _watchdog() -> None:
                        nonlocal timed_out
                        while not watchdog_stop.is_set():
                            if stop_flag.is_set():
                                emit({"event": "stop_requested", "reason": "cancelled"})
                                try:
                                    tasker.post_stop()
                                except Exception:
                                    pass
                                return
                            if deadline and time.monotonic() >= deadline:
                                timed_out = True
                                emit({"event": "stop_requested", "reason": "timed_out"})
                                try:
                                    tasker.post_stop()
                                except Exception:
                                    pass
                                return
                            watchdog_stop.wait(0.1)

                    watchdog_thread = threading.Thread(target=_watchdog, daemon=True)
                    watchdog_thread.start()

                    while idx < len(tasks):
                        if stop_flag.is_set() or timed_out:
                            break
                        item = tasks[idx]
                        emit({"event": "task_started", "index": idx, "name": item["name"], "entry": item.get("entry")})
                        if item.get("is_pretask"):
                            rem = max(1.0, deadline - time.monotonic()) if deadline else None
                            res = self._run_pretask(item, timeout=rem, stop_event=stop_flag)
                            results.append(res)
                            emit({"event": "task_finished", "index": idx, **res})
                            if res["status"] != "succeeded" and stop_on_error:
                                break
                            idx += 1
                            continue

                        t0 = time.monotonic()
                        entry = item["entry"]
                        override_dict = item.get("pipeline_override") or {}
                        job = tasker.post_task(entry, override_dict)
                        detail = job.wait().get()
                        elapsed = round(time.monotonic() - t0, 3)

                        if stop_flag.is_set():
                            status = "cancelled"
                        elif timed_out:
                            status = "timed_out"
                        elif detail is not None and getattr(getattr(detail, "status", None), "succeeded", False):
                            status = "succeeded"
                        elif getattr(job, "succeeded", False):
                            status = "succeeded"
                        else:
                            status = "failed"

                        res = {
                            "name": item["name"],
                            "entry": entry,
                            "status": status,
                            "elapsed_s": elapsed,
                        }
                        results.append(res)
                        emit({"event": "task_finished", "index": idx, **res})
                        if status in ("cancelled", "timed_out"):
                            break
                        if status != "succeeded" and stop_on_error:
                            break
                        idx += 1
            finally:
                watchdog_stop.set()
                if watchdog_thread is not None:
                    watchdog_thread.join(timeout=1.0)
                if tasker is not None:
                    try:
                        tasker.post_stop().wait()
                    except Exception:
                        pass
                for handler in handlers.values():
                    finished_evt = getattr(handler, "callback_finished", None)
                    if finished_evt is not None:
                        finished_evt.wait(timeout=3.0)

        total_elapsed = round(time.monotonic() - started_monotonic, 3)
        if stop_flag.is_set():
            overall = "cancelled"
        elif timed_out:
            overall = "timed_out"
        elif results and all(r["status"] == "succeeded" for r in results) and len(results) == len(tasks):
            overall = "completed"
        else:
            overall = "failed"

        summary = {
            "ok": overall == "completed",
            "status": overall,
            "summary": format_run_summary(
                status=overall,
                tasks_completed=sum(1 for r in results if r["status"] == "succeeded"),
                tasks_total=len(tasks),
                elapsed_s=total_elapsed,
                task_names=[t["name"] for t in tasks],
            ),
            "backend": "local",
            "controller": ctrl_def["name"],
            "connection": connection_info,
            "elapsed_s": total_elapsed,
            "plan_sha256": plan.get("plan_sha256"),
            "tasks_total": len(tasks),
            "tasks_completed": sum(1 for r in results if r["status"] == "succeeded"),
            "results": results,
        }
        emit({"event": "plan_finished", "status": overall, "elapsed_s": total_elapsed})
        return summary

    def capture_screenshot(
        self,
        interface: dict[str, Any],
        *,
        controller_name: str | None = None,
        window_selector: str | int | None = None,
        out_path: Path | None = None,
        include_base64: bool = False,
    ) -> dict[str, Any]:
        ctrl_def = _controller_def(interface, controller_name)
        hwnd_val = _parse_window_selector(window_selector)
        ensure_maafw_binary_path(self.root)
        try:
            from maa.library import Library  # type: ignore[import-not-found]
        except Exception as exc:
            raise CliError(f"maafw Python bindings unavailable: {exc}", code="maafw_unavailable") from exc
        binary_dir = ensure_maafw_binary_path(self.root)
        if binary_dir:
            Library.open(binary_dir)

        with redirect_stdout(sys.stderr):
            controller, conn_info = self._connect_controller(ctrl_def, window_selector=hwnd_val)
            job = controller.post_screencap()
            job.wait()
            if not getattr(job, "succeeded", False):
                raise CliError("controller screencap failed", code="screencap_failed")
            image = controller.cached_image
            if image is None or getattr(image, "size", 0) == 0:
                raise CliError("controller returned empty screenshot", code="screencap_failed")

        import cv2  # lazy import: only needed when capturing locally

        ok_enc, buf = cv2.imencode(".png", image)
        if not ok_enc:
            raise CliError("failed to encode screenshot to PNG", code="screencap_failed")
        png_bytes = buf.tobytes()
        height, width = int(image.shape[0]), int(image.shape[1])

        saved_path = None
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(png_bytes)
            saved_path = str(out_path)

        return {
            "ok": True,
            "backend": "local",
            "connection": conn_info,
            "width": width,
            "height": height,
            "bytes": len(png_bytes),
            **({"path": saved_path} if saved_path else {}),
            **({"base64": base64.b64encode(png_bytes).decode("ascii")} if include_base64 else {}),
        }


class RemoteHostBackend:
    """HTTP client targeting MaaPetit's built-in Rust Axum web_server.rs (:12701)."""

    def __init__(self, host_url: str, *, request_timeout: float = 15.0):
        self.base_url = host_url.rstrip("/")
        self.request_timeout = request_timeout

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.request_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw:
                    return None
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return raw
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            msg = err_body
            try:
                parsed = json.loads(err_body)
                if isinstance(parsed, dict) and parsed.get("error"):
                    msg = str(parsed["error"])
            except json.JSONDecodeError:
                pass
            raise CliError(f"host HTTP {exc.code} on {method} {path}: {msg}", code="host_http_error") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CliError(f"cannot reach MaaPetit host {self.base_url}: {exc}", code="host_unreachable") from exc

    def ping(self) -> dict[str, Any]:
        t0 = time.monotonic()
        pong = self._request("GET", "/ping")
        state = self._request("GET", "/api/maa/state")
        return {
            "reachable": True,
            "url": self.base_url,
            "ping": pong,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "instances": list((state or {}).get("instances", {}).keys()) if isinstance(state, dict) else [],
        }

    def discover_windows(
        self,
        interface: dict[str, Any],
        *,
        controller_name: str | None = None,
    ) -> dict[str, Any]:
        ctrl = _controller_def(interface, controller_name)
        ctrl_type = ctrl.get("type")
        if ctrl_type == "Win32":
            windows = self._request("GET", "/api/maa/windows") or []
            win_cfg = ctrl.get("win32") or {}
            class_re = re.compile(win_cfg.get("class_regex", ".*"))
            title_re = re.compile(win_cfg.get("window_regex", ".*"))
            matched = [
                {
                    **w,
                    "handle_hex": f"0x{int(w['handle']):X}",
                }
                for w in windows
                if class_re.search(str(w.get("class_name", "")))
                and title_re.search(str(w.get("window_name", "")))
            ]
            return {
                "backend": "host",
                "host": self.base_url,
                "controller": ctrl["name"],
                "controller_type": "Win32",
                "windows": matched,
                "total_desktop_windows": len(windows),
            }
        if ctrl_type == "Linux":
            instances = self._request("GET", "/api/maa/gamescope-instances") or []
            return {
                "backend": "host",
                "host": self.base_url,
                "controller": ctrl["name"],
                "controller_type": "Linux",
                "gamescope_instances": instances,
            }
        raise CliError(f"unsupported remote controller type: {ctrl_type}", code="unsupported_controller")

    def stop(self, instance_id: str = "cli") -> dict[str, Any]:
        encoded = urllib.parse.quote(instance_id, safe="")
        return self._request("POST", f"/api/maa/instances/{encoded}/tasks/stop")

    def get_logs(self, instance_id: str | None = None) -> Any:
        all_logs = self._request("GET", "/api/logs") or {}
        if instance_id and isinstance(all_logs, dict):
            return all_logs.get(instance_id, [])
        return all_logs

    def get_stats(self, kind: str) -> dict[str, Any]:
        out: dict[str, Any] = {"backend": "host", "host": self.base_url}
        if kind in ("fishing", "all"):
            out["fishing"] = self._request("GET", "/api/fishing-stats")
        if kind in ("account", "all"):
            out["account"] = self._request("GET", "/api/account-state")
        return out

    def capture_screenshot(
        self,
        *,
        instance_id: str = "cli",
        out_path: Path | None = None,
        include_base64: bool = False,
    ) -> dict[str, Any]:
        encoded = urllib.parse.quote(instance_id, safe="")
        url = f"{self.base_url}/api/maa/instances/{encoded}/screenshot"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=max(15.0, self.request_timeout)) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise CliError(f"host HTTP {exc.code} on GET screenshot: {err_body}", code="host_http_error") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CliError(f"cannot reach MaaPetit host {self.base_url}: {exc}", code="host_unreachable") from exc

        if "application/json" in ctype:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            data_url = str(parsed.get("dataUrl") or "")
            if "," in data_url:
                png_bytes = base64.b64decode(data_url.split(",", 1)[1])
            else:
                raise CliError("host returned unexpected JSON screenshot response", code="screencap_failed")
        else:
            png_bytes = raw

        saved_path = None
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(png_bytes)
            saved_path = str(out_path)

        return {
            "ok": True,
            "backend": "host",
            "host": self.base_url,
            "instance_id": instance_id,
            "bytes": len(png_bytes),
            **({"path": saved_path} if saved_path else {}),
            **({"base64": base64.b64encode(png_bytes).decode("ascii")} if include_base64 else {}),
        }

    def _build_controller_payload(
        self,
        interface: dict[str, Any],
        ctrl: dict[str, Any],
        window_selector: int | None,
    ) -> dict[str, Any]:
        ctrl_type = ctrl.get("type")
        short_side = int(ctrl.get("display_short_side") or 720)
        if ctrl_type == "Win32":
            win_cfg = ctrl.get("win32") or {}
            hwnd = window_selector
            if hwnd is None:
                found = self.discover_windows(interface, controller_name=ctrl["name"]).get("windows", [])
                if not found:
                    raise CliError("no matching game window reported by host", code="window_not_found")
                hwnd = int(found[0]["handle"])
            cap_bit = _WIN32_SCREENCAP_BITS.get(win_cfg.get("screencap", "FramePool"), 2)
            fallbacks = [
                _WIN32_SCREENCAP_BITS[name]
                for name in (win_cfg.get("screencap_fallbacks") or [])
                if name in _WIN32_SCREENCAP_BITS
            ]
            mouse_bit = _WIN32_INPUT_BITS.get(win_cfg.get("mouse", "Seize"), 1)
            kbd_bit = _WIN32_INPUT_BITS.get(win_cfg.get("keyboard", "Seize"), 1)
            return {
                "type": "Win32",
                "handle": hwnd,
                "screencap_method": cap_bit,
                "screencap_fallbacks": fallbacks,
                "mouse_method": mouse_bit,
                "keyboard_method": kbd_bit,
                "display_short_side": short_side,
            }
        if ctrl_type == "Linux":
            linux_cfg = ctrl.get("linux") or {}
            cap_bit = _LINUX_SCREENCAP_BITS.get(linux_cfg.get("screencap", "PipeWire"), 2)
            inp_bit = _LINUX_INPUT_BITS.get(linux_cfg.get("input", "Libei"), 4)
            payload: dict[str, Any] = {
                "type": "Linux",
                "screencap_method": cap_bit,
                "input_method": inp_bit,
                "pipewire_source": linux_cfg.get("pipewire_source"),
                "use_win32_vk_code": bool(linux_cfg.get("use_win32_vk_code", True)),
                "display_short_side": short_side,
            }
            if linux_cfg.get("pipewire_source") == "Gamescope":
                gs_list = self.discover_windows(interface, controller_name=ctrl["name"]).get("gamescope_instances", [])
                chosen = None
                if window_selector is not None:
                    chosen = next((g for g in gs_list if g.get("display_no") == window_selector), None)
                elif gs_list:
                    chosen = gs_list[0]
                if not chosen:
                    raise CliError("no Gamescope instance reported by host", code="window_not_found")
                payload["pw_node_id"] = chosen.get("pipewire_node_id")
                payload["eis_socket_path"] = chosen.get("eis_socket_path")
            return payload
        raise CliError(f"unsupported remote controller type: {ctrl_type}", code="unsupported_controller")

    def run_plan(
        self,
        root: Path,
        interface: dict[str, Any],
        plan: dict[str, Any],
        *,
        instance_id: str = "cli",
        window_selector: str | int | None = None,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        on_event: EventCallback | None = None,
    ) -> dict[str, Any]:
        stop_flag = stop_event or threading.Event()
        emit = on_event or (lambda _ev: None)
        started_monotonic = time.monotonic()
        deadline = (started_monotonic + timeout) if timeout and timeout > 0 else None

        ctrl = _controller_def(interface, plan.get("controller"))
        encoded_id = urllib.parse.quote(instance_id, safe="")
        hwnd_val = _parse_window_selector(window_selector)

        state = self._request("GET", "/api/maa/state") or {}
        inst_state = (state.get("instances") or {}).get(instance_id) or {}

        if not inst_state.get("connected"):
            ctrl_payload = self._build_controller_payload(interface, ctrl, hwnd_val)
            self._request("POST", f"/api/maa/instances/{encoded_id}/connect", ctrl_payload)
        if not inst_state.get("resource_loaded"):
            res_paths = ["./resource"]
            self._request("POST", f"/api/maa/instances/{encoded_id}/resource/load", {"paths": res_paths})

        tasks_payload: list[dict[str, Any]] = []
        selected_id_map: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(plan.get("tasks") or []):
            if item.get("is_pretask"):
                continue
            sel_id = f"cli-{idx}-{item['name']}"
            selected_id_map[sel_id] = item
            tasks_payload.append({
                "entry": item["entry"],
                "pipeline_override": json.dumps(item.get("pipeline_override_list") or [], ensure_ascii=False),
                "selected_task_id": sel_id,
                "task_name": item["name"],
            })

        if not tasks_payload:
            raise CliError("no MaaFramework tasks to submit to remote host", code="empty_plan")

        agent_def = interface.get("agent")
        agent_configs = None
        if isinstance(agent_def, dict) and agent_def.get("child_exec"):
            agent_configs = [{
                "child_exec": agent_def["child_exec"],
                "child_args": agent_def.get("child_args"),
            }]

        start_body = {
            "tasks": tasks_payload,
            "agent_configs": agent_configs,
            "reset_state": True,
            "controller_info": {"name": ctrl["name"], "type": ctrl.get("type")},
        }
        emit({"event": "plan_started", "backend": "host", "instance_id": instance_id, "tasks_total": len(tasks_payload)})
        start_resp = self._request("POST", f"/api/maa/instances/{encoded_id}/tasks/start", start_body) or {}
        task_ids = start_resp.get("taskIds", [])

        timed_out = False
        cancelled = False
        final_inst: dict[str, Any] = {}
        while True:
            if stop_flag.is_set():
                cancelled = True
                emit({"event": "stop_requested", "reason": "cancelled"})
                try:
                    self.stop(instance_id)
                except Exception:
                    pass
                break
            if deadline and time.monotonic() >= deadline:
                timed_out = True
                emit({"event": "stop_requested", "reason": "timed_out"})
                try:
                    self.stop(instance_id)
                except Exception:
                    pass
                break

            poll_state = self._request("GET", "/api/maa/state") or {}
            final_inst = (poll_state.get("instances") or {}).get(instance_id) or {}
            run_state = final_inst.get("task_run_state") or {}
            overall_raw = run_state.get("overall_status")
            if not final_inst.get("is_running") and overall_raw in ("Succeeded", "Failed"):
                break
            time.sleep(0.5)

        statuses = (final_inst.get("task_run_state") or {}).get("statuses") or {}
        results = [
            {
                "name": item["name"],
                "entry": item["entry"],
                "selected_task_id": sel_id,
                "status": statuses.get(sel_id, "cancelled" if cancelled else ("timed_out" if timed_out else "unknown")),
            }
            for sel_id, item in selected_id_map.items()
        ]
        if cancelled:
            overall = "cancelled"
        elif timed_out:
            overall = "timed_out"
        elif (final_inst.get("task_run_state") or {}).get("overall_status") == "Succeeded":
            overall = "completed"
        else:
            overall = "failed"

        total_elapsed = round(time.monotonic() - started_monotonic, 3)
        completed_count = sum(1 for r in results if r["status"] == "succeeded")
        emit({"event": "plan_finished", "status": overall, "elapsed_s": total_elapsed})
        return {
            "ok": overall == "completed",
            "status": overall,
            "summary": format_run_summary(
                status=overall,
                tasks_completed=completed_count,
                tasks_total=len(tasks_payload),
                elapsed_s=total_elapsed,
                task_names=[item["name"] for item in selected_id_map.values()],
            ),
            "backend": "host",
            "host": self.base_url,
            "instance_id": instance_id,
            "task_ids": task_ids,
            "elapsed_s": total_elapsed,
            "plan_sha256": plan.get("plan_sha256"),
            "tasks_total": len(tasks_payload),
            "tasks_completed": completed_count,
            "results": results,
        }
