"""Machine-readable CLI manifest, effects legend, SKILL.md renderer, and skill installer."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from maapetit.cli import CLI_NAME, CLI_VERSION

EFFECTS: dict[str, str] = {
    "read": "inspects local files, runtime state, or windows; mutates nothing",
    "game": "connects to the game controller and sends automation inputs or stops active tasks",
    "process": "starts, polls, or stops a detached background worker process",
    "files": "writes files at requested output or skill install paths",
    "network": "talks to a configured local/remote MaaPetit HTTP host (--host)",
}


def _fl(name: str, value: str | None, doc: str) -> dict[str, Any]:
    return {"name": name, "value": value, "doc": doc}


COMMON_SPEC_FLAGS: list[dict[str, Any]] = [
    _fl("root", "path", "MaaPetit repository or runtime root (else MAAPETIT_ROOT / auto-detect)"),
    _fl("host", "url", "Drive an existing MaaPetit Rust web_server.rs host (e.g. http://127.0.0.1:12701)"),
    _fl("controller", "name", "Controller profile from interface.json (e.g. petit_windows, petit_linux_gamescope)"),
    _fl("instance", "name", "Config page/instance name or ID (for reading saved options or --host targeting)"),
    _fl("timeout", "sec", "Execution or wait timeout in seconds"),
    _fl("human", None, "Pretty-print the JSON output (also -H)"),
]

COMMAND_SPECS: list[dict[str, Any]] = [
    {
        "name": "doctor",
        "effects": ["read", "network"],
        "usage": f"{CLI_NAME} doctor [--host url] [--controller name] [--root path]",
        "flags": [],
        "summary": "Check MaaPetit root, interface.json, maafw runtime, elevation, game windows, and optional --host health. Run this first.",
    },
    {
        "name": "tasks",
        "effects": ["read"],
        "usage": f"{CLI_NAME} tasks list [--group name] [--all] | {CLI_NAME} tasks describe <task> [--instance name]",
        "flags": [
            _fl("group", "name", "Filter listed tasks by group name (routine, periodic, game_control, daily)"),
            _fl("all", None, "Include developer-only tasks in list/describe"),
            _fl("instance", "name", "Include currently saved option values from config/mxu-MaaPetit.json"),
        ],
        "summary": "Discover available tasks, descriptions, groups, and full option schemas (cases, defaults, validation rules).",
    },
    {
        "name": "presets",
        "effects": ["read"],
        "usage": f"{CLI_NAME} presets list | {CLI_NAME} presets describe <preset>",
        "flags": [],
        "summary": "List built-in task presets or expand a preset into a runnable orchestration plan JSON.",
    },
    {
        "name": "windows",
        "effects": ["read", "network"],
        "usage": f"{CLI_NAME} windows [--controller name] [--host url]",
        "flags": [],
        "summary": "Discover connectable game windows (Win32) or Linux Gamescope instances.",
    },
    {
        "name": "run",
        "effects": ["game", "process", "network"],
        "usage": (
            f"{CLI_NAME} run [<task>...] [--preset name] [--plan file|-] [--instance name] "
            "[--opt K=V]... [--global-opt K=V]... [--override json] [--window hwnd] "
            "[--check] [--expect-sha256 hex] [--detach] [--webhook url] [--timeout sec] [--stop-on-error] [--all]"
        ),
        "flags": [
            _fl("preset", "name", "Run enabled tasks from a built-in preset"),
            _fl("plan", "file|-", "Run a multi-task JSON orchestration plan from file or stdin ('-')"),
            _fl("instance", "name", "Load enabled tasks and saved options from config/mxu-MaaPetit.json"),
            _fl("opt", "K=V", "Repeatable task option override (plain value, JSON, or Key.field=val)"),
            _fl("global-opt", "K=V", "Repeatable global option override (e.g. FocusLostBehavior=Background)"),
            _fl("override", "json", "Raw pipeline_override JSON object merged last into every task"),
            _fl("window", "hwnd", "Explicit Win32 HWND (decimal or 0x hex) or Gamescope display_no"),
            _fl("check", None, "Validate plan and compile pipeline_override + plan_sha256 without touching the game"),
            _fl("expect-sha256", "hex", "Only execute when compiled plan_sha256 matches this reviewed hash"),
            _fl("detach", None, "Start asynchronously in a supervised background worker and return job_id immediately"),
            _fl("webhook", "url", "POST JSON completion summary to this HTTP URL when the run/job ends (ideal for QQ bots)"),
            _fl("stop-on-error", None, "Abort remaining queued tasks if any task fails"),
            _fl("all", None, "Allow running developer-only tasks"),
        ],
        "summary": "Validate or execute one or more tasks in order, synchronously or detached, with ephemeral per-task option orchestration.",
    },
    {
        "name": "screenshot",
        "effects": ["read", "files", "network"],
        "usage": f"{CLI_NAME} screenshot [--out file.png] [--base64] [--window hwnd] [--controller name] [--host url]",
        "flags": [
            _fl("out", "path", "Write captured PNG screenshot to this file path"),
            _fl("base64", None, "Include base64-encoded PNG data in JSON output"),
            _fl("window", "hwnd", "Explicit Win32 HWND (decimal or 0x hex)"),
        ],
        "summary": "Capture a game screenshot as PNG (local maafw or --host) for multimodal inspection or QQ bot reporting.",
    },
    {
        "name": "job",
        "effects": ["read", "process", "game", "network"],
        "usage": (
            f"{CLI_NAME} job list [--status s] [--limit N] | "
            f"{CLI_NAME} job status <id> | "
            f"{CLI_NAME} job wait <id> [--timeout sec] [--stall-after sec] [--poll sec] | "
            f"{CLI_NAME} job logs <id> [--tail N] [--stream stdout|stderr|events] | "
            f"{CLI_NAME} job cancel <id> [--force] [--wait sec]"
        ),
        "flags": [
            _fl("status", "state", "Filter job list (running, completed, failed, cancelled, timed_out)"),
            _fl("limit", "N", "Max jobs returned by job list (default 20)"),
            _fl("stall-after", "sec", "In job wait: return stalled=true if log/event output is idle for N seconds"),
            _fl("poll", "sec", "Polling interval in seconds for job wait (default 1.0)"),
            _fl("tail", "N", "Number of trailing log lines/events to return (default 50)"),
            _fl("stream", "name", "Log stream for job logs: stdout, stderr, or events (default stdout)"),
            _fl("force", None, "In job cancel: force-kill immediately instead of graceful post_stop wait"),
            _fl("wait", "sec", "Graceful stop wait timeout in seconds for job cancel (default 5.0)"),
        ],
        "summary": "Inspect, stream logs from, wait on (with stall detection), or gracefully cancel detached task jobs.",
    },
    {
        "name": "stop",
        "effects": ["process", "game", "network"],
        "usage": f"{CLI_NAME} stop [--force] [--wait sec] [--host url] [--instance name]",
        "flags": [
            _fl("force", None, "Force-kill running local detached workers if graceful stop does not finish"),
            _fl("wait", "sec", "Graceful stop wait timeout in seconds (default 5.0)"),
        ],
        "summary": "Gracefully stop all running detached CLI jobs (and active tasks on --host when specified).",
    },
    {
        "name": "stats",
        "effects": ["read", "network"],
        "usage": f"{CLI_NAME} stats [fishing|account|all] [--days N] [--account key] [--host url]",
        "flags": [
            _fl("days", "N", "Recent game-days of fishing statistics to include (default 7)"),
            _fl("account", "key", "Account key filter (e.g. CN:123456 or default)"),
        ],
        "summary": "Read local (or --host) fishing harvest ledger and account state.",
    },
    {
        "name": "schema",
        "effects": ["read", "files"],
        "usage": f"{CLI_NAME} schema [--command a,b] [--effects read,game] [--compact] [--skill] [--out file]",
        "flags": [
            _fl("command", "a,b", "Include only named commands (comma-separated)"),
            _fl("effects", "a,b", "Include commands declaring any of these effects (comma-separated)"),
            _fl("compact", None, "Omit prose descriptions for a smaller agent context"),
            _fl("skill", None, "Render a drop-in SKILL.md instead of JSON"),
            _fl("out", "path", "Write schema or rendered SKILL.md to a file"),
        ],
        "summary": "Emit the machine-readable CLI manifest or render a drop-in SKILL.md for AI agents.",
    },
    {
        "name": "install",
        "effects": ["files", "read"],
        "usage": f"{CLI_NAME} install [antigravity|workbuddy|codex|opencode|claude|all|doctor] [--global]",
        "flags": [
            _fl("global", None, "Install into user home (~/.gemini/config, ~/.workbuddy, ~/.codex, ~/.config/opencode, ~/.claude) instead of current workspace"),
        ],
        "summary": "Install or verify the generated maapetit-cli SKILL.md for Antigravity, WorkBuddy, Codex, OpenCode, and Claude Code.",
    },
    {
        "name": "qq",
        "effects": ["read", "files", "network", "process"],
        "usage": (
            f"{CLI_NAME} qq init [--out path] [--force] | "
            f"{CLI_NAME} qq doctor [--config path] | "
            f"{CLI_NAME} qq test-message <text> [--config path] [--user id] [--group id] | "
            f"{CLI_NAME} qq serve [--config path]"
        ),
        "flags": [
            _fl("config", "path", "Path to qq-bot.toml or JSON config (default config/qq-bot.toml)"),
            _fl("out", "path", "Output path for qq init"),
            _fl("force", None, "Overwrite existing config in qq init"),
            _fl("user", "id", "Simulated QQ user_id for qq test-message"),
            _fl("group", "id", "Simulated QQ group_id for qq test-message"),
        ],
        "summary": "Manage and run the cross-platform OneBot v11 (NapCatQQ) + Antigravity QQ bot bridge.",
    },
    {
        "name": "version",
        "effects": ["read"],
        "usage": f"{CLI_NAME} version",
        "flags": [],
        "summary": "Print CLI version and MaaPetit interface.json version.",
    },
]


def usage_of(name: str) -> str:
    for spec in COMMAND_SPECS:
        if spec["name"] == name:
            return spec["usage"]
    return f"{CLI_NAME} <command> [options]"


def build_manifest(
    specs: list[dict[str, Any]] | None = None,
    *,
    interface_version: str | None = None,
    compact: bool = False,
) -> dict[str, Any]:
    selected = list(COMMAND_SPECS if specs is None else specs)
    if compact:
        commands = [
            {
                "name": item["name"],
                "effects": item["effects"],
                "usage": item["usage"],
                "flags": [f["name"] for f in item["flags"]],
            }
            for item in selected
        ]
    else:
        commands = selected
    return {
        "name": CLI_NAME,
        "version": CLI_VERSION,
        "interface_version": interface_version,
        "description": "Drive MaaPetit headless from an AI agent: orchestrate tasks, validate overrides, and start/stop jobs on demand. JSON in, JSON out.",
        "contract": {
            "output": "one JSON object on stdout per invocation; -H / --human pretty-prints",
            "exit_code": "0 when ok is true, 1 when ok is false",
            "isolation": "MaaFramework and agent logs never pollute stdout; detached jobs write stdout.log, stderr.log, events.jsonl, and result.json",
            "persistence": "run never modifies config/mxu-MaaPetit.json; all --opt / --plan overrides are ephemeral",
            "env": {
                "MAAPETIT_ROOT": "override MaaPetit project/runtime root directory",
                "MAAPETIT_CLI_HOST": "default MaaPetit Rust web_server.rs URL (e.g. http://127.0.0.1:12701)",
                "MAAPETIT_CLI_JOBS_DIR": "override detached job state directory",
                "MAAPETIT_CLI_WEBHOOK": "default HTTP webhook URL for job completion notifications (e.g. QQ bot)",
                "MAAFW_BINARY_PATH": "override MaaFramework native binary directory",
            },
            "common_flags": [f["name"] for f in COMMON_SPEC_FLAGS] if compact else COMMON_SPEC_FLAGS,
        },
        "effects_legend": EFFECTS,
        "commands": commands,
    }


def render_skill(manifest: dict[str, Any]) -> str:
    rows = "\n".join(
        f"| `{c['usage']}` | {', '.join(c['effects'])} | {c.get('summary', '')} |"
        for c in manifest["commands"]
    )
    legend = "\n".join(f"- **{k}**: {v}" for k, v in manifest["effects_legend"].items())
    common_flags = manifest["contract"]["common_flags"]
    common = ", ".join(
        f"`--{f['name']}{' <' + f['value'] + '>' if f.get('value') else ''}`"
        if isinstance(f, dict)
        else f"`--{f}`"
        for f in common_flags
    )
    return f"""---
name: maapetit-cli
description: Drive MaaPetit headless from the shell: discover tasks/options, compose dynamic multi-task plans, pre-check overrides, and start/monitor/stop game automation jobs with JSON in and JSON out. Use when an AI agent needs to trigger, orchestrate, or stop MaaPetit tasks on demand.
---

# {manifest['name']} {manifest['version']}

Run `{CLI_NAME} doctor` first. Every command prints ONE JSON object on stdout and exits `1` exactly when `ok` is `false`; pass `-H` to pretty-print. Ephemeral `--opt` / `--plan` runs never mutate `config/mxu-MaaPetit.json`.

## Orchestration Loop

1. **Inspect**: `{CLI_NAME} doctor`, `{CLI_NAME} windows`, `{CLI_NAME} tasks list`, `{CLI_NAME} tasks describe <task>`.
2. **Validate**: `{CLI_NAME} run ... --check` to verify task names, option values, and compiled `pipeline_override` (returns `plan_sha256`).
3. **Run & Control**:
   - Short tasks: `{CLI_NAME} run claim_mail claim_events --timeout 300`
   - Long/interruptible tasks: `{CLI_NAME} run fishing_coastal --opt CoastalFishing_TargetQuality=gold_priority --detach`
   - Monitor: `{CLI_NAME} job status <id>`, `{CLI_NAME} job wait <id> --stall-after 120`, `{CLI_NAME} job logs <id> --tail 30`
   - Stop anytime: `{CLI_NAME} job cancel <id>` or `{CLI_NAME} stop` (gracefully calls `post_stop` and releases held keys).
4. **Multi-step Plan**: Pipe JSON via `--plan -`:
   ```json
   {{
     "global_options": {{"FocusLostBehavior": "Pause"}},
     "tasks": [
       {{"name": "claim_mail", "options": {{"Mail_DeleteRead": "keep"}}}},
       {{"name": "fishing_coastal", "options": {{"CoastalFishing_CustomStop": true, "CoastalFishing_CustomStopLimits": {{"max_duration_minutes": "20"}}}}}}
     ]
   }}
   ```

## Commands

| usage | effects | what it does |
|---|---|---|
{rows}

## Effects

{legend}

Common flags on commands: {common}. Machine-readable manifest: `{CLI_NAME} schema`.
"""


AGENT_INSTALL_TARGETS = ("antigravity", "workbuddy", "codex", "opencode", "claude")


def install_skill(
    target: str,
    *,
    is_global: bool = False,
    cwd: Path | None = None,
    home: Path | None = None,
    interface_version: str | None = None,
) -> dict[str, Any]:
    raw_target = (target or "all").strip().lower()
    is_doctor = raw_target == "doctor"
    if raw_target in ("all", "doctor"):
        names = list(AGENT_INSTALL_TARGETS)
    else:
        aliases = {
            "agy": "antigravity",
            "wb": "workbuddy",
            "work-buddy": "workbuddy",
            "codebuddy": "workbuddy",
            "cbc": "workbuddy",
            "claude-code": "claude",
            "claudecode": "claude",
        }
        names = []
        for part in raw_target.split(","):
            norm = aliases.get(part.strip(), part.strip())
            if norm not in AGENT_INSTALL_TARGETS:
                raise ValueError(
                    f"unknown install target: {part.strip()} "
                    f"(expected one of {', '.join(AGENT_INSTALL_TARGETS)}, all, doctor)"
                )
            if norm not in names:
                names.append(norm)

    base_home = Path.home() if home is None else home
    base_root = base_home if is_global else (Path.cwd() if cwd is None else cwd)
    targets = {
        "antigravity": (
            base_home / ".gemini" / "config" / "skills" / CLI_NAME / "SKILL.md"
            if is_global
            else base_root / ".agents" / "skills" / CLI_NAME / "SKILL.md"
        ),
        "workbuddy": (
            base_home / ".workbuddy" / "skills" / CLI_NAME / "SKILL.md"
            if is_global
            else base_root / ".workbuddy" / "skills" / CLI_NAME / "SKILL.md"
        ),
        "codex": (
            base_home / ".codex" / "skills" / CLI_NAME / "SKILL.md"
            if is_global
            else base_root / ".agents" / "skills" / CLI_NAME / "SKILL.md"
        ),
        "opencode": (
            base_home / ".config" / "opencode" / "skills" / CLI_NAME / "SKILL.md"
            if is_global
            else base_root / ".opencode" / "skills" / CLI_NAME / "SKILL.md"
        ),
        "claude": (
            base_home / ".claude" / "skills" / CLI_NAME / "SKILL.md"
            if is_global
            else base_root / ".claude" / "skills" / CLI_NAME / "SKILL.md"
        ),
    }

    skill_text = render_skill(build_manifest(interface_version=interface_version))
    items: list[dict[str, Any]] = []
    written_paths: dict[Path, bool] = {}
    ok = True
    for name in names:
        path = targets[name]
        exists = path.is_file()
        current = path.read_text(encoding="utf-8") if exists else None
        if is_doctor:
            items.append({
                "target": name,
                "path": str(path),
                "installed": exists,
                "current": current == skill_text,
            })
            continue
        if path in written_paths:
            items.append({
                "target": name,
                "path": str(path),
                "installed": True,
                "changed": written_paths[path],
                "shared_path": True,
            })
            continue
        if current == skill_text:
            written_paths[path] = False
            items.append({"target": name, "path": str(path), "installed": True, "changed": False})
            continue
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(skill_text, encoding="utf-8")
            written_paths[path] = True
            items.append({"target": name, "path": str(path), "installed": True, "changed": True})
        except OSError as exc:
            ok = False
            items.append({"target": name, "path": str(path), "installed": False, "error": str(exc)})
    return {"ok": ok, "action": raw_target, "global": is_global, "targets": items}
