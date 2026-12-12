"""Unit tests for cooking recipe aliases (e.g. 鱼汤 -> 时鱼汤) and auto-selection."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from maapetit.agent.action.cooking import select_cooking_recipe
from maapetit.agent.cooking_vision import (
    RECIPE_DETAIL_TITLE_ROI,
    RECIPE_GRID_XS,
    RECIPE_GRID_YS,
    resolve_cooking_recipe_name,
)
from maapetit.agent.daily.runtime import OCRHit
from maapetit.cli.compiler import compile_plan, load_project_interface, resolve_cooking_recipe_alias


class _FakeRecipeRuntime:
    def __init__(self, cards: dict[tuple[int, int], tuple[str, bool]]) -> None:
        self.cards = cards  # (col, row) -> (title, is_unmastered)
        self.selected: tuple[int, int] | None = None
        self.stopped = False
        self.logs: list[str] = []

    def log(self, text: str, **_kwargs: Any) -> None:
        self.logs.append(text)

    def capture(self) -> np.ndarray:
        return np.zeros((720, 1280, 3), dtype=np.uint8)

    def click(self, x: int, y: int, *, post_delay: float = 0.0) -> bool:
        for ci, rx in enumerate(RECIPE_GRID_XS):
            for ri, ry in enumerate(RECIPE_GRID_YS):
                if abs(x - rx) <= 30 and abs(y - ry) <= 30:
                    self.selected = (ci, ri)
                    return True
        return True

    def find_text(self, keywords, *, roi=None, frame=None):
        kws = (keywords,) if isinstance(keywords, str) else tuple(keywords)
        if self.selected is None or self.selected not in self.cards:
            return None
        title, unmastered = self.cards[self.selected]
        if roi == RECIPE_DETAIL_TITLE_ROI:
            for kw in kws:
                if kw and kw in title:
                    return OCRHit(text=title, box=(500, 190, 100, 36), score=0.99)
            return None
        if unmastered and any(k in ("待掌握", "未掌握", "未解锁") for k in kws):
            return OCRHit(text="待掌握", box=(500, 250, 80, 28), score=0.99)
        return None


def test_recipe_alias_resolution() -> None:
    assert resolve_cooking_recipe_name("鱼汤") == "时鱼汤"
    assert resolve_cooking_recipe_name("fish soup") == "时鱼汤"
    assert resolve_cooking_recipe_name("Fish_Soup") == "时鱼汤"
    assert resolve_cooking_recipe_name("时鱼汤") == "时鱼汤"
    assert resolve_cooking_recipe_alias("鱼汤") == "时鱼汤"


def test_cli_compiler_normalizes_alias_deterministically() -> None:
    root = Path(__file__).resolve().parents[1]
    iface = load_project_interface(root)
    p_alias = compile_plan(
        root,
        iface,
        plan_spec={"tasks": [{"name": "auto_cook", "options": {"AutoCook_Recipe": "鱼汤", "AutoCook_MaxQuality": "white"}}]},
    )
    p_canonical = compile_plan(
        root,
        iface,
        plan_spec={"tasks": [{"name": "auto_cook", "options": {"AutoCook_Recipe": "时鱼汤", "AutoCook_MaxQuality": "white"}}]},
    )
    assert p_alias["plan_sha256"] == p_canonical["plan_sha256"]
    override = p_alias["tasks"][0]["pipeline_override"]["MaaPetit_AutoCook"]["custom_action_param"]
    assert override["recipe"] == "时鱼汤"
    assert override["max_quality"] == "white"


def test_select_cooking_recipe_resolves_alias_and_selects() -> None:
    rt = _FakeRecipeRuntime(
        {
            (0, 0): ("菌菇派", False),
            (1, 0): ("果茶", False),
            (2, 0): ("时鱼汤", False),
        }
    )
    ok, resolved, reason = select_cooking_recipe(rt, "鱼汤", max_scroll_pages=0)
    assert ok is True
    assert resolved == "时鱼汤"
    assert reason == "selected"
    assert rt.selected == (2, 0)


def test_select_cooking_recipe_fails_closed_on_unmastered() -> None:
    rt = _FakeRecipeRuntime({(0, 1): ("菌菇沙拉", True)})
    ok, resolved, reason = select_cooking_recipe(rt, "菌菇沙拉", max_scroll_pages=0)
    assert ok is False
    assert resolved == "菌菇沙拉"
    assert reason == "recipe_unmastered"


def test_select_cooking_recipe_fails_closed_when_not_found() -> None:
    rt = _FakeRecipeRuntime({(0, 0): ("菌菇派", False)})
    ok, resolved, reason = select_cooking_recipe(rt, "佛跳墙", max_scroll_pages=0)
    assert ok is False
    assert resolved == "佛跳墙"
    assert reason == "recipe_not_found"


def test_auto_cook_defaults_to_white_and_succeeds_when_ingredients_missing() -> None:
    from maapetit.agent.action.cooking import run_auto_cook_loop
    from maapetit.agent.cooking_vision import CookStartButton, DEFAULT_COOK_MAX_QUALITY

    assert DEFAULT_COOK_MAX_QUALITY == "white"
    root = Path(__file__).resolve().parents[1]
    iface = load_project_interface(root)
    default_plan = compile_plan(root, iface, task_names=["auto_cook"])
    assert default_plan["tasks"][0]["pipeline_override"]["MaaPetit_AutoCook"]["custom_action_param"]["max_quality"] == "white"

    class _InsufficientVision:
        auto_cook_ready = True
        def detect_high_quality_warning(self, *_a, **_kw): return None
        def detect_cook_button(self, _frame):
            return CookStartButton((1140, 668), (1040, 640, 200, 56), 0.95, 0.0, enabled=False, kind="insufficient")

    rt = _FakeRecipeRuntime({})
    res = run_auto_cook_loop(rt, _InsufficientVision())  # type: ignore[arg-type]
    assert res.succeeded is True
    assert res.stop_reason == "ingredients_exhausted"
    assert res.rounds == 0
