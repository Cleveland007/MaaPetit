# MaaPetit for Agents — CLI & Personal QQ Bot Agent Setup Runbook

> **Project**: **MaaPetit for Agents** (Agent-first fork of `architect9331/MaaPetit`)
> **Audience**: AI Coding Agents (Antigravity / WorkBuddy / Claude Code / Codex / OpenCode) onboarding a user's **Windows** (primary) or **macOS/Linux** machine to `maapetit-cli` and the built-in OneBot v11 + Agent QQ Bot bridge.
> **Constraint**: Zero third-party Python dependencies (pure Python 3.12+ stdlib). Never commit `config/qq-bot.toml` or `.local/` (both are gitignored).

---

## 0. Command Prefix by OS

| OS | CLI Command | QQ Bot Command |
| --- | --- | --- |
| **Windows** (primary) | `scripts\maapetit-cli.cmd` | `scripts\maapetit-qq.cmd` |
| **macOS / Linux** | `PYTHONPATH=src python3 -m maapetit.cli` | `scripts/maapetit-qq.sh` |

*(On Windows, `scripts\*.cmd` auto-detects `python\python.exe` → `.venv\Scripts\python.exe` → `uv` → system `python` and forces `PYTHONUTF8=1`.)*

---

## 1. Install `maapetit-cli` Skill & Verify CLI Contract

Run in the MaaPetit root directory:

```bash
# 1. Install SKILL.md globally for Antigravity / Codex / OpenCode / Claude Code
<CLI> install all --global -H
<CLI> install doctor --global -H

# 2. Verify CLI contract (every command returns one JSON object with ok: true/false)
<CLI> version -H
<CLI> doctor -H
<CLI> tasks list -H
<CLI> run claim_mail --opt Mail_DeleteRead=keep --check -H
```

Expected:
- `install doctor` reports `"installed": true, "current": true` for the target agent.
- `run ... --check` returns `"ok": true` and a deterministic `"plan_sha256"` without touching the game.
- `doctor` returns `"ready": true` on Windows when `maafw` is available or `--host http://127.0.0.1:12701` is reachable (offline macOS dev machines report `maafw.available: false`, which is normal for contract checks).

---

## 2. Start OneBot v11 Protocol Backend (NapCatQQ)

The host running Antigravity + `maapetit-qq` **does NOT need desktop QQ open**. Use a secondary QQ account inside NapCatQQ:

### Windows (Recommended — Native, No Docker)
1. Download and unzip **NapCat.Shell (Windows)** (`NapCat.Shell.Windows.Node.zip`, `v4.18.42`) from the preserved archive releases (`Cleveland007/NapCatQQ` or `XingYunStar/NapCatQQ`, since upstream `NapNeko/NapCatQQ` ended and cleared releases) and launch `napcat.bat`.
2. Open WebUI `http://127.0.0.1:6099/webui` (get one-time token from console logs or `napcat/config/webui.json`) and scan QR code with the bot QQ account.
3. In **网络配置 → 新建 → WebSocket 服务器**, create and enable:
   - `host`: `127.0.0.1`
   - `port`: `3001`
   - `messagePostFormat`: `array`
   - `enable`: `true`

### macOS / Linux (Docker Test Stack)
```bash
docker compose -f scripts/docker-compose.napcat.yml up -d
docker logs --tail 40 maapetit-napcat   # Read WebUI URL + token, scan QR in browser
```
In WebUI **网络配置 → 新建 → WebSocket 服务器**, set `host: 0.0.0.0`, `port: 3001`, `messagePostFormat: array`, `enable: true`.
*(Alternatively, Agents may hot-configure via local NapCat WebUI API `/api/auth/login` + `/api/OB11Config/SetConfig` without restarting the container.)*

---

## 3. Initialize & Configure `config/qq-bot.toml`

```bash
<QQ> init -H
```

Edit `config/qq-bot.toml` (only fill the required fields):

```toml
[onebot]
mode = "client"               # "client" connects to NapCat WS; "server" accepts Reverse WS
url = "ws://127.0.0.1:3001"
access_token = ""             # Must match NapCat WS token if set

[security]
allowed_users = [<USER_MAIN_QQ_ID>]   # REQUIRED: empty rejects all messages
allowed_groups = []                   # Optional group whitelist (requires @bot or /maa)
notify_users = [<USER_MAIN_QQ_ID>]    # Receives async --webhook job notifications

[maapetit]
host = ""                     # Windows GUI host (keeps HDR & mouse hook): "http://127.0.0.1:12701"

[webhook]
enabled = true
host = "127.0.0.1"
port = 18080
path = "/maapetit-hook"
screenshot_on_finish = false  # Set true on Windows to auto-attach base64:// screenshot

[agent]
enabled = true
provider = "antigravity"      # "antigravity" | "workbuddy" | "claude" | "codex" | "custom"
binary = "agy"                # For provider="workbuddy", leave "" to auto-detect WorkBuddy.app / Windows WorkBuddy CLI
effort = "low"                # Keeps QQ turns fast; optional fast model via `agy models`
model = ""                    # Optional, e.g. "gemini-4-hydrogen-low" (or "auto" for workbuddy)
```

---

## 4. Verify & Launch

1. **Ensure Agent CLI is signed in** in the user's normal terminal (run `agy` once, complete OAuth, then `/exit`).
2. **Run pre-flight checks & offline dry-run**:
   ```bash
   <QQ> doctor -H
   <QQ> test-message "/验证" -H
   <QQ> test-message "/钓鱼 20 预检" -H
   ```
3. **Start live bridge daemon** (in the user's terminal so Keychain/credential store is accessible):
   ```bash
   <QQ> serve
   ```
   Confirm stderr prints:
   - `webhook receiver listening on http://127.0.0.1:18080/maapetit-hook`
   - `connected to OneBot v11 WS`
4. **Windows one-click start/stop & auto-login (recommended)**:
   - Set `autoLoginAccount` to the bot QQ in NapCat's `napcat\config\webui.json` so restarts auto-login without re-scanning QR.
   - Use `scripts\start-qq-bot.cmd` (auto-discovers sibling `..\NapCat\napcat.bat` and `..\MaaPetit-App\MaaPetit.exe`, skips already-running services; supports `--no-pause` / `--no-app` and `MAAPETIT_NAPCAT_DIR` / `MAAPETIT_APP_EXE`) and `scripts\stop-qq-bot.cmd` (stops QQ Bot + NapCat without closing the game).
   - For Windows auto-start on login, place a minimized shortcut to `scripts\start-qq-bot.cmd --no-pause` in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\`.

---

## 5. Verification Checklist in QQ (from `allowed_users` Private Chat)

| Send in QQ | Expected Behavior |
| --- | --- |
| `/帮助` | Instant (<0.5s) command list |
| `/验证` | Instant 5/5 CLI contract report + `doctor` + `agy` path |
| `/截图` | Returns game screenshot as `base64://` image (when game/host connected) |
| `帮我打开游戏，领取每日奖励，然后开始钓鱼` | Antigravity verifies `tasks`, compiles multi-step `--plan`, runs `--check` (`plan_sha256`), and launches `--detach` when runtime is ready |
| `暂停钓鱼，帮我把紫色品质以下的鱼做成时鱼汤卖掉` | Checks running jobs; detects unsupported steps (auto-select recipe / auto-sell) and replies with exact fallback: `功能还不支持，请反馈给作者，将在后续版本支持。` |
| `/重置` | Resets current provider's per-chat `conversation_id` (sessions are isolated per provider and auto-heal on stale IDs) |
| `/agent workbuddy [prompt]` / `/agent antigravity [prompt]` | Live-switches QQ Bot backend between WorkBuddy and Antigravity without restarting; optionally executes `prompt` immediately in the same message |

---

## 6. Agent Troubleshooting Notes

- **Bot does not reply in QQ**: Check `config/qq-bot.toml` `[security].allowed_users` includes the sender's QQ ID and NapCat WS server is enabled on `:3001`.
- **Natural language reports auth required**: Install `agy` on Windows via `irm https://antigravity.google/cli/install.ps1 | iex` (default `%LOCALAPPDATA%\agy\bin\agy.exe`), run `agy` once to sign in, and launch `<QQ> serve` from the user's normal terminal.
- **`/agent` shows `antigravity(❌)` on Windows even after installing `agy`**: Fixed via `discover_antigravity_binary()` in `qq_bot.py`, which checks `%LOCALAPPDATA%\agy\bin\agy.exe` and `~/.local/bin/agy` in addition to `PATH` (no terminal restart required).
- **Windows bundled Python reports `No module named maapetit.cli`**: MaaPetit's embeddable `python\python.exe` ships a `python312._pth` file that ignores `PYTHONPATH`. Fixed in `scripts\maapetit-cli.cmd`, `scripts\maapetit-qq.cmd`, `jobs.py` (`--detach`), and `qq_bot.py` (`MaaPetitCliRunner`) by explicitly injecting `src` into `sys.path`.
- **`--host http://127.0.0.1:12701` returns HTTP 403 on `resource/load`**: Occurs when CLI repo root differs from `MaaPetit-App` host root; fixed in `backends.py` by sending relative `["./resource"]`.
- **Slow natural-language turns**: Set `[agent] model = "gemini-4-hydrogen-low"` and `effort = "low"` for fast, low-reasoning orchestration (verified via `agy models`). Fast deterministic actions should use `/` slash commands (`/验证`, `/状态`, `/停止`, `/截图`, `/预检`).
- **Headless `agy -p` returns `denied_actions: Bash`, leaks raw JSON, or takes >60s**: Fixed in `qq_bot.py` by passing `--dangerously-skip-permissions --disable-slash-commands` for non-`plan` Antigravity turns, guarding `parse_agent_output()` so empty-response JSON envelopes never leak raw JSON to QQ, streamlining the scheduler preamble to avoid redundant probe turns, and parsing the trailing JSON line in `MaaPetitCLIBridge` when native `maafw` C++ logs appear on stdout.
- **Detached job returns `job_id` on Windows but game never moves (0-byte worker logs)**: CLI agents such as `agy.exe` terminate their Bash tool's Windows Job Object on exit, killing `--detach` child workers. Fixed by adding a loopback `POST /maapetit-dispatch` handoff on `maapetit-qq serve` (`MAAPETIT_CLI_DISPATCH_URL`, validated against `jobs_root()` and optional token) plus `CREATE_BREAKAWAY_FROM_JOB` fallback in `jobs.py`.
