"""Unit & end-to-end offline tests for maapetit-cli qq (OneBot v11 + Antigravity bridge)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import urllib.request

from maapetit.cli import run_cli
from maapetit.cli.backends import deliver_webhook
from maapetit.cli.qq_bot import (
    AgentBridge,
    ChatTarget,
    QQBotConfig,
    QQBotRouter,
    QQBotService,
    WebhookConfig,
    WebhookServer,
    build_compact_task_catalog_hint,
    build_subprocess_argv,
    clean_markdown_for_qq,
    extract_incoming_text,
    format_webhook_notification,
    init_qq_config,
    load_qq_config,
    parse_agent_output,
    split_text_for_qq,
    ws_accept_server_handshake,
    ws_connect,
)

ROOT = Path(__file__).resolve().parents[1]


class QQBotConfigAndSecurityTests(unittest.TestCase):
    def test_init_and_load_toml_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "qq-bot.toml"
            res = init_qq_config(cfg_path, root=ROOT)
            self.assertTrue(res["ok"])
            self.assertTrue(res["created"])
            self.assertTrue(cfg_path.is_file())

            # Second init without --force must not overwrite
            res2 = init_qq_config(cfg_path, root=ROOT, force=False)
            self.assertTrue(res2["ok"])
            self.assertFalse(res2["created"])

            cfg = load_qq_config(cfg_path, root=ROOT)
            self.assertEqual(cfg.onebot.mode, "client")
            self.assertEqual(cfg.security.allowed_users, [])
            self.assertEqual(cfg.agent.provider, "antigravity")
            self.assertEqual(cfg.agent.binary, "agy")
            self.assertTrue(cfg.webhook.enabled)

    def test_security_whitelist_and_group_at_gate(self) -> None:
        cfg = QQBotConfig()
        router = QQBotRouter(cfg, root=ROOT)
        # Empty whitelist rejects everyone by default
        ok, target, _ = router.is_authorized(
            {"post_type": "message", "message_type": "private", "user_id": 123456, "message": "/帮助"}
        )
        self.assertFalse(ok)
        self.assertIsNone(target)

        cfg.security.allowed_users = [123456]
        cfg.security.allowed_groups = [888888]
        cfg.security.require_at_in_group = True

        # Authorized private message
        ok, target, text = router.is_authorized(
            {"post_type": "message", "message_type": "private", "user_id": 123456, "message": "/状态"}
        )
        self.assertTrue(ok)
        self.assertEqual(target, ChatTarget("private", 123456))
        self.assertEqual(text, "/状态")

        # Unauthorized user rejected
        ok, _, _ = router.is_authorized(
            {"post_type": "message", "message_type": "private", "user_id": 999999, "message": "/状态"}
        )
        self.assertFalse(ok)

        # Group without @bot rejected
        ok, _, _ = router.is_authorized(
            {
                "post_type": "message",
                "message_type": "group",
                "user_id": 123456,
                "group_id": 888888,
                "self_id": 777777,
                "message": [{"type": "text", "data": {"text": "闲聊消息"}}],
            }
        )
        self.assertFalse(ok)

        # Group with @bot segment accepted
        ok, target, text = router.is_authorized(
            {
                "post_type": "message",
                "message_type": "group",
                "user_id": 123456,
                "group_id": 888888,
                "self_id": 777777,
                "message": [
                    {"type": "at", "data": {"qq": "777777"}},
                    {"type": "text", "data": {"text": " /验证"}},
                ],
            }
        )
        self.assertTrue(ok)
        self.assertEqual(target, ChatTarget("group", 888888))
        self.assertEqual(text, "/验证")

        # Group with /maa prefix accepted even without @bot
        ok, target, text = router.is_authorized(
            {
                "post_type": "message",
                "message_type": "group",
                "user_id": 123456,
                "group_id": 888888,
                "self_id": 777777,
                "raw_message": "/maa /自检",
            }
        )
        self.assertTrue(ok)
        self.assertEqual(text, "/自检")

    def test_extract_incoming_cq_string(self) -> None:
        text, mentioned = extract_incoming_text(
            {"self_id": 555, "raw_message": "[CQ:at,qq=555]  帮我跑个日常"}
        )
        self.assertTrue(mentioned)
        self.assertEqual(text, "帮我跑个日常")

    def test_windows_cmd_wrapper_and_text_splitting(self) -> None:
        with mock.patch("maapetit.cli.qq_bot.os.name", "nt"), mock.patch(
            "maapetit.cli.qq_bot.resolve_executable", return_value=r"C:\Tools\agy.cmd"
        ):
            argv = build_subprocess_argv("agy", ["-p", "hello"])
            self.assertEqual(argv[1:4], ["/d", "/c", r"C:\Tools\agy.cmd"])
            self.assertEqual(argv[4:], ["-p", "hello"])

        long_text = "\n".join(f"line-{i:04d}-" + ("x" * 60) for i in range(100))
        chunks = split_text_for_qq(long_text, max_len=1000)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c) <= 1000 for c in chunks))

    def test_clean_markdown_for_qq_and_task_catalog_hint(self) -> None:
        raw = "### 标题\n- **尚不支持**：`auto_cook` 不含出售\n```json\n{\"ok\": true}\n```\n__提示__"
        cleaned = clean_markdown_for_qq(raw)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("__", cleaned)
        self.assertNotIn("```", cleaned)
        self.assertNotIn("###", cleaned)
        self.assertIn("尚不支持：auto_cook 不含出售", cleaned)
        self.assertIn('{"ok": true}', cleaned)

        catalog = build_compact_task_catalog_hint(ROOT)
        self.assertIn("claim_mail", catalog)
        self.assertIn("fishing_coastal", catalog)
        self.assertIn("auto_cook", catalog)
        self.assertIn("start_game", catalog)

    def test_parse_agent_output_formats(self) -> None:
        reply, conv = parse_agent_output(json.dumps({"result": "任务预检通过", "conversation_id": "conv-123"}))
        self.assertEqual(reply, "任务预检通过")
        self.assertEqual(conv, "conv-123")

        ndjson = "\n".join(
            [
                json.dumps({"type": "init", "conversationId": "conv-stream"}),
                json.dumps({"type": "delta", "delta": "你好"}),
                json.dumps({"type": "delta", "delta": "世界"}),
            ]
        )
        reply2, conv2 = parse_agent_output(ndjson)
        self.assertEqual(reply2, "你好世界")
        self.assertEqual(conv2, "conv-stream")

        reply3, conv3 = parse_agent_output("plain text response")
        self.assertEqual(reply3, "plain text response")
        self.assertIsNone(conv3)

        # WorkBuddy / CodeBuddy JSON array output
        wb_json = json.dumps(
            [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}], "sessionId": "wb-sess-1"},
                {"type": "result", "subtype": "success", "result": "OK", "session_id": "wb-sess-1"},
            ]
        )
        reply4, conv4 = parse_agent_output(wb_json)
        self.assertEqual(reply4, "OK")
        self.assertEqual(conv4, "wb-sess-1")

        # Antigravity JSON envelope with empty response and denied_actions must never leak raw JSON
        denied_json = json.dumps(
            {
                "conversation_id": "5fadd4e4-e0cb-4653-8781-f6db50c99c2c",
                "status": "SUCCESS",
                "response": "",
                "duration_seconds": 80.5,
                "num_turns": 1,
                "usage": {"input_tokens": 23005, "output_tokens": 1429},
                "denied_actions": [{"action": "command", "display_name": "Bash"}],
            }
        )
        reply5, conv5 = parse_agent_output(denied_json)
        self.assertEqual(conv5, "5fadd4e4-e0cb-4653-8781-f6db50c99c2c")
        self.assertIn("Bash", reply5)
        self.assertIn("权限", reply5)
        self.assertNotIn("conversation_id", reply5)

        # Antigravity JSON envelope with empty response and no denied_actions returns empty string, not raw JSON
        empty_env = json.dumps({"conversation_id": "conv-empty", "status": "SUCCESS", "response": ""})
        reply6, conv6 = parse_agent_output(empty_env)
        self.assertEqual(reply6, "")
        self.assertEqual(conv6, "conv-empty")

    def test_antigravity_build_command_flags(self) -> None:
        cfg = QQBotConfig()
        cfg.agent.provider = "antigravity"
        cfg.agent.model = "gemini-4-hydrogen-low"
        cfg.agent.effort = "none"
        cfg.agent.mode = "auto"
        bridge = AgentBridge(cfg, root=ROOT)

        argv_auto = bridge._build_command("agy.exe", "hello", None)
        self.assertIn("--disable-slash-commands", argv_auto)
        self.assertIn("--dangerously-skip-permissions", argv_auto)
        self.assertNotIn("--mode", argv_auto)
        self.assertIn("--effort", argv_auto)
        self.assertIn("none", argv_auto)

        cfg.agent.mode = "plan"
        argv_plan = bridge._build_command("agy.exe", "hello", "conv-1")
        self.assertIn("--disable-slash-commands", argv_plan)
        self.assertNotIn("--dangerously-skip-permissions", argv_plan)
        self.assertIn("--mode", argv_plan)
        self.assertIn("plan", argv_plan)
        self.assertIn("-r", argv_plan)
        self.assertIn("conv-1", argv_plan)


class QQBotNetworkAndProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_pure_stdlib_websocket_client_server_large_payload_and_auth(self) -> None:
        received_server: list[str] = []

        async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            ws = await ws_accept_server_handshake(
                reader,
                writer,
                expected_path="/onebot/v11/ws",
                access_token="secret-token",
            )
            if ws is None:
                return
            try:
                msg = await ws.recv_text()
                received_server.append(msg)
                # Echo back a large >70KB payload (tests 16-bit & 64-bit extended frame length)
                await ws.send_text("ACK:" + ("A" * 70000))
            finally:
                await ws.close()

        server = await asyncio.start_server(_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            # Wrong token must fail handshake
            with self.assertRaises(ConnectionError):
                await ws_connect(f"ws://127.0.0.1:{port}/onebot/v11/ws", access_token="wrong")

            # Correct token succeeds and handles >70KB payload
            client = await ws_connect(f"ws://127.0.0.1:{port}/onebot/v11/ws", access_token="secret-token")
            try:
                big_msg = "B" * 66000
                await client.send_text(big_msg)
                reply = await client.recv_text()
                self.assertEqual(len(reply), 4 + 70000)
                self.assertTrue(reply.startswith("ACK:"))
            finally:
                await client.close()
            self.assertEqual(len(received_server), 1)
            self.assertEqual(len(received_server[0]), 66000)
        finally:
            server.close()
            await server.wait_closed()

    async def test_webhook_server_and_onebot_push(self) -> None:
        api_calls: list[dict] = []

        async def _fake_napcat(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            ws = await ws_accept_server_handshake(reader, writer, expected_path="/", access_token="tok")
            if ws is None:
                return
            try:
                raw = await ws.recv_text()
                req = json.loads(raw)
                api_calls.append(req)
                await ws.send_json({"status": "ok", "retcode": 0, "data": {"message_id": 42}, "echo": req["echo"]})
                await asyncio.sleep(0.1)
            finally:
                await ws.close()

        napcat_server = await asyncio.start_server(_fake_napcat, "127.0.0.1", 0)
        napcat_port = napcat_server.sockets[0].getsockname()[1]

        cfg = QQBotConfig()
        cfg.onebot.mode = "client"
        cfg.onebot.url = f"ws://127.0.0.1:{napcat_port}/"
        cfg.onebot.access_token = "tok"
        cfg.security.allowed_users = [10086]
        cfg.webhook = WebhookConfig(enabled=True, host="127.0.0.1", port=0, path="/maapetit-hook")

        service = QQBotService(cfg, root=ROOT)
        service.router.job_origins["job-xyz"] = ChatTarget("private", 10086)

        wh_server = WebhookServer(cfg.webhook, service._on_webhook_payload)
        await wh_server.start()
        wh_port = wh_server.bound_port

        ws = await ws_connect(cfg.onebot.url, access_token="tok")
        pump_task = asyncio.create_task(service._pump_ws(ws))
        try:
            # Verify /health endpoint
            health_body = await asyncio.to_thread(
                lambda: urllib.request.urlopen(f"http://127.0.0.1:{wh_port}/health", timeout=5).read().decode("utf-8")
            )
            self.assertTrue(json.loads(health_body)["ok"])

            # Deliver a real maapetit-cli style webhook payload
            delivery = await asyncio.to_thread(
                deliver_webhook,
                f"http://127.0.0.1:{wh_port}/maapetit-hook",
                {
                    "event": "maapetit.job.finished",
                    "job": "job-xyz",
                    "status": "completed",
                    "ok": True,
                    "summary": "completed: 2/2 tasks in 12.3s (claim_mail, claim_events)",
                },
            )
            self.assertTrue(delivery["delivered"])
            self.assertEqual(delivery["status_code"], 200)
            self.assertEqual(len(api_calls), 1)
            self.assertEqual(api_calls[0]["action"], "send_private_msg")
            self.assertEqual(api_calls[0]["params"]["user_id"], 10086)
            sent_text = api_calls[0]["params"]["message"][0]["data"]["text"]
            self.assertIn("job-xyz", sent_text)
            self.assertIn("completed", sent_text)
        finally:
            service._stop_event.set()
            await ws.close()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)
            await wh_server.close()
            napcat_server.close()
            await napcat_server.wait_closed()


class QQBotRouterAndAgentBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_bridge_session_persistence_and_auth_fast_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Create a portable Python fake-agy script
            fake_agy = tmp_dir / "fake_agy.py"
            fake_agy.write_text(
                "\n".join(
                    [
                        "import json, sys",
                        "args = sys.argv[1:]",
                        "if any('NEED_AUTH' in a for a in args):",
                        "    sys.stdout.write('Authentication required. Please visit the URL to log in:\\n')",
                        "    sys.stdout.flush()",
                        "    import time; time.sleep(30)",
                        "    sys.exit(1)",
                        "conv = 'conv-new-001'",
                        "if '-r' in args:",
                        "    conv = args[args.index('-r') + 1]",
                        "    if conv == 'stale-conv-id':",
                        "        print(json.dumps({'status': 'ERROR', 'error': 'conversation \"stale-conv-id\" not found'}))",
                        "        sys.exit(1)",
                        "prompt = args[args.index('-p') + 1] if '-p' in args else ''",
                        "print(json.dumps({'result': f'ECHO({conv}): {prompt[-20:]}', 'conversation_id': conv}, ensure_ascii=False))",
                    ]
                ),
                encoding="utf-8",
            )
            wrapper = tmp_dir / ("fake_agy.cmd" if os.name == "nt" else "fake_agy.sh")
            if os.name == "nt":
                wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{fake_agy}" %*\r\n', encoding="utf-8")
            else:
                wrapper.write_text(f'#!/usr/bin/env sh\nexec "{sys.executable}" "{fake_agy}" "$@"\n', encoding="utf-8")
                wrapper.chmod(0o755)

            cfg = QQBotConfig()
            cfg.agent.provider = "antigravity"
            cfg.agent.binary = str(wrapper)
            cfg.agent.timeout_s = 10.0
            sessions_file = tmp_dir / "sessions.json"

            bridge = AgentBridge(cfg, root=ROOT, sessions_file=sessions_file)
            ok1, reply1 = await bridge.ask("private:100", "第一次测试")
            self.assertTrue(ok1)
            self.assertIn("conv-new-001", reply1)

            # Second turn must pass -r conv-new-001
            ok2, reply2 = await bridge.ask("private:100", "第二次追问")
            self.assertTrue(ok2)
            self.assertIn("conv-new-001", reply2)

            # Reset clears persisted conversation
            self.assertTrue(bridge.reset_session("private:100"))
            self.assertFalse(bridge.reset_session("private:100"))

            # Stale session ID auto-heals by dropping and retrying fresh
            bridge._sessions["antigravity:private:100"] = "stale-conv-id"
            ok_heal, reply_heal = await bridge.ask("private:100", "重试恢复")
            self.assertTrue(ok_heal)
            self.assertIn("conv-new-001", reply_heal)

            # Auth prompt must fast-fail without waiting 30s!
            ok_auth, reply_auth = await bridge.ask("private:100", "NEED_AUTH")
            self.assertFalse(ok_auth)
            self.assertIn("登录认证", reply_auth)

    async def test_router_screenshot_base64_segment(self) -> None:
        cfg = QQBotConfig()
        cfg.security.allowed_users = [100]
        router = QQBotRouter(cfg, root=ROOT)
        fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nTEST").decode("ascii")

        async def _fake_run(args: list[str], *, timeout_s: float | None = None):
            self.assertEqual(args, ["screenshot", "--base64"])
            return 0, {"ok": True, "width": 1280, "height": 720, "bytes": 12, "base64": fake_png}

        router.cli.run = _fake_run  # type: ignore[method-assign]
        segs = await router.handle_text(ChatTarget("private", 100), "/截图")
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["type"], "text")
        self.assertEqual(segs[1]["type"], "image")
        self.assertEqual(segs[1]["data"]["file"], f"base64://{fake_png}")

    def test_cli_qq_subcommands_real_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "qq-bot.toml"
            code, init_res, _ = run_cli(["qq", "init", "--out", str(cfg_path), "--root", str(ROOT)])
            self.assertEqual(code, 0)
            assert isinstance(init_res, dict)
            self.assertTrue(init_res["ok"])

            code, doc_res, _ = run_cli(["qq", "doctor", "--config", str(cfg_path), "--root", str(ROOT)])
            self.assertEqual(code, 0)
            assert isinstance(doc_res, dict)
            self.assertTrue(doc_res["ok"])
            self.assertIn("onebot", doc_res)
            self.assertIn("agent", doc_res)

            # End-to-end real CLI verification via /验证
            code, verify_res, _ = run_cli(
                ["qq", "test-message", "/验证", "--config", str(cfg_path), "--root", str(ROOT)]
            )
            self.assertEqual(code, 0)
            assert isinstance(verify_res, dict)
            self.assertTrue(verify_res["ok"])
            text = verify_res["reply_segments"][0]["data"]["text"]
            self.assertIn("5/5 项 CLI 契约通过", text)

            # End-to-end /自检 formatting (works on both Windows and non-maafw macOS)
            code, self_check, _ = run_cli(
                ["qq", "test-message", "/自检", "--config", str(cfg_path), "--root", str(ROOT)]
            )
            self.assertEqual(code, 0)
            assert isinstance(self_check, dict)
            self.assertIn("interface.json: ✅", self_check["reply_segments"][0]["data"]["text"])

            # End-to-end /任务 formatting
            code, tasks_res, _ = run_cli(
                ["qq", "test-message", "/任务", "--config", str(cfg_path), "--root", str(ROOT)]
            )
            self.assertEqual(code, 0)
            assert isinstance(tasks_res, dict)
            self.assertIn("[routine]", tasks_res["reply_segments"][0]["data"]["text"])

            # End-to-end real precheck via /钓鱼 25 预检
            code, fish_res, _ = run_cli(
                ["qq", "test-message", "/钓鱼", "25", "预检", "--config", str(cfg_path), "--root", str(ROOT)]
            )
            self.assertEqual(code, 0)
            assert isinstance(fish_res, dict)
            self.assertTrue(fish_res["ok"])
            self.assertIn("海岸钓鱼 25 分钟预检通过", fish_res["reply_segments"][0]["data"]["text"])

    def test_webhook_notification_formatting(self) -> None:
        msg = format_webhook_notification(
            {"event": "maapetit.job.finished", "job": "j1", "status": "failed", "error": "window not found"}
        )
        self.assertIn("❌", msg)
        self.assertIn("j1", msg)
        self.assertIn("window not found", msg)

    async def test_webhook_dispatch_worker_endpoint_security_and_handoff(self) -> None:
        from maapetit.cli.jobs import _try_remote_dispatch_worker

        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp) / "jobs"
            valid_jdir = jobs_dir / "20261212-000001-abcd"
            valid_jdir.mkdir(parents=True)
            (valid_jdir / "job.json").write_text(json.dumps({"id": "20261212-000001-abcd"}), encoding="utf-8")

            outside_dir = Path(tmp) / "outside"
            outside_dir.mkdir(parents=True)
            (outside_dir / "job.json").write_text(json.dumps({"id": "evil"}), encoding="utf-8")

            cfg = QQBotConfig()
            cfg.webhook = WebhookConfig(enabled=True, host="127.0.0.1", port=0, path="/maapetit-hook", secret="sec123")
            service = QQBotService(cfg, root=ROOT)

            wh = WebhookServer(cfg.webhook, service._on_webhook_payload, on_dispatch=service._on_dispatch_worker)
            await wh.start()
            dispatch_url = f"http://127.0.0.1:{wh.bound_port}/maapetit-dispatch"
            try:
                with mock.patch.dict(os.environ, {"MAAPETIT_CLI_JOBS_DIR": str(jobs_dir)}), mock.patch(
                    "maapetit.cli.qq_bot.spawn_worker_for_job_dir", return_value=42424
                ) as mock_spawn:
                    # Rejects missing/wrong token
                    pid_bad_tok = await asyncio.to_thread(_try_remote_dispatch_worker, dispatch_url, valid_jdir, token="wrong")
                    self.assertIsNone(pid_bad_tok)
                    self.assertEqual(mock_spawn.call_count, 0)

                    # Rejects directory outside jobs_root()
                    pid_outside = await asyncio.to_thread(_try_remote_dispatch_worker, dispatch_url, outside_dir, token="sec123")
                    self.assertIsNone(pid_outside)
                    self.assertEqual(mock_spawn.call_count, 0)

                    # Succeeds for valid job dir inside jobs_root()
                    pid_ok = await asyncio.to_thread(_try_remote_dispatch_worker, dispatch_url, valid_jdir, token="sec123")
                    self.assertEqual(pid_ok, 42424)
                    mock_spawn.assert_called_once_with(valid_jdir.resolve())
            finally:
                await wh.close()


if __name__ == "__main__":
    unittest.main()
