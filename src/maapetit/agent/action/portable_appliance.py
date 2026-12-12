"""Portable cooking appliance deployment & stowing for 《星布谷地》(Petit Planet).

Allows AI agents and automated cooking workflows to carry a cooking appliance
(烹饪台 / 煮锅 / 烤箱 / 榨汁机) in the backpack's Furniture (`家具`) tab, deploy it
on demand in front of the player, open the cooking screen, and stow it cleanly
back into the backpack (long-press `F`) once finished.

Calibrated end-to-end against real 《星布谷地》 1280x720 gameplay:
- Stows held tools (`R`) before opening backpack (`E`) to avoid the
  `当前状态无法打开界面` block while holding fishing rod / tools.
- Strictly verifies `摆放装饰` inside the upper detail pill (`y < 502`) and refuses
  to click `丢在地上` / `丢弃` (`y >= 500`) under all circumstances.
- Handles the real 3D placement preview mode (`[Q] 旋转90° [E]`, `[F] 确定`,
  `[Esc] 退出`) via keyboard only (mouse is locked in preview):
  - Classifies the ground footprint grid as valid (`green`) vs blocked (`red`)
    via calibrated HSV ratios (`0.08+` vs `0.0000` separation).
  - Tries `Q` 90° rotation before exiting preview (`Esc`) + backpack (`Esc`) to
    reposition off non-buildable plaza tiles or obstacles.
  - Closes the post-placement backpack (`Esc`) that the game automatically
    reopens after `[F] 确定`, then takes a short `0.30s` step forward (`W`) into
    `[F] 烹饪` interaction range.
- Detects both recipe-selected (`开始烹饪`) and freshly-opened (`烹饪能力` / `简单`)
  cooking screens.
- Guarantees `VK_F` and movement keys are released in `try/finally` blocks even
  when stopped mid-action.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time as wall_time
from typing import Any

import cv2
import numpy as np
from maa.custom_action import CustomAction

from maapetit.agent.client_config import parse_custom_param
from maapetit.agent.cooking_vision import CookingVision
from maapetit.agent.daily.runtime import Runtime
from maapetit.agent.navigation.beacon_nav import (
    INTERACT_F_ROI,
    INTERACT_F_THRESHOLD,
    VK_A,
    VK_D,
    VK_F,
    VK_S,
    VK_W,
    _load_bgr,
    _match_template,
)
from maapetit.agent.navigation.controller import relative_camera
from maapetit.agent.registration import agent_action
from maapetit.agent.task_control import task_time

VK_ESCAPE = 27
VK_E = ord("E")
VK_Q = ord("Q")
VK_R = ord("R")

# Calibrated 1280x720 backpack & furniture UI ROIs from real 《星布谷地》 screenshots.
BACKPACK_HEADER_ROI = (890, 5, 220, 62)
BACKPACK_CLOSE_PT = (1222, 29)
BACKPACK_FURNITURE_TAB_PT = (1221, 447)  # 5th vertical icon (wardrobe) on right tab rail.
BACKPACK_SEARCH_BTN_PT = (1223, 678)

# 4 columns x 8 rows square grid of circular furniture slots.
BACKPACK_GRID_XS: tuple[int, ...] = (932, 1002, 1073, 1143)
BACKPACK_GRID_YS: tuple[int, ...] = (100, 170, 240, 310, 380, 450, 520, 590)
BACKPACK_GRID_SWIPE_UP = (1038, 540, 1038, 180)

# Left detail card (cream panel when a furniture item is selected).
BACKPACK_DETAIL_TITLE_ROI = (600, 195, 260, 75)
BACKPACK_PLACE_BTN_ROI = (635, 438, 235, 68)
BACKPACK_PLACE_BTN_FALLBACK = (749, 475)
BACKPACK_PLACE_MAX_SAFE_Y = 502  # Lower pill `丢在地上` starts at y=506; never click below this.

# 3D Placement Preview ROIs (calibrated from real 1280x720 screenshots).
PREVIEW_CONTROLS_ROI = (945, 440, 325, 250)  # `[Q] 旋转90° [E]`, `[F] 确定`, `[Esc] 退出`
PREVIEW_LOAD_ROI = (1080, 12, 190, 78)  # `区域负荷`
PREVIEW_FOOTPRINT_ROI = (480, 290, 300, 120)  # Ground grid under ghost furniture
FOOTPRINT_MIN_RATIO = 0.02

# Cooking UI ROIs (supports both freshly opened recipe grid and recipe-selected screen).
COOKING_TOP_BAR_ROI = (20, 10, 1240, 100)  # `简单` | `烹饪能力`
COOKING_START_ROI = (960, 600, 310, 110)  # `开始烹饪`

# Slot occupancy thresholds calibrated against real 1280x720 backpack screenshots
# (occupied: std ~40+, sat>35 ratio ~0.88+; empty cream circles: std ~12, sat>35 ratio 0.00).
SLOT_PATCH_HALF = 22
SLOT_OCCUPIED_SAT_RATIO_MIN = 0.12
SLOT_OCCUPIED_STD_MIN = 22.0

# Keywords for OCR matching & safety guards.
BACKPACK_OPEN_KEYWORDS: tuple[str, ...] = (
    "家具",
    "消耗品",
    "材料",
    "鱼",
    "工具",
    "服饰",
    "默认顺序",
    "筛选",
    "便携餐食包",
    "Furniture",
    "Backpack",
)
FURNITURE_TAB_KEYWORDS: tuple[str, ...] = ("家具", "Furniture")
PLACE_BTN_KEYWORDS: tuple[str, ...] = ("摆放装饰", "摆放", "Place")
FORBIDDEN_DROP_KEYWORDS: tuple[str, ...] = ("丢在地上", "丢弃", "销毁", "扔掉", "Drop", "Discard")
PREVIEW_UI_KEYWORDS: tuple[str, ...] = ("旋转90", "旋转", "确定", "退出", "区域负荷", "Rotate", "Confirm")
PLACEMENT_BLOCKED_KEYWORDS: tuple[str, ...] = ("无法摆放", "无法放置", "空间不足", "位置受阻", "障碍", "不能摆放", "Cannot place")
COOKING_START_KEYWORDS: tuple[str, ...] = ("开始烹饪", "Cook")
COOKING_TOP_KEYWORDS: tuple[str, ...] = ("烹饪能力", "简单", "招牌", "宴客", "秘制", "Cooking")
DEFAULT_INTERACT_KEYWORDS: tuple[str, ...] = (
    "烹饪",
    "开始烹饪",
    "使用",
    "煮锅",
    "烤箱",
    "榨汁机",
    "烹饪台",
    "灶台",
    "料理",
    "Cook",
    "Use",
)

APPLIANCE_ALIASES: dict[str, tuple[str, ...]] = {
    "cooking_station": ("烹饪台", "灶台", "料理台", "Cooking Station"),
    "pot": ("煮锅", "烹饪锅", "炖锅", "Cooking Pot", "Pot"),
    "oven": ("烤箱", "烤炉", "烘焙烤箱", "Oven"),
    "juicer": ("榨汁机", "果汁机", "搅拌机", "Juicer"),
}
ALL_APPLIANCE_NAMES: tuple[str, ...] = tuple(
    name for names in APPLIANCE_ALIASES.values() for name in names
)

SWEEP_YAW_DELTAS: tuple[int, ...] = (0, 160, -320, 480, -640)
# Repositioning steps when current ground is non-buildable (e.g. central stone plaza).
REPOSITION_STEPS: tuple[tuple[tuple[int, float], ...], ...] = (
    ((VK_S, 1.8), (VK_A, 1.2)),
    ((VK_S, 1.6), (VK_D, 1.4)),
    ((VK_A, 1.8),),
    ((VK_D, 2.0),),
    ((VK_W, 1.6), (VK_A, 1.2)),
)


@dataclass(frozen=True)
class PortableApplianceResult:
    succeeded: bool
    action: str  # "deploy" | "stow" | "roundtrip"
    appliance_matched: str
    stop_reason: str
    placed_from_backpack: bool = False
    opened_cooking_ui: bool = False
    stowed: bool = False


def normalize_appliance_target(target: object) -> str:
    text = str(target or "").strip().lower()
    if text in APPLIANCE_ALIASES or text == "any":
        return text
    return "cooking_station"


def resolve_appliance_keywords(target: str = "cooking_station", custom_name: str = "") -> tuple[str, ...]:
    """Return ordered furniture-name keywords to match in the backpack detail card."""
    custom = str(custom_name or "").strip()
    if custom:
        return (custom,)
    norm = normalize_appliance_target(target)
    if norm == "any":
        return ALL_APPLIANCE_NAMES
    return APPLIANCE_ALIASES[norm]


def slot_is_occupied(frame: np.ndarray | None, cx: int, cy: int) -> bool:
    """Fast (<0.1ms) check separating occupied furniture slots from empty cream circles."""
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[2] < 3:
        return False
    h, w = frame.shape[:2]
    x0 = max(0, cx - SLOT_PATCH_HALF)
    x1 = min(w, cx + SLOT_PATCH_HALF)
    y0 = max(0, cy - SLOT_PATCH_HALF)
    y1 = min(h, cy + SLOT_PATCH_HALF)
    if x1 - x0 < 16 or y1 - y0 < 16:
        return False
    patch = frame[y0:y1, x0:x1]
    if float(np.std(patch)) >= SLOT_OCCUPIED_STD_MIN:
        return True
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    sat_ratio = float(np.mean(hsv[:, :, 1] > 35))
    return sat_ratio >= SLOT_OCCUPIED_SAT_RATIO_MIN


def detect_placement_grid_status(frame: np.ndarray | None) -> str:
    """Classify 3D placement preview footprint grid as `'green'` (valid), `'red'` (blocked), or `'unknown'`.

    Calibrated on real 1280x720 captures:
    - Plaza blocked red grid: red_ratio ~0.086..0.094, green_ratio 0.000
    - Grass valid green grid: red_ratio 0.000, green_ratio ~0.081
    """
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[2] < 3:
        return "unknown"
    rx, ry, rw, rh = PREVIEW_FOOTPRINT_ROI
    if frame.shape[0] < ry + rh or frame.shape[1] < rx + rw:
        return "unknown"
    roi = frame[ry : ry + rh, rx : rx + rw]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    # Strict scarlet red (s >= 145) avoids false-triggering on pink/magenta sand beaches.
    red_ratio = float(np.mean(((h <= 8) | (h >= 173)) & (s >= 145) & (v >= 135)))
    green_ratio = float(np.mean((h >= 34) & (h <= 72) & (s >= 120) & (v >= 140)))
    if green_ratio >= FOOTPRINT_MIN_RATIO and green_ratio >= red_ratio:
        return "green"
    if red_ratio >= FOOTPRINT_MIN_RATIO and red_ratio > green_ratio:
        return "red"
    return "unknown"


def _hit_center_xy(hit: Any) -> tuple[int, int] | None:
    if hit is None:
        return None
    center = getattr(hit, "center", None)
    if isinstance(center, (tuple, list)) and len(center) == 2:
        return (int(round(float(center[0]))), int(round(float(center[1]))))
    box = getattr(hit, "box", None)
    if isinstance(box, (tuple, list)) and len(box) == 4:
        return (
            int(round(float(box[0]) + float(box[2]) * 0.5)),
            int(round(float(box[1]) + float(box[3]) * 0.5)),
        )
    return None


def _is_backpack_open(runtime: Runtime, frame: np.ndarray | None) -> bool:
    if frame is None:
        return False
    if runtime.find_text(BACKPACK_OPEN_KEYWORDS, roi=BACKPACK_HEADER_ROI, frame=frame) is not None:
        return True
    return runtime.find_text(("默认顺序", "筛选", "摆放装饰", "丢在地上"), roi=(600, 420, 620, 290), frame=frame) is not None


def _is_furniture_tab_active(runtime: Runtime, frame: np.ndarray | None) -> bool:
    if frame is None:
        return False
    return runtime.find_text(FURNITURE_TAB_KEYWORDS, roi=BACKPACK_HEADER_ROI, frame=frame) is not None


def _is_placement_preview_open(runtime: Runtime, frame: np.ndarray | None) -> bool:
    if frame is None:
        return False
    if runtime.find_text(PREVIEW_UI_KEYWORDS, roi=PREVIEW_CONTROLS_ROI, frame=frame) is not None:
        return True
    return runtime.find_text(("区域负荷",), roi=PREVIEW_LOAD_ROI, frame=frame) is not None


def _is_cooking_ui_open(runtime: Runtime, vision: CookingVision, frame: np.ndarray | None) -> bool:
    if frame is None:
        return False
    if vision.auto_cook_ready and vision.detect_cook_button(frame) is not None:
        return True
    if runtime.find_text(COOKING_START_KEYWORDS, roi=COOKING_START_ROI, frame=frame) is not None:
        return True
    return runtime.find_text(COOKING_TOP_KEYWORDS, roi=COOKING_TOP_BAR_ROI, frame=frame) is not None


def _detect_interact_f(
    runtime: Runtime,
    frame: np.ndarray | None,
    f_tpl: np.ndarray | None,
    keywords: tuple[str, ...],
) -> tuple[int, int, str] | None:
    """Detect `[F] <label>` interaction capsule in the right-center prompt column."""
    if frame is None:
        return None
    fy: int | None = None
    if f_tpl is not None:
        f_hit = _match_template(frame, f_tpl, INTERACT_F_ROI, threshold=INTERACT_F_THRESHOLD)
        if f_hit is not None:
            fy = int(f_hit[1])
    if fy is not None:
        pill_roi = (862, max(0, fy - 24), 260, 48)
        hit = runtime.find_text(keywords, roi=pill_roi, frame=frame)
        if hit is not None:
            return (855, fy, str(getattr(hit, "text", "") or ""))
        return None
    hit = runtime.find_text(keywords, roi=(862, 330, 260, 195), frame=frame)
    if hit is not None:
        pt = _hit_center_xy(hit) or (920, 420)
        return (pt[0], pt[1], str(getattr(hit, "text", "") or ""))
    return None


def _hold_key_safe(runtime: Runtime, vk: int, duration_s: float) -> bool:
    """Press and hold a key for `duration_s`, guaranteeing release in `finally`."""
    controller = getattr(runtime, "controller", None)
    down_fn = getattr(controller, "post_key_down", None)
    up_fn = getattr(controller, "post_key_up", None)
    if not (callable(down_fn) and callable(up_fn)):
        runtime.press_key(vk, post_delay=max(0.15, float(duration_s)))
        return True

    pressed = False
    try:
        down_fn(vk).wait()
        pressed = True
        end_at = task_time.monotonic() + max(0.05, float(duration_s))
        while not runtime.stopped and task_time.monotonic() < end_at:
            remaining = end_at - task_time.monotonic()
            runtime.sleep(min(0.08, max(0.01, remaining)))
    finally:
        if pressed:
            try:
                up_fn(vk).wait()
            except Exception:
                pass
    return not runtime.stopped


def _key_vk(runtime: Runtime, action_name: str, default_vk: int) -> int:
    gk = getattr(runtime, "game_keys", None)
    if gk is not None:
        try:
            binding = gk.get(action_name)
            if binding is not None and getattr(binding, "kind", "key") == "key":
                return int(binding.code)
        except Exception:
            pass
    return default_vk


def _open_backpack_furniture(runtime: Runtime) -> bool:
    """Stow held tools if needed, open backpack (`E`), and switch to the `家具` (Furniture) tab."""
    bp_vk = _key_vk(runtime, "backpack", VK_E)
    stow_vk = _key_vk(runtime, "stow_tool", VK_R)

    frame = runtime.capture()
    if not _is_backpack_open(runtime, frame):
        for attempt in range(3):
            if runtime.stopped:
                return False
            if attempt == 0:
                # Stowing held tools (e.g. fishing rod) prevents `当前状态无法打开界面`.
                runtime.press_key(stow_vk, post_delay=0.65)
            runtime.press_key(bp_vk, post_delay=0.7)
            frame = runtime.capture()
            if _is_backpack_open(runtime, frame):
                break
            if runtime.find_text(("无法打开界面", "当前状态"), roi=(380, 120, 520, 160), frame=frame) is not None:
                runtime.press_key(stow_vk, post_delay=0.8)
        else:
            runtime.log("未能打开背包界面，无法取出便携厨具。")
            return False

    if _is_furniture_tab_active(runtime, frame):
        return True

    for _ in range(3):
        if runtime.stopped:
            return False
        runtime.click(BACKPACK_FURNITURE_TAB_PT[0], BACKPACK_FURNITURE_TAB_PT[1], post_delay=0.55)
        frame = runtime.capture()
        if _is_furniture_tab_active(runtime, frame):
            return True
    runtime.log("已打开背包但未能切换到「家具」页签。")
    return False


def _close_backpack_and_preview_safe(runtime: Runtime, *, max_attempts: int = 4) -> bool:
    """Exit placement preview (if active) and close backpack cleanly back to overworld."""
    for attempt in range(max(1, int(max_attempts))):
        if runtime.stopped:
            return False
        frame = runtime.capture()
        in_preview = _is_placement_preview_open(runtime, frame)
        in_bp = _is_backpack_open(runtime, frame)
        if not in_preview and not in_bp:
            return True
        if in_preview or attempt < 2:
            runtime.press_key(VK_ESCAPE, post_delay=0.5)
        else:
            runtime.click(BACKPACK_CLOSE_PT[0], BACKPACK_CLOSE_PT[1], post_delay=0.5)
    final_f = runtime.capture()
    return (not _is_placement_preview_open(runtime, final_f)) and (not _is_backpack_open(runtime, final_f))


def _select_appliance_in_furniture_grid(
    runtime: Runtime,
    keywords: tuple[str, ...],
    *,
    max_scroll_pages: int = 2,
) -> str | None:
    """Scan occupied furniture slots (up to `max_scroll_pages + 1` pages) and select matching appliance."""
    for page in range(max(0, int(max_scroll_pages)) + 1):
        if runtime.stopped:
            return None
        frame = runtime.capture()
        cur_hit = runtime.find_text(keywords, roi=BACKPACK_DETAIL_TITLE_ROI, frame=frame)
        if cur_hit is not None:
            return str(getattr(cur_hit, "text", "") or keywords[0])

        occupied_slots: list[tuple[int, int]] = []
        for sy in BACKPACK_GRID_YS:
            for sx in BACKPACK_GRID_XS:
                if slot_is_occupied(frame, sx, sy):
                    occupied_slots.append((sx, sy))

        if not occupied_slots and page == 0:
            occupied_slots = [(sx, BACKPACK_GRID_YS[0]) for sx in BACKPACK_GRID_XS]

        for sx, sy in occupied_slots:
            if runtime.stopped:
                return None
            runtime.click(sx, sy, post_delay=0.38)
            check = runtime.capture()
            hit = runtime.find_text(keywords, roi=BACKPACK_DETAIL_TITLE_ROI, frame=check)
            if hit is not None:
                return str(getattr(hit, "text", "") or keywords[0])

        if page < max_scroll_pages:
            swipe_fn = getattr(runtime, "swipe", None)
            if callable(swipe_fn):
                x1, y1, x2, y2 = BACKPACK_GRID_SWIPE_UP
                swipe_fn(x1, y1, x2, y2, duration_ms=350, post_delay=0.45)
            else:
                break
    return None


def _click_place_decoration_safe(runtime: Runtime) -> bool:
    """Verify and click `摆放装饰` while strictly guarding against `丢在地上`."""
    frame = runtime.capture()
    place_hit = runtime.find_text(PLACE_BTN_KEYWORDS, roi=BACKPACK_PLACE_BTN_ROI, frame=frame)
    if place_hit is None:
        runtime.log("未在详情面板检测到「摆放装饰」按钮，为防误点「丢在地上」已安全中止。")
        return False

    matched_text = str(getattr(place_hit, "text", "") or "")
    if any(bad in matched_text for bad in FORBIDDEN_DROP_KEYWORDS):
        runtime.log(f"检测到危险按钮文案「{matched_text}」，已阻止点击以防丢弃家具。")
        return False

    pt = _hit_center_xy(place_hit) or BACKPACK_PLACE_BTN_FALLBACK
    if pt[1] >= BACKPACK_PLACE_MAX_SAFE_Y:
        runtime.log(f"「摆放装饰」命中坐标 y={pt[1]} 逼近「丢在地上」区域，已安全阻止。")
        return False

    runtime.click(pt[0], pt[1], post_delay=0.75)
    return True


def _confirm_placement_in_preview(
    runtime: Runtime,
    f_tpl: np.ndarray | None,
    interact_keywords: tuple[str, ...],
) -> tuple[bool, bool]:
    """Handle real 3D placement preview (`[Q] 旋转90°`, `[F] 确定`, `[Esc] 退出`) or instant placement.

    Returns `(placed_ok, blocked)`.
    """
    f_vk = _key_vk(runtime, "interact", VK_F)
    frame = runtime.capture()

    if runtime.find_text(PLACEMENT_BLOCKED_KEYWORDS, roi=(280, 120, 720, 480), frame=frame) is not None:
        return (False, True)

    if _detect_interact_f(runtime, frame, f_tpl, interact_keywords) is not None:
        return (True, False)

    if _is_placement_preview_open(runtime, frame):
        grid = detect_placement_grid_status(frame)
        if grid == "red":
            # Try rotating 90° with Q once in case only current orientation collides.
            runtime.press_key(VK_Q, post_delay=0.45)
            frame = runtime.capture()
            grid = detect_placement_grid_status(frame)

        # Always try confirming with keyboard `F` (`[F] 确定`): harmless no-op if genuinely blocked
        # (preview stays open), and succeeds immediately even on colored/pink terrain!
        runtime.press_key(f_vk, post_delay=0.85)
        after = runtime.capture()

        if runtime.find_text(PLACEMENT_BLOCKED_KEYWORDS, roi=(280, 120, 720, 480), frame=after) is not None:
            return (False, True)

        # In real 《星布谷地》, confirming `[F] 确定` exits preview and returns to Backpack `家具` menu!
        if not _is_placement_preview_open(runtime, after):
            if _is_backpack_open(runtime, after):
                _close_backpack_and_preview_safe(runtime)
            return (True, False)

        # Still inside placement preview after pressing F -> spot is blocked (e.g. non-buildable plaza).
        return (False, True)

    # Instant placement fallback when backpack closed cleanly without preview overlay.
    if not _is_backpack_open(runtime, frame):
        return (True, False)

    return (False, False)


def _find_interact_after_place(
    runtime: Runtime,
    f_tpl: np.ndarray | None,
    interact_keywords: tuple[str, ...],
    *,
    step_forward_first: bool = False,
) -> tuple[int, int, str] | None:
    """Locate `[F] 烹饪` prompt directly ahead, after a short 0.30s step forward, or via gentle camera sweep."""
    frame = runtime.capture()
    hit = _detect_interact_f(runtime, frame, f_tpl, interact_keywords)
    if hit is not None:
        return hit

    if step_forward_first:
        # Real gameplay places furniture ~0.5m ahead; a 0.30s `W` tap enters `[F] 烹饪` range immediately.
        _hold_key_safe(runtime, VK_W, 0.30)
        runtime.sleep(0.20)
        hit = _detect_interact_f(runtime, runtime.capture(), f_tpl, interact_keywords)
        if hit is not None:
            return hit

    controller = getattr(runtime, "controller", None)
    for dyaw in SWEEP_YAW_DELTAS[1:]:
        if runtime.stopped:
            return None
        if controller is not None:
            try:
                relative_camera(controller, dyaw, 0)
                runtime.sleep(0.22)
            except Exception:
                break
        frame = runtime.capture()
        hit = _detect_interact_f(runtime, frame, f_tpl, interact_keywords)
        if hit is not None:
            return hit

    if not step_forward_first:
        _hold_key_safe(runtime, VK_W, 0.25)
        runtime.sleep(0.18)
        return _detect_interact_f(runtime, runtime.capture(), f_tpl, interact_keywords)
    return None


def deploy_portable_appliance(
    runtime: Runtime,
    *,
    target: str = "cooking_station",
    custom_name: str = "",
    open_ui: bool = True,
    max_place_retries: int = 4,
    max_scroll_pages: int = 2,
    open_ui_timeout_s: float = 4.0,
    vision: CookingVision | None = None,
    image_root: Path | None = None,
) -> PortableApplianceResult:
    """Deploy a cooking appliance from backpack (`E -> 家具 -> 摆放装饰 -> [F] 确定`) and optionally open cooking UI."""
    cook_vision = vision or (CookingVision(image_root) if image_root is not None else CookingVision())
    f_tpl = _load_bgr("exploration/interact_f.png")
    keywords = resolve_appliance_keywords(target, custom_name)
    interact_keywords = tuple(dict.fromkeys((*keywords, *DEFAULT_INTERACT_KEYWORDS)))
    f_vk = _key_vk(runtime, "interact", VK_F)

    # 1. Shortcut: already inside cooking screen.
    initial = runtime.capture()
    if _is_cooking_ui_open(runtime, cook_vision, initial):
        runtime.log("当前已处于烹饪界面，无需重复摆放厨具。")
        return PortableApplianceResult(
            succeeded=True,
            action="deploy",
            appliance_matched=keywords[0],
            stop_reason="already_in_cooking_ui",
            placed_from_backpack=False,
            opened_cooking_ui=True,
        )

    # 2. Shortcut: matching `[F]` cooking prompt is already right in front of the player.
    nearby_hit = _detect_interact_f(runtime, initial, f_tpl, interact_keywords)
    if nearby_hit is not None:
        runtime.log(f"检测到眼前已有厨具交互「{nearby_hit[2] or keywords[0]}」，直接交互打开。")
        if not open_ui:
            return PortableApplianceResult(
                succeeded=True,
                action="deploy",
                appliance_matched=nearby_hit[2] or keywords[0],
                stop_reason="already_nearby",
                placed_from_backpack=False,
                opened_cooking_ui=False,
            )
        runtime.press_key(f_vk, post_delay=0.7)
        deadline = task_time.monotonic() + max(1.0, float(open_ui_timeout_s))
        while not runtime.stopped and task_time.monotonic() < deadline:
            if _is_cooking_ui_open(runtime, cook_vision, runtime.capture()):
                return PortableApplianceResult(
                    succeeded=True,
                    action="deploy",
                    appliance_matched=nearby_hit[2] or keywords[0],
                    stop_reason="opened_nearby_appliance",
                    placed_from_backpack=False,
                    opened_cooking_ui=True,
                )
            runtime.sleep(0.25)

    # 3. Deploy from backpack (`R` stow tool -> `E` -> `家具` -> select target -> `摆放装饰` -> `[F] 确定`).
    matched_name = ""
    placed_ok = False
    attempts = max(1, int(max_place_retries))
    for attempt in range(attempts):
        if runtime.stopped:
            return PortableApplianceResult(False, "deploy", matched_name, "stopped")

        if not _open_backpack_furniture(runtime):
            return PortableApplianceResult(False, "deploy", matched_name, "backpack_open_failed")

        found = _select_appliance_in_furniture_grid(
            runtime,
            keywords,
            max_scroll_pages=max_scroll_pages,
        )
        if not found:
            _close_backpack_and_preview_safe(runtime)
            runtime.log(f"未在背包「家具」中找到目标厨具（关键词：{' / '.join(keywords[:4])}）。")
            return PortableApplianceResult(False, "deploy", "", "appliance_not_found_in_backpack")

        matched_name = found
        runtime.log(f"已在背包「家具」中定位到「{matched_name}」，准备点击「摆放装饰」。")

        if not _click_place_decoration_safe(runtime):
            _close_backpack_and_preview_safe(runtime)
            return PortableApplianceResult(False, "deploy", matched_name, "place_button_blocked_or_missing")

        ok_place, blocked = _confirm_placement_in_preview(runtime, f_tpl, interact_keywords)
        if ok_place:
            placed_ok = True
            break

        # Blocked spot recovery: exit preview & backpack, walk away from plaza/obstacles, and retry.
        _close_backpack_and_preview_safe(runtime)
        if attempt + 1 < attempts:
            reason_msg = "当前位置不可摆放（红格/广场保护区或障碍）" if blocked else "未能确认摆放结果"
            runtime.log(f"{reason_msg}，自动移步寻找空地后重试（{attempt + 2}/{attempts}）……")
            moves = REPOSITION_STEPS[attempt % len(REPOSITION_STEPS)]
            for move_vk, move_s in moves:
                if runtime.stopped:
                    return PortableApplianceResult(False, "deploy", matched_name, "stopped")
                _hold_key_safe(runtime, move_vk, move_s)
            runtime.sleep(0.25)

    if not placed_ok:
        runtime.log(f"尝试 {attempts} 次后仍未成功摆放「{matched_name or keywords[0]}」，请移步至草地等可摆放空地重试。")
        return PortableApplianceResult(False, "deploy", matched_name, "placement_failed")

    if not open_ui:
        runtime.log(f"已成功将「{matched_name}」从背包摆放至地面。")
        return PortableApplianceResult(
            succeeded=True,
            action="deploy",
            appliance_matched=matched_name,
            stop_reason="placed",
            placed_from_backpack=True,
            opened_cooking_ui=False,
        )

    # 4. Step forward into `[F] 烹饪` range and open cooking UI.
    f_hit = _find_interact_after_place(
        runtime,
        f_tpl,
        interact_keywords,
        step_forward_first=True,
    )
    if f_hit is None:
        runtime.log(f"「{matched_name}」已摆放，但未检测到 [F] 烹饪交互提示。")
        return PortableApplianceResult(
            succeeded=False,
            action="deploy",
            appliance_matched=matched_name,
            stop_reason="interact_prompt_not_found",
            placed_from_backpack=True,
            opened_cooking_ui=False,
        )

    runtime.press_key(f_vk, post_delay=0.75)
    deadline = task_time.monotonic() + max(1.0, float(open_ui_timeout_s))
    while not runtime.stopped and task_time.monotonic() < deadline:
        if _is_cooking_ui_open(runtime, cook_vision, runtime.capture()):
            runtime.log(f"已通过便携「{matched_name}」打开烹饪界面。")
            return PortableApplianceResult(
                succeeded=True,
                action="deploy",
                appliance_matched=matched_name,
                stop_reason="deployed_and_opened",
                placed_from_backpack=True,
                opened_cooking_ui=True,
            )
        runtime.sleep(0.25)

    runtime.log(f"已对「{matched_name}」按下交互键，但未检测到烹饪界面打开。")
    return PortableApplianceResult(
        succeeded=False,
        action="deploy",
        appliance_matched=matched_name,
        stop_reason="cooking_ui_did_not_open",
        placed_from_backpack=True,
        opened_cooking_ui=False,
    )


def stow_portable_appliance(
    runtime: Runtime,
    *,
    target: str = "any",
    custom_name: str = "",
    stow_hold_s: float = 1.50,
    max_attempts: int = 2,
    vision: CookingVision | None = None,
    image_root: Path | None = None,
) -> PortableApplianceResult:
    """Exit cooking UI (if open) and long-press `F` to stow the placed appliance back into the backpack."""
    cook_vision = vision or (CookingVision(image_root) if image_root is not None else CookingVision())
    f_tpl = _load_bgr("exploration/interact_f.png")
    keywords = resolve_appliance_keywords(target, custom_name)
    interact_keywords = tuple(dict.fromkeys((*keywords, *DEFAULT_INTERACT_KEYWORDS)))
    f_vk = _key_vk(runtime, "interact", VK_F)

    # 1. Close cooking UI, placement preview, or backpack cleanly so we are back in overworld.
    for attempt in range(4):
        if runtime.stopped:
            return PortableApplianceResult(False, "stow", "", "stopped")
        frame = runtime.capture()
        in_cook = _is_cooking_ui_open(runtime, cook_vision, frame)
        in_bp = _is_backpack_open(runtime, frame)
        in_prev = _is_placement_preview_open(runtime, frame)
        if not in_cook and not in_bp and not in_prev:
            break
        if in_cook and attempt >= 1:
            # Top-right `X` closes cooking UI even right after a level-up banner.
            runtime.click(1222, 38, post_delay=0.7)
        else:
            runtime.press_key(VK_ESCAPE, post_delay=0.65)

    # 2. Face the appliance and long-press `F` (~1.5s) to stow back into backpack.
    matched_label = ""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        if runtime.stopped:
            return PortableApplianceResult(False, "stow", matched_label, "stopped")

        f_hit = _find_interact_after_place(
            runtime,
            f_tpl,
            interact_keywords,
            step_forward_first=False,
        )
        if f_hit is None:
            if attempt > 0:
                runtime.log("便携厨具已成功收回背包。")
                return PortableApplianceResult(
                    succeeded=True,
                    action="stow",
                    appliance_matched=matched_label or keywords[0],
                    stop_reason="stowed",
                    stowed=True,
                )
            runtime.log("未在角色附近检测到可收回的厨具 [F] 提示。")
            return PortableApplianceResult(
                succeeded=False,
                action="stow",
                appliance_matched="",
                stop_reason="appliance_prompt_not_found",
                stowed=False,
            )

        matched_label = f_hit[2] or matched_label or keywords[0]
        hold_duration = float(stow_hold_s) + (0.35 * attempt)
        runtime.log(f"检测到面前厨具「{matched_label}」，长按 F（{hold_duration:.2f}s）收回背包……")
        _hold_key_safe(runtime, f_vk, hold_duration)
        runtime.sleep(0.6)

        after = runtime.capture()
        if _is_cooking_ui_open(runtime, cook_vision, after):
            runtime.press_key(VK_ESCAPE, post_delay=0.6)
            continue

        if _detect_interact_f(runtime, after, f_tpl, interact_keywords) is None:
            runtime.log(f"已将「{matched_label}」收回背包。")
            return PortableApplianceResult(
                succeeded=True,
                action="stow",
                appliance_matched=matched_label,
                stop_reason="stowed",
                stowed=True,
            )

    runtime.log(f"尝试 {attempts} 次长按 F 后，厨具「{matched_label}」交互提示仍存在，请确认是否已收回。")
    return PortableApplianceResult(
        succeeded=False,
        action="stow",
        appliance_matched=matched_label,
        stop_reason="stow_not_confirmed",
        stowed=False,
    )


@agent_action("maapetit.portable_appliance")
class PortableApplianceAction(CustomAction):
    """Deploy a portable cooking appliance from backpack, stow it back, or run a full cook roundtrip."""

    def run(self, context, argv):
        from maapetit.agent.action.cooking import run_auto_cook_loop
        from maapetit.agent.cooking_vision import DEFAULT_COOK_MAX_QUALITY, normalize_cook_max_quality
        from maapetit.agent.telemetry import emit_event, record_task_metrics

        runtime = Runtime(context, allow_background=False)
        params = parse_custom_param(argv.custom_action_param)
        action = str(params.get("action") or "deploy").strip().lower()
        target = normalize_appliance_target(params.get("target") or "cooking_station")
        custom_name = str(params.get("custom_name") or "").strip()
        open_ui = bool(params.get("open_ui", True))
        stow_hold_s = max(0.8, min(3.0, float(params.get("stow_hold_s", 1.50) or 1.50)))
        max_place_retries = max(1, min(6, int(params.get("max_place_retries", 4) or 4)))
        max_scroll_pages = max(0, min(6, int(params.get("max_scroll_pages", 2) or 2)))

        started = wall_time.monotonic()
        vision = CookingVision()

        if action == "stow":
            res = stow_portable_appliance(
                runtime,
                target=target if params.get("target") else "any",
                custom_name=custom_name,
                stow_hold_s=stow_hold_s,
                vision=vision,
            )
        elif action == "roundtrip":
            deploy_res = deploy_portable_appliance(
                runtime,
                target=target,
                custom_name=custom_name,
                open_ui=True,
                max_place_retries=max_place_retries,
                max_scroll_pages=max_scroll_pages,
                vision=vision,
            )
            if not deploy_res.succeeded:
                res = deploy_res
            else:
                cook_ok = False
                stow_res: PortableApplianceResult | None = None
                try:
                    max_rounds = max(0, int(params.get("max_rounds", 0) or 0))
                    max_quality = normalize_cook_max_quality(params.get("max_quality", DEFAULT_COOK_MAX_QUALITY))
                    cook_res = run_auto_cook_loop(
                        runtime,
                        vision,
                        max_rounds=max_rounds,
                        max_quality=max_quality,
                    )
                    cook_ok = bool(cook_res.succeeded)
                finally:
                    if deploy_res.placed_from_backpack and not runtime.stopped:
                        stow_res = stow_portable_appliance(
                            runtime,
                            target=target,
                            custom_name=deploy_res.appliance_matched or custom_name,
                            stow_hold_s=stow_hold_s,
                            vision=vision,
                        )
                stowed_ok = bool(stow_res.stowed) if stow_res is not None else (not deploy_res.placed_from_backpack)
                res = PortableApplianceResult(
                    succeeded=cook_ok and stowed_ok,
                    action="roundtrip",
                    appliance_matched=deploy_res.appliance_matched,
                    stop_reason="roundtrip_done" if (cook_ok and stowed_ok) else "roundtrip_partial",
                    placed_from_backpack=deploy_res.placed_from_backpack,
                    opened_cooking_ui=deploy_res.opened_cooking_ui,
                    stowed=stowed_ok,
                )
        else:
            res = deploy_portable_appliance(
                runtime,
                target=target,
                custom_name=custom_name,
                open_ui=open_ui,
                max_place_retries=max_place_retries,
                max_scroll_pages=max_scroll_pages,
                vision=vision,
            )

        record_task_metrics(
            action=res.action,
            target=target,
            succeeded=res.succeeded,
            stop_reason=res.stop_reason,
            placed_from_backpack=res.placed_from_backpack,
            stowed=res.stowed,
        )
        emit_event(
            "portable_appliance",
            {
                "action": res.action,
                "target": target,
                "appliance": res.appliance_matched,
                "outcome": res.stop_reason,
                "succeeded": res.succeeded,
                "duration_s": round(max(0.0, wall_time.monotonic() - started), 1),
            },
        )
        return res.succeeded
