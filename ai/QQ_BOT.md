# MaaPetit for Agents — QQ 机器人 & 多引擎 Agent 桥接指南（Windows 优先 · 兼容 macOS）

`maapetit-cli qq` 内置了一个**零第三方依赖（纯 Python 3.12+ 标准库）**的 OneBot v11 + 多引擎（Antigravity / WorkBuddy / Claude / Codex）桥接服务（面向 AI Agent 直接读取执行的极简安装接入清单见 [AGENT_SETUP_CLI_QQ.md](AGENT_SETUP_CLI_QQ.md)）：

- **Windows 免配依赖**：直接使用 MaaPetit 运行包自带的 `python\python.exe` 即可启动，无需 `pip install`，无需 Docker / WSL2。
- **双协议模式**：原生支持 OneBot v11 **正向 WebSocket**（连接 NapCat WS 服务端）与 **反向 WebSocket**（等待 NapCat 连入）。
- **双处理通道**：
  1. **确定性斜杠指令（0 延迟、不耗模型额度）**：`/自检`、`/验证`、`/任务`、`/预检`、`/日常`、`/钓鱼`、`/状态`、`/停止`、`/截图`、`/渔获`、`/cli`。
  2. **自然语言 → Antigravity (`agy -p`)**：在 QQ 直接说人话即可驱动 Antigravity 调用 `maapetit-cli` 进行编排、参数校验和故障排查，并按聊天自动保持多轮上下文（`/重置` 清空）。
- **异步 Webhook 回调 + `base64://` 截图**：后台任务跑完/报错自动推送回发起该任务的 QQ 聊天；截图统一转 `base64://` 回传，避免 Windows 路径与容器路径不互通问题。

---

## 一、Windows 主力部署（推荐：NapCat.Shell 原生版，无需 Docker）

### 1. 生成配置并填入白名单

```cmd
:: 1. 安装 maapetit-cli Skill 到 Antigravity（只需执行一次）
scripts\maapetit-cli.cmd install antigravity --global -H

:: 2. 生成 config\qq-bot.toml（该目录已在 .gitignore 中，不会误提交）
scripts\maapetit-qq.cmd init -H
```

编辑 `config\qq-bot.toml`：
- `[security].allowed_users = [你的主号QQ]`、`notify_users = [你的主号QQ]`（**必填**，为空时拒绝所有消息）
- 若希望连 MaaPetit 桌面客户端宿主（保留 HDR 色调映射与鼠标钩子）：设置 `[maapetit].host = "http://127.0.0.1:12701"`
- 追求 QQ 快速响应推荐配置：`[agent].model = "gemini-4-hydrogen-low"`、`effort = "low"`（低推理快速模型）
- Windows 若尚未安装 `agy` CLI，可在 PowerShell 执行 `irm https://antigravity.google/cli/install.ps1 | iex`（默认装至 `%LOCALAPPDATA%\agy\bin\agy.exe`，`qq_bot.py` 会自动探测，无需重启终端）；首次使用请运行一次 `agy` 确认登录态。

### 2. 启动 NapCat.Shell（建议使用 QQ 小号）

1. 下载并解压 **NapCat.Shell Windows 版**（`NapCat.Shell.Windows.Node.zip` `v4.18.42`；注：上游 `NapNeko/NapCatQQ` 已停更清空 Release，可从归档仓库 `Cleveland007/NapCatQQ` 或 `XingYunStar/NapCatQQ` 获取），运行 `napcat.bat` 并用 **QQ 小号**扫码登录。
2. 打开 NapCat WebUI（默认 `http://127.0.0.1:6099/webui`，token 见控制台日志或 `napcat\config\webui.json`）→ **网络配置 → 新建 → WebSocket 服务器**：
   - Host：`127.0.0.1`
   - Port：`3001`
   - 消息上报格式：`array`
   - Token：与 `config\qq-bot.toml` 的 `[onebot].access_token` 保持一致（本地回环可留空，建议设置强随机串）。

### 3. 自检与启动桥接

```cmd
:: 检查配置、agy 路径、Skill 与 OneBot 端口连通性
scripts\maapetit-qq.cmd doctor -H

:: 不依赖 QQ 先本地干跑一条测试指令（验证 CLI 契约）
scripts\maapetit-qq.cmd test-message "/验证" -H

:: 启动桥接常驻服务（或直接双击 scripts\maapetit-qq.cmd）
scripts\maapetit-qq.cmd serve
```

### 4. Windows 一键启停与开机自启（推荐）

在 NapCat WebUI（或 `napcat\config\webui.json`）将 `autoLoginAccount` 设为机器人小号 QQ 后，重启即可自动快速登录（免反复扫码）。之后直接双击或运行：

```bat
:: 一键启动（自动探测并按需拉起 MaaPetit 客户端 + NapCat.Shell + QQ 机器人，防重复启动）
scripts\start-qq-bot.cmd

:: 一键停止（仅停 QQ 机器人与 NapCat，不影响游戏与 MaaPetit 客户端）
scripts\stop-qq-bot.cmd
```

- 默认自动探测同级目录 `..\NapCat\napcat.bat` 与 `..\MaaPetit-App\MaaPetit.exe`，也可用环境变量 `MAAPETIT_NAPCAT_DIR` / `MAAPETIT_APP_EXE` 指定自定义路径。
- 如需开机自启：把 `scripts\start-qq-bot.cmd` 建快捷方式放到 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\`，目标参数加 `--no-pause`、运行方式选「最小化」即可。

---

## 二、macOS / Linux 开发与验证

### 1. 启动 NapCatQQ 测试容器（可选，真 QQ 联调用）

```bash
docker compose -f scripts/docker-compose.napcat.yml up -d
docker compose -f scripts/docker-compose.napcat.yml logs -f napcat
```

扫码登录小号后，在 `http://127.0.0.1:6099` 添加 WebSocket 服务器（`0.0.0.0:3001`）。

### 2. 初始化、干跑测试与启动

```bash
# 安装 Antigravity Skill（全局）
PYTHONPATH=src python3 -m maapetit.cli install antigravity --global -H

# 初始化 config/qq-bot.toml
scripts/maapetit-qq.sh init -H

# 离线干跑测试（验证斜杠命令、CLI 契约或 Antigravity 联动）
scripts/maapetit-qq.sh test-message "/验证" -H
scripts/maapetit-qq.sh test-message "/预检 claim_mail --opt Mail_DeleteRead=keep" -H

# 启动桥接服务
scripts/maapetit-qq.sh serve
```

> 提示：在 macOS 上调试局域网内的 Windows 游戏机时，只需在 `config/qq-bot.toml` 填入 `[maapetit].host = "http://<Windows局域网IP>:12701"` 即可远程驱动并截图。

---

## 三、常用 QQ 指令一览

| 指令 | 说明 |
| --- | --- |
| `/帮助` / `/help` | 查看指令菜单与当前 Agent 状态 |
| `/自检` / `/doctor` | 检查 MaaPetit 根目录、`interface.json`、`maafw`、窗口与宿主健康状态 |
| `/验证` / `/verify` | 一键跑完 `maapetit-cli` 核心契约验证（`version`/`doctor`/`tasks`/`presets`/`run --check`/`install doctor` + `agy` 检查） |
| `/任务` / `/tasks` | 列出所有可用任务 |
| `/预设` / `/presets` | 列出所有内置预设 |
| `/窗口` / `/windows` | 扫描可连接游戏窗口 |
| `/预检 <任务...>` | 仅校验参数与编译 `pipeline_override`（返回 `plan_sha256`，不操作游戏） |
| `/日常` | 后台启动 `DailyClaims` 预设并在完成后通过 Webhook 回推通知 |
| `/钓鱼 [分钟]` | 后台启动海岸钓鱼（默认 20 分钟；支持 `/钓鱼 30 预检` 仅做预检） |
| `/运行 <参数...>` | 后台启动任意 `maapetit-cli run` 参数 |
| `/状态` / `/status` | 查看最近 5 条 CLI 任务状态与空闲时长 |
| `/日志 <job_id>` | 查看指定任务最近 15 条事件日志 |
| `/停止 [job_id]` | 优雅停止指定任务或全部运行中的任务（底层触发 `post_stop` 释放按键） |
| `/截图` / `/screenshot` | 截取当前游戏画面并以 `base64://` 图片发回 QQ |
| `/渔获 [天数]` | 查看最近 N 天渔获统计（默认 1 天） |
| `/cli <原始参数...>` | 透传执行任意 `maapetit-cli` 命令并返回格式化 JSON |
| `/重置` / `/reset` | 清空当前引擎的会话上下文（各引擎会话互相隔离，且失效会话自动自愈重试） |
| `/agent [antigravity\|workbuddy] [需求]` | 查看当前 Agent 引擎、实时切换引擎，或直接带一句需求在同条消息内切换并执行 |
| 直接发自然语言 / `/ai <需求>` | 交由当前 Agent（Antigravity / WorkBuddy）结合实时预注入的 `interface.json` 任务目录核对能力并编排执行；回复自动清理 Markdown 符号；不支持的功能按规范提示反馈作者 |

### 自然语言触发样例

- **私聊**：直接发送自然语言（不带 `/` 开头即可），或 `/ai <需求>`：
  - `帮我打开游戏，领取每日奖励，然后开始钓鱼` → 自动核对能力，编译多任务计划（`start_game` → 每日领奖 → `fishing_coastal`）并先 `--check` 校验，环境就绪时后台 `--detach` 启动。
  - `帮我把手上的紫色以下品质的鱼都做成时鱼汤，并出售` → 核对后发现「自动选定菜谱（时鱼汤）」与「自动出售」目前尚不支持，自动明确回复「功能还不支持，请反馈给作者，将在后续版本支持」，同时提示 `auto_cook` 已支持的半自动替代方式（手动选好菜谱后按 `AutoCook_MaxQuality=blue` 连续做菜）。
- **群聊**（需将群号加入 `[security].allowed_groups`）：`@机器人 <需求>` 或 `/maa <需求>`。

---

## 四、安全建议与常见排障

1. **只放行本人主号**：务必把 `[security].allowed_users` 设为你的主号 QQ，不要把机器人放进陌生人群并开放写入权限。
2. **端口仅绑定本机回环**：OneBot WS 与本地 Webhook 默认仅监听 `127.0.0.1`，避免局域网越权访问。
3. **Antigravity 权限与低延迟配置**：推荐设置 `model = "gemini-4-hydrogen-low"` 与 `effort = "low"`；如未先在终端执行 `agy` 登录，桥接器会在检测到 OAuth 提示时自动快速中止并提醒登录，不会卡死进程。
4. **Windows 嵌入式 Python 报 `No module named maapetit.cli`（已修复）**：MaaPetit 随包的 `python\python.exe` 包含 `python312._pth`，会忽略 `PYTHONPATH`。`scripts\maapetit-cli.cmd`、`scripts\maapetit-qq.cmd`、`jobs.py`（`--detach`）与 `qq_bot.py` 均已改为启动时显式注入 `src` 到 `sys.path`。
5. **Windows 安装 `agy` 后 `/agent` 显示 `antigravity(❌)`（已修复）**：官方 PowerShell 安装脚本默认将 `agy.exe` 放在 `%LOCALAPPDATA%\agy\bin\agy.exe`，未重启终端前不在 `PATH` 中。现已新增 `discover_antigravity_binary()` 自动探测默认安装目录，`/agent` 与切换引擎均能正确识别。
6. **源码目录与 `MaaPetit-App` 分离时 `--host` 报 403（已修复）**：远端宿主加载资源已改为相对路径 `./resource`，不再因绝对路径跨目录触发宿主路径安全拦截。
7. **无交互 `agy -p` 报 `denied_actions: Bash`、泄漏原始 JSON 或响应慢（已修复）**：`AgentBridge` 在 `mode` 为默认/自动时改为传入 `--dangerously-skip-permissions --disable-slash-commands`（`mode = "plan"` 时仍保持只读），`parse_agent_output` 不再把空 `response` 的结构化 JSON 原文发到 QQ，并精简系统提示词避免多轮冗余查询；同时 `MaaPetitCLIBridge` 会忽略 `maafw` 原生 C++ 混入 stdout 的前置日志行，确保 `/自检` 等指令稳定解析 JSON。
8. **Windows 下 Agent 返回 `job_id` 但游戏未执行、任务日志 0 字节（已修复）**：`agy.exe` 等 CLI Agent 执行完 Bash 命令后会清理其 Windows Job Object 子进程树，误杀 `--detach` 拉起的后台 worker。现已由常驻 `maapetit-qq serve` 在本地回环提供 `POST /maapetit-dispatch` 并自动注入 `MAAPETIT_CLI_DISPATCH_URL` 接力拉起 worker（直调 CLI 时也会尝试 `CREATE_BREAKAWAY_FROM_JOB`），新机器开箱即用。
