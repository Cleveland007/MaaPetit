"""Command-line dispatcher for maapetit-cli (strict single-JSON stdout contract)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import signal
import sys
import threading
from typing import Any

from maapetit.cli.backends import (
    LocalMaafwBackend,
    RemoteHostBackend,
    deliver_webhook,
    is_elevated,
    probe_maafw,
)
from maapetit.cli.compiler import (
    CliError,
    compile_plan,
    default_controller_name,
    describe_option,
    is_task_visible,
    load_mxu_config,
    load_project_interface,
    option_keys_recursive,
    parse_opt_assignments,
    read_json,
    resolve_preset_tasks,
    resolve_root,
    resolve_task_def,
    task_catalog,
)
from maapetit.cli.jobs import (
    job_cancel,
    job_logs,
    job_status,
    job_wait,
    jobs_root,
    list_jobs,
    run_worker_entrypoint,
    spawn_detached_job,
    stop_all_jobs,
)
from maapetit.cli.manifest import (
    COMMAND_SPECS,
    build_manifest,
    install_skill,
    render_skill,
    usage_of,
)

# Flags that take no value (booleans)
_BOOL_FLAGS = {
    "human",
    "all",
    "check",
    "detach",
    "stop-on-error",
    "compact",
    "skill",
    "global",
    "force",
    "base64",
    "help",
    "version",
}

# Flags that may be repeated and accumulated into a list
_REPEATABLE_FLAGS = {"opt", "global-opt"}


def _parse_argv(argv: list[str]) -> tuple[list[str], dict[str, Any]]:
    """Order-independent CLI parser supporting --flag=val, --flag val, -H, and repeatable flags."""
    positional: list[str] = []
    flags: dict[str, Any] = {}
    idx = 0
    n = len(argv)
    while idx < n:
        token = argv[idx]
        if token == "--":
            positional.extend(argv[idx + 1 :])
            break
        if token == "-H":
            flags["human"] = True
            idx += 1
            continue
        if token in ("-h", "--help"):
            flags["help"] = True
            idx += 1
            continue
        if token in ("-v", "--version"):
            flags["version"] = True
            idx += 1
            continue
        if token.startswith("--") and len(token) > 2:
            raw = token[2:]
            if "=" in raw:
                name, val = raw.split("=", 1)
                if name in _REPEATABLE_FLAGS:
                    flags.setdefault(name, []).append(val)
                elif name in _BOOL_FLAGS:
                    flags[name] = val.strip().lower() not in ("false", "0", "no", "off")
                else:
                    flags[name] = val
                idx += 1
                continue
            name = raw
            if name in _BOOL_FLAGS:
                flags[name] = True
                idx += 1
                continue
            if idx + 1 >= n:
                raise CliError(f"flag '--{name}' requires a value", code="invalid_arguments")
            val = argv[idx + 1]
            if name in _REPEATABLE_FLAGS:
                flags.setdefault(name, []).append(val)
            else:
                flags[name] = val
            idx += 2
            continue
        positional.append(token)
        idx += 1
    return positional, flags


def _as_float(value: Any, flag_name: str) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise CliError(f"invalid --{flag_name}: {value!r} (expected number)", code="invalid_arguments") from exc
    if num <= 0:
        raise CliError(f"invalid --{flag_name}: {value!r} (must be > 0)", code="invalid_arguments")
    return num


def _as_int(value: Any, flag_name: str, *, default: int, min_val: int = 1) -> int:
    if value is None:
        return default
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise CliError(f"invalid --{flag_name}: {value!r} (expected integer)", code="invalid_arguments") from exc
    if num < min_val:
        raise CliError(f"invalid --{flag_name}: {value!r} (must be >= {min_val})", code="invalid_arguments")
    return num


def _effective_host(flags: dict[str, Any]) -> str | None:
    host = flags.get("host") or os.environ.get("MAAPETIT_CLI_HOST", "").strip()
    return str(host).strip() or None


def _effective_webhook(flags: dict[str, Any]) -> str | None:
    url = flags.get("webhook") or os.environ.get("MAAPETIT_CLI_WEBHOOK", "").strip()
    return str(url).strip() or None


def _read_local_stats(root: Path, kind: str, *, days: int, account: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True, "backend": "local"}
    if kind in ("account", "all"):
        acc_path = root / "config" / "account_state.json"
        out["account"] = read_json(acc_path) if acc_path.is_file() else {"current_uid": None, "accounts": {}}
    if kind in ("fishing", "all"):
        stats_base = root / "config" / "fishing_stats"
        ledgers: dict[str, Any] = {}
        if stats_base.is_dir():
            candidates: list[tuple[str, Path]] = []
            default_file = stats_base / "default.json"
            if default_file.is_file():
                candidates.append(("default", default_file))
            cn_dir = stats_base / "CN"
            if cn_dir.is_dir():
                for fp in sorted(cn_dir.glob("*.json")):
                    candidates.append((f"CN:{fp.stem}", fp))
            for key, fp in candidates:
                if account and key != account and f"CN:{account}" != key:
                    continue
                try:
                    raw = read_json(fp)
                except Exception:
                    continue
                day_map = raw.get("days") if isinstance(raw, dict) else None
                if isinstance(day_map, dict) and days > 0:
                    recent_keys = sorted(day_map.keys())[-days:]
                    trimmed = {**raw, "days": {dk: day_map[dk] for dk in recent_keys}}
                else:
                    trimmed = raw
                ledgers[key] = trimmed
        out["fishing"] = {"days_limit": days, "accounts": ledgers}
    return out


def _cmd_doctor(flags: dict[str, Any]) -> dict[str, Any]:
    root = resolve_root(flags.get("root"))
    iface_exists = (root / "interface.json").is_file()
    interface = load_project_interface(root) if iface_exists else None
    config = load_mxu_config(root) if iface_exists else None
    maafw_info = probe_maafw(root)
    host = _effective_host(flags)

    host_status: dict[str, Any] | None = None
    host_ok = True
    if host:
        try:
            host_status = RemoteHostBackend(host).ping()
        except CliError as exc:
            host_ok = False
            host_status = {"reachable": False, "url": host, "error": str(exc)}

    ctrl_name = flags.get("controller") or (default_controller_name(interface) if interface else None)
    windows_info: dict[str, Any] | None = None
    if interface:
        if host and host_ok:
            try:
                windows_info = RemoteHostBackend(host).discover_windows(interface, controller_name=ctrl_name)
            except CliError as exc:
                windows_info = {"error": str(exc)}
        elif maafw_info["available"]:
            try:
                windows_info = LocalMaafwBackend(root).discover_windows(interface, controller_name=ctrl_name)
            except CliError as exc:
                windows_info = {"error": str(exc)}

    ready = bool(iface_exists and ((host and host_ok) or maafw_info["available"]))
    running_jobs = list_jobs(status_filter="running", limit=20)["jobs"]

    return {
        "ok": ready,
        "ready": ready,
        "root": str(root),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "elevated": is_elevated(),
        },
        "interface": {
            "found": iface_exists,
            "version": interface.get("version") if interface else None,
            "controllers": [c.get("name") for c in (interface or {}).get("controllers", [])],
            "default_controller": ctrl_name,
        },
        "resource_dir_exists": (root / "resource").is_dir(),
        "config": {
            "exists": config is not None,
            "instances": [i.get("name") for i in (config or {}).get("instances", [])],
        },
        "maafw": maafw_info,
        "host": host_status,
        "windows": windows_info,
        "jobs_dir": str(jobs_root()),
        "running_jobs": running_jobs,
    }


def _cmd_tasks(args: list[str], flags: dict[str, Any]) -> dict[str, Any]:
    root = resolve_root(flags.get("root"))
    interface = load_project_interface(root)
    sub = args[0] if args else "list"
    include_dev = bool(flags.get("all"))

    if sub == "list":
        group_filter = flags.get("group")
        catalog = task_catalog(interface)
        items = []
        for name, task in catalog.items():
            if not include_dev and not is_task_visible(task):
                continue
            groups = task.get("group", [])
            if group_filter and group_filter not in groups:
                continue
            items.append({
                "name": name,
                **({"short_name": task["short_name"]} if task.get("short_name") else {}),
                "label": task.get("label"),
                "description": task.get("description"),
                "entry": task.get("entry"),
                "group": groups,
                "controller": task.get("controller", []),
                "default_enabled": bool(task.get("default_check", False)),
                "is_pretask": bool(task.get("is_pretask", False)),
                "options": task.get("option", []),
            })
        return {"ok": True, "count": len(items), "tasks": items}

    if sub == "describe":
        if len(args) < 2:
            raise CliError("missing task name", code="invalid_arguments", details={"usage": usage_of("tasks")})
        task = resolve_task_def(interface, args[1], include_dev=include_dev)
        keys: list[str] = []
        for k in task.get("option", []):
            option_keys_recursive(k, interface["options"], keys)
        result: dict[str, Any] = {
            "ok": True,
            "task": {
                "name": task["name"],
                **({"short_name": task["short_name"]} if task.get("short_name") else {}),
                "label": task.get("label"),
                "description": task.get("description"),
                "entry": task.get("entry"),
                "group": task.get("group", []),
                "controller": task.get("controller", []),
                "is_pretask": bool(task.get("is_pretask", False)),
            },
            "options": [describe_option(k, interface["options"][k]) for k in keys],
            "global_options": [
                describe_option(gk, interface["options"][gk])
                for gk in interface.get("global_options", [])
                if gk in interface["options"]
            ],
        }
        inst_name = flags.get("instance")
        if inst_name:
            cfg = load_mxu_config(root)
            if cfg:
                matches = [
                    p for p in cfg.get("instances", [])
                    if p.get("name") == inst_name or p.get("id") == inst_name
                ]
                if len(matches) == 1:
                    saved_task = next(
                        (t for t in matches[0].get("tasks", []) if t.get("taskName") == task["name"]),
                        None,
                    )
                    if saved_task:
                        saved_vals = saved_task.get("optionValues", {})
                        result["saved_options"] = {k: saved_vals[k] for k in keys if k in saved_vals}
        return result

    raise CliError(f"unknown tasks subcommand: {sub}", code="invalid_arguments", details={"usage": usage_of("tasks")})


def _cmd_presets(args: list[str], flags: dict[str, Any]) -> dict[str, Any]:
    root = resolve_root(flags.get("root"))
    interface = load_project_interface(root)
    sub = args[0] if args else "list"

    if sub == "list":
        presets = [
            {
                "name": p.get("name"),
                "label": p.get("label"),
                "description": p.get("description"),
                "tasks": [
                    {"name": t.get("name"), "enabled": bool(t.get("enabled", True))}
                    for t in p.get("task", [])
                ],
            }
            for p in interface.get("presets", [])
        ]
        return {"ok": True, "count": len(presets), "presets": presets}

    if sub == "describe":
        if len(args) < 2:
            raise CliError("missing preset name", code="invalid_arguments", details={"usage": usage_of("presets")})
        expanded = resolve_preset_tasks(interface, args[1])
        return {"ok": True, **expanded}

    raise CliError(f"unknown presets subcommand: {sub}", code="invalid_arguments", details={"usage": usage_of("presets")})


def _cmd_windows(flags: dict[str, Any]) -> dict[str, Any]:
    root = resolve_root(flags.get("root"))
    interface = load_project_interface(root)
    host = _effective_host(flags)
    ctrl_name = flags.get("controller")
    if host:
        info = RemoteHostBackend(host).discover_windows(interface, controller_name=ctrl_name)
    else:
        info = LocalMaafwBackend(root).discover_windows(interface, controller_name=ctrl_name)
    return {"ok": True, **info}


def _load_plan_spec(plan_arg: str) -> dict[str, Any]:
    if plan_arg == "-":
        raw = sys.stdin.read()
    else:
        path = Path(plan_arg).expanduser()
        if not path.is_file():
            raise CliError(f"plan file not found: {plan_arg}", code="plan_not_found")
        raw = path.read_text(encoding="utf-8-sig")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid plan JSON: {exc}", code="invalid_plan") from exc
    if not isinstance(parsed, dict):
        raise CliError("plan JSON must be an object", code="invalid_plan")
    return parsed


def _cmd_run(args: list[str], flags: dict[str, Any]) -> dict[str, Any]:
    root = resolve_root(flags.get("root"))
    interface = load_project_interface(root)

    plan_spec = _load_plan_spec(flags["plan"]) if flags.get("plan") is not None else None
    cli_task_opts = parse_opt_assignments(flags.get("opt") or [])
    cli_global_opts = parse_opt_assignments(flags.get("global-opt") or [])

    raw_override = None
    if flags.get("override") is not None:
        try:
            raw_override = json.loads(flags["override"])
        except json.JSONDecodeError as exc:
            raise CliError(f"invalid --override JSON: {exc}", code="invalid_override") from exc

    plan = compile_plan(
        root,
        interface,
        task_names=args or None,
        preset_name=flags.get("preset"),
        plan_spec=plan_spec,
        instance_name=flags.get("instance") if not (args or flags.get("preset") or plan_spec) else None,
        cli_task_opts=cli_task_opts,
        cli_global_opts=cli_global_opts,
        raw_override=raw_override,
        controller_name=flags.get("controller"),
        stop_on_error=bool(flags.get("stop-on-error")),
        include_dev=bool(flags.get("all")),
    )

    expect_sha = flags.get("expect-sha256")
    if expect_sha and str(expect_sha).strip().lower() != plan["plan_sha256"]:
        raise CliError(
            f"plan_sha256 mismatch: expected {expect_sha}, got {plan['plan_sha256']}",
            code="sha256_mismatch",
            details={"expected": expect_sha, "actual": plan["plan_sha256"]},
        )

    if flags.get("check"):
        return {
            "ok": True,
            "checked_only": True,
            "plan_sha256": plan["plan_sha256"],
            "plan": plan,
        }

    timeout = _as_float(flags.get("timeout"), "timeout")
    host = _effective_host(flags)
    webhook = _effective_webhook(flags)
    instance_id = flags.get("instance") or "cli"
    window = flags.get("window")

    if flags.get("detach"):
        return spawn_detached_job(
            root=root,
            plan=plan,
            host=host,
            instance_id=instance_id,
            window=window,
            timeout=timeout,
            webhook=webhook,
        )

    stop_event = threading.Event()
    prev_handlers: dict[int, Any] = {}

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass

    try:
        if host:
            result = RemoteHostBackend(host).run_plan(
                root,
                interface,
                plan,
                instance_id=instance_id,
                window_selector=window,
                timeout=timeout,
                stop_event=stop_event,
            )
        else:
            result = LocalMaafwBackend(root).run_plan(
                interface,
                plan,
                window_selector=window,
                timeout=timeout,
                stop_event=stop_event,
            )
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass

    if webhook:
        delivery = deliver_webhook(
            webhook,
            {
                "event": "maapetit.run.finished",
                "status": result.get("status"),
                "ok": bool(result.get("ok")),
                "summary": result.get("summary"),
                "elapsed_s": result.get("elapsed_s"),
                "tasks_total": result.get("tasks_total"),
                "tasks_completed": result.get("tasks_completed"),
                "results": result.get("results", []),
                "error": result.get("error"),
            },
        )
        result["webhook_delivery"] = delivery
    return result


def _cmd_screenshot(flags: dict[str, Any]) -> dict[str, Any]:
    out_raw = flags.get("out")
    include_b64 = bool(flags.get("base64"))
    if not out_raw and not include_b64:
        raise CliError(
            "pass --out <file.png> and/or --base64",
            code="invalid_arguments",
            details={"usage": usage_of("screenshot")},
        )
    out_path = Path(out_raw).expanduser() if out_raw else None
    host = _effective_host(flags)
    if host:
        return RemoteHostBackend(host).capture_screenshot(
            instance_id=flags.get("instance") or "cli",
            out_path=out_path,
            include_base64=include_b64,
        )
    root = resolve_root(flags.get("root"))
    interface = load_project_interface(root)
    return LocalMaafwBackend(root).capture_screenshot(
        interface,
        controller_name=flags.get("controller"),
        window_selector=flags.get("window"),
        out_path=out_path,
        include_base64=include_b64,
    )


def _cmd_job(args: list[str], flags: dict[str, Any]) -> dict[str, Any]:
    sub = args[0] if args else "list"
    if sub == "list":
        limit = _as_int(flags.get("limit"), "limit", default=20)
        return list_jobs(status_filter=flags.get("status"), limit=limit)
    if sub == "status":
        if len(args) < 2:
            raise CliError("missing job id", code="invalid_arguments", details={"usage": usage_of("job")})
        return job_status(args[1])
    if sub == "logs":
        if len(args) < 2:
            raise CliError("missing job id", code="invalid_arguments", details={"usage": usage_of("job")})
        tail = _as_int(flags.get("tail"), "tail", default=50, min_val=0)
        return job_logs(args[1], stream=str(flags.get("stream") or "stdout"), tail=tail)
    if sub == "wait":
        if len(args) < 2:
            raise CliError("missing job id", code="invalid_arguments", details={"usage": usage_of("job")})
        timeout = _as_float(flags.get("timeout"), "timeout")
        stall_after = _as_float(flags.get("stall-after"), "stall-after")
        poll = _as_float(flags.get("poll"), "poll") or 1.0
        return job_wait(args[1], timeout=timeout, stall_after=stall_after, poll=poll)
    if sub == "cancel":
        if len(args) < 2:
            raise CliError("missing job id", code="invalid_arguments", details={"usage": usage_of("job")})
        wait_s = _as_float(flags.get("wait"), "wait") or 5.0
        return job_cancel(args[1], force=bool(flags.get("force")), wait_s=wait_s)
    raise CliError(f"unknown job subcommand: {sub}", code="invalid_arguments", details={"usage": usage_of("job")})


def _cmd_stop(flags: dict[str, Any]) -> dict[str, Any]:
    wait_s = _as_float(flags.get("wait"), "wait") or 5.0
    return stop_all_jobs(
        force=bool(flags.get("force")),
        wait_s=wait_s,
        host=_effective_host(flags),
        instance_id=flags.get("instance"),
    )


def _cmd_stats(args: list[str], flags: dict[str, Any]) -> dict[str, Any]:
    kind = args[0] if args else "all"
    if kind not in ("fishing", "account", "all"):
        raise CliError(f"unknown stats kind: {kind} (expected fishing, account, or all)", code="invalid_arguments")
    host = _effective_host(flags)
    if host:
        return {"ok": True, **RemoteHostBackend(host).get_stats(kind)}
    root = resolve_root(flags.get("root"))
    days = _as_int(flags.get("days"), "days", default=7, min_val=0)
    return _read_local_stats(root, kind, days=days, account=flags.get("account"))


def _cmd_schema(flags: dict[str, Any]) -> tuple[dict[str, Any] | str, bool]:
    root = resolve_root(flags.get("root"))
    iface_ver = None
    if (root / "interface.json").is_file():
        try:
            iface_ver = load_project_interface(root).get("version")
        except Exception:
            iface_ver = None

    specs = list(COMMAND_SPECS)
    if flags.get("command"):
        wanted = {item.strip() for item in str(flags["command"]).split(",") if item.strip()}
        specs = [c for c in specs if c["name"] in wanted]
    if flags.get("effects"):
        wanted_eff = {item.strip() for item in str(flags["effects"]).split(",") if item.strip()}
        specs = [c for c in specs if wanted_eff.intersection(c["effects"])]

    manifest = build_manifest(specs, interface_version=iface_ver, compact=bool(flags.get("compact")))
    out_path = flags.get("out")
    if flags.get("skill"):
        skill_text = render_skill(build_manifest(specs, interface_version=iface_ver, compact=False))
        if out_path:
            target = Path(out_path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(skill_text, encoding="utf-8")
            return {"ok": True, "wrote": str(target), "bytes": len(skill_text.encode("utf-8"))}, False
        return skill_text, True

    payload = {"ok": True, **manifest}
    if out_path:
        target = Path(out_path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"ok": True, "wrote": str(target), "commands": len(specs)}, False
    return payload, False


def _cmd_install(args: list[str], flags: dict[str, Any]) -> dict[str, Any]:
    target = args[0] if args else "all"
    root = resolve_root(flags.get("root"))
    iface_ver = None
    if (root / "interface.json").is_file():
        try:
            iface_ver = load_project_interface(root).get("version")
        except Exception:
            iface_ver = None
    try:
        return install_skill(target, is_global=bool(flags.get("global")), interface_version=iface_ver)
    except ValueError as exc:
        raise CliError(str(exc), code="invalid_arguments", details={"usage": usage_of("install")}) from exc


def _cmd_qq(args: list[str], flags: dict[str, Any]) -> tuple[dict[str, Any] | str, bool, int | None]:
    from maapetit.cli.qq_bot import (
        init_qq_config,
        load_qq_config,
        qq_doctor,
        run_qq_serve,
        run_qq_test_message,
    )

    sub = args[0] if args else "doctor"
    root = resolve_root(flags.get("root"))
    if sub == "init":
        return init_qq_config(flags.get("out") or flags.get("config"), root=root, force=bool(flags.get("force"))), False, None
    if sub == "doctor":
        cfg = load_qq_config(flags.get("config"), root=root)
        return qq_doctor(cfg, root=root), False, None
    if sub == "test-message":
        text = " ".join(args[1:]).strip()
        if not text:
            raise CliError("missing message text for qq test-message", code="invalid_arguments", details={"usage": usage_of("qq")})
        cfg = load_qq_config(flags.get("config"), root=root)
        user_id = _as_int(flags.get("user"), "user", default=0, min_val=0) or None
        group_id = _as_int(flags.get("group"), "group", default=0, min_val=0) or None
        return run_qq_test_message(cfg, text, user_id=user_id, group_id=group_id, root=root), False, None
    if sub == "serve":
        cfg = load_qq_config(flags.get("config"), root=root)
        exit_code = run_qq_serve(cfg, root=root)
        return "", True, exit_code
    raise CliError(f"unknown qq subcommand: {sub}", code="invalid_arguments", details={"usage": usage_of("qq")})


def _cmd_version(flags: dict[str, Any]) -> dict[str, Any]:
    from maapetit.cli import CLI_NAME, CLI_VERSION
    root = resolve_root(flags.get("root"))
    iface_ver = None
    if (root / "interface.json").is_file():
        try:
            iface_ver = load_project_interface(root).get("version")
        except Exception:
            iface_ver = None
    return {
        "ok": True,
        "name": CLI_NAME,
        "version": CLI_VERSION,
        "interface_version": iface_ver,
    }


def _emit_json(payload: dict[str, Any], *, human: bool) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2 if human else None)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def run_cli(argv: list[str]) -> tuple[int, dict[str, Any] | str, bool]:
    """Execute a CLI invocation and return ``(exit_code, payload_or_raw_text, is_raw_text)``."""
    try:
        positional, flags = _parse_argv(argv)
        if positional and positional[0] == "_worker":
            if len(positional) < 2:
                raise CliError("missing worker job dir", code="invalid_arguments")
            code = run_worker_entrypoint(positional[1])
            return code, "", True

        if flags.get("version") and not positional:
            return 0, _cmd_version(flags), False

        if not positional or flags.get("help"):
            # Return concise machine-readable help manifest (or usage of a named command)
            if positional:
                cmd_name = positional[0]
                spec = next((c for c in COMMAND_SPECS if c["name"] == cmd_name), None)
                if spec is None:
                    raise CliError(
                        f"unknown command: {cmd_name}",
                        code="unknown_command",
                        details={"commands": [c["name"] for c in COMMAND_SPECS]},
                    )
                return 0, {"ok": True, "command": spec}, False
            return 0, {"ok": True, **build_manifest(compact=True)}, False

        cmd = positional[0]
        rest = positional[1:]

        if cmd == "doctor":
            res = _cmd_doctor(flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "tasks":
            res = _cmd_tasks(rest, flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "presets":
            res = _cmd_presets(rest, flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "windows":
            res = _cmd_windows(flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "run":
            res = _cmd_run(rest, flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "screenshot":
            res = _cmd_screenshot(flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "job":
            res = _cmd_job(rest, flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "stop":
            res = _cmd_stop(flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "stats":
            res = _cmd_stats(rest, flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "schema":
            res_or_text, is_raw = _cmd_schema(flags)
            if is_raw:
                return 0, res_or_text, True
            assert isinstance(res_or_text, dict)
            return (0 if res_or_text.get("ok") else 1), res_or_text, False
        if cmd == "install":
            res = _cmd_install(rest, flags)
            return (0 if res.get("ok") else 1), res, False
        if cmd == "qq":
            res_or_text, is_raw, explicit_code = _cmd_qq(rest, flags)
            if is_raw:
                return (explicit_code if explicit_code is not None else 0), res_or_text, True
            assert isinstance(res_or_text, dict)
            return (0 if res_or_text.get("ok") else 1), res_or_text, False
        if cmd == "version":
            res = _cmd_version(flags)
            return 0, res, False

        raise CliError(
            f"unknown command: {cmd}",
            code="unknown_command",
            details={"commands": [c["name"] for c in COMMAND_SPECS]},
        )
    except CliError as exc:
        err_payload: dict[str, Any] = {
            "ok": False,
            "error": str(exc),
            "code": exc.code,
        }
        if exc.details:
            err_payload["details"] = exc.details
        return 1, err_payload, False
    except Exception as exc:
        return 1, {"ok": False, "error": str(exc), "code": "internal_error"}, False


def main(argv: list[str] | None = None) -> int:
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] == "_worker":
        return run_worker_entrypoint(args[1]) if len(args) >= 2 else 1

    human = "-H" in args or "--human" in args
    code, payload, is_raw = run_cli(args)
    if is_raw:
        if isinstance(payload, str) and payload:
            sys.stdout.write(payload)
            if not payload.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        return code
    assert isinstance(payload, dict)
    _emit_json(payload, human=human)
    return code
