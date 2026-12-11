"""Comprehensive offline unit & integration tests for maapetit-cli."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock

from maapetit.cli import CLI_NAME, CLI_VERSION, main as cli_main, run_cli
from maapetit.cli.backends import LocalMaafwBackend
from maapetit.cli.compiler import (
    CliError,
    compile_plan,
    load_project_interface,
    parse_opt_assignments,
)
from maapetit.cli.manifest import COMMAND_SPECS, install_skill

ROOT = Path(__file__).resolve().parents[1]


class _FakeHostState:
    """In-memory mock of MaaPetit Rust web_server.rs for end-to-end HTTP & detached job tests."""

    def __init__(self, *, hold_running_until_stop: bool = False, complete_after_polls: int = 1):
        self.lock = threading.Lock()
        self.hold_running_until_stop = hold_running_until_stop
        self.complete_after_polls = complete_after_polls
        self.connected_payloads: list[dict] = []
        self.loaded_resources: list[list[str]] = []
        self.started_requests: list[dict] = []
        self.stop_calls: list[str] = []
        self.instances: dict[str, dict] = {}
        self.state_polls = 0
        self.windows = [
            {"handle": 0x12345, "class_name": "UnityWndClass", "window_name": "星布谷地"},
            {"handle": 0x99999, "class_name": "Notepad", "window_name": "Untitled"},
        ]
        self.fishing_stats = {"schema_version": 1, "days": {"2026-12-11": {"total": 12}}}
        self.account_state = {"current_uid": "123456", "accounts": {"123456": {}}}
        self.webhook_payloads: list[dict] = []
        self.screenshot_png = b"\x89PNG\r\n\x1a\nFAKEPNGDATA"


def _start_fake_host(state: _FakeHostState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send(self, code: int, payload) -> None:
            if isinstance(payload, str):
                body = payload.encode("utf-8")
                ctype = "text/plain; charset=utf-8"
            else:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                ctype = "application/json"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            return json.loads(raw.decode("utf-8")) if raw else None

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/ping":
                self._send(200, "pong")
                return
            if self.path == "/api/maa/windows":
                self._send(200, state.windows)
                return
            if self.path == "/api/fishing-stats":
                self._send(200, state.fishing_stats)
                return
            if self.path == "/api/account-state":
                self._send(200, state.account_state)
                return
            if self.path.startswith("/api/maa/instances/") and self.path.endswith("/screenshot"):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(state.screenshot_png)))
                self.end_headers()
                self.wfile.write(state.screenshot_png)
                return
            if self.path == "/api/maa/state":
                with state.lock:
                    state.state_polls += 1
                    for inst in state.instances.values():
                        if inst.get("is_running") and not state.hold_running_until_stop:
                            inst["_polls"] = inst.get("_polls", 0) + 1
                            if inst["_polls"] >= state.complete_after_polls:
                                inst["is_running"] = False
                                rs = inst["task_run_state"]
                                rs["overall_status"] = "Succeeded"
                                for sel_id in list(rs["statuses"].keys()):
                                    rs["statuses"][sel_id] = "succeeded"
                    snapshot = {
                        "instances": {
                            k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
                            for k, v in state.instances.items()
                        }
                    }
                self._send(200, snapshot)
                return
            self._send(404, {"error": f"not found: {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            body = self._read_json()
            if self.path == "/webhook":
                with state.lock:
                    state.webhook_payloads.append(body)
                self._send(200, {"received": True})
                return
            parts = self.path.strip("/").split("/")
            # /api/maa/instances/<id>/...
            if len(parts) >= 5 and parts[:3] == ["api", "maa", "instances"]:
                inst_id = parts[3]
                tail = "/".join(parts[4:])
                with state.lock:
                    inst = state.instances.setdefault(
                        inst_id,
                        {
                            "connected": False,
                            "resource_loaded": False,
                            "tasker_inited": False,
                            "is_running": False,
                            "task_run_state": {
                                "statuses": {},
                                "mappings": {},
                                "pending_task_ids": [],
                                "current_task_index": 0,
                                "overall_status": None,
                            },
                        },
                    )
                    if tail == "connect":
                        state.connected_payloads.append(body)
                        inst["connected"] = True
                        self._send(200, {"connId": 101})
                        return
                    if tail == "resource/load":
                        state.loaded_resources.append(body.get("paths", []))
                        inst["resource_loaded"] = True
                        self._send(200, {"resIds": [201]})
                        return
                    if tail == "tasks/start":
                        state.started_requests.append(body)
                        inst["is_running"] = True
                        inst["_polls"] = 0
                        rs = inst["task_run_state"]
                        rs["overall_status"] = "Running"
                        rs["statuses"] = {
                            t["selected_task_id"]: "running"
                            for t in body.get("tasks", [])
                            if t.get("selected_task_id")
                        }
                        self._send(200, {"taskIds": list(range(1, len(body.get("tasks", [])) + 1))})
                        return
                    if tail == "tasks/stop":
                        state.stop_calls.append(inst_id)
                        inst["is_running"] = False
                        rs = inst["task_run_state"]
                        rs["overall_status"] = "Failed"
                        for sel_id in list(rs["statuses"].keys()):
                            rs["statuses"][sel_id] = "cancelled"
                        self._send(200, {"ok": True})
                        return
            self._send(404, {"error": f"not found: {self.path}"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


class ManifestAndDiscoveryTests(unittest.TestCase):
    def test_schema_contract_and_skill_rendering(self) -> None:
        code, payload, is_raw = run_cli(["schema", "--root", str(ROOT)])
        self.assertEqual(code, 0)
        self.assertFalse(is_raw)
        assert isinstance(payload, dict)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["name"], CLI_NAME)
        self.assertEqual(payload["version"], CLI_VERSION)
        self.assertTrue(payload["interface_version"])
        self.assertEqual(len(payload["commands"]), len(COMMAND_SPECS))

        # Compact + command + effects filters
        code, compact, _ = run_cli(["schema", "--compact", "--effects", "game", "--root", str(ROOT)])
        self.assertEqual(code, 0)
        assert isinstance(compact, dict)
        names = [c["name"] for c in compact["commands"]]
        self.assertIn("run", names)
        self.assertIn("stop", names)
        self.assertNotIn("version", names)

        # Skill rendering
        code, skill_md, is_raw = run_cli(["schema", "--skill", "--root", str(ROOT)])
        self.assertEqual(code, 0)
        self.assertTrue(is_raw)
        assert isinstance(skill_md, str)
        self.assertIn("name: maapetit-cli", skill_md)
        self.assertIn("maapetit-cli doctor", skill_md)
        self.assertIn("maapetit-cli job cancel", skill_md)

    def test_install_skill_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            fake_home = Path(tmp) / "home"
            workspace.mkdir()
            fake_home.mkdir()

            # Project-local install covers all 5 agents (antigravity, workbuddy, codex, opencode, claude)
            res = install_skill("all", cwd=workspace, home=fake_home, interface_version="0.2.6-beta.1")
            self.assertTrue(res["ok"])
            self.assertEqual([t["target"] for t in res["targets"]], ["antigravity", "workbuddy", "codex", "opencode", "claude"])
            self.assertTrue(all(t["installed"] and t["changed"] for t in res["targets"]))
            self.assertTrue((workspace / ".agents" / "skills" / CLI_NAME / "SKILL.md").is_file())
            self.assertTrue((workspace / ".workbuddy" / "skills" / CLI_NAME / "SKILL.md").is_file())
            self.assertTrue((workspace / ".opencode" / "skills" / CLI_NAME / "SKILL.md").is_file())
            self.assertTrue((workspace / ".claude" / "skills" / CLI_NAME / "SKILL.md").is_file())

            # Second run is idempotent
            res2 = install_skill("all", cwd=workspace, home=fake_home, interface_version="0.2.6-beta.1")
            self.assertTrue(res2["ok"])
            self.assertTrue(all(t["installed"] and not t["changed"] for t in res2["targets"]))

            # Doctor reports up-to-date
            doc = install_skill("doctor", cwd=workspace, home=fake_home, interface_version="0.2.6-beta.1")
            self.assertTrue(doc["ok"])
            self.assertTrue(all(t["installed"] and t["current"] for t in doc["targets"]))

            # Global install writes distinct user paths for all 5 agents
            gres = install_skill("all", is_global=True, cwd=workspace, home=fake_home, interface_version="0.2.6-beta.1")
            self.assertTrue(gres["ok"])
            self.assertTrue((fake_home / ".gemini" / "config" / "skills" / CLI_NAME / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".workbuddy" / "skills" / CLI_NAME / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".codex" / "skills" / CLI_NAME / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".config" / "opencode" / "skills" / CLI_NAME / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".claude" / "skills" / CLI_NAME / "SKILL.md").is_file())

            # Comma-separated & alias targets work
            sres = install_skill("agy,wb,opencode", is_global=True, cwd=workspace, home=fake_home, interface_version="0.2.6-beta.1")
            self.assertTrue(sres["ok"])
            self.assertEqual([t["target"] for t in sres["targets"]], ["antigravity", "workbuddy", "opencode"])

    def test_tasks_list_describe_and_presets(self) -> None:
        code, res, _ = run_cli(["tasks", "list", "--root", str(ROOT)])
        self.assertEqual(code, 0)
        assert isinstance(res, dict)
        names = {t["name"] for t in res["tasks"]}
        self.assertIn("claim_mail", names)
        self.assertIn("fishing_coastal", names)
        # Developer tasks are hidden unless --all
        self.assertNotIn("daily_routine", names)

        code_all, res_all, _ = run_cli(["tasks", "list", "--all", "--root", str(ROOT)])
        self.assertEqual(code_all, 0)
        assert isinstance(res_all, dict)
        self.assertIn("daily_routine", {t["name"] for t in res_all["tasks"]})

        # Describe includes nested conditional options
        code_desc, desc, _ = run_cli(["tasks", "describe", "fishing_coastal", "--root", str(ROOT)])
        self.assertEqual(code_desc, 0)
        assert isinstance(desc, dict)
        opt_keys = [o["key"] for o in desc["options"]]
        self.assertIn("CoastalFishing_CustomStop", opt_keys)
        self.assertIn("CoastalFishing_CustomStopLimits", opt_keys)

        # Presets list & describe
        code_pl, pl, _ = run_cli(["presets", "list", "--root", str(ROOT)])
        self.assertEqual(code_pl, 0)
        assert isinstance(pl, dict)
        self.assertIn("DailyClaims", {p["name"] for p in pl["presets"]})

        code_pd, pd, _ = run_cli(["presets", "describe", "DailyClaims", "--root", str(ROOT)])
        self.assertEqual(code_pd, 0)
        assert isinstance(pd, dict)
        self.assertEqual([t["name"] for t in pd["tasks"]], [
            "claim_mail", "claim_events", "claim_footprints", "claim_encyclopedia"
        ])


class CompilerAndCheckTests(unittest.TestCase):
    def test_compile_custom_stop_nested_input_and_deep_merge(self) -> None:
        code, res, _ = run_cli([
            "run", "fishing_coastal",
            "--opt", "CoastalFishing_TargetQuality=gold_priority",
            "--opt", "CoastalFishing_CustomStop=true",
            "--opt", "CoastalFishing_CustomStopLimits.max_duration_minutes=25",
            "--global-opt", "FocusLostBehavior=Return",
            "--global-opt", "GameDisplayProfile=Fullscreen16x10",
            "--check",
            "--root", str(ROOT),
        ])
        self.assertEqual(code, 0)
        assert isinstance(res, dict)
        self.assertTrue(res["ok"])
        self.assertTrue(res["checked_only"])
        self.assertEqual(len(res["plan_sha256"]), 64)

        task = res["plan"]["tasks"][0]
        self.assertEqual(task["entry"], "MaaPetit_CoastalFishing")
        ov = task["pipeline_override"]
        self.assertEqual(ov["MaaPetit_FocusLost"]["custom_action_param"]["mode"], "return")
        self.assertEqual(ov["MaaPetit_DisplayProfile"]["custom_action_param"]["profile"], "Fullscreen16x10")
        cap = ov["MaaPetit_CoastalFishing"]["custom_action_param"]
        self.assertEqual(cap["target_quality"], "gold_priority")
        self.assertTrue(cap["custom_stop"])
        self.assertEqual(cap["custom_max_duration_minutes"], 25)
        self.assertEqual(cap["custom_target_catches"], 0)

    def test_compile_checkbox_developer_task_accumulates_sibling_modules(self) -> None:
        code, res, _ = run_cli([
            "run", "daily_routine", "--all",
            "--opt", "Daily_Modules=letter_box,activity_center",
            "--opt", "Daily_T1_Modules=[]",
            "--check",
            "--root", str(ROOT),
        ])
        self.assertEqual(code, 0)
        assert isinstance(res, dict)
        modules = res["plan"]["tasks"][0]["pipeline_override"]["MaaPetit_DailyRoutine"]["custom_action_param"]["modules"]
        self.assertTrue(modules["letter_box"])
        self.assertTrue(modules["activity_center"])
        self.assertFalse(modules["vip_card"])
        self.assertFalse(modules["scarecrow_farm"])

    def test_plan_stdin_and_expect_sha256(self) -> None:
        plan_json = json.dumps({
            "global_options": {"FocusLostBehavior": "Background"},
            "stop_on_error": True,
            "tasks": [
                {"name": "claim_mail", "options": {"Mail_DeleteRead": "keep"}},
                {"name": "claim_events"},
            ],
        })
        with mock.patch.object(sys, "stdin", io.StringIO(plan_json)):
            code, res, _ = run_cli(["run", "--plan", "-", "--check", "--root", str(ROOT)])
        self.assertEqual(code, 0)
        assert isinstance(res, dict)
        sha = res["plan_sha256"]
        self.assertEqual(len(res["plan"]["tasks"]), 2)
        self.assertTrue(res["plan"]["stop_on_error"])

        # Matching sha passes
        with mock.patch.object(sys, "stdin", io.StringIO(plan_json)):
            code2, res2, _ = run_cli(["run", "--plan", "-", "--check", "--expect-sha256", sha, "--root", str(ROOT)])
        self.assertEqual(code2, 0)
        assert isinstance(res2, dict)
        self.assertTrue(res2["ok"])

        # Mismatched sha fails cleanly
        with mock.patch.object(sys, "stdin", io.StringIO(plan_json)):
            code3, res3, _ = run_cli(["run", "--plan", "-", "--check", "--expect-sha256", "deadbeef", "--root", str(ROOT)])
        self.assertEqual(code3, 1)
        assert isinstance(res3, dict)
        self.assertEqual(res3["code"], "sha256_mismatch")

    def test_invalid_option_rejected_with_actionable_details(self) -> None:
        code, res, _ = run_cli([
            "run", "claim_mail",
            "--opt", "Mail_DeleteRead=invalid_mode",
            "--check",
            "--root", str(ROOT),
        ])
        self.assertEqual(code, 1)
        assert isinstance(res, dict)
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "invalid_option")
        self.assertIn("keep", res["details"]["allowed"])

    def test_instance_loads_saved_mxu_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            # Symlink interface & definitions from real repo so config/ is isolated
            for name in ("interface.json", "options", "tasks", "resource"):
                (fake_root / name).symlink_to(ROOT / name)
            cfg_dir = fake_root / "config"
            cfg_dir.mkdir()
            (cfg_dir / "mxu-MaaPetit.json").write_text(
                json.dumps({
                    "globalOptionValues": {
                        "FocusLostBehavior": {"type": "select", "caseName": "Background"},
                    },
                    "instances": [
                        {
                            "id": "inst-1",
                            "name": "日常",
                            "tasks": [
                                {
                                    "taskName": "claim_mail",
                                    "enabled": True,
                                    "optionValues": {
                                        "Mail_DeleteRead": {"type": "select", "caseName": "delete"},
                                    },
                                },
                                {"taskName": "claim_events", "enabled": False},
                            ],
                        }
                    ],
                }),
                encoding="utf-8",
            )
            code, res, _ = run_cli(["run", "--instance", "日常", "--check", "--root", str(fake_root)])
            self.assertEqual(code, 0)
            assert isinstance(res, dict)
            self.assertEqual([t["name"] for t in res["plan"]["tasks"]], ["claim_mail"])
            cap = res["plan"]["tasks"][0]["pipeline_override"]["MaaPetit_ClaimMail"]["custom_action_param"]
            self.assertTrue(cap["delete_read_mail"])
            self.assertEqual(
                res["plan"]["tasks"][0]["pipeline_override"]["MaaPetit_FocusLost"]["custom_action_param"]["mode"],
                "background",
            )

    def test_parse_opt_assignments_handles_json_and_dotted_fields(self) -> None:
        parsed = parse_opt_assignments([
            "A=true",
            "B=[\"x\",\"y\"]",
            "C.foo=123",
            "C.bar=hello",
        ])
        self.assertEqual(parsed, {"A": True, "B": ["x", "y"], "C": {"foo": "123", "bar": "hello"}})

    def test_preset_multi_task_routes_option_to_matching_task(self) -> None:
        code, res, _ = run_cli([
            "run", "--preset", "DailyClaims",
            "--opt", "Mail_DeleteRead=delete",
            "--check",
            "--root", str(ROOT),
        ])
        self.assertEqual(code, 0)
        assert isinstance(res, dict)
        self.assertTrue(res["ok"])
        mail_task = next(t for t in res["plan"]["tasks"] if t["name"] == "claim_mail")
        self.assertTrue(
            mail_task["pipeline_override"]["MaaPetit_ClaimMail"]["custom_action_param"]["delete_read_mail"]
        )

        # Typo option not belonging to any task in the preset still fails
        bad_code, bad_res, _ = run_cli([
            "run", "--preset", "DailyClaims",
            "--opt", "NonExistentOpt=1",
            "--check",
            "--root", str(ROOT),
        ])
        self.assertEqual(bad_code, 1)
        assert isinstance(bad_res, dict)
        self.assertEqual(bad_res["code"], "unknown_option")


class LocalBackendMockTests(unittest.TestCase):
    def test_local_backend_runs_tasks_isolates_stdout_and_handles_stop(self) -> None:
        posted_tasks: list[tuple[str, dict]] = []
        stop_called = threading.Event()
        callback_drained = threading.Event()
        callback_drained.set()

        class FakeJob:
            def __init__(self, succeeded: bool = True):
                self.succeeded = succeeded

            def wait(self):
                return self

            def get(self):
                return SimpleNamespace(status=SimpleNamespace(succeeded=self.succeeded))

        class FakeLibrary:
            @staticmethod
            def open(_path):
                return True

        class FakeResource:
            def post_bundle(self, _path):
                return FakeJob(True)

            def register_custom_action(self, _name, _handler):
                return True

            def register_custom_recognition(self, _name, _handler):
                return True

        class FakeWin32Controller:
            def __init__(self, hwnd, cap, mouse, kbd):
                self.hwnd = hwnd
                self.cap = cap

            def set_screenshot_target_short_side(self, _v):
                pass

            def post_connection(self):
                return FakeJob(True)

        class FakeToolkit:
            @staticmethod
            def find_desktop_windows():
                return [SimpleNamespace(hwnd=0x5678, class_name="UnityWndClass", window_name="星布谷地")]

        class FakeTasker:
            @staticmethod
            def set_log_dir(_path):
                pass

            def bind(self, _res, _ctrl):
                return True

            def post_task(self, entry, override):
                # Noisy stdout inside task execution must not leak into real stdout
                print(f"noisy agent log for {entry}")
                posted_tasks.append((entry, override))
                return FakeJob(True)

            def post_stop(self):
                stop_called.set()
                return FakeJob(True)

        fake_maa = ModuleType("maa")
        fake_lib_mod = ModuleType("maa.library")
        fake_lib_mod.Library = FakeLibrary  # type: ignore[attr-defined]
        fake_res_mod = ModuleType("maa.resource")
        fake_res_mod.Resource = FakeResource  # type: ignore[attr-defined]
        fake_ctrl_mod = ModuleType("maa.controller")
        fake_ctrl_mod.Win32Controller = FakeWin32Controller  # type: ignore[attr-defined]
        fake_tk_mod = ModuleType("maa.toolkit")
        fake_tk_mod.Toolkit = FakeToolkit  # type: ignore[attr-defined]
        fake_tasker_mod = ModuleType("maa.tasker")
        fake_tasker_mod.Tasker = FakeTasker  # type: ignore[attr-defined]
        fake_def_mod = ModuleType("maa.define")
        fake_def_mod.MaaWin32ScreencapMethodEnum = SimpleNamespace(FramePool=2, ScreenDC=32, PrintWindow=16)  # type: ignore[attr-defined]
        fake_def_mod.MaaWin32InputMethodEnum = SimpleNamespace(Seize=1)  # type: ignore[attr-defined]

        fake_modules = {
            "maa": fake_maa,
            "maa.library": fake_lib_mod,
            "maa.resource": fake_res_mod,
            "maa.controller": fake_ctrl_mod,
            "maa.toolkit": fake_tk_mod,
            "maa.tasker": fake_tasker_mod,
            "maa.define": fake_def_mod,
        }

        interface = load_project_interface(ROOT)
        plan = compile_plan(
            ROOT,
            interface,
            task_names=["claim_mail", "claim_events"],
            controller_name="petit_windows",
        )

        fake_reg_mod = ModuleType("maapetit.agent.registration")

        from contextlib import contextmanager

        @contextmanager
        def fake_local_reg(_res):
            yield {"dummy": SimpleNamespace(callback_finished=callback_drained)}

        fake_reg_mod.local_registration = fake_local_reg  # type: ignore[attr-defined]
        fake_modules["maapetit.agent.registration"] = fake_reg_mod

        captured_stdout = io.StringIO()
        captured_stderr = io.StringIO()
        events: list[dict] = []

        with (
            mock.patch.dict(sys.modules, fake_modules),
            mock.patch("maapetit.cli.backends._import_all_agent_modules"),
            mock.patch.object(sys, "stdout", captured_stdout),
            mock.patch.object(sys, "stderr", captured_stderr),
        ):
            backend = LocalMaafwBackend(ROOT)
            result = backend.run_plan(interface, plan, on_event=events.append)

        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "completed")
        self.assertIn("completed: 2/2 tasks", result["summary"])
        self.assertEqual([e for e, _ in posted_tasks], ["MaaPetit_ClaimMail", "MaaPetit_ClaimEvents"])
        self.assertEqual(captured_stdout.getvalue(), "")
        self.assertIn("noisy agent log", captured_stderr.getvalue())
        self.assertTrue(stop_called.is_set())
        self.assertEqual(events[0]["event"], "plan_started")
        self.assertEqual(events[-1]["event"], "plan_finished")


class RemoteHostAndDetachedJobTests(unittest.TestCase):
    def test_remote_host_doctor_windows_run_stats_and_stop(self) -> None:
        state = _FakeHostState(hold_running_until_stop=False, complete_after_polls=1)
        server, url = _start_fake_host(state)
        try:
            with tempfile.TemporaryDirectory() as jobs_tmp, mock.patch.dict(
                os.environ, {"MAAPETIT_CLI_JOBS_DIR": jobs_tmp}
            ):
                code_doc, doc, _ = run_cli(["doctor", "--host", url, "--controller", "petit_windows", "--root", str(ROOT)])
                self.assertEqual(code_doc, 0)
                assert isinstance(doc, dict)
                self.assertTrue(doc["ok"])
                self.assertTrue(doc["host"]["reachable"])
                self.assertEqual(len(doc["windows"]["windows"]), 1)

                code_win, win, _ = run_cli(["windows", "--host", url, "--controller", "petit_windows", "--root", str(ROOT)])
                self.assertEqual(code_win, 0)
                assert isinstance(win, dict)
                self.assertEqual(win["windows"][0]["handle"], 0x12345)

                code_run, run_res, _ = run_cli([
                    "run", "claim_mail",
                    "--host", url,
                    "--controller", "petit_windows",
                    "--instance", "agent-1",
                    "--webhook", f"{url}/webhook",
                    "--root", str(ROOT),
                ])
                self.assertEqual(code_run, 0)
                assert isinstance(run_res, dict)
                self.assertTrue(run_res["ok"])
                self.assertEqual(run_res["status"], "completed")
                self.assertIn("completed: 1/1 tasks", run_res["summary"])
                self.assertTrue(run_res["webhook_delivery"]["delivered"])
                self.assertEqual(len(state.webhook_payloads), 1)
                self.assertEqual(state.webhook_payloads[0]["event"], "maapetit.run.finished")
                self.assertEqual(len(state.connected_payloads), 1)
                self.assertEqual(len(state.started_requests), 1)

                shot_file = Path(jobs_tmp) / "shot.png"
                code_shot, shot_res, _ = run_cli([
                    "screenshot",
                    "--host", url,
                    "--instance", "agent-1",
                    "--out", str(shot_file),
                    "--base64",
                ])
                self.assertEqual(code_shot, 0)
                assert isinstance(shot_res, dict)
                self.assertTrue(shot_res["ok"])
                self.assertEqual(shot_file.read_bytes(), state.screenshot_png)
                self.assertTrue(shot_res.get("base64"))

                code_stats, stats_res, _ = run_cli(["stats", "all", "--host", url, "--root", str(ROOT)])
                self.assertEqual(code_stats, 0)
                assert isinstance(stats_res, dict)
                self.assertEqual(stats_res["account"]["current_uid"], "123456")

                code_stop, stop_res, _ = run_cli(["stop", "--host", url, "--instance", "agent-1"])
                self.assertEqual(code_stop, 0)
                assert isinstance(stop_res, dict)
                self.assertIn("agent-1", state.stop_calls)
        finally:
            server.shutdown()
            server.server_close()

    def test_detached_job_lifecycle_wait_stall_and_graceful_cancel(self) -> None:
        # 1. Detached job that completes cleanly
        state_ok = _FakeHostState(hold_running_until_stop=False, complete_after_polls=2)
        server_ok, url_ok = _start_fake_host(state_ok)
        try:
            with tempfile.TemporaryDirectory() as jobs_tmp, mock.patch.dict(
                os.environ, {"MAAPETIT_CLI_JOBS_DIR": jobs_tmp}
            ):
                code, started, _ = run_cli([
                    "run", "claim_mail",
                    "--host", url_ok,
                    "--controller", "petit_windows",
                    "--webhook", f"{url_ok}/webhook",
                    "--detach",
                    "--root", str(ROOT),
                ])
                self.assertEqual(code, 0)
                assert isinstance(started, dict)
                job_id = started["job"]
                self.assertEqual(started["status"], "running")

                w_code, waited, _ = run_cli(["job", "wait", job_id, "--timeout", "15", "--poll", "0.2"])
                self.assertEqual(w_code, 0)
                assert isinstance(waited, dict)
                self.assertEqual(waited["status"], "completed")
                self.assertTrue(waited["result"]["ok"])
                self.assertTrue(waited["result"]["webhook_delivery"]["delivered"])
                self.assertEqual(len(state_ok.webhook_payloads), 1)
                self.assertEqual(state_ok.webhook_payloads[0]["event"], "maapetit.job.finished")
                self.assertEqual(state_ok.webhook_payloads[0]["job"], job_id)

                l_code, listed, _ = run_cli(["job", "list"])
                self.assertEqual(l_code, 0)
                assert isinstance(listed, dict)
                self.assertEqual(listed["jobs"][0]["job"], job_id)

                ev_code, ev_logs, _ = run_cli(["job", "logs", job_id, "--stream", "events"])
                self.assertEqual(ev_code, 0)
                assert isinstance(ev_logs, dict)
                ev_names = [e["event"] for e in ev_logs["events"]]
                self.assertIn("plan_started", ev_names)
                self.assertIn("plan_finished", ev_names)
        finally:
            server_ok.shutdown()
            server_ok.server_close()

        # 2. Long-running detached job: detect stall, then gracefully cancel
        state_hold = _FakeHostState(hold_running_until_stop=True)
        server_hold, url_hold = _start_fake_host(state_hold)
        try:
            with tempfile.TemporaryDirectory() as jobs_tmp, mock.patch.dict(
                os.environ, {"MAAPETIT_CLI_JOBS_DIR": jobs_tmp}
            ):
                code, started, _ = run_cli([
                    "run", "fishing_coastal",
                    "--host", url_hold,
                    "--controller", "petit_windows",
                    "--instance", "fish-1",
                    "--detach",
                    "--root", str(ROOT),
                ])
                self.assertEqual(code, 0)
                assert isinstance(started, dict)
                job_id = started["job"]

                # Wait briefly so the worker connects and enters running poll loop
                deadline = time.monotonic() + 8.0
                while not state_hold.started_requests and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertTrue(state_hold.started_requests, "worker did not submit task to fake host")

                # Stall detection returns ok=False, stalled=True without killing the job
                st_code, stalled, _ = run_cli(["job", "wait", job_id, "--stall-after", "1", "--poll", "0.2"])
                self.assertEqual(st_code, 1)
                assert isinstance(stalled, dict)
                self.assertTrue(stalled.get("stalled"))
                self.assertEqual(stalled["status"], "running")

                # Graceful cancel stops the remote host and terminates worker cleanly
                c_code, cancelled, _ = run_cli(["job", "cancel", job_id, "--wait", "5"])
                self.assertEqual(c_code, 0)
                assert isinstance(cancelled, dict)
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertIn("fish-1", state_hold.stop_calls)
        finally:
            server_hold.shutdown()
            server_hold.server_close()

    def test_local_stats_reads_fishing_and_account_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            (fake_root / "config" / "fishing_stats" / "CN").mkdir(parents=True)
            (fake_root / "config" / "account_state.json").write_text(
                json.dumps({"current_uid": "888888", "accounts": {"888888": {"name": "tester"}}}),
                encoding="utf-8",
            )
            (fake_root / "config" / "fishing_stats" / "CN" / "888888.json").write_text(
                json.dumps({
                    "schema_version": 1,
                    "days": {
                        "2026-12-09": {"total": 5},
                        "2026-12-10": {"total": 7},
                        "2026-12-11": {"total": 9},
                    },
                }),
                encoding="utf-8",
            )
            code, res, _ = run_cli(["stats", "all", "--days", "2", "--account", "888888", "--root", str(fake_root)])
            self.assertEqual(code, 0)
            assert isinstance(res, dict)
            self.assertEqual(res["account"]["current_uid"], "888888")
            days = res["fishing"]["accounts"]["CN:888888"]["days"]
            self.assertEqual(sorted(days.keys()), ["2026-12-10", "2026-12-11"])

    def test_main_emits_single_json_line_on_stdout(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            exit_code = cli_main(["version", "--root", str(ROOT)])
        self.assertEqual(exit_code, 0)
        lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        parsed = json.loads(lines[0])
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["name"], CLI_NAME)


if __name__ == "__main__":
    unittest.main()
