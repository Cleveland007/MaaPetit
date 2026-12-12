"""Cross-platform (Windows-first + macOS/Linux) OneBot v11 QQ Bot & Antigravity bridge.

Zero third-party dependencies (pure Python 3.12+ stdlib) so it runs directly
on MaaPetit's bundled Windows ``python/python.exe`` as well as macOS/Linux
development checkouts.

Supports:
- NapCatQQ / OneBot v11 over forward WebSocket (``mode = "client"``) or reverse
  WebSocket (``mode = "server"``) using a pure-stdlib RFC 6455 implementation.
- Deterministic fast slash commands directly backed by ``maapetit-cli``.
- Natural-language orchestration routed to Antigravity CLI (``agy -p``) with
  per-chat conversation persistence (plus optional ``claude`` / ``codex``).
- Local HTTP Webhook receiver for asynchronous ``maapetit-cli --webhook`` job
  completion notifications and ``base64://`` screenshot attachments.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import time
import tomllib
from typing import Any, Awaitable, Callable
import urllib.parse

from maapetit.cli.compiler import CliError, is_task_visible, load_project_interface, resolve_root, task_catalog
from maapetit.cli.jobs import jobs_root, spawn_worker_for_job_dir
from maapetit.cli.manifest import install_skill

_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_QQ_TEXT_LEN = 3200
_AUTH_PROMPT_MARKERS = (
    "authentication required",
    "please visit the url to log in",
    "accounts.google.com/o/oauth2",
    "paste the authorization code",
)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class OneBotConfig:
    mode: str = "client"  # "client" (forward WS) or "server" (reverse WS)
    url: str = "ws://127.0.0.1:3001"
    access_token: str = ""
    listen_host: str = "127.0.0.1"
    listen_port: int = 8081
    listen_path: str = "/onebot/v11/ws"
    reconnect_delay_s: float = 3.0


@dataclass
class SecurityConfig:
    allowed_users: list[int] = field(default_factory=list)
    allowed_groups: list[int] = field(default_factory=list)
    require_at_in_group: bool = True
    notify_users: list[int] = field(default_factory=list)
    notify_groups: list[int] = field(default_factory=list)


@dataclass
class MaaPetitBridgeConfig:
    root: str = ""
    host: str = ""
    instance: str = ""
    command_timeout_s: float = 60.0


@dataclass
class WebhookConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 18080
    path: str = "/maapetit-hook"
    secret: str = ""
    screenshot_on_finish: bool = False

    @property
    def url(self) -> str:
        connect_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        norm_path = self.path if self.path.startswith("/") else f"/{self.path}"
        return f"http://{connect_host}:{self.port}{norm_path}"

    @property
    def dispatch_url(self) -> str:
        connect_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{connect_host}:{self.port}/maapetit-dispatch"


@dataclass
class AgentConfig:
    enabled: bool = True
    provider: str = "antigravity"  # antigravity | workbuddy | claude | codex | custom
    binary: str = "agy"
    model: str = ""
    mode: str = ""
    effort: str = "low"  # low | medium | high (keeps QQ replies fast & snappy)
    extra_args: list[str] = field(default_factory=list)
    cwd: str = ""
    timeout_s: float = 300.0
    persist_sessions: bool = True
    preamble: str = (
        "你是个人 QQ 里的 MaaPetit（《星布谷地》助手）快速调度员。追求极速（1~2 步完成），回复简短纯文本，严禁输出 JSON/代码。\n"
        "命令：环境已注入 MAAPETIT_ROOT / MAAPETIT_CLI_HOST / MAAPETIT_CLI_WEBHOOK，Windows 直接用 `scripts\\maapetit-cli.cmd`。\n"
        "规则：\n"
        "1. 【极速直启，禁止多余探查】常用任务和参数已在下方给出，**不要**反复跑 `tasks list` / `doctor` / `job list`，直接用 `scripts\\maapetit-cli.cmd run --plan - --detach` 一次性提交并回报 `job_id` 与任务步骤（仅当用户明确说「预检/不启动」时才加 `--check`）。若需先停旧任务可先 `scripts\\maapetit-cli.cmd stop`。\n"
        "2. 【常用参数速查】\n"
        "   - 钓鱼：默认 `fishing_coastal`；按条数停加选项 `CoastalFishing_CustomStop: true` + `CoastalFishing_CustomStopLimits: {\"target_catches\": \"<N>\"}`；按分钟停用 `max_duration_minutes`。河塘用 `fishing_spot`，星空街市用 `fishing_bazaar_bridge`。\n"
        "   - 做菜：依次串联 `portable_appliance_deploy`（`PortableAppliance_Target: \"any\"`）→ `auto_cook`（`AutoCook_Recipe: \"时鱼汤\"` [别名「鱼汤」自动映射]；品质 `AutoCook_MaxQuality` 默认 `white` 仅白鱼，说「蓝色以下/蓝色及以下」→ `blue`，说「紫色品质以下/紫色及以下/不碰金鱼」→ `purple`[紫+蓝+白]，说「全部/金色」→ `gold`；缺材料会自动标记完成继续下一步）→ `portable_appliance_stow`。\n"
        "   - 配比换算：1 份时鱼汤耗 2 条鱼。若说「钓 N 条鱼全做成鱼汤」可用 `override: {\"MaaPetit_AutoCook\": {\"custom_action_param\": {\"max_rounds\": <N//2>}}}`；若说把背包里的鱼做成鱼汤则不限轮数。\n"
        "3. 【不支持兜底】仅当包含尚未支持的动作（如自动出售料理/物品）时，明确指出哪一步不支持并回复：「功能还不支持，请反馈给作者，将在后续版本支持。」\n"
    )


@dataclass
class QQBotConfig:
    onebot: OneBotConfig = field(default_factory=OneBotConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    maapetit: MaaPetitBridgeConfig = field(default_factory=MaaPetitBridgeConfig)
    webhook: WebhookConfig = field(default_factory=WebhookConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    config_path: str | None = None


def default_qq_config_path(root: Path | None = None) -> Path:
    env_path = os.environ.get("MAAPETIT_QQ_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    base = root if root is not None else resolve_root(None)
    return (base / "config" / "qq-bot.toml").resolve()


def render_default_config_toml() -> str:
    return """# MaaPetit QQ Bot & Antigravity Bridge 配置文件（Windows / macOS / Linux 通用）
#
# Windows 主力推荐：使用 NapCat.Shell 原生免安装版（无需 Docker），开启 OneBot v11 WebSocket。
# macOS / Linux 测试推荐：使用 scripts/docker-compose.napcat.yml 启动 NapCatQQ 容器。
# 详细步骤见：ai/QQ_BOT.md

[onebot]
# "client" = 正向 WS（主动连接 NapCat 的 WS 服务端，默认 ws://127.0.0.1:3001）
# "server" = 反向 WS（监听本地端口，等待 NapCat 反向连入）
mode = "client"
url = "ws://127.0.0.1:3001"
access_token = ""
# 以下三项仅在 mode = "server" 时生效
listen_host = "127.0.0.1"
listen_port = 8081
listen_path = "/onebot/v11/ws"
reconnect_delay_s = 3.0

[security]
# 【必填】允许控制机器人的本人 QQ 号白名单（为空时默认拒绝所有消息，防止陌生人触发本机 CLI / Agent）
allowed_users = []
# 可选：允许在哪些 QQ 群内触发（仍受 allowed_users 限制）
allowed_groups = []
# 群聊中是否必须 @机器人 或以 /maa 开头才响应
require_at_in_group = true
# 异步任务（--webhook）完成时默认推送给哪些 QQ 号 / 群（留空则自动回复给发起该任务的聊天）
notify_users = []
notify_groups = []

[maapetit]
# 留空自动识别当前 MaaPetit 目录
root = ""
# Windows 下如需连接 MaaPetit 客户端宿主（保留 HDR 色调映射与鼠标钩子），可填 "http://127.0.0.1:12701"
# 在 macOS 远程调试局域网 Windows 机器时，也可填 "http://<Windows局域网IP>:12701"
host = ""
# 可选：默认使用的配置页/实例名
instance = ""
command_timeout_s = 60.0

[webhook]
enabled = true
host = "127.0.0.1"
port = 18080
path = "/maapetit-hook"
# 可选：本地 Webhook 鉴权头 X-MaaPetit-Token（本地回环通常留空即可）
secret = ""
# 任务结束时是否自动截取一张游戏画面一并推到 QQ（需要游戏窗口已连接）
screenshot_on_finish = false

[agent]
enabled = true
# 支持: "antigravity"（默认，调用 agy -p）| "workbuddy"（自动探测 WorkBuddy 内置 codebuddy CLI）| "claude" | "codex" | "custom"
provider = "antigravity"
# provider = "workbuddy" 时可留空自动探测本机 WorkBuddy.app / Windows WorkBuddy 内置 CLI
binary = "agy"
model = ""
# 执行模式：antigravity 支持 "" | "plan" | "accept-edits" | "auto"；workbuddy 默认 "auto"
mode = ""
# 推理档位："low"（推荐，QQ 回复快）| "medium" | "high" | ""（跟随全局默认）
effort = "low"
extra_args = []
# 工作目录（留空则默认为 MaaPetit 根目录）
cwd = ""
timeout_s = 300.0
# 按聊天会话保留 Antigravity 上下文（发 /重置 或 /reset 可清空）
persist_sessions = true
"""


def _parse_int_list(raw: Any, field_name: str) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, (int, str)):
        raw = [part.strip() for part in str(raw).split(",") if part.strip()]
    if not isinstance(raw, list):
        raise CliError(f"invalid {field_name}: expected list of QQ IDs", code="invalid_config")
    result: list[int] = []
    for item in raw:
        try:
            val = int(str(item).strip())
        except ValueError as exc:
            raise CliError(f"invalid QQ ID in {field_name}: {item!r}", code="invalid_config") from exc
        if val > 0 and val not in result:
            result.append(val)
    return result


def load_qq_config(path: str | Path | None = None, *, root: Path | None = None) -> QQBotConfig:
    cfg = QQBotConfig()
    cfg_path = Path(path).expanduser().resolve() if path else default_qq_config_path(root)
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        cfg.config_path = str(cfg_path)
        text = cfg_path.read_text(encoding="utf-8")
        try:
            if cfg_path.suffix.lower() == ".json":
                parsed = json.loads(text)
            else:
                parsed = tomllib.loads(text)
        except Exception as exc:
            raise CliError(f"failed to parse QQ bot config {cfg_path}: {exc}", code="invalid_config") from exc
        if not isinstance(parsed, dict):
            raise CliError(f"QQ bot config must be a table/object: {cfg_path}", code="invalid_config")
        raw = parsed
    elif path is not None:
        raise CliError(f"QQ bot config file not found: {cfg_path}", code="config_not_found")

    ob = raw.get("onebot") or {}
    cfg.onebot = OneBotConfig(
        mode=str(os.environ.get("MAAPETIT_QQ_ONEBOT_MODE") or ob.get("mode") or "client").strip().lower(),
        url=str(os.environ.get("MAAPETIT_QQ_ONEBOT_URL") or ob.get("url") or "ws://127.0.0.1:3001").strip(),
        access_token=str(
            os.environ.get("MAAPETIT_QQ_ONEBOT_TOKEN")
            if os.environ.get("MAAPETIT_QQ_ONEBOT_TOKEN") is not None
            else ob.get("access_token", "")
        ),
        listen_host=str(ob.get("listen_host") or "127.0.0.1").strip(),
        listen_port=int(ob.get("listen_port") or 8081),
        listen_path=str(ob.get("listen_path") or "/onebot/v11/ws").strip(),
        reconnect_delay_s=max(0.5, float(ob.get("reconnect_delay_s") or 3.0)),
    )
    if cfg.onebot.mode not in ("client", "server"):
        raise CliError(f"invalid onebot.mode: {cfg.onebot.mode!r} (expected 'client' or 'server')", code="invalid_config")

    sec = raw.get("security") or {}
    env_users = os.environ.get("MAAPETIT_QQ_ALLOWED_USERS")
    env_groups = os.environ.get("MAAPETIT_QQ_ALLOWED_GROUPS")
    cfg.security = SecurityConfig(
        allowed_users=_parse_int_list(env_users if env_users is not None else sec.get("allowed_users"), "security.allowed_users"),
        allowed_groups=_parse_int_list(env_groups if env_groups is not None else sec.get("allowed_groups"), "security.allowed_groups"),
        require_at_in_group=bool(sec.get("require_at_in_group", True)),
        notify_users=_parse_int_list(sec.get("notify_users"), "security.notify_users"),
        notify_groups=_parse_int_list(sec.get("notify_groups"), "security.notify_groups"),
    )

    mp = raw.get("maapetit") or {}
    cfg.maapetit = MaaPetitBridgeConfig(
        root=str(os.environ.get("MAAPETIT_ROOT") or mp.get("root") or (str(root) if root else "")).strip(),
        host=str(os.environ.get("MAAPETIT_CLI_HOST") or mp.get("host") or "").strip(),
        instance=str(mp.get("instance") or "").strip(),
        command_timeout_s=max(5.0, float(mp.get("command_timeout_s") or 60.0)),
    )

    wh = raw.get("webhook") or {}
    cfg.webhook = WebhookConfig(
        enabled=bool(wh.get("enabled", True)),
        host=str(wh.get("host") or "127.0.0.1").strip(),
        port=int(wh.get("port") or 18080),
        path=str(wh.get("path") or "/maapetit-hook").strip() or "/maapetit-hook",
        secret=str(wh.get("secret") or ""),
        screenshot_on_finish=bool(wh.get("screenshot_on_finish", False)),
    )

    ag = raw.get("agent") or {}
    default_preamble = AgentConfig().preamble
    provider = str(os.environ.get("MAAPETIT_QQ_AGENT_PROVIDER") or ag.get("provider") or "antigravity").strip().lower()
    default_bin = "codebuddy" if provider in ("workbuddy", "codebuddy") else ("claude" if provider == "claude" else ("codex" if provider == "codex" else "agy"))
    raw_bin = os.environ.get("MAAPETIT_QQ_AGENT_BIN")
    if raw_bin is None:
        raw_bin = ag.get("binary")
    cfg.agent = AgentConfig(
        enabled=bool(ag.get("enabled", True)),
        provider=provider,
        binary=str(raw_bin if raw_bin is not None else default_bin).strip(),
        model=str(ag.get("model") or "").strip(),
        mode=str(ag.get("mode") or "").strip(),
        effort=str(ag.get("effort") if ag.get("effort") is not None else "low").strip(),
        extra_args=[str(x) for x in (ag.get("extra_args") or [])],
        cwd=str(ag.get("cwd") or "").strip(),
        timeout_s=max(10.0, float(ag.get("timeout_s") or 300.0)),
        persist_sessions=bool(ag.get("persist_sessions", True)),
        preamble=str(ag.get("preamble")) if ag.get("preamble") is not None else default_preamble,
    )
    return cfg


def init_qq_config(out_path: str | Path | None = None, *, root: Path | None = None, force: bool = False) -> dict[str, Any]:
    target = Path(out_path).expanduser().resolve() if out_path else default_qq_config_path(root)
    existed = target.is_file()
    if existed and not force:
        return {
            "ok": True,
            "path": str(target),
            "created": False,
            "message": "config already exists (pass --force to overwrite)",
        }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_default_config_toml(), encoding="utf-8")
    return {
        "ok": True,
        "path": str(target),
        "created": True,
        "overwrote": existed,
    }


# ---------------------------------------------------------------------------
# Cross-platform subprocess helpers (Windows-first + macOS/Linux)
# ---------------------------------------------------------------------------


def resolve_executable(binary: str) -> str | None:
    if not binary:
        return None
    candidate = Path(binary).expanduser()
    if candidate.is_file():
        return str(candidate.resolve())
    return shutil.which(binary)


def discover_workbuddy_binary() -> str | None:
    """Locate WorkBuddy / CodeBuddy CLI on macOS, Windows, or PATH."""
    for name in ("codebuddy", "cbc", "workbuddy"):
        found = shutil.which(name)
        if found:
            return found

    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy"),
                Path.home() / "Applications" / "WorkBuddy.app" / "Contents" / "Resources" / "app.asar.unpacked" / "cli" / "bin" / "codebuddy",
            ]
        )
    elif os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        prog_files = Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files")
        for base in (local_app / "Programs" / "WorkBuddy", prog_files / "WorkBuddy"):
            cli_bin = base / "resources" / "app.asar.unpacked" / "cli" / "bin"
            for fname in ("codebuddy.cmd", "codebuddy.exe", "codebuddy"):
                candidates.append(cli_bin / fname)

    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve())
    return None


def discover_antigravity_binary() -> str | None:
    """Locate Antigravity CLI (`agy`) on PATH or standard per-OS install locations."""
    found = shutil.which("agy")
    if found:
        return found

    candidates: list[Path] = []
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates.extend(
            [
                local_app / "agy" / "bin" / "agy.exe",
                local_app / "agy" / "bin" / "agy.cmd",
                Path.home() / ".local" / "bin" / "agy.exe",
            ]
        )
    else:
        candidates.extend(
            [
                Path.home() / ".local" / "bin" / "agy",
                Path("/usr/local/bin/agy"),
            ]
        )

    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve())
    return None


def resolve_agent_executable(provider: str, binary: str) -> str | None:
    norm = (provider or "").strip().lower()
    if binary:
        found = resolve_executable(binary)
        if found:
            return found
    if norm in ("workbuddy", "codebuddy"):
        return discover_workbuddy_binary()
    if norm == "antigravity":
        return discover_antigravity_binary()
    return None


def build_subprocess_argv(binary: str, args: list[str]) -> list[str]:
    """Build an exec argv list safe on both Windows (.cmd/.bat/.exe) and POSIX."""
    resolved = resolve_executable(binary) or binary
    if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/d", "/c", resolved, *args]
    return [resolved, *args]


def _windows_no_window_kwargs() -> dict[str, Any]:
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _base_utf8_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        for key, value in extra.items():
            if value:
                env[key] = value
    return env


# ---------------------------------------------------------------------------
# Pure-stdlib RFC 6455 WebSocket (Client + Server)
# ---------------------------------------------------------------------------


class WebSocketClosed(Exception):
    """Raised when a WebSocket connection closes cleanly or unexpectedly."""


def _mask_bytes(data: bytes, mask: bytes) -> bytes:
    if not data:
        return b""
    out = bytearray(len(data))
    m0, m1, m2, m3 = mask[0], mask[1], mask[2], mask[3]
    for i, b in enumerate(data):
        rem = i & 3
        if rem == 0:
            out[i] = b ^ m0
        elif rem == 1:
            out[i] = b ^ m1
        elif rem == 2:
            out[i] = b ^ m2
        else:
            out[i] = b ^ m3
    return bytes(out)


class _WebSocket:
    """Minimal, RFC 6455-compliant asyncio WebSocket transport (zero dependencies)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, is_client: bool):
        self.reader = reader
        self.writer = writer
        self.is_client = is_client
        self._write_lock = asyncio.Lock()
        self.closed = False

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            raise WebSocketClosed("socket already closed")
        length = len(payload)
        first = 0x80 | (opcode & 0x0F)
        mask_bit = 0x80 if self.is_client else 0x00
        if length < 126:
            header = struct.pack("!BB", first, mask_bit | length)
        elif length < 65536:
            header = struct.pack("!BBH", first, mask_bit | 126, length)
        else:
            header = struct.pack("!BBQ", first, mask_bit | 127, length)

        if self.is_client:
            mask = secrets.token_bytes(4)
            frame = header + mask + _mask_bytes(payload, mask)
        else:
            frame = header + payload

        async with self._write_lock:
            self.writer.write(frame)
            await self.writer.drain()

    async def send_text(self, text: str) -> None:
        await self._send_frame(0x1, text.encode("utf-8"))

    async def send_json(self, payload: dict[str, Any]) -> None:
        await self.send_text(json.dumps(payload, ensure_ascii=False))

    async def send_pong(self, payload: bytes = b"") -> None:
        await self._send_frame(0xA, payload[:125])

    async def close(self, code: int = 1000) -> None:
        if self.closed:
            return
        try:
            await self._send_frame(0x8, struct.pack("!H", code))
        except Exception:
            pass
        self.closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass

    async def _read_single_frame(self) -> tuple[bool, int, bytes]:
        try:
            hdr = await self.reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            self.closed = True
            raise WebSocketClosed(str(exc)) from exc

        b1, b2 = hdr[0], hdr[1]
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            ext = await self.reader.readexactly(2)
            length = struct.unpack("!H", ext)[0]
        elif length == 127:
            ext = await self.reader.readexactly(8)
            length = struct.unpack("!Q", ext)[0]

        mask = await self.reader.readexactly(4) if masked else b""
        payload = await self.reader.readexactly(length) if length else b""
        if masked:
            payload = _mask_bytes(payload, mask)
        return fin, opcode, payload

    async def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            fin, opcode, payload = await self._read_single_frame()
            if opcode == 0x8:  # Close
                await self.close()
                raise WebSocketClosed("peer closed connection")
            if opcode == 0x9:  # Ping
                await self.send_pong(payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")


async def ws_connect(url: str, *, access_token: str = "", timeout: float = 10.0) -> _WebSocket:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("ws", "wss"):
        raise CliError(f"unsupported WebSocket URL scheme: {url!r}", code="invalid_config")
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if access_token and "access_token=" not in path:
        sep = "&" if "?" in path else "?"
        path = f"{path}{sep}access_token={urllib.parse.quote(access_token, safe='')}"

    ssl_ctx = ssl.create_default_context() if parsed.scheme == "wss" else None
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=ssl_ctx),
        timeout=timeout,
    )
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    host_header = f"{host}:{port}" if parsed.port else host
    headers = [
        f"GET {path} HTTP/1.1",
        f"Host: {host_header}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
        "User-Agent: maapetit-qq-bot",
    ]
    if access_token:
        headers.append(f"Authorization: Bearer {access_token}")
    request_blob = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
    writer.write(request_blob)
    await writer.drain()

    raw_resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    lines = raw_resp.decode("iso-8859-1", errors="replace").split("\r\n")
    status_line = lines[0] if lines else ""
    if " 101 " not in status_line:
        writer.close()
        raise ConnectionError(f"WebSocket handshake failed: {status_line!r}")

    resp_headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()

    expected_accept = base64.b64encode(
        hashlib.sha1((key + _WS_MAGIC_GUID).encode("ascii")).digest()
    ).decode("ascii")
    if resp_headers.get("sec-websocket-accept") != expected_accept:
        writer.close()
        raise ConnectionError("WebSocket handshake failed: invalid Sec-WebSocket-Accept")

    return _WebSocket(reader, writer, is_client=True)


async def ws_accept_server_handshake(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    expected_path: str = "/onebot/v11/ws",
    access_token: str = "",
) -> _WebSocket | None:
    try:
        raw_req = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
    except Exception:
        writer.close()
        return None
    lines = raw_req.decode("iso-8859-1", errors="replace").split("\r\n")
    if not lines:
        writer.close()
        return None
    parts = lines[0].split(" ")
    if len(parts) < 2:
        writer.close()
        return None
    target = urllib.parse.urlsplit(parts[1])
    norm_expected = expected_path if expected_path.startswith("/") else f"/{expected_path}"
    if expected_path and target.path != norm_expected:
        writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        return None

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    if access_token:
        auth = headers.get("authorization", "")
        query_tokens = urllib.parse.parse_qs(target.query).get("access_token", [])
        valid = (auth == f"Bearer {access_token}") or (access_token in query_tokens)
        if not valid:
            writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()
            return None

    ws_key = headers.get("sec-websocket-key", "")
    if not ws_key:
        writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()
        return None

    accept = base64.b64encode(
        hashlib.sha1((ws_key + _WS_MAGIC_GUID).encode("ascii")).digest()
    ).decode("ascii")
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    ).encode("ascii")
    writer.write(resp)
    await writer.drain()
    return _WebSocket(reader, writer, is_client=False)


# ---------------------------------------------------------------------------
# OneBot v11 message helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChatTarget:
    kind: str  # "private" or "group"
    target_id: int

    @property
    def session_key(self) -> str:
        return f"{self.kind}:{self.target_id}"


def text_segment(text: str) -> dict[str, Any]:
    return {"type": "text", "data": {"text": text}}


def image_base64_segment(b64_png: str) -> dict[str, Any]:
    clean = b64_png.strip()
    if clean.startswith("base64://"):
        file_val = clean
    else:
        file_val = f"base64://{clean}"
    return {"type": "image", "data": {"file": file_val}}


def clean_markdown_for_qq(text: str) -> str:
    """Strip common Markdown syntax so replies read cleanly in QQ chat bubbles."""
    if not text:
        return ""
    lines: list[str] = []
    for raw_line in text.splitlines():
        if raw_line.strip().startswith("```"):
            continue
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", raw_line)
        line = re.sub(r"\*\*([^\n*]+?)\*\*", r"\1", line)
        line = re.sub(r"__([^\n_]+?)__", r"\1", line)
        line = re.sub(r"`([^`\n]+)`", r"\1", line)
        lines.append(line)
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def build_compact_task_catalog_hint(root: Path) -> str:
    """Read interface.json in-process to pre-inject real task capabilities (saves LLM turns)."""
    try:
        iface = load_project_interface(root)
        items = [t for t in task_catalog(iface).values() if is_task_visible(t)]
    except Exception:
        return ""
    if not items:
        return ""
    lines = ["当前版本真实可用任务速查（直接来自 interface.json，可减少额外查询轮次）："]
    for item in items:
        name = item.get("short_name") or item.get("name") or ""
        label = item.get("label") or ""
        desc = str(item.get("description") or "").replace("\n", " ").strip()
        if len(desc) > 90:
            desc = desc[:90] + "…"
        opts = item.get("option") or item.get("options") or []
        opt_txt = f" [options: {', '.join(str(o) for o in opts[:6])}]" if opts else ""
        lines.append(f"- {name} ({label}): {desc}{opt_txt}")
    return "\n".join(lines)


def split_text_for_qq(text: str, *, max_len: int = _MAX_QQ_TEXT_LEN) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while len(remaining) > max_len:
        cut = remaining.rfind("\n", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def extract_incoming_text(event: dict[str, Any]) -> tuple[str, bool]:
    """Extract normalized text and whether the bot itself was @-mentioned."""
    self_id = str(event.get("self_id") or "")
    mentioned_self = False
    msg = event.get("message")
    if isinstance(msg, list):
        parts: list[str] = []
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            data = seg.get("data") or {}
            if seg_type == "at":
                qq_target = str(data.get("qq") or "")
                if self_id and qq_target == self_id:
                    mentioned_self = True
                elif not self_id and qq_target:
                    mentioned_self = True
            elif seg_type == "text":
                parts.append(str(data.get("text") or ""))
        return "".join(parts).strip(), mentioned_self

    raw = str(event.get("raw_message") or msg or "")
    if self_id and f"[CQ:at,qq={self_id}]" in raw:
        mentioned_self = True
        raw = raw.replace(f"[CQ:at,qq={self_id}]", "")
    elif re.search(r"\[CQ:at,qq=\d+\]", raw) and not self_id:
        mentioned_self = True
        raw = re.sub(r"\[CQ:at,qq=\d+\]", "", raw)
    # Remove any residual CQ codes so text routing stays clean
    raw = re.sub(r"\[CQ:[^\]]+\]", "", raw)
    return raw.strip(), mentioned_self


# ---------------------------------------------------------------------------
# CLI runner & Antigravity (agy) subprocess bridge
# ---------------------------------------------------------------------------


class MaaPetitCliRunner:
    """Async wrapper executing ``python -m maapetit.cli`` with UTF-8 + Windows safety."""

    def __init__(self, cfg: QQBotConfig, *, root: Path | None = None):
        self.cfg = cfg
        self.root = root if root is not None else resolve_root(cfg.maapetit.root or None)

    def _base_env(self) -> dict[str, str]:
        src_dir = str((self.root / "src").resolve())
        existing_py = os.environ.get("PYTHONPATH", "")
        py_path = f"{src_dir}{os.pathsep}{existing_py}" if existing_py else src_dir
        extra = {
            "PYTHONPATH": py_path,
            "MAAPETIT_ROOT": str(self.root),
            "MAAPETIT_CLI_HOST": self.cfg.maapetit.host,
            "MAAPETIT_CLI_WEBHOOK": self.cfg.webhook.url if self.cfg.webhook.enabled else "",
        }
        return _base_utf8_env(extra)

    async def run(self, args: list[str], *, timeout_s: float | None = None) -> tuple[int, dict[str, Any]]:
        full_args = list(args)
        if "--root" not in full_args:
            full_args.extend(["--root", str(self.root)])
        if self.cfg.maapetit.host and "--host" not in full_args:
            full_args.extend(["--host", self.cfg.maapetit.host])
        if self.cfg.maapetit.instance and "--instance" not in full_args and full_args and full_args[0] in ("run", "screenshot", "stop"):
            full_args.extend(["--instance", self.cfg.maapetit.instance])

        src_dir = self.root / "src"
        if src_dir.is_dir():
            # Windows embeddable python (python312._pth) ignores PYTHONPATH; inject src explicitly.
            boot = (
                "import os,sys; "
                "sys.path.insert(0, os.path.join(os.environ['MAAPETIT_ROOT'], 'src')); "
                "from maapetit.cli.main import main; raise SystemExit(main())"
            )
            cmd = [sys.executable, "-u", "-c", boot, *full_args]
        else:
            cmd = [sys.executable, "-u", "-m", "maapetit.cli", *full_args]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.root),
            env=self._base_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_windows_no_window_kwargs(),
        )
        effective_timeout = timeout_s or self.cfg.maapetit.command_timeout_s
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=effective_timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return 1, {"ok": False, "error": f"maapetit-cli timed out after {effective_timeout:.0f}s", "code": "timeout"}

        stdout_text = stdout_b.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
        if not stdout_text:
            return proc.returncode or 1, {
                "ok": False,
                "error": stderr_text or f"maapetit-cli exited with code {proc.returncode} and no output",
                "code": "empty_output",
            }
        try:
            payload = json.loads(stdout_text)
            if isinstance(payload, dict):
                return proc.returncode or 0, payload
        except json.JSONDecodeError:
            # Native C++ libraries (e.g. maafw PluginMgr) may emit log lines on stdout before the JSON payload.
            for raw_line in reversed(stdout_text.splitlines()):
                line = raw_line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    payload = json.loads(line)
                    if isinstance(payload, dict):
                        return proc.returncode or 0, payload
                except json.JSONDecodeError:
                    continue
        return proc.returncode or 0, {
            "ok": (proc.returncode == 0),
            "raw_output": stdout_text,
            **({"stderr": stderr_text} if stderr_text else {}),
        }


def parse_agent_output(stdout_text: str, stderr_text: str = "") -> tuple[str, str | None]:
    """Parse Antigravity / Claude / Codex JSON, NDJSON, or plain-text output."""
    text = stdout_text.strip()
    if not text:
        return stderr_text.strip(), None

    def _extract_from_obj(obj: dict[str, Any]) -> tuple[str | None, str | None]:
        conv_id = (
            obj.get("conversation_id")
            or obj.get("conversationId")
            or obj.get("session_id")
            or obj.get("sessionId")
        )
        conv_str = str(conv_id).strip() if conv_id else None
        for key in ("result", "response", "text", "output", "message", "final_response"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip(), conv_str
            if isinstance(val, dict):
                nested_text, nested_conv = _extract_from_obj(val)
                if nested_text:
                    return nested_text, conv_str or nested_conv
        content = obj.get("content")
        if isinstance(content, list):
            parts = [
                str(item.get("text"))
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            if parts:
                return "\n".join(parts).strip(), conv_str
        return None, conv_str

    # 1. Single JSON object or JSON array (e.g. Antigravity / WorkBuddy --output-format json)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            reply, conv = _extract_from_obj(parsed)
            if reply is not None:
                return reply, conv
            # Never leak raw structured envelope JSON (conversation_id / usage / denied_actions) to QQ!
            if any(k in parsed for k in ("conversation_id", "session_id", "denied_actions", "usage", "status")):
                denied = parsed.get("denied_actions")
                if isinstance(denied, list) and denied:
                    names = ", ".join(
                        str(d.get("display_name") or d.get("action") or "tool")
                        for d in denied
                        if isinstance(d, dict)
                    )
                    return (
                        f"Agent 调用终端命令被权限模式拦截（{names}），未操作游戏。请检查 config/qq-bot.toml 权限配置后重试。",
                        conv,
                    )
                err_msg = parsed.get("error") or parsed.get("message")
                if isinstance(err_msg, str) and err_msg.strip():
                    return err_msg.strip(), conv
                return "", conv
        elif isinstance(parsed, list):
            conv_from_list: str | None = None
            result_reply: str | None = None
            assistant_reply: str | None = None
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                reply_i, conv_i = _extract_from_obj(item)
                if conv_i:
                    conv_from_list = conv_i
                if item.get("type") == "result" and reply_i:
                    result_reply = reply_i
                elif item.get("role") == "assistant" and reply_i:
                    assistant_reply = reply_i
            if result_reply is not None:
                return result_reply, conv_from_list
            if assistant_reply is not None:
                return assistant_reply, conv_from_list
    except json.JSONDecodeError:
        pass

    # 2. NDJSON / stream-json lines
    conv_found: str | None = None
    last_reply: str | None = None
    delta_chunks: list[str] = []
    parsed_any = False
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_any = True
        reply, conv = _extract_from_obj(obj)
        if conv:
            conv_found = conv
        if obj.get("type") in ("delta", "text_delta", "assistant_delta") and isinstance(obj.get("delta"), str):
            delta_chunks.append(obj["delta"])
        elif reply:
            last_reply = reply

    if parsed_any:
        if last_reply:
            return last_reply, conv_found
        if delta_chunks:
            return "".join(delta_chunks).strip(), conv_found

    # 3. Plain text fallback
    return text, conv_found


class AgentBridge:
    """Bridges natural-language QQ chats to Antigravity CLI (``agy -p``) or compatible CLIs."""

    def __init__(self, cfg: QQBotConfig, *, root: Path, sessions_file: Path | None = None):
        self.cfg = cfg
        self.root = root
        self.sessions_file = sessions_file or (Path.home() / ".cache" / "maapetit-cli" / "qq-sessions.json")
        self._sessions: dict[str, str] = self._load_sessions()
        self._locks: dict[str, asyncio.Lock] = {}

    def _load_sessions(self) -> dict[str, str]:
        if not self.cfg.agent.persist_sessions or not self.sessions_file.is_file():
            return {}
        try:
            data = json.loads(self.sessions_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and v}
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_sessions(self) -> None:
        if not self.cfg.agent.persist_sessions:
            return
        try:
            self.sessions_file.parent.mkdir(parents=True, exist_ok=True)
            self.sessions_file.write_text(
                json.dumps(self._sessions, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _provider_session_key(self, session_key: str) -> str:
        return f"{self.cfg.agent.provider}:{session_key}"

    def reset_session(self, session_key: str) -> bool:
        pkey = self._provider_session_key(session_key)
        existed = (pkey in self._sessions) or (session_key in self._sessions)
        self._sessions.pop(pkey, None)
        self._sessions.pop(session_key, None)
        self._save_sessions()
        return existed

    def _build_command(self, resolved_bin: str, prompt: str, conv_id: str | None) -> list[str]:
        ag = self.cfg.agent
        args: list[str] = []
        if ag.provider == "antigravity":
            args.extend(["-p", prompt, "--output-format", "json", "--disable-slash-commands"])
            if conv_id:
                args.extend(["-r", conv_id])
            if ag.model:
                args.extend(["--model", ag.model])
            mode_low = (ag.mode or "").strip().lower()
            if mode_low == "plan":
                args.extend(["--mode", "plan"])
            elif mode_low in ("", "auto", "yolo", "bypass", "bypasspermissions"):
                # Non-interactive QQ bridge needs non-blocking shell tool approval for maapetit-cli.
                args.append("--dangerously-skip-permissions")
            else:
                args.extend(["--mode", ag.mode])
            if ag.effort:
                args.extend(["--effort", ag.effort])
            args.extend(ag.extra_args)
        elif ag.provider in ("workbuddy", "codebuddy"):
            args.extend(["-p", prompt, "--output-format", "json"])
            if conv_id:
                args.extend(["--resume", conv_id])
            if ag.model:
                args.extend(["--model", ag.model])
            perm_mode = ag.mode or "bypassPermissions"
            args.extend(["--permission-mode", perm_mode])
            if perm_mode != "plan":
                args.extend(
                    [
                        "--allowedTools",
                        "Bash(python:*)",
                        "Bash(python3:*)",
                        "Bash(maapetit-cli:*)",
                        "Bash(scripts\\maapetit-cli.cmd:*)",
                        "Read",
                    ]
                )
            if ag.effort:
                args.extend(["--effort", ag.effort])
            args.extend(ag.extra_args)
        elif ag.provider == "claude":
            args.extend(["-p", prompt, "--output-format", "json"])
            if conv_id:
                args.extend(["--resume", conv_id])
            if ag.model:
                args.extend(["--model", ag.model])
            args.extend(ag.extra_args)
        elif ag.provider == "codex":
            args.extend(["exec", prompt, *ag.extra_args])
        else:
            args.extend([*ag.extra_args, prompt])
        if (
            os.name == "nt"
            and ag.provider in ("workbuddy", "codebuddy")
            and not resolved_bin.lower().endswith((".exe", ".cmd", ".bat"))
        ):
            node_bin = shutil.which("node") or "node"
            return [node_bin, resolved_bin, *args]
        return build_subprocess_argv(resolved_bin, args)

    async def ask(self, session_key: str, user_text: str) -> tuple[bool, str]:
        if not self.cfg.agent.enabled:
            return False, "Agent 对话未启用（请检查 config/qq-bot.toml 中的 [agent].enabled）。"

        resolved = resolve_agent_executable(self.cfg.agent.provider, self.cfg.agent.binary)
        if not resolved:
            return (
                False,
                f"未找到 Agent 命令（provider={self.cfg.agent.provider}, binary={self.cfg.agent.binary!r}）。"
                "请先安装并确保其在 PATH 中，或在 config/qq-bot.toml 指定完整路径。",
            )

        lock = self._locks.setdefault(session_key, asyncio.Lock())
        async with lock:
            pkey = self._provider_session_key(session_key)
            conv_id = self._sessions.get(pkey) if self.cfg.agent.persist_sessions else None
            ok, reply, new_conv_id, stale_session = await self._run_turn(resolved, user_text, conv_id)
            if not ok and conv_id and stale_session:
                self._sessions.pop(pkey, None)
                self._save_sessions()
                ok, reply, new_conv_id, _ = await self._run_turn(resolved, user_text, None)
            if new_conv_id and self.cfg.agent.persist_sessions:
                self._sessions[pkey] = new_conv_id
                self._save_sessions()
            return ok, reply

    async def _run_turn(self, resolved: str, user_text: str, conv_id: str | None) -> tuple[bool, str, str | None, bool]:
            prompt = user_text
            if not conv_id and self.cfg.agent.preamble.strip():
                catalog_hint = build_compact_task_catalog_hint(self.root)
                header_parts = [self.cfg.agent.preamble.strip()]
                if catalog_hint:
                    header_parts.append(catalog_hint)
                prompt = "\n\n".join(header_parts) + f"\n\n用户消息：{user_text}"

            cmd = self._build_command(resolved, prompt, conv_id)
            cwd = Path(self.cfg.agent.cwd).expanduser().resolve() if self.cfg.agent.cwd else self.root
            src_dir = str((self.root / "src").resolve())
            existing_py = os.environ.get("PYTHONPATH", "")
            env = _base_utf8_env(
                {
                    "PYTHONPATH": f"{src_dir}{os.pathsep}{existing_py}" if existing_py else src_dir,
                    "MAAPETIT_ROOT": str(self.root),
                    "MAAPETIT_CLI_HOST": self.cfg.maapetit.host,
                    "MAAPETIT_CLI_WEBHOOK": self.cfg.webhook.url if self.cfg.webhook.enabled else "",
                    "MAAPETIT_CLI_DISPATCH_URL": self.cfg.webhook.dispatch_url if self.cfg.webhook.enabled else "",
                    "MAAPETIT_CLI_DISPATCH_TOKEN": self.cfg.webhook.secret if self.cfg.webhook.enabled else "",
                }
            )
            t_start = time.monotonic()
            bin_label = Path(resolved).name
            sys.stderr.write(
                f"[maapetit-qq] invoking {bin_label} "
                f"(provider={self.cfg.agent.provider}, effort={self.cfg.agent.effort or 'default'}, "
                f"resume={'yes' if conv_id else 'no'})...\n"
            )
            sys.stderr.flush()
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **_windows_no_window_kwargs(),
            )

            stdout_buf: list[bytes] = []
            stderr_buf: list[bytes] = []
            auth_detected = asyncio.Event()

            async def _drain(stream: asyncio.StreamReader | None, bucket: list[bytes]) -> None:
                if stream is None:
                    return
                while True:
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    bucket.append(chunk)
                    lower = chunk.decode("utf-8", errors="ignore").lower()
                    if any(marker in lower for marker in _AUTH_PROMPT_MARKERS):
                        auth_detected.set()

            t_out = asyncio.create_task(_drain(proc.stdout, stdout_buf))
            t_err = asyncio.create_task(_drain(proc.stderr, stderr_buf))
            t_wait = asyncio.create_task(proc.wait())
            t_auth = asyncio.create_task(auth_detected.wait())

            try:
                done, pending = await asyncio.wait(
                    {t_wait, t_auth},
                    timeout=self.cfg.agent.timeout_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if auth_detected.is_set() and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                    await asyncio.gather(t_out, t_err, return_exceptions=True)
                    return (
                        False,
                        f"Agent (`{bin_label}`) 尚未完成登录认证，请先在本机终端运行 `{bin_label}` 完成登录后再试。",
                        None,
                        False,
                    )
                if not done:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:
                        pass
                    await asyncio.gather(t_out, t_err, return_exceptions=True)
                    return False, f"Agent 调用超时（>{self.cfg.agent.timeout_s:.0f}s），请重试或发 /重置 清空上下文。", None, False
                await asyncio.gather(t_out, t_err, return_exceptions=True)
            finally:
                for task in (t_out, t_err, t_wait, t_auth):
                    if not task.done():
                        task.cancel()

            stdout_text = b"".join(stdout_buf).decode("utf-8", errors="replace")
            stderr_text = b"".join(stderr_buf).decode("utf-8", errors="replace")
            combined_lower = (stdout_text + "\n" + stderr_text).lower()
            if any(marker in combined_lower for marker in _AUTH_PROMPT_MARKERS):
                return (
                    False,
                    f"Agent (`{bin_label}`) 尚未完成登录认证，请先在本机终端运行 `{bin_label}` 完成登录后再试。",
                    None,
                    False,
                )

            reply, new_conv_id = parse_agent_output(stdout_text, stderr_text)
            elapsed = time.monotonic() - t_start
            sys.stderr.write(f"[maapetit-qq] {bin_label} finished in {elapsed:.1f}s (code={proc.returncode})\n")
            sys.stderr.flush()
            if proc.returncode != 0:
                stale = bool(
                    conv_id
                    and any(
                        m in combined_lower
                        for m in ("not found", "no conversation", "invalid session", "unknown session")
                    )
                )
                detail = reply or stderr_text.strip() or f"exit code {proc.returncode}"
                return False, f"Agent 执行失败（code={proc.returncode}）：\n{detail[:1500]}", None, stale
            return True, clean_markdown_for_qq(reply) or "（Agent 返回空内容）", new_conv_id, False


# ---------------------------------------------------------------------------
# QQ Bot Router (Security + Slash Commands + Antigravity + Webhook Format)
# ---------------------------------------------------------------------------


def format_webhook_notification(payload: dict[str, Any]) -> str:
    status = str(payload.get("status") or ("completed" if payload.get("ok") else "failed"))
    icon = {
        "completed": "✅",
        "failed": "❌",
        "cancelled": "⏹️",
        "timed_out": "⏱️",
    }.get(status, "ℹ️")
    event = str(payload.get("event") or "maapetit.job.finished")
    lines = [f"{icon} MaaPetit 任务通知 ({status})"]
    if payload.get("job"):
        lines.append(f"任务 ID: {payload['job']}")
    if payload.get("summary"):
        lines.append(f"摘要: {payload['summary']}")
    else:
        done = payload.get("tasks_completed")
        total = payload.get("tasks_total")
        elapsed = payload.get("elapsed_s")
        if done is not None and total is not None:
            lines.append(f"进度: {done}/{total} | 耗时: {elapsed}s")
    if payload.get("error"):
        lines.append(f"错误: {payload['error']}")
    if event and event not in ("maapetit.job.finished", "maapetit.run.finished"):
        lines.append(f"事件: {event}")
    return "\n".join(lines)


class QQBotRouter:
    """Routes OneBot v11 message events to fast CLI commands or Antigravity."""

    def __init__(
        self,
        cfg: QQBotConfig,
        *,
        cli_runner: MaaPetitCliRunner | None = None,
        agent_bridge: AgentBridge | None = None,
        root: Path | None = None,
    ):
        self.cfg = cfg
        self.root = root if root is not None else resolve_root(cfg.maapetit.root or None)
        self.cli = cli_runner or MaaPetitCliRunner(cfg, root=self.root)
        self.agent = agent_bridge or AgentBridge(cfg, root=self.root)
        # Remember who launched a detached job so --webhook replies back to the right chat
        self.job_origins: dict[str, ChatTarget] = {}

    def is_authorized(self, event: dict[str, Any]) -> tuple[bool, ChatTarget | None, str]:
        if event.get("post_type") != "message":
            return False, None, ""
        msg_type = str(event.get("message_type") or "")
        try:
            user_id = int(event.get("user_id") or 0)
        except (TypeError, ValueError):
            return False, None, ""
        if not self.cfg.security.allowed_users or user_id not in self.cfg.security.allowed_users:
            return False, None, ""

        text, mentioned = extract_incoming_text(event)
        if not text:
            return False, None, ""

        if msg_type == "private":
            return True, ChatTarget("private", user_id), text

        if msg_type == "group":
            try:
                group_id = int(event.get("group_id") or 0)
            except (TypeError, ValueError):
                return False, None, ""
            if group_id not in self.cfg.security.allowed_groups:
                return False, None, ""
            has_prefix = text.startswith("/maa ") or text == "/maa"
            if self.cfg.security.require_at_in_group and not (mentioned or has_prefix):
                return False, None, ""
            if has_prefix:
                text = text[4:].strip()
            if not text:
                return False, None, ""
            return True, ChatTarget("group", group_id), text

        return False, None, ""

    def _help_text(self) -> str:
        agent_line = (
            f"已启用 ({self.cfg.agent.provider}: {self.cfg.agent.binary})"
            if self.cfg.agent.enabled
            else "未启用"
        )
        return "\n".join(
            [
                "🤖 MaaPetit QQ 助手（Windows / macOS 通用）",
                "━━ 快捷指令（直调 CLI，0 延迟）━━",
                "/自检 (/doctor) — 环境/窗口/宿主健康检查",
                "/验证 (/verify) — 一键跑 MaaPetit CLI 契约验证",
                "/任务 (/tasks) — 查看可用任务列表",
                "/预设 (/presets) — 查看内置预设",
                "/窗口 (/windows) — 扫描可连接游戏窗口",
                "/预检 <任务...> — 仅校验参数与编译计划（不操作游戏）",
                "/日常 — 后台运行 DailyClaims 预设",
                "/钓鱼 [分钟] — 后台海岸钓鱼（默认 20 分钟）",
                "/运行 <参数...> — 后台运行自定义 CLI 参数",
                "/状态 (/status) — 查看运行中与最近任务",
                "/日志 <job_id> — 查看任务最近事件日志",
                "/停止 [job_id] — 优雅停止指定任务或全部任务",
                "/截图 (/screenshot) — 截取当前游戏画面并回传",
                "/渔获 [天数] — 查询最近 N 天渔获统计",
                "/cli <原始参数...> — 透传执行任意 maapetit-cli 命令",
                "━━ AI 自然语言编排（Antigravity / WorkBuddy）━━",
                f"当前 Agent: {agent_line}",
                "/agent [antigravity|workbuddy] — 查看或实时切换 Agent 引擎",
                "直接发自然语言（或 /ai <需求>）即可编排与排查；发 /重置 清空上下文。",
            ]
        )

    async def handle_text(self, target: ChatTarget, text: str) -> list[dict[str, Any]]:
        cleaned = text.strip()
        if not cleaned:
            return []

        parts = cleaned.split(None, 1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if head in ("/help", "/帮助", "帮助"):
            return [text_segment(self._help_text())]

        if head in ("/reset", "/重置"):
            existed = self.agent.reset_session(target.session_key)
            return [text_segment("已重置当前会话的 Agent 上下文。" if existed else "当前没有待清空的会话上下文。")]

        if head in ("/agent", "/切换"):
            return await self._cmd_agent(target, rest)

        if head in ("/doctor", "/自检"):
            return await self._cmd_doctor()

        if head in ("/verify", "/验证"):
            return await self._cmd_verify()

        if head in ("/tasks", "/任务"):
            return await self._cmd_tasks()

        if head in ("/presets", "/预设"):
            return await self._cmd_presets()

        if head in ("/windows", "/窗口"):
            return await self._cmd_windows()

        if head in ("/status", "/状态"):
            return await self._cmd_status()

        if head in ("/logs", "/日志"):
            return await self._cmd_logs(rest)

        if head in ("/stop", "/停止"):
            return await self._cmd_stop(rest)

        if head in ("/screenshot", "/截图"):
            return await self._cmd_screenshot()

        if head in ("/stats", "/渔获"):
            return await self._cmd_stats(rest)

        if head in ("/check", "/预检"):
            return await self._cmd_check(rest)

        if head in ("/daily", "/日常"):
            return await self._cmd_launch_detached(target, ["run", "--preset", "DailyClaims", "--detach"])

        if head in ("/fish", "/钓鱼"):
            return await self._cmd_fish(target, rest)

        if head in ("/run", "/运行"):
            return await self._cmd_run_custom(target, rest)

        if head == "/cli":
            return await self._cmd_raw_cli(rest)

        if head == "/ai":
            if not rest:
                return [text_segment("用法：/ai <你的需求>，例如：/ai 帮我检查海岸钓鱼参数并做一次预检")]
            ok, reply = await self.agent.ask(target.session_key, rest)
            return [text_segment(reply if ok else f"⚠️ {reply}")]

        if cleaned.startswith("/"):
            return [text_segment(f"未知指令：{head}\n发 /帮助 查看支持的指令，或直接发自然语言交由 Antigravity 处理。")]

        # Natural language -> Antigravity
        ok, reply = await self.agent.ask(target.session_key, cleaned)
        return [text_segment(reply if ok else f"⚠️ {reply}")]

    async def _cmd_agent(self, target: ChatTarget, rest: str) -> list[dict[str, Any]]:
        tokens = rest.strip().split(None, 1)
        choice = tokens[0].lower() if tokens else ""
        followup_prompt = tokens[1].strip() if len(tokens) > 1 else ""
        if not choice or choice == "status":
            resolved = resolve_agent_executable(self.cfg.agent.provider, self.cfg.agent.binary)
            wb_bin = discover_workbuddy_binary()
            agy_bin = (
                resolved
                if self.cfg.agent.provider == "antigravity" and resolved
                else discover_antigravity_binary()
            )
            return [
                text_segment(
                    "\n".join(
                        [
                            f"🤖 当前 Agent: {self.cfg.agent.provider} ({resolved or '未找到'})",
                            f"模型: {self.cfg.agent.model or '默认'} | 推理档位: {self.cfg.agent.effort or '默认'}",
                            f"可用引擎: antigravity({'✅' if agy_bin else '❌'}) / workbuddy({'✅' if wb_bin else '❌'})",
                            "用法: /agent workbuddy 或 /agent workbuddy <直接跟一句话指令>",
                        ]
                    )
                )
            ]
        aliases = {
            "agy": "antigravity",
            "antigravity": "antigravity",
            "wb": "workbuddy",
            "work-buddy": "workbuddy",
            "workbuddy": "workbuddy",
            "codebuddy": "workbuddy",
            "cbc": "workbuddy",
            "claude": "claude",
            "codex": "codex",
        }
        provider = aliases.get(choice)
        if not provider:
            return [text_segment("支持的引擎: antigravity / workbuddy / claude / codex")]
        default_bin = {
            "antigravity": "agy",
            "workbuddy": "",
            "claude": "claude",
            "codex": "codex",
        }[provider]
        resolved = resolve_agent_executable(provider, default_bin)
        if not resolved:
            return [text_segment(f"❌ 切换失败：本机未找到 {provider} 可执行程序。")]
        self.cfg.agent.provider = provider
        self.cfg.agent.binary = resolved if provider == "workbuddy" else default_bin
        self.cfg.agent.model = ""
        if followup_prompt:
            ok, reply = await self.agent.ask(target.session_key, followup_prompt)
            prefix = f"[已切换至 {provider}]\n"
            return [text_segment((prefix + reply) if ok else f"⚠️ {reply}")]
        self.agent.reset_session(target.session_key)
        return [text_segment(f"✅ 已切换当前 Agent 为 {provider}（并已重置该引擎会话）。\n路径: {resolved}")]

    async def _cmd_doctor(self) -> list[dict[str, Any]]:
        _, data = await self.cli.run(["doctor"])
        if data.get("error") and not data.get("interface"):
            return [text_segment(f"❌ 自检异常：{data.get('error')}")]
        plat = data.get("platform")
        plat_str = (
            f"{plat.get('system', '')} {plat.get('arch', '')} (Py {plat.get('python', '')})".strip()
            if isinstance(plat, dict)
            else str(plat or sys.platform)
        )
        iface = data.get("interface") if isinstance(data.get("interface"), dict) else {}
        maafw = data.get("maafw") if isinstance(data.get("maafw"), dict) else {}
        host_info = data.get("host") if isinstance(data.get("host"), dict) else None
        ready = bool(data.get("ready") or data.get("ok"))
        maafw_err = maafw.get("error")
        maafw_line = "✅ 可用" if maafw.get("available") else ("❌ 不可用" + (f" ({maafw_err})" if maafw_err else ""))
        lines = [
            f"🩺 MaaPetit 自检（{'✅ 就绪' if ready else '⚠️ 未就绪'}）",
            f"平台: {plat_str}",
            f"根目录: {data.get('root') or self.root}",
            f"interface.json: {'✅' if iface.get('found') else '❌'} ({iface.get('version') or '-'})",
            f"maafw: {maafw_line}",
        ]
        if host_info:
            lines.append(
                f"Host ({host_info.get('url', self.cfg.maapetit.host)}): "
                f"{'✅ 在线' if host_info.get('reachable') else '❌ 不可达'}"
            )
        windows = data.get("windows")
        if isinstance(windows, list):
            lines.append(f"检测到游戏窗口: {len(windows)} 个")
        return [text_segment("\n".join(lines))]

    async def _cmd_verify(self) -> list[dict[str, Any]]:
        checks: list[tuple[str, list[str]]] = [
            ("version", ["version"]),
            ("tasks list", ["tasks", "list"]),
            ("presets list", ["presets", "list"]),
            ("run --check", ["run", "claim_mail", "--opt", "Mail_DeleteRead=keep", "--check"]),
            ("install doctor", ["install", "doctor", "--global"]),
        ]
        lines = ["🧪 MaaPetit CLI 契约验证结果："]
        passed = 0
        for label, args in checks:
            code, data = await self.cli.run(args)
            ok = (code == 0) and bool(data.get("ok"))
            if ok:
                passed += 1
            extra = ""
            if label == "version" and data.get("interface_version"):
                extra = f" (v{data.get('version')} / iface {data['interface_version']})"
            elif label == "tasks list" and isinstance(data.get("tasks"), list):
                extra = f" ({len(data['tasks'])} tasks)"
            elif label == "presets list" and isinstance(data.get("presets"), list):
                extra = f" ({len(data['presets'])} presets)"
            elif label == "run --check" and data.get("plan_sha256"):
                extra = f" (sha256={str(data['plan_sha256'])[:12]})"
            elif not ok:
                extra = f" — {data.get('error') or data.get('code') or 'failed'}"
            lines.append(f"{'✅' if ok else '❌'} {label}{extra}")

        _, doc = await self.cli.run(["doctor"])
        doc_ready = bool(doc.get("ready") or doc.get("ok"))
        if doc_ready:
            lines.append("✅ doctor (运行环境就绪)")
        else:
            reason = (doc.get("maafw") or {}).get("error") or doc.get("error") or "未配置 maafw / --host"
            lines.append(f"⚠️ doctor (仅离线契约可用：{reason})")

        agy_bin = resolve_agent_executable(self.cfg.agent.provider, self.cfg.agent.binary)
        wb_bin = discover_workbuddy_binary()
        lines.append(f"{'✅' if agy_bin else '⚠️'} 当前 Agent ({self.cfg.agent.provider}): {agy_bin or '未找到'}")
        if self.cfg.agent.provider != "workbuddy" and wb_bin:
            lines.append(f"✅ WorkBuddy 已就绪（发 /agent workbuddy 可切换）")
        lines.append(f"总计: {passed}/{len(checks)} 项 CLI 契约通过")
        return [text_segment("\n".join(lines))]

    async def _cmd_tasks(self) -> list[dict[str, Any]]:
        _, data = await self.cli.run(["tasks", "list"])
        if not data.get("ok"):
            return [text_segment(f"❌ 获取任务失败：{data.get('error')}")]
        tasks = data.get("tasks") or []
        lines = [f"📋 可用任务（共 {len(tasks)} 项）："]
        for item in tasks[:30]:
            name = item.get("name")
            label = item.get("label") or ""
            raw_group = item.get("group")
            group = ",".join(str(g) for g in raw_group) if isinstance(raw_group, list) else str(raw_group or "")
            suffix = f" [{group}]" if group else ""
            lines.append(f"- {name}{f' ({label})' if label and label != name else ''}{suffix}")
        if len(tasks) > 30:
            lines.append(f"... 另有 {len(tasks) - 30} 项")
        return [text_segment("\n".join(lines))]

    async def _cmd_presets(self) -> list[dict[str, Any]]:
        _, data = await self.cli.run(["presets", "list"])
        if not data.get("ok"):
            return [text_segment(f"❌ 获取预设失败：{data.get('error')}")]
        presets = data.get("presets") or []
        lines = [f"📦 内置预设（共 {len(presets)} 项）："]
        for item in presets[:20]:
            lines.append(f"- {item.get('name')}: {item.get('label') or item.get('description') or ''}")
        return [text_segment("\n".join(lines))]

    async def _cmd_windows(self) -> list[dict[str, Any]]:
        _, data = await self.cli.run(["windows"])
        if not data.get("ok"):
            return [text_segment(f"❌ 扫描窗口失败：{data.get('error')}")]
        windows = data.get("windows") or []
        if not windows:
            return [text_segment("未检测到可连接的游戏窗口。")]
        lines = [f"🪟 检测到 {len(windows)} 个窗口："]
        for win in windows[:10]:
            hwnd = win.get("hwnd") or win.get("handle") or win.get("display_no")
            title = win.get("window_name") or win.get("title") or ""
            cls = win.get("class_name") or ""
            lines.append(f"- {hwnd}: {title} ({cls})")
        return [text_segment("\n".join(lines))]

    async def _cmd_status(self) -> list[dict[str, Any]]:
        _, data = await self.cli.run(["job", "list", "--limit", "5"])
        if not data.get("ok"):
            return [text_segment(f"❌ 查询状态失败：{data.get('error')}")]
        jobs = data.get("jobs") or []
        if not jobs:
            return [text_segment("当前暂无 CLI 任务记录。")]
        lines = ["📊 最近任务状态："]
        for job in jobs:
            status = job.get("status")
            icon = "🟢" if status == "running" else ("✅" if status == "completed" else "⚪")
            tasks = ",".join(job.get("tasks") or [])
            idle = job.get("idle_s")
            idle_txt = f" | idle={idle}s" if status == "running" and idle is not None else ""
            lines.append(f"{icon} {job.get('id')} [{status}] {tasks}{idle_txt}")
        return [text_segment("\n".join(lines))]

    async def _cmd_logs(self, rest: str) -> list[dict[str, Any]]:
        if not rest:
            return [text_segment("用法：/日志 <job_id>")]
        job_id = rest.split()[0]
        _, data = await self.cli.run(["job", "logs", job_id, "--stream", "events", "--tail", "15"])
        if not data.get("ok"):
            return [text_segment(f"❌ 读取日志失败：{data.get('error')}")]
        entries = data.get("events") or data.get("lines") or []
        if not entries:
            return [text_segment(f"任务 {job_id} 暂无事件日志。")]
        formatted = [
            json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else str(item)
            for item in entries[-15:]
        ]
        return [text_segment(f"📜 任务 {job_id} 最近事件：\n" + "\n".join(formatted))]

    async def _cmd_stop(self, rest: str) -> list[dict[str, Any]]:
        args = ["job", "cancel", rest.split()[0]] if rest else ["stop"]
        _, data = await self.cli.run(args)
        if not data.get("ok"):
            return [text_segment(f"❌ 停止失败：{data.get('error')}")]
        return [text_segment(f"⏹️ 已发送停止信号：{json.dumps(data, ensure_ascii=False)[:600]}")]

    async def _cmd_screenshot(self) -> list[dict[str, Any]]:
        _, data = await self.cli.run(["screenshot", "--base64"])
        if not data.get("ok") or not data.get("base64"):
            return [text_segment(f"❌ 截图失败：{data.get('error') or '未返回图片数据'}")]
        meta = f"📸 截图成功 ({data.get('width', '?')}x{data.get('height', '?')}, {data.get('bytes', 0)} bytes)"
        return [text_segment(meta), image_base64_segment(str(data["base64"]))]

    async def _cmd_stats(self, rest: str) -> list[dict[str, Any]]:
        days = "1"
        if rest:
            token = rest.split()[0]
            if not token.isdigit():
                return [text_segment("用法：/渔获 [天数]，例如：/渔获 7")]
            days = token
        _, data = await self.cli.run(["stats", "fishing", "--days", days])
        if not data.get("ok"):
            return [text_segment(f"❌ 查询渔获失败：{data.get('error')}")]
        return [text_segment(f"🎣 最近 {days} 天渔获统计：\n{json.dumps(data, ensure_ascii=False, indent=2)[:2500]}")]

    async def _cmd_check(self, rest: str) -> list[dict[str, Any]]:
        if not rest:
            return [text_segment("用法：/预检 <任务或参数>，例如：/预检 claim_mail --opt Mail_DeleteRead=keep")]
        try:
            tokens = shlex.split(rest)
        except ValueError as exc:
            return [text_segment(f"❌ 参数解析失败：{exc}")]
        if "--check" not in tokens:
            tokens.append("--check")
        _, data = await self.cli.run(["run", *tokens])
        if not data.get("ok"):
            return [text_segment(f"❌ 预检未通过：{data.get('error')}")]
        return [
            text_segment(
                "\n".join(
                    [
                        "✅ 预检通过（未操作游戏）",
                        f"plan_sha256: {data.get('plan_sha256')}",
                        f"任务数: {data.get('tasks_total')}",
                        f"任务列表: {', '.join(t.get('name', '?') for t in (data.get('tasks') or []))}",
                    ]
                )
            )
        ]

    async def _cmd_fish(self, target: ChatTarget, rest: str) -> list[dict[str, Any]]:
        minutes = 20
        check_only = False
        for token in rest.split():
            if token in ("--check", "预检"):
                check_only = True
            elif token.isdigit():
                minutes = max(1, int(token))
        args = [
            "run",
            "fishing_coastal",
            "--opt",
            "CoastalFishing_CustomStop=true",
            "--opt",
            f"CoastalFishing_CustomStopLimits.max_duration_minutes={minutes}",
        ]
        if check_only:
            args.append("--check")
            _, data = await self.cli.run(args)
            if not data.get("ok"):
                return [text_segment(f"❌ 钓鱼预检失败：{data.get('error')}")]
            return [text_segment(f"✅ 海岸钓鱼 {minutes} 分钟预检通过 (plan_sha256={data.get('plan_sha256')})")]
        args.append("--detach")
        return await self._cmd_launch_detached(target, args)

    async def _cmd_run_custom(self, target: ChatTarget, rest: str) -> list[dict[str, Any]]:
        if not rest:
            return [text_segment("用法：/运行 <任务及参数>，例如：/运行 claim_mail claim_events")]
        try:
            tokens = shlex.split(rest)
        except ValueError as exc:
            return [text_segment(f"❌ 参数解析失败：{exc}")]
        if "--check" in tokens:
            return await self._cmd_check(rest)
        if "--detach" not in tokens:
            tokens.append("--detach")
        return await self._cmd_launch_detached(target, ["run", *tokens])

    async def _cmd_launch_detached(self, target: ChatTarget, args: list[str]) -> list[dict[str, Any]]:
        cmd_args = list(args)
        if self.cfg.webhook.enabled and "--webhook" not in cmd_args:
            cmd_args.extend(["--webhook", self.cfg.webhook.url])
        _, data = await self.cli.run(cmd_args)
        if not data.get("ok"):
            return [text_segment(f"❌ 启动任务失败：{data.get('error')}")]
        job_id = str(data.get("job") or data.get("job_id") or data.get("id") or "")
        if job_id:
            self.job_origins[job_id] = target
        return [
            text_segment(
                "\n".join(
                    [
                        "🚀 已后台启动任务",
                        f"任务 ID: {job_id or '-'}",
                        f"任务数: {data.get('tasks_total', '-')}",
                        "发 /状态 查询进度，发 /停止 随时优雅停止；完成后将自动回推通知。",
                    ]
                )
            )
        ]

    async def _cmd_raw_cli(self, rest: str) -> list[dict[str, Any]]:
        if not rest:
            return [text_segment("用法：/cli <maapetit-cli 参数>，例如：/cli tasks describe fishing_coastal")]
        try:
            tokens = shlex.split(rest)
        except ValueError as exc:
            return [text_segment(f"❌ 参数解析失败：{exc}")]
        if tokens and tokens[0] == "qq":
            return [text_segment("❌ 禁止在 /cli 中递归调用 qq 子命令。")]
        _, data = await self.cli.run(tokens)
        pretty = json.dumps(data, ensure_ascii=False, indent=2)
        return [text_segment(pretty[:3000] + ("\n...（已截断）" if len(pretty) > 3000 else ""))]


# ---------------------------------------------------------------------------
# Async HTTP Webhook Receiver (stdlib asyncio.start_server)
# ---------------------------------------------------------------------------


WebhookCallback = Callable[[dict[str, Any]], Awaitable[None]]
DispatchCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class WebhookServer:
    """Pure-stdlib async HTTP server receiving ``maapetit-cli --webhook`` POSTs and worker dispatch requests."""

    def __init__(
        self,
        cfg: WebhookConfig,
        on_payload: WebhookCallback,
        *,
        on_dispatch: DispatchCallback | None = None,
    ):
        self.cfg = cfg
        self.on_payload = on_payload
        self.on_dispatch = on_dispatch
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, self.cfg.host, self.cfg.port)

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.cfg.port

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _write_json(self, writer: asyncio.StreamWriter, status: int, reason: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        resp = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(resp)
        await writer.drain()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            lines = raw_head.decode("iso-8859-1", errors="replace").split("\r\n")
            req_parts = lines[0].split(" ")
            if len(req_parts) < 2:
                await self._write_json(writer, 400, "Bad Request", {"ok": False, "error": "malformed request"})
                return
            method = req_parts[0].upper()
            req_path = urllib.parse.urlsplit(req_parts[1]).path
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if method == "GET" and req_path == "/health":
                await self._write_json(writer, 200, "OK", {"ok": True, "service": "maapetit-qq-bot"})
                return

            norm_path = self.cfg.path if self.cfg.path.startswith("/") else f"/{self.cfg.path}"
            is_webhook = method == "POST" and req_path == norm_path
            is_dispatch = method == "POST" and req_path == "/maapetit-dispatch" and self.on_dispatch is not None
            if not is_webhook and not is_dispatch:
                await self._write_json(writer, 404, "Not Found", {"ok": False, "error": "not found"})
                return

            if self.cfg.secret and headers.get("x-maapetit-token", "") != self.cfg.secret:
                await self._write_json(writer, 401, "Unauthorized", {"ok": False, "error": "invalid token"})
                return

            content_len = int(headers.get("content-length") or "0")
            body = await asyncio.wait_for(reader.readexactly(content_len), timeout=10.0) if content_len > 0 else b"{}"
            payload = json.loads(body.decode("utf-8", errors="replace"))
            if not isinstance(payload, dict):
                await self._write_json(writer, 400, "Bad Request", {"ok": False, "error": "JSON object required"})
                return

            if is_dispatch:
                assert self.on_dispatch is not None
                result = await self.on_dispatch(payload)
                status = 200 if result.get("ok") else 400
                reason = "OK" if status == 200 else "Bad Request"
                await self._write_json(writer, status, reason, result)
                return

            await self.on_payload(payload)
            await self._write_json(writer, 200, "OK", {"ok": True})
        except Exception as exc:
            try:
                await self._write_json(writer, 500, "Internal Server Error", {"ok": False, "error": str(exc)})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Full OneBot v11 Runtime Daemon
# ---------------------------------------------------------------------------


class QQBotService:
    """Runs OneBot v11 WebSocket transport + Webhook HTTP server together."""

    def __init__(self, cfg: QQBotConfig, *, root: Path | None = None):
        self.cfg = cfg
        self.root = root if root is not None else resolve_root(cfg.maapetit.root or None)
        self.router = QQBotRouter(cfg, root=self.root)
        self._active_ws: _WebSocket | None = None
        self._pending_echo: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._webhook_server: WebhookServer | None = None
        self._ws_server: asyncio.AbstractServer | None = None
        self._stop_event = asyncio.Event()

    def _log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        sys.stderr.write(f"[maapetit-qq {stamp}] {msg}\n")
        sys.stderr.flush()

    async def call_api(self, action: str, params: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        ws = self._active_ws
        if ws is None or ws.closed:
            raise ConnectionError("OneBot WebSocket is not connected")
        echo = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_echo[echo] = fut
        try:
            await ws.send_json({"action": action, "params": params, "echo": echo})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_echo.pop(echo, None)

    async def send_reply(self, target: ChatTarget, segments: list[dict[str, Any]]) -> None:
        if not segments:
            return
        # Split oversized text segments while preserving image segments
        batches: list[list[dict[str, Any]]] = [[]]
        for seg in segments:
            if seg.get("type") == "text":
                text_chunks = split_text_for_qq(str((seg.get("data") or {}).get("text") or ""))
                for idx, chunk in enumerate(text_chunks):
                    if idx > 0:
                        batches.append([])
                    batches[-1].append(text_segment(chunk))
            else:
                batches[-1].append(seg)

        action = "send_private_msg" if target.kind == "private" else "send_group_msg"
        id_key = "user_id" if target.kind == "private" else "group_id"
        for batch in batches:
            if not batch:
                continue
            await self.call_api(action, {id_key: target.target_id, "message": batch})

    async def _on_webhook_payload(self, payload: dict[str, Any]) -> None:
        text = format_webhook_notification(payload)
        segments: list[dict[str, Any]] = [text_segment(text)]
        if self.cfg.webhook.screenshot_on_finish:
            _, shot = await self.router.cli.run(["screenshot", "--base64"])
            if shot.get("ok") and shot.get("base64"):
                segments.append(image_base64_segment(str(shot["base64"])))

        recipients: list[ChatTarget] = []
        job_id = str(payload.get("job") or "")
        origin = self.router.job_origins.pop(job_id, None) if job_id else None
        if origin is not None:
            recipients.append(origin)
        for uid in self.cfg.security.notify_users:
            t = ChatTarget("private", uid)
            if t not in recipients:
                recipients.append(t)
        for gid in self.cfg.security.notify_groups:
            t = ChatTarget("group", gid)
            if t not in recipients:
                recipients.append(t)
        if not recipients and self.cfg.security.allowed_users:
            recipients.append(ChatTarget("private", self.cfg.security.allowed_users[0]))

        for target in recipients:
            try:
                await self.send_reply(target, segments)
            except Exception as exc:
                self._log(f"failed to push webhook notification to {target.session_key}: {exc}")

    async def _handle_event(self, event: dict[str, Any]) -> None:
        echo = event.get("echo")
        if echo is not None and str(echo) in self._pending_echo:
            fut = self._pending_echo[str(echo)]
            if not fut.done():
                fut.set_result(event)
            return

        allowed, target, text = self.router.is_authorized(event)
        if not allowed or target is None:
            return
        self._log(f"recv [{target.session_key}] {text[:120]}")
        low_text = text.lower()
        is_agent_inline = (low_text.startswith("/agent ") or low_text.startswith("/切换 ")) and len(text.split(None, 2)) >= 3
        is_nl = (not text.startswith("/")) or low_text.startswith("/ai ") or is_agent_inline
        ack_task: asyncio.Task[Any] | None = None
        if is_nl and self.cfg.agent.enabled:
            async def _delayed_ack() -> None:
                await asyncio.sleep(4.0)
                try:
                    label = "WorkBuddy" if self.cfg.agent.provider in ("workbuddy", "codebuddy") else self.cfg.agent.provider
                    await self.send_reply(target, [text_segment(f"⏳ 收到，{label} 正在解析需求并校验 MaaPetit CLI 能力，请稍候…")])
                except Exception:
                    pass
            ack_task = asyncio.create_task(_delayed_ack())
        try:
            segments = await self.router.handle_text(target, text)
            if ack_task is not None and not ack_task.done():
                ack_task.cancel()
            await self.send_reply(target, segments)
        except Exception as exc:
            if ack_task is not None and not ack_task.done():
                ack_task.cancel()
            self._log(f"error handling message [{target.session_key}]: {exc}")
            try:
                await self.send_reply(target, [text_segment(f"❌ 处理消息时出错：{exc}")])
            except Exception:
                pass

    async def _pump_ws(self, ws: _WebSocket) -> None:
        self._active_ws = ws
        tasks: set[asyncio.Task[Any]] = set()
        try:
            while not self._stop_event.is_set():
                raw = await ws.recv_text()
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                task = asyncio.create_task(self._handle_event(event))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        except WebSocketClosed:
            pass
        finally:
            if self._active_ws is ws:
                self._active_ws = None
            for fut in list(self._pending_echo.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("OneBot WebSocket disconnected"))
            self._pending_echo.clear()
            await ws.close()

    async def _run_client_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._log(f"connecting to OneBot v11 WS: {self.cfg.onebot.url}")
                ws = await ws_connect(self.cfg.onebot.url, access_token=self.cfg.onebot.access_token)
                self._log("connected to OneBot v11 WS")
                await self._pump_ws(ws)
                self._log("OneBot v11 WS disconnected")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log(f"OneBot connection error: {exc}")
            if not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.onebot.reconnect_delay_s)
                except asyncio.TimeoutError:
                    pass

    async def _run_server_loop(self) -> None:
        async def _on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            ws = await ws_accept_server_handshake(
                reader,
                writer,
                expected_path=self.cfg.onebot.listen_path,
                access_token=self.cfg.onebot.access_token,
            )
            if ws is None:
                return
            self._log("accepted OneBot v11 reverse WS connection")
            await self._pump_ws(ws)
            self._log("reverse WS peer disconnected")

        self._ws_server = await asyncio.start_server(
            _on_conn,
            self.cfg.onebot.listen_host,
            self.cfg.onebot.listen_port,
        )
        self._log(
            f"listening for OneBot v11 reverse WS on "
            f"ws://{self.cfg.onebot.listen_host}:{self.cfg.onebot.listen_port}{self.cfg.onebot.listen_path}"
        )
        await self._stop_event.wait()

    async def _on_dispatch_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_dir = str(payload.get("job_dir") or "").strip()
        if not raw_dir:
            return {"ok": False, "error": "job_dir is required"}
        try:
            jdir = Path(raw_dir).expanduser().resolve()
            root_jobs = jobs_root().resolve()
            jdir.relative_to(root_jobs)
        except Exception:
            return {"ok": False, "error": "job_dir must be inside jobs root"}
        if not (jdir / "job.json").is_file():
            return {"ok": False, "error": "job.json not found in job_dir"}
        try:
            pid = await asyncio.to_thread(spawn_worker_for_job_dir, jdir)
        except Exception as exc:
            return {"ok": False, "error": f"failed to spawn worker: {exc}"}
        self._log(f"dispatched detached worker outside agent job-object: job={jdir.name} pid={pid}")
        return {"ok": True, "job": jdir.name, "pid": pid}

    async def serve(self) -> None:
        if not self.cfg.security.allowed_users:
            self._log("WARNING: security.allowed_users is empty; all incoming QQ messages will be ignored!")
        if self.cfg.webhook.enabled:
            self._webhook_server = WebhookServer(
                self.cfg.webhook,
                self._on_webhook_payload,
                on_dispatch=self._on_dispatch_worker,
            )
            await self._webhook_server.start()
            self._log(f"webhook receiver listening on {self.cfg.webhook.url}")

        try:
            if self.cfg.onebot.mode == "server":
                await self._run_server_loop()
            else:
                await self._run_client_loop()
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        self._stop_event.set()
        if self._active_ws is not None:
            await self._active_ws.close()
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
            self._ws_server = None
        if self._webhook_server is not None:
            await self._webhook_server.close()
            self._webhook_server = None


# ---------------------------------------------------------------------------
# Diagnostics & CLI command entrypoints
# ---------------------------------------------------------------------------


def _tcp_probe(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def qq_doctor(cfg: QQBotConfig, *, root: Path | None = None) -> dict[str, Any]:
    resolved_root = root if root is not None else resolve_root(cfg.maapetit.root or None)
    agent_bin = resolve_agent_executable(cfg.agent.provider, cfg.agent.binary) if cfg.agent.enabled else None
    wb_bin = discover_workbuddy_binary()
    skill_status = install_skill("doctor", is_global=True)
    agy_skill = next((t for t in skill_status.get("targets", []) if t.get("target") == "antigravity"), None)
    wb_skill = next((t for t in skill_status.get("targets", []) if t.get("target") == "workbuddy"), None)

    onebot_reachable: bool | None = None
    if cfg.onebot.mode == "client":
        parsed = urllib.parse.urlsplit(cfg.onebot.url)
        ob_host = parsed.hostname or "127.0.0.1"
        ob_port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        onebot_reachable = _tcp_probe(ob_host, ob_port)

    warnings: list[str] = []
    if not cfg.config_path:
        warnings.append("config/qq-bot.toml not found yet (run `maapetit-cli qq init`)")
    if not cfg.security.allowed_users:
        warnings.append("security.allowed_users is empty — set your QQ user ID before starting serve")
    if cfg.agent.enabled and not agent_bin:
        warnings.append(f"agent binary {cfg.agent.binary!r} not found in PATH")
    if cfg.onebot.mode == "client" and onebot_reachable is False:
        warnings.append(f"OneBot WS endpoint {cfg.onebot.url} is not reachable (start NapCatQQ first)")

    return {
        "ok": True,
        "platform": sys.platform,
        "config_path": cfg.config_path,
        "config_exists": bool(cfg.config_path),
        "root": str(resolved_root),
        "onebot": {
            "mode": cfg.onebot.mode,
            "url": cfg.onebot.url if cfg.onebot.mode == "client" else f"ws://{cfg.onebot.listen_host}:{cfg.onebot.listen_port}{cfg.onebot.listen_path}",
            "reachable": onebot_reachable,
        },
        "security": {
            "allowed_users_count": len(cfg.security.allowed_users),
            "allowed_groups_count": len(cfg.security.allowed_groups),
            "require_at_in_group": cfg.security.require_at_in_group,
        },
        "webhook": {
            "enabled": cfg.webhook.enabled,
            "url": cfg.webhook.url,
        },
        "agent": {
            "enabled": cfg.agent.enabled,
            "provider": cfg.agent.provider,
            "binary": cfg.agent.binary,
            "resolved_binary": agent_bin,
            "workbuddy_binary": wb_bin,
            "antigravity_skill_installed": bool(agy_skill and agy_skill.get("installed")),
            "antigravity_skill_current": bool(agy_skill and agy_skill.get("current")),
            "workbuddy_skill_installed": bool(wb_skill and wb_skill.get("installed")),
            "workbuddy_skill_current": bool(wb_skill and wb_skill.get("current")),
        },
        "warnings": warnings,
    }


def run_qq_test_message(
    cfg: QQBotConfig,
    text: str,
    *,
    user_id: int | None = None,
    group_id: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Dry-run a single QQ message through QQBotRouter without needing NapCat online."""
    uid = user_id or (cfg.security.allowed_users[0] if cfg.security.allowed_users else 10001)
    effective_cfg = cfg
    if uid not in effective_cfg.security.allowed_users:
        effective_cfg.security.allowed_users = [*effective_cfg.security.allowed_users, uid]
    if group_id and group_id not in effective_cfg.security.allowed_groups:
        effective_cfg.security.allowed_groups = [*effective_cfg.security.allowed_groups, group_id]

    event: dict[str, Any] = {
        "post_type": "message",
        "message_type": "group" if group_id else "private",
        "user_id": uid,
        "self_id": 999999,
        "message": ([{"type": "at", "data": {"qq": "999999"}}, text_segment(text)] if group_id else [text_segment(text)]),
    }
    if group_id:
        event["group_id"] = group_id

    router = QQBotRouter(effective_cfg, root=root)
    allowed, target, extracted = router.is_authorized(event)
    if not allowed or target is None:
        return {"ok": False, "authorized": False, "error": "message rejected by security policy"}

    segments = asyncio.run(router.handle_text(target, extracted))
    return {
        "ok": True,
        "authorized": True,
        "target": {"kind": target.kind, "id": target.target_id},
        "input": extracted,
        "reply_segments": segments,
    }


def run_qq_serve(cfg: QQBotConfig, *, root: Path | None = None) -> int:
    service = QQBotService(cfg, root=root)

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        if os.name != "nt":
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, service._stop_event.set)
                except (NotImplementedError, RuntimeError):
                    pass
        await service.serve()

    try:
        asyncio.run(_runner())
        return 0
    except KeyboardInterrupt:
        return 0
