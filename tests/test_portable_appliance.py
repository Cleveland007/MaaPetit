"""Unit tests for portable cooking appliance deployment & stowing."""
from __future__ import annotations

from typing import Any

import numpy as np

from maapetit.agent.action import portable_appliance as pa
from maapetit.agent.daily.runtime import OCRHit


class _FakeJob:
    succeeded = True

    def wait(self) -> "_FakeJob":
        return self


class _FakeController:
    def __init__(self) -> None:
        self.key_events: list[tuple[str, int]] = []

    def post_key_down(self, vk: int) -> _FakeJob:
        self.key_events.append(("down", int(vk)))
        return _FakeJob()

    def post_key_up(self, vk: int) -> _FakeJob:
        self.key_events.append(("up", int(vk)))
        return _FakeJob()


class _FakeVision:
    auto_cook_ready = True

    def __init__(self, cook_open_fn) -> None:
        self._cook_open_fn = cook_open_fn

    def detect_cook_button(self, frame: np.ndarray | None):
        return object() if self._cook_open_fn() else None


class _FakeRuntime:
    """Deterministic state-machine simulating real 《星布谷地》 backpack, 3D preview & overworld."""

    def __init__(
        self,
        *,
        items: list[str],
        red_first_attempt: bool = False,
        green_after_rotate: bool = False,
        drop_label_on_place_btn: bool = False,
        initial_state: str = "overworld",
        interact_label: str = "烹饪",
        require_step_forward: bool = True,
        fresh_cooking_ui: bool = True,
    ) -> None:
        self.items = list(items)
        self.red_first_attempt = red_first_attempt
        self.green_after_rotate = green_after_rotate
        self.drop_label_on_place_btn = drop_label_on_place_btn
        self.interact_label = interact_label
        self.require_step_forward = require_step_forward
        self.fresh_cooking_ui = fresh_cooking_ui

        self.state = initial_state  # "overworld" | "backpack_other" | "backpack_furniture" | "preview" | "cooking"
        self.selected_idx: int | None = None
        self.placed_item: str | None = None
        self.in_interact_range: bool = initial_state == "cooking"
        self.place_attempts = 0
        self.rotated_this_attempt = False
        self.stopped = False
        self.logs: list[str] = []
        self.clicks: list[tuple[int, int]] = []
        self.keys: list[int] = []
        self.controller = _FakeController()

        orig_up = self.controller.post_key_up

        def _on_key_up(vk: int) -> _FakeJob:
            job = orig_up(vk)
            if int(vk) == pa.VK_F and self.state == "overworld" and self.placed_item is not None:
                self.placed_item = None
                self.in_interact_range = False
            elif int(vk) == pa.VK_W and self.state == "overworld" and self.placed_item is not None:
                self.in_interact_range = True
            return job

        self.controller.post_key_up = _on_key_up  # type: ignore[method-assign]

    def log(self, text: str, **_kwargs: Any) -> None:
        self.logs.append(text)

    def sleep(self, _seconds: float) -> None:
        return None

    def _is_grid_red(self) -> bool:
        if not self.red_first_attempt or self.place_attempts > 1:
            return False
        return not (self.green_after_rotate and self.rotated_this_attempt)

    def capture(self) -> np.ndarray:
        frame = np.full((720, 1280, 3), (212, 232, 238), dtype=np.uint8)
        if self.state == "backpack_furniture":
            for idx in range(min(len(self.items), len(pa.BACKPACK_GRID_XS))):
                cx = pa.BACKPACK_GRID_XS[idx]
                cy = pa.BACKPACK_GRID_YS[0]
                frame[cy - 20 : cy + 20, cx - 20 : cx + 20] = (40, 140, 220)
                frame[cy - 10 : cy + 10, cx - 10 : cx + 10] = (230, 190, 60)
        elif self.state == "preview":
            rx, ry, rw, rh = pa.PREVIEW_FOOTPRINT_ROI
            if self._is_grid_red():
                # Paint bright red BGR (40, 40, 220) across part of footprint ROI
                frame[ry + 20 : ry + 80, rx + 50 : rx + 250] = (40, 40, 220)
            else:
                # Paint bright green BGR (40, 220, 90) across part of footprint ROI
                frame[ry + 20 : ry + 80, rx + 50 : rx + 250] = (40, 220, 90)
        return frame

    def press_key(self, vk: int, *, post_delay: float = 0.0) -> bool:
        self.keys.append(int(vk))
        if vk == pa.VK_E:
            if self.state == "overworld":
                self.state = "backpack_other"
            elif self.state.startswith("backpack"):
                self.state = "overworld"
        elif vk == pa.VK_Q:
            if self.state == "preview":
                self.rotated_this_attempt = True
        elif vk == pa.VK_ESCAPE:
            if self.state == "preview":
                # Real game returns to Backpack `家具` menu on Esc from preview!
                self.state = "backpack_furniture"
            elif self.state in ("cooking", "backpack_other", "backpack_furniture"):
                self.state = "overworld"
        elif vk == pa.VK_F:
            if self.state == "preview":
                if not self._is_grid_red() and self.selected_idx is not None:
                    self.placed_item = self.items[self.selected_idx]
                    self.in_interact_range = not self.require_step_forward
                    # Real game returns to Backpack `家具` menu after confirming `[F] 确定`!
                    self.state = "backpack_furniture"
            elif self.state == "overworld" and self.placed_item is not None and self.in_interact_range:
                self.state = "cooking"
        return True

    def click(self, x: int, y: int, *, post_delay: float = 0.0) -> bool:
        self.clicks.append((int(x), int(y)))
        if self.state == "backpack_other":
            if abs(x - pa.BACKPACK_FURNITURE_TAB_PT[0]) <= 30 and abs(y - pa.BACKPACK_FURNITURE_TAB_PT[1]) <= 30:
                self.state = "backpack_furniture"
                self.selected_idx = 0 if self.items else None
                return True
        if self.state == "backpack_furniture":
            for idx, sx in enumerate(pa.BACKPACK_GRID_XS):
                if abs(x - sx) <= 28 and abs(y - pa.BACKPACK_GRID_YS[0]) <= 28:
                    if idx < len(self.items):
                        self.selected_idx = idx
                    return True
            if 640 <= x <= 860 and 440 <= y <= 501 and self.selected_idx is not None:
                self.place_attempts += 1
                self.rotated_this_attempt = False
                self.state = "preview"
                return True
            if abs(x - pa.BACKPACK_CLOSE_PT[0]) <= 25 and abs(y - pa.BACKPACK_CLOSE_PT[1]) <= 25:
                self.state = "overworld"
                return True
        return True

    def find_text(self, keywords, *, roi=None, frame=None):
        kws = (keywords,) if isinstance(keywords, str) else tuple(keywords)

        def _hit(text: str, box: tuple[int, int, int, int]) -> OCRHit | None:
            for kw in kws:
                if kw and kw in text:
                    return OCRHit(text=text, box=box, score=0.99)
            return None

        if self.state == "backpack_other":
            if roi == pa.BACKPACK_HEADER_ROI:
                return _hit("消耗品", (920, 15, 70, 32))
            return None

        if self.state == "backpack_furniture":
            if roi == pa.BACKPACK_HEADER_ROI:
                return _hit("家具", (920, 15, 70, 32))
            if roi == pa.BACKPACK_DETAIL_TITLE_ROI and self.selected_idx is not None:
                return _hit(self.items[self.selected_idx], (680, 215, 110, 36))
            if roi == pa.BACKPACK_PLACE_BTN_ROI and self.selected_idx is not None:
                label = "丢在地上" if self.drop_label_on_place_btn else "摆放装饰"
                return _hit(label, (660, 452, 180, 44))
            return None

        if self.state == "preview":
            if roi == pa.PREVIEW_CONTROLS_ROI:
                return _hit("确定", (1050, 560, 120, 40))
            if roi == pa.PREVIEW_LOAD_ROI:
                return _hit("区域负荷", (1100, 30, 120, 32))
            return None

        if self.state == "overworld" and self.placed_item is not None and self.in_interact_range:
            if roi is not None and roi[0] >= 850 and roi[1] >= 300:
                return _hit(self.interact_label, (880, 400, 120, 36))
            return None

        if self.state == "cooking":
            if self.fresh_cooking_ui and roi == pa.COOKING_TOP_BAR_ROI:
                return _hit("烹饪能力", (1040, 30, 120, 36))
            if not self.fresh_cooking_ui and roi == pa.COOKING_START_ROI:
                return _hit("开始烹饪", (1050, 645, 160, 48))
            return None

        return None


def test_slot_is_occupied_separates_icons_from_empty_cream() -> None:
    frame = np.full((720, 1280, 3), (212, 232, 238), dtype=np.uint8)
    cx0, cy0 = pa.BACKPACK_GRID_XS[0], pa.BACKPACK_GRID_YS[0]
    frame[cy0 - 18 : cy0 + 18, cx0 - 18 : cx0 + 18] = (50, 140, 215)
    frame[cy0 - 8 : cy0 + 8, cx0 - 8 : cx0 + 8] = (230, 195, 70)
    cx1, cy1 = pa.BACKPACK_GRID_XS[1], pa.BACKPACK_GRID_YS[0]
    frame[cy1 - 18 : cy1 + 18, cx1 - 18 : cx1 + 18] = (204, 224, 230)

    assert pa.slot_is_occupied(frame, cx0, cy0) is True
    assert pa.slot_is_occupied(frame, cx1, cy1) is False


def test_detect_placement_grid_status_green_vs_red() -> None:
    rx, ry, rw, rh = pa.PREVIEW_FOOTPRINT_ROI
    red_frame = np.full((720, 1280, 3), (120, 120, 120), dtype=np.uint8)
    red_frame[ry + 10 : ry + 90, rx + 40 : rx + 260] = (35, 35, 220)
    assert pa.detect_placement_grid_status(red_frame) == "red"

    green_frame = np.full((720, 1280, 3), (120, 120, 120), dtype=np.uint8)
    green_frame[ry + 10 : ry + 90, rx + 40 : rx + 260] = (40, 225, 85)
    assert pa.detect_placement_grid_status(green_frame) == "green"


def test_deploy_real_preview_confirm_close_backpack_step_forward_and_open_cooking(monkeypatch) -> None:
    monkeypatch.setattr(pa, "_load_bgr", lambda _rel: None)
    rt = _FakeRuntime(items=["木长椅", "花环拱门", "煮锅"], require_step_forward=True, fresh_cooking_ui=True)
    vision = _FakeVision(lambda: False)  # Freshly opened cooking screen has no `开始烹饪` yet, only `烹饪能力`

    res = pa.deploy_portable_appliance(rt, target="pot", open_ui=True, vision=vision)

    assert res.succeeded is True
    assert res.appliance_matched == "煮锅"
    assert res.placed_from_backpack is True
    assert res.opened_cooking_ui is True
    assert res.stop_reason == "deployed_and_opened"
    assert rt.state == "cooking"
    # Stowed tool with R before E, stepped forward with W after closing post-place backpack
    assert pa.VK_R in rt.keys
    assert ("down", pa.VK_W) in rt.controller.key_events
    assert ("up", pa.VK_W) in rt.controller.key_events
    # Anti-drop guard: no click ever landed inside `丢在地上` pill (y >= 502)
    for cx, cy in rt.clicks:
        assert not (635 <= cx <= 870 and cy >= pa.BACKPACK_PLACE_MAX_SAFE_Y)


def test_deploy_blocks_click_if_drop_label_detected(monkeypatch) -> None:
    monkeypatch.setattr(pa, "_load_bgr", lambda _rel: None)
    rt = _FakeRuntime(items=["烹饪台"], drop_label_on_place_btn=True)
    vision = _FakeVision(lambda: False)

    res = pa.deploy_portable_appliance(rt, target="cooking_station", vision=vision)

    assert res.succeeded is False
    assert res.stop_reason == "place_button_blocked_or_missing"
    assert rt.placed_item is None


def test_deploy_rotates_with_q_on_red_grid_and_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(pa, "_load_bgr", lambda _rel: None)
    rt = _FakeRuntime(items=["烤箱"], red_first_attempt=True, green_after_rotate=True)
    vision = _FakeVision(lambda: False)

    res = pa.deploy_portable_appliance(rt, target="oven", open_ui=True, vision=vision)

    assert res.succeeded is True
    assert rt.place_attempts == 1
    assert pa.VK_Q in rt.keys
    assert rt.state == "cooking"


def test_deploy_repositions_off_plaza_when_red_even_after_rotate(monkeypatch) -> None:
    monkeypatch.setattr(pa, "_load_bgr", lambda _rel: None)
    rt = _FakeRuntime(items=["烹饪台"], red_first_attempt=True, green_after_rotate=False)
    vision = _FakeVision(lambda: False)

    res = pa.deploy_portable_appliance(rt, target="cooking_station", open_ui=True, max_place_retries=2, vision=vision)

    assert res.succeeded is True
    assert rt.place_attempts == 2
    assert rt.state == "cooking"
    assert ("down", pa.VK_S) in rt.controller.key_events
    assert ("up", pa.VK_S) in rt.controller.key_events


def test_stow_exits_cooking_and_long_presses_f(monkeypatch) -> None:
    monkeypatch.setattr(pa, "_load_bgr", lambda _rel: None)
    monkeypatch.setattr(pa, "relative_camera", lambda *_a, **_kw: None)
    rt = _FakeRuntime(items=["榨汁机"], initial_state="cooking")
    rt.placed_item = "榨汁机"
    vision = _FakeVision(lambda: False)

    res = pa.stow_portable_appliance(rt, target="juicer", stow_hold_s=0.1, vision=vision)

    assert res.succeeded is True
    assert res.stowed is True
    assert res.stop_reason == "stowed"
    assert rt.state == "overworld"
    assert rt.placed_item is None
    assert pa.VK_ESCAPE in rt.keys
    assert ("down", pa.VK_F) in rt.controller.key_events
    assert ("up", pa.VK_F) in rt.controller.key_events


def test_resolve_appliance_keywords() -> None:
    assert "煮锅" in pa.resolve_appliance_keywords("pot")
    assert "烤箱" in pa.resolve_appliance_keywords("oven")
    assert "榨汁机" in pa.resolve_appliance_keywords("juicer")
    assert "烹饪台" in pa.resolve_appliance_keywords("cooking_station")
    assert pa.resolve_appliance_keywords("pot", "我的复古炖锅") == ("我的复古炖锅",)
    any_kws = pa.resolve_appliance_keywords("any")
    assert all(k in any_kws for k in ("烹饪台", "煮锅", "烤箱", "榨汁机"))
