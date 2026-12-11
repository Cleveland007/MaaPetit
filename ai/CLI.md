# `maapetit-cli` — Agent-First Headless CLI

`maapetit-cli`（入口 `python -m maapetit.cli`、`maapetit-cli` 或 Windows 启动脚本 `scripts\maapetit-cli.cmd`）参考 [`blender-cli`](https://github.com/Cleveland007/blender-cli) 的契约设计，面向 Windows 运行环境、主流 AI 编程 Agent（**Antigravity / Codex / OpenCode / Claude Code**）以及外部机器人（如个人 **QQ 机器人**）提供自由编排与随起随停能力：

- **JSON in, JSON out**：每次调用在 `stdout` 严格输出 **1 个 JSON 对象**（`{"ok": true/false, ...}`），`ok: false` 时退出码为 `1`；加 `-H` / `--human` 漂亮打印。
- **不污染 `stdout`、不修改 GUI 配置**：所有 `--opt` / `--plan` 覆盖均为临时编排，不改写 `config/mxu-MaaPetit.json`。
- **双后端支持**：
  - 默认直驱本地 `maafw`（无 Tauri / WebView2 依赖）；
  - 传入 `--host http://127.0.0.1:12701`（或环境变量 `MAAPETIT_CLI_HOST`）可直连 MaaPetit Rust 宿主 `web_server.rs`，完整保留 Windows HDR 色调映射与鼠标钩子。

## Windows 快速使用

```cmd
:: 使用随包或本机 Python 启动（自动开启 UTF-8）
scripts\maapetit-cli.cmd doctor -H

:: 一键安装 SKILL.md 到 Antigravity / Codex / OpenCode / Claude Code
scripts\maapetit-cli.cmd install all --global -H
scripts\maapetit-cli.cmd install doctor --global -H
```

支持的目标及安装路径：

| 目标 | 项目级目录（默认） | 全局目录（`--global`） |
| --- | --- | --- |
| `antigravity` | `.agents/skills/maapetit-cli/SKILL.md` | `~/.gemini/config/skills/maapetit-cli/SKILL.md` |
| `workbuddy` | `.workbuddy/skills/maapetit-cli/SKILL.md` | `~/.workbuddy/skills/maapetit-cli/SKILL.md` |
| `codex` | `.agents/skills/maapetit-cli/SKILL.md` | `~/.codex/skills/maapetit-cli/SKILL.md` |
| `opencode` | `.opencode/skills/maapetit-cli/SKILL.md` | `~/.config/opencode/skills/maapetit-cli/SKILL.md` |
| `claude` | `.claude/skills/maapetit-cli/SKILL.md` | `~/.claude/skills/maapetit-cli/SKILL.md` |

## 常用编排工作流

```bash
# 1. 环境与窗口自检（Agent 优先运行）
maapetit-cli doctor -H

# 2. 发现任务、预设与选项定义
maapetit-cli tasks list -H
maapetit-cli tasks describe fishing_coastal -H
maapetit-cli presets list -H
maapetit-cli windows -H

# 3. 预检参数与编译后的 pipeline_override（不操作游戏，返回 plan_sha256）
maapetit-cli run claim_mail claim_events --opt Mail_DeleteRead=keep --check -H

# 4. 自由编排多任务计划（文件或 stdin），后台启动并在结束时推送 Webhook
maapetit-cli run --plan - --detach --webhook http://127.0.0.1:8080/maapetit-hook <<'EOF'
{
  "global_options": {
    "FocusLostBehavior": "Pause"
  },
  "tasks": [
    {"name": "claim_mail", "options": {"Mail_DeleteRead": "keep"}},
    {"name": "claim_events"},
    {
      "name": "fishing_coastal",
      "options": {
        "CoastalFishing_TargetQuality": "gold_priority",
        "CoastalFishing_CustomStop": true,
        "CoastalFishing_CustomStopLimits": {"max_duration_minutes": "20"}
      }
    }
  ]
}
EOF

# 5. 随查随停（含无输出卡死检测 idle_s / --stall-after）
maapetit-cli job list -H
maapetit-cli job status <job_id> -H
maapetit-cli job wait <job_id> --stall-after 120 -H
maapetit-cli job logs <job_id> --stream events --tail 30 -H
maapetit-cli job cancel <job_id> -H

# 一键优雅停止所有正在运行的 CLI 任务（底层调用 post_stop 释放按键）
maapetit-cli stop -H

# 截取当前游戏画面（可供多模态 Agent 或 QQ 机器人回传）
maapetit-cli screenshot --out shot.png -H

# 查询渔获统计与账号状态
maapetit-cli stats fishing --days 7 -H
```

## 个人 QQ 机器人对接（内置 OneBot v11 + Antigravity 桥接）

`maapetit-cli qq` 已经内置跨平台（Windows 优先 + macOS/Linux 兼容、零第三方依赖）的 OneBot v11（NapCatQQ）与 Antigravity (`agy -p`) 桥接服务，完整部署指南见 [QQ_BOT.md](QQ_BOT.md)：

```cmd
:: Windows 一键初始化、干跑验证与启动
scripts\maapetit-qq.cmd init -H
scripts\maapetit-qq.cmd doctor -H
scripts\maapetit-qq.cmd test-message "/验证" -H
scripts\maapetit-qq.cmd serve
```

核心能力：

1. **确定性快捷指令（0 延迟）**：
   - `/验证` → 一键跑完 CLI 契约验证（`version`/`doctor`/`tasks`/`presets`/`run --check`/`install doctor`）
   - `/日常` → `maapetit-cli run --preset DailyClaims --detach --webhook http://127.0.0.1:18080/maapetit-hook`
   - `/钓鱼 30` → `maapetit-cli run fishing_coastal --opt CoastalFishing_CustomStop=true --opt CoastalFishing_CustomStopLimits.max_duration_minutes=30 --detach --webhook ...`
   - `/状态` → `maapetit-cli job list --limit 5`
   - `/停止` → `maapetit-cli stop`
   - `/截图` → `maapetit-cli screenshot --base64`（以 `base64://` 发送图片到 QQ，无跨平台路径问题）
   - `/渔获` → `maapetit-cli stats fishing --days 1`
2. **自然语言 → Antigravity (`agy -p`)**：直接发自然语言或 `/ai <需求>`，自动带入 `MAAPETIT_ROOT` / `MAAPETIT_CLI_HOST` / `MAAPETIT_CLI_WEBHOOK` 并按聊天维持会话上下文（`/重置` 清空）。
3. **异步回调推送**：内置本地 HTTP Webhook 接收端，任务完成/失败/超时/取消时自动向发起聊天与通知白名单回推摘要与可选截图。
