"""Interface loader, option validator, and MXU-compatible pipeline_override compiler."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from maapetit.paths import app_root

HIDDEN_GROUPS = {"developer", "developer_zhaoxi", "developer_xinghai"}
ROUTE_TEST_ENTRY = "MaaPetit_RouteTest"
PRETASK_PREFIX = "__MXU_PRETASK__"

HOTKEY_KEY_MAP: dict[str, dict[str, int]] = {
    "Win32": {
        "BACKSPACE": 0x08, "TAB": 0x09, "ENTER": 0x0D, "SHIFT": 0x10, "CTRL": 0x11,
        "ALT": 0x12, "META": 0x5B, "COMMAND": 0x5B, "CMD": 0x5B, "PAUSE": 0x13,
        "CAPSLOCK": 0x14, "ESC": 0x1B, "SPACE": 0x20, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
        "END": 0x23, "HOME": 0x24, "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
        "INSERT": 0x2D, "DELETE": 0x2E,
        **{str(i): 0x30 + i for i in range(10)},
        **{chr(ord("A") + i): 0x41 + i for i in range(26)},
        **{f"F{i}": 0x6F + i for i in range(1, 13)},
    },
    "MacOS": {
        "BACKSPACE": 0x33, "TAB": 0x30, "ENTER": 0x24, "SHIFT": 0x38, "CTRL": 0x3B,
        "ALT": 0x3A, "META": 0x37, "COMMAND": 0x37, "CMD": 0x37, "CAPSLOCK": 0x39,
        "ESC": 0x35, "SPACE": 0x31, "PAGEUP": 0x74, "PAGEDOWN": 0x79, "END": 0x77,
        "HOME": 0x73, "LEFT": 0x7B, "UP": 0x7E, "RIGHT": 0x7C, "DOWN": 0x7D, "DELETE": 0x75,
        "0": 0x1D, "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15, "5": 0x17, "6": 0x16,
        "7": 0x1A, "8": 0x1C, "9": 0x19, "A": 0x00, "B": 0x0B, "C": 0x08, "D": 0x02,
        "E": 0x0E, "F": 0x03, "G": 0x05, "H": 0x04, "I": 0x22, "J": 0x26, "K": 0x28,
        "L": 0x25, "M": 0x2E, "N": 0x2D, "O": 0x1F, "P": 0x23, "Q": 0x0C, "R": 0x0F,
        "S": 0x01, "T": 0x11, "U": 0x20, "V": 0x09, "W": 0x0D, "X": 0x07, "Y": 0x10,
        "Z": 0x06, "F1": 0x7A, "F2": 0x78, "F3": 0x63, "F4": 0x76, "F5": 0x60, "F6": 0x61,
        "F7": 0x62, "F8": 0x64, "F9": 0x65, "F10": 0x6D, "F11": 0x67, "F12": 0x6F,
    },
    "Adb": {
        "BACKSPACE": 67, "TAB": 61, "ENTER": 66, "SHIFT": 59, "CTRL": 113, "ALT": 57,
        "META": 117, "COMMAND": 117, "CMD": 117, "SPACE": 62, "ESC": 111, "DELETE": 112,
        "HOME": 3, "END": 123, "PAGEUP": 92, "PAGEDOWN": 93, "LEFT": 21, "RIGHT": 22,
        "UP": 19, "DOWN": 20,
        **{str(i): 7 + i for i in range(10)},
        **{chr(ord("A") + i): 29 + i for i in range(26)},
        **{f"F{i}": 130 + i for i in range(1, 13)},
    },
    "WlRoots": {
        "BACKSPACE": 14, "TAB": 15, "ENTER": 28, "SHIFT": 42, "CTRL": 29, "ALT": 56,
        "META": 125, "COMMAND": 125, "CMD": 125, "SPACE": 57, "ESC": 1, "DELETE": 111,
        "HOME": 102, "END": 107, "PAGEUP": 104, "PAGEDOWN": 109, "LEFT": 105, "RIGHT": 106,
        "UP": 103, "DOWN": 108, "0": 11, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7,
        "7": 8, "8": 9, "9": 10, "A": 30, "B": 48, "C": 46, "D": 32, "E": 18, "F": 33,
        "G": 34, "H": 35, "I": 23, "J": 36, "K": 37, "L": 38, "M": 50, "N": 49, "O": 24,
        "P": 25, "Q": 16, "R": 19, "S": 31, "T": 20, "U": 22, "V": 47, "W": 17, "X": 45,
        "Y": 21, "Z": 44, "F1": 59, "F2": 60, "F3": 61, "F4": 62, "F5": 63, "F6": 64,
        "F7": 65, "F8": 66, "F9": 67, "F10": 68, "F11": 87, "F12": 88,
    },
}
HOTKEY_KEY_MAP["Linux"] = HOTKEY_KEY_MAP["WlRoots"]


class CliError(Exception):
    """Structured CLI error surfaced to the JSON envelope."""

    def __init__(self, message: str, *, code: str = "error", details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def resolve_root(explicit_root: str | Path | None = None) -> Path:
    if explicit_root:
        return Path(explicit_root).expanduser().resolve()
    return app_root()


def load_project_interface(root: Path) -> dict[str, Any]:
    """Load interface.json, imported fragments, and localized labels."""
    iface_path = root / "interface.json"
    if not iface_path.is_file():
        raise CliError(f"interface.json not found under root: {root}", code="root_not_found")
    data = read_json(iface_path)

    translations: dict[str, str] = {}
    languages = data.get("languages") or {}
    for lang_key in ("zh_cn", "en_us"):
        rel = languages.get(lang_key)
        if rel and (root / rel).is_file():
            translations = read_json(root / rel)
            break

    def _resolve_label(value: Any) -> Any:
        if isinstance(value, str) and value.startswith("$"):
            return translations.get(value[1:], value[1:])
        if isinstance(value, list):
            return [_resolve_label(item) for item in value]
        if isinstance(value, dict):
            return {
                k: (_resolve_label(v) if k in ("label", "description", "pattern_msg", "min_filled_msg") else v)
                for k, v in value.items()
            }
        return value

    def _resolve_tree(obj: Any) -> Any:
        if isinstance(obj, list):
            return [_resolve_tree(item) for item in obj]
        if isinstance(obj, dict):
            return {
                k: (_resolve_label(v) if k in ("label", "description", "pattern_msg", "min_filled_msg") else _resolve_tree(v))
                for k, v in obj.items()
            }
        return obj

    tasks = list(data.get("task", []))
    options = dict(data.get("option", {}))
    presets = list(data.get("preset", []))
    pretasks = list(data.get("pretask", []))
    global_options = list(data.get("global_option", []))

    for rel_import in data.get("import", []):
        part = read_json(root / rel_import)
        tasks.extend(part.get("task", []))
        options.update(part.get("option", {}))
        presets.extend(part.get("preset", []))
        pretasks.extend(part.get("pretask", []))
        global_options.extend(part.get("global_option", []))

    return {
        "name": data.get("name", "MaaPetit"),
        "version": data.get("version"),
        "interface_version": data.get("interface_version"),
        "controllers": _resolve_tree(data.get("controller", [])),
        "resources": _resolve_tree(data.get("resource", [])),
        "agent": data.get("agent"),
        "tasks": _resolve_tree(tasks),
        "options": _resolve_tree(options),
        "presets": _resolve_tree(presets),
        "pretasks": _resolve_tree(pretasks),
        "global_options": global_options,
    }


def load_mxu_config(root: Path) -> dict[str, Any] | None:
    path = root / "config" / "mxu-MaaPetit.json"
    if not path.is_file():
        return None
    return read_json(path)


def is_task_visible(task: dict[str, Any]) -> bool:
    if task.get("developer_only") is True or task.get("entry") == ROUTE_TEST_ENTRY:
        return False
    return not HIDDEN_GROUPS.intersection(task.get("group", []))


def task_catalog(interface: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return mapping of canonical task name -> task definition (including pretasks)."""
    catalog: dict[str, dict[str, Any]] = {}
    for task in interface.get("tasks", []):
        catalog[task["name"]] = dict(task)
    for pretask in interface.get("pretasks", []):
        raw_name = pretask.get("name") or pretask.get("exec")
        canonical = f"{PRETASK_PREFIX}{raw_name}"
        entry = {**pretask, "name": canonical, "short_name": raw_name, "is_pretask": True}
        catalog[canonical] = entry
    return catalog


def resolve_task_def(
    interface: dict[str, Any],
    task_name: str,
    *,
    include_dev: bool = False,
) -> dict[str, Any]:
    catalog = task_catalog(interface)
    task = catalog.get(task_name)
    if task is None and not task_name.startswith(PRETASK_PREFIX):
        task = catalog.get(f"{PRETASK_PREFIX}{task_name}")
    if task is None:
        visible_names = [n for n, t in catalog.items() if include_dev or is_task_visible(t)]
        raise CliError(
            f"unknown task '{task_name}'",
            code="unknown_task",
            details={"available_tasks": visible_names},
        )
    if not include_dev and not is_task_visible(task):
        raise CliError(
            f"task '{task_name}' is developer-only (pass --all to allow developer tasks)",
            code="developer_task_blocked",
        )
    return task


def option_keys_recursive(option_key: str, options: dict[str, Any], found: list[str] | None = None) -> list[str]:
    result = [] if found is None else found
    if option_key in result or option_key not in options:
        return result
    result.append(option_key)
    for case in options[option_key].get("cases", []):
        for nested in case.get("option", []):
            option_keys_recursive(nested, options, result)
    return result


def describe_option(key: str, definition: dict[str, Any]) -> dict[str, Any]:
    kind = definition.get("type", "select")
    info: dict[str, Any] = {
        "key": key,
        "type": kind,
        "label": definition.get("label"),
        "description": definition.get("description"),
    }
    if kind in ("select", "checkbox"):
        info["cases"] = [
            {
                "name": case["name"],
                "label": case.get("label"),
                **({"nested_options": case["option"]} if case.get("option") else {}),
            }
            for case in definition.get("cases", [])
        ]
        info["default"] = definition.get("default_case")
    elif kind == "switch":
        info["default"] = _switch_case_is_true(definition.get("default_case"))
        nested = {
            case["name"]: case["option"]
            for case in definition.get("cases", [])
            if case.get("option")
        }
        if nested:
            info["nested_options_by_case"] = nested
    elif kind in ("input", "hotkey"):
        entries = definition.get("inputs" if kind == "input" else "hotkeys", [])
        info["fields"] = [
            {
                "name": item["name"],
                "label": item.get("label"),
                "default": item.get("default", ""),
                "pipeline_type": item.get("pipeline_type", "string"),
                **({"verify": item["verify"]} if item.get("verify") else {}),
                **({"format": item["pattern_msg"]} if item.get("pattern_msg") else {}),
            }
            for item in entries
        ]
        if definition.get("min_filled"):
            info["min_filled"] = definition["min_filled"]
        if definition.get("min_filled_msg"):
            info["min_filled_msg"] = definition["min_filled_msg"]
    return info


def default_controller_name(interface: dict[str, Any]) -> str | None:
    controllers = interface.get("controllers", [])
    names = [c["name"] for c in controllers if c.get("name")]
    if os.name == "nt" and "petit_windows" in names:
        return "petit_windows"
    if os.name != "nt":
        for preferred in ("petit_linux_gamescope", "petit_linux_portal"):
            if preferred in names:
                return preferred
    return names[0] if names else None


def default_resource_name(interface: dict[str, Any]) -> str | None:
    resources = interface.get("resources", [])
    return resources[0]["name"] if resources and resources[0].get("name") else None


def _switch_case_is_true(case_name: Any) -> bool:
    if isinstance(case_name, bool):
        return case_name
    text = str(case_name or "").strip().lower()
    return text in ("yes", "true", "on", "1", "y", "enable", "enabled")


def _find_switch_case(cases: list[dict[str, Any]], checked: bool) -> dict[str, Any] | None:
    true_names = {"yes", "true", "on", "enable", "enabled", "1"}
    false_names = {"no", "false", "off", "disable", "disabled", "0"}
    wanted = true_names if checked else false_names
    for case in cases:
        if str(case.get("name", "")).strip().lower() in wanted:
            return case
    if len(cases) >= 2:
        return cases[0] if checked else cases[1]
    return cases[0] if cases else None


def _is_scope_compatible(
    definition: dict[str, Any],
    controller_name: str | None,
    resource_name: str | None,
) -> bool:
    allowed_controllers = definition.get("controller")
    if allowed_controllers:
        if not controller_name or controller_name not in allowed_controllers:
            return False
    allowed_resources = definition.get("resource")
    if allowed_resources:
        if not resource_name or resource_name not in allowed_resources:
            return False
    return True


def create_default_option_value(definition: dict[str, Any]) -> dict[str, Any]:
    kind = definition.get("type", "select")
    if kind == "switch":
        return {"type": "switch", "value": _switch_case_is_true(definition.get("default_case"))}
    if kind == "checkbox":
        default_cases = definition.get("default_case")
        if isinstance(default_cases, list):
            return {"type": "checkbox", "caseNames": list(default_cases)}
        return {"type": "checkbox", "caseNames": []}
    if kind in ("input", "hotkey"):
        entries = definition.get("inputs" if kind == "input" else "hotkeys", [])
        return {"type": kind, "values": {item["name"]: str(item.get("default", "")) for item in entries}}
    cases = definition.get("cases", [])
    default_case = definition.get("default_case") or (cases[0]["name"] if cases else "")
    return {"type": "select", "caseName": default_case}


# Canonical cooking recipe aliases normalized deterministically at CLI compile time.
COOKING_RECIPE_ALIASES: dict[str, str] = {
    "鱼汤": "时鱼汤",
    "fish soup": "时鱼汤",
    "fish_soup": "时鱼汤",
    "fishsoup": "时鱼汤",
}


def resolve_cooking_recipe_alias(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    return COOKING_RECIPE_ALIASES.get(raw.casefold(), COOKING_RECIPE_ALIASES.get(raw, raw))


def normalize_option_value(key: str, definition: dict[str, Any], raw_value: Any) -> dict[str, Any]:
    """Accept plain JSON, CLI strings, or MXU stored OptionValue dicts and validate strictly."""
    kind = definition.get("type", "select")

    # Unwrap MXU stored format if passed directly (e.g. loaded from config/mxu-MaaPetit.json)
    if isinstance(raw_value, dict) and raw_value.get("type") == kind:
        if kind == "switch" and "value" in raw_value:
            raw_value = raw_value["value"]
        elif kind == "select" and "caseName" in raw_value:
            raw_value = raw_value["caseName"]
        elif kind == "checkbox" and "caseNames" in raw_value:
            raw_value = raw_value["caseNames"]
        elif kind in ("input", "hotkey") and "values" in raw_value:
            raw_value = raw_value["values"]

    if kind == "switch":
        if isinstance(raw_value, bool):
            return {"type": "switch", "value": raw_value}
        if isinstance(raw_value, str):
            low = raw_value.strip().lower()
            if low in ("true", "yes", "on", "1"):
                return {"type": "switch", "value": True}
            if low in ("false", "no", "off", "0"):
                return {"type": "switch", "value": False}
        raise CliError(f"option '{key}' expects boolean (true/false/Yes/No), got {raw_value!r}", code="invalid_option")

    if kind == "select":
        names = [case["name"] for case in definition.get("cases", [])]
        val = str(raw_value) if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool) else raw_value
        if val not in names:
            raise CliError(
                f"option '{key}' must be one of {names}, got {raw_value!r}",
                code="invalid_option",
                details={"option": key, "allowed": names},
            )
        return {"type": "select", "caseName": val}

    if kind == "checkbox":
        names = [case["name"] for case in definition.get("cases", [])]
        if isinstance(raw_value, str):
            items = [part.strip() for part in raw_value.split(",") if part.strip()]
        elif isinstance(raw_value, list):
            items = list(raw_value)
        else:
            raise CliError(
                f"option '{key}' expects a list or comma-separated string from {names}",
                code="invalid_option",
                details={"option": key, "allowed": names},
            )
        invalid = [item for item in items if item not in names]
        if invalid:
            raise CliError(
                f"option '{key}' has unknown checkbox values {invalid}; allowed: {names}",
                code="invalid_option",
                details={"option": key, "allowed": names},
            )
        return {"type": "checkbox", "caseNames": items}

    if kind in ("input", "hotkey"):
        entries = definition.get("inputs" if kind == "input" else "hotkeys", [])
        allowed = {item["name"]: item for item in entries}
        # Convenience: single-field input accepts a scalar string/int directly.
        if not isinstance(raw_value, dict):
            if len(entries) == 1 and isinstance(raw_value, (str, int, float)) and not isinstance(raw_value, bool):
                raw_value = {entries[0]["name"]: str(raw_value)}
            else:
                raise CliError(
                    f"option '{key}' expects an object with fields {list(allowed.keys())}",
                    code="invalid_option",
                    details={"option": key, "fields": list(allowed.keys())},
                )
        min_filled = int(definition.get("min_filled") or 0)
        normalized: dict[str, str] = {}
        for field_name, field_val in raw_value.items():
            if field_name not in allowed:
                raise CliError(
                    f"option '{key}' has no field '{field_name}'; valid fields: {list(allowed.keys())}",
                    code="invalid_option",
                    details={"option": key, "fields": list(allowed.keys())},
                )
            if isinstance(field_val, bool) or not isinstance(field_val, (str, int, float)):
                raise CliError(
                    f"option '{key}.{field_name}' expects a string value, got {field_val!r}",
                    code="invalid_option",
                )
            cleaned = str(field_val).strip()
            if key == "AutoCook_Recipe" and field_name == "recipe":
                cleaned = resolve_cooking_recipe_alias(cleaned)
            pattern = allowed[field_name].get("verify")
            if pattern and (cleaned or min_filled <= 0) and not re.search(pattern, cleaned):
                msg = allowed[field_name].get("pattern_msg") or pattern
                raise CliError(
                    f"option '{key}.{field_name}' value {cleaned!r} failed validation: {msg}",
                    code="invalid_option",
                )
            normalized[field_name] = cleaned
        merged = {**{item["name"]: str(item.get("default", "")) for item in entries}, **normalized}
        if min_filled > 0:
            filled = sum(1 for item in entries if str(merged.get(item["name"], "")).strip())
            if filled < min_filled:
                msg = definition.get("min_filled_msg") or f"option '{key}' requires at least {min_filled} non-empty field(s)"
                raise CliError(msg, code="invalid_option")
        return {"type": kind, "values": merged}

    raise CliError(f"unsupported option type '{kind}' for option '{key}'", code="invalid_option")


def _convert_hotkey_key_name(key_name: str, controller_type: str | None) -> int:
    table = HOTKEY_KEY_MAP.get(controller_type or "")
    if table is None and controller_type != "MacOS":
        table = HOTKEY_KEY_MAP["Win32"]
    if table is None:
        return 0
    return int(table.get(key_name.strip().upper(), 0))


def _substitute_placeholders(
    node: Any,
    replacements: dict[str, tuple[Any, str]],
    pattern: re.Pattern[str] | None,
) -> Any:
    if isinstance(node, str):
        if node in replacements:
            return replacements[node][0]
        if pattern is None:
            return node
        return pattern.sub(lambda m: replacements[m.group(0)][1], node)
    if isinstance(node, list):
        return [_substitute_placeholders(item, replacements, pattern) for item in node]
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            nk = pattern.sub(lambda m: replacements[m.group(0)][1], k) if pattern is not None else k
            out[nk] = _substitute_placeholders(v, replacements, pattern)
        return out
    return node


def _collect_option_overrides(
    option_key: str,
    option_values: dict[str, dict[str, Any]],
    overrides: list[dict[str, Any]],
    all_options: dict[str, Any],
    *,
    controller_name: str | None,
    resource_name: str | None,
    controller_type: str | None,
) -> None:
    option_def = all_options.get(option_key)
    if not option_def:
        return
    if not _is_scope_compatible(option_def, controller_name, resource_name):
        return

    option_value = option_values.get(option_key) or create_default_option_value(option_def)
    kind = option_value.get("type")

    if kind == "checkbox" and option_def.get("type") == "checkbox":
        selected = set(option_value.get("caseNames", []))
        for case_def in option_def.get("cases", []):
            if case_def["name"] in selected and case_def.get("pipeline_override"):
                overrides.append(deepcopy(case_def["pipeline_override"]))
    elif kind in ("select", "switch") and "cases" in option_def:
        if kind == "switch":
            checked = bool(option_value.get("value"))
            case_def = _find_switch_case(option_def.get("cases", []), checked)
        else:
            wanted = option_value.get("caseName")
            case_def = next((c for c in option_def.get("cases", []) if c.get("name") == wanted), None)
        if case_def and case_def.get("pipeline_override"):
            overrides.append(deepcopy(case_def["pipeline_override"]))
        if case_def and case_def.get("option"):
            for nested_key in case_def["option"]:
                _collect_option_overrides(
                    nested_key,
                    option_values,
                    overrides,
                    all_options,
                    controller_name=controller_name,
                    resource_name=resource_name,
                    controller_type=controller_type,
                )
    elif kind in ("input", "hotkey") and option_def.get("pipeline_override"):
        entries = option_def.get("hotkeys" if kind == "hotkey" else "inputs", [])
        replacements: dict[str, tuple[Any, str]] = {}
        values = option_value.get("values", {})
        for entry in entries:
            name = entry["name"]
            raw = str(values.get(name, entry.get("default", "")))
            if kind == "hotkey":
                parts = [p.strip() for p in raw.split("+") if p.strip()]
                primary = parts[-1] if parts else ""
                mods = parts[:-1] if len(parts) > 1 else []
                p_code = _convert_hotkey_key_name(primary, controller_type) if primary else 0
                m1 = _convert_hotkey_key_name(mods[0], controller_type) if len(mods) > 0 else 0
                m2 = _convert_hotkey_key_name(mods[1], controller_type) if len(mods) > 1 else 0
                for ph, code in (
                    (f"{{{name}}}", p_code),
                    (f"{{{name}.primary}}", p_code),
                    (f"{{{name}.modifier1}}", m1),
                    (f"{{{name}.modifier2}}", m2),
                ):
                    replacements[ph] = (code, str(code))
                continue
            pipeline_type = entry.get("pipeline_type", "string")
            placeholder = f"{{{name}}}"
            if pipeline_type == "int":
                trimmed = raw.strip()
                int_val = int(trimmed) if re.fullmatch(r"-?\d+", trimmed) else 0
                replacements[placeholder] = (int_val, str(int_val))
            elif pipeline_type == "bool":
                bool_val = raw.strip().lower() in ("true", "1", "yes", "y")
                replacements[placeholder] = (bool_val, "true" if bool_val else "false")
            else:
                replacements[placeholder] = (raw, raw)

        keys = sorted(replacements.keys(), key=len, reverse=True)
        pattern = re.compile("|".join(re.escape(k) for k in keys)) if keys else None
        resolved = _substitute_placeholders(option_def["pipeline_override"], replacements, pattern)
        if isinstance(resolved, dict):
            overrides.append(resolved)


def deep_merge_objects(*sources: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for source in sources:
        for key, value in source.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = deep_merge_objects(result[key], value)
            else:
                result[key] = deepcopy(value)
    return result


def merge_custom_action_parameters(overrides: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mirror MXU's mergeCustomActionParameters so sibling custom_action_param fields accumulate."""
    params_by_node: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for override in overrides:
        merged = dict(override)
        for node_name, value in override.items():
            if not isinstance(value, dict) or "custom_action_param" not in value:
                continue
            params = value["custom_action_param"]
            if not isinstance(params, dict):
                params_by_node.pop(node_name, None)
                continue
            combined = deep_merge_objects(params_by_node.get(node_name, {}), params)
            params_by_node[node_name] = combined
            merged[node_name] = {**value, "custom_action_param": combined}
        out.append(merged)
    return out


def fold_overrides_to_dict(overrides: list[dict[str, Any]]) -> dict[str, Any]:
    """Fold an ordered override list into a single dict for Python maafw Tasker.post_task()."""
    merged_list = merge_custom_action_parameters(overrides)
    folded: dict[str, Any] = {}
    for item in merged_list:
        for node_name, node_val in item.items():
            if isinstance(node_val, dict) and isinstance(folded.get(node_name), dict):
                folded[node_name] = {**folded[node_name], **deepcopy(node_val)}
            else:
                folded[node_name] = deepcopy(node_val)
    return folded


def compile_task_override(
    interface: dict[str, Any],
    task_def: dict[str, Any],
    *,
    task_options: dict[str, Any] | None = None,
    global_options: dict[str, Any] | None = None,
    raw_override: dict[str, Any] | None = None,
    controller_name: str | None = None,
    resource_name: str | None = None,
) -> dict[str, Any]:
    """Validate options and compile both array (MXU/Rust) and dict (maafw Python) overrides."""
    all_options = interface.get("options", {})
    ctrl_name = controller_name or default_controller_name(interface)
    res_name = resource_name or default_resource_name(interface)

    ctrl_def = next((c for c in interface.get("controllers", []) if c.get("name") == ctrl_name), None)
    ctrl_type = None
    if ctrl_def:
        raw_type = ctrl_def.get("type")
        if (raw_type == "WlRoots" and (ctrl_def.get("wlroots") or {}).get("use_win32_vk_code")) or (
            raw_type == "Linux" and (ctrl_def.get("linux") or {}).get("use_win32_vk_code")
        ):
            ctrl_type = "Win32"
        else:
            ctrl_type = raw_type

    allowed_global = set(interface.get("global_options", []))
    allowed_task_keys: list[str] = []
    res_def = next((r for r in interface.get("resources", []) if r.get("name") == res_name), None)
    for opt_list in (
        (res_def or {}).get("option", []),
        (ctrl_def or {}).get("option", []),
        task_def.get("option", []),
    ):
        for k in opt_list:
            option_keys_recursive(k, all_options, allowed_task_keys)
    allowed_task_set = set(allowed_task_keys)

    normalized_global: dict[str, dict[str, Any]] = {}
    for k, v in (global_options or {}).items():
        if k not in all_options:
            raise CliError(f"unknown global option '{k}'", code="unknown_option", details={"allowed": sorted(allowed_global)})
        if k not in allowed_global:
            # Allow global options defined in interface even if also referenced as nested options of globals
            nested_globals: list[str] = []
            for gk in allowed_global:
                option_keys_recursive(gk, all_options, nested_globals)
            if k not in nested_globals:
                raise CliError(
                    f"option '{k}' is not a global option",
                    code="invalid_option",
                    details={"allowed_global_options": sorted(allowed_global)},
                )
        normalized_global[k] = normalize_option_value(k, all_options[k], v)

    normalized_task: dict[str, dict[str, Any]] = {}
    for k, v in (task_options or {}).items():
        if k not in allowed_task_set:
            raise CliError(
                f"option '{k}' is not valid for task '{task_def['name']}'",
                code="unknown_option",
                details={"task": task_def["name"], "allowed_options": allowed_task_keys},
            )
        normalized_task[k] = normalize_option_value(k, all_options[k], v)

    overrides: list[dict[str, Any]] = []
    if task_def.get("pipeline_override"):
        overrides.append(deepcopy(task_def["pipeline_override"]))

    for opt_key in interface.get("global_options", []):
        _collect_option_overrides(
            opt_key,
            normalized_global,
            overrides,
            all_options,
            controller_name=ctrl_name,
            resource_name=res_name,
            controller_type=ctrl_type,
        )
    if res_def and res_def.get("option"):
        for opt_key in res_def["option"]:
            _collect_option_overrides(
                opt_key,
                normalized_task,
                overrides,
                all_options,
                controller_name=ctrl_name,
                resource_name=res_name,
                controller_type=ctrl_type,
            )
    if ctrl_def and ctrl_def.get("option"):
        for opt_key in ctrl_def["option"]:
            _collect_option_overrides(
                opt_key,
                normalized_task,
                overrides,
                all_options,
                controller_name=ctrl_name,
                resource_name=res_name,
                controller_type=ctrl_type,
            )
    for opt_key in task_def.get("option", []):
        _collect_option_overrides(
            opt_key,
            normalized_task,
            overrides,
            all_options,
            controller_name=ctrl_name,
            resource_name=res_name,
            controller_type=ctrl_type,
        )

    if raw_override:
        if not isinstance(raw_override, dict):
            raise CliError("--override must be a JSON object", code="invalid_override")
        overrides.append(deepcopy(raw_override))

    override_list = merge_custom_action_parameters(overrides)
    override_dict = fold_overrides_to_dict(overrides)
    return {
        "name": task_def["name"],
        "label": task_def.get("label"),
        "entry": task_def.get("entry"),
        "is_pretask": bool(task_def.get("is_pretask")),
        "pretask": {
            "exec": task_def.get("exec"),
            "args": task_def.get("args", []),
        } if task_def.get("is_pretask") else None,
        "options": {k: _plain_option_value(v) for k, v in normalized_task.items()},
        "pipeline_override_list": override_list,
        "pipeline_override": override_dict,
    }


def _plain_option_value(opt_val: dict[str, Any]) -> Any:
    kind = opt_val.get("type")
    if kind == "switch":
        return opt_val.get("value")
    if kind == "select":
        return opt_val.get("caseName")
    if kind == "checkbox":
        return opt_val.get("caseNames", [])
    if kind in ("input", "hotkey"):
        return opt_val.get("values", {})
    return opt_val


def parse_opt_assignments(pairs: list[str]) -> dict[str, Any]:
    """Parse repeatable ``--opt K=V`` / ``--opt K.field=V`` CLI arguments."""
    result: dict[str, Any] = {}
    for raw in pairs:
        if "=" not in raw:
            raise CliError(f"invalid option assignment '{raw}': expected KEY=VALUE", code="invalid_option")
        key_part, val_part = raw.split("=", 1)
        key_part = key_part.strip()
        if not key_part:
            raise CliError(f"empty option key in '{raw}'", code="invalid_option")

        # Try JSON decoding for booleans, lists, objects; fall back to plain string.
        parsed_val: Any = val_part
        stripped = val_part.strip()
        if stripped.startswith(("{", "[")) or stripped in ("true", "false"):
            try:
                parsed_val = json.loads(stripped)
            except json.JSONDecodeError:
                parsed_val = val_part

        if "." in key_part:
            opt_key, field_name = key_part.split(".", 1)
            existing = result.get(opt_key)
            if existing is None:
                result[opt_key] = {field_name: str(parsed_val)}
            elif isinstance(existing, dict):
                existing[field_name] = str(parsed_val)
            else:
                raise CliError(f"conflicting assignments for option '{opt_key}'", code="invalid_option")
        else:
            result[key_part] = parsed_val
    return result


def resolve_preset_tasks(interface: dict[str, Any], preset_name: str) -> dict[str, Any]:
    presets = interface.get("presets", [])
    match = next((p for p in presets if p.get("name") == preset_name), None)
    if match is None:
        raise CliError(
            f"unknown preset '{preset_name}'",
            code="unknown_preset",
            details={"available_presets": [p.get("name") for p in presets]},
        )
    tasks = [
        {"name": item["name"], "options": item.get("option", {})}
        for item in match.get("task", [])
        if item.get("enabled", True)
    ]
    return {
        "preset": match["name"],
        "label": match.get("label"),
        "description": match.get("description"),
        "tasks": tasks,
    }


def resolve_instance_plan(
    root: Path,
    interface: dict[str, Any],
    instance_query: str | None,
    *,
    include_dev: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    config = load_mxu_config(root)
    if config is None:
        raise CliError(
            f"config file not found: {root / 'config' / 'mxu-MaaPetit.json'}",
            code="config_not_found",
        )
    instances = config.get("instances", [])
    if not instances:
        raise CliError("no instances configured in config/mxu-MaaPetit.json", code="instance_not_found")
    if instance_query:
        matches = [
            item for item in instances
            if item.get("name") == instance_query or item.get("id") == instance_query
        ]
        if len(matches) != 1:
            raise CliError(
                f"instance '{instance_query}' not found",
                code="instance_not_found",
                details={"available_instances": [{"id": i.get("id"), "name": i.get("name")} for i in instances]},
            )
        page = matches[0]
    else:
        page = instances[0]

    catalog = task_catalog(interface)
    tasks: list[dict[str, Any]] = []
    for item in page.get("tasks", []):
        if not item.get("enabled", False):
            continue
        name = item.get("taskName")
        defn = catalog.get(name)
        if defn is None:
            continue
        if not include_dev and not is_task_visible(defn):
            continue
        tasks.append({"name": name, "options": dict(item.get("optionValues") or {})})

    global_opts = dict(config.get("globalOptionValues") or {})
    return page, tasks, global_opts


def compile_plan(
    root: Path,
    interface: dict[str, Any],
    *,
    task_names: list[str] | None = None,
    preset_name: str | None = None,
    plan_spec: dict[str, Any] | None = None,
    instance_name: str | None = None,
    cli_task_opts: dict[str, Any] | None = None,
    cli_global_opts: dict[str, Any] | None = None,
    raw_override: dict[str, Any] | None = None,
    controller_name: str | None = None,
    resource_name: str | None = None,
    stop_on_error: bool = False,
    include_dev: bool = False,
) -> dict[str, Any]:
    """Compile a validated, deterministic multi-task execution plan + plan_sha256."""
    sources = sum(bool(x) for x in (task_names, preset_name, plan_spec))
    if sources > 1:
        raise CliError(
            "specify only one of positional <task>..., --preset, or --plan",
            code="invalid_arguments",
        )

    # Start with saved global options from config if present (non-fatal if absent)
    config = load_mxu_config(root)
    base_global: dict[str, Any] = dict((config or {}).get("globalOptionValues") or {})
    # Keep only global options still known in interface.json
    known_globals: list[str] = []
    for gk in interface.get("global_options", []):
        option_keys_recursive(gk, interface.get("options", {}), known_globals)
    base_global = {k: v for k, v in base_global.items() if k in known_globals}

    plan_items: list[dict[str, Any]] = []
    source_kind = "tasks"

    if plan_spec is not None:
        if not isinstance(plan_spec, dict) or not isinstance(plan_spec.get("tasks"), list):
            raise CliError("plan JSON must be an object containing a 'tasks' array", code="invalid_plan")
        source_kind = "plan"
        if isinstance(plan_spec.get("global_options"), dict):
            base_global.update(plan_spec["global_options"])
        if plan_spec.get("controller") and not controller_name:
            controller_name = str(plan_spec["controller"])
        if plan_spec.get("resource") and not resource_name:
            resource_name = str(plan_spec["resource"])
        if plan_spec.get("stop_on_error"):
            stop_on_error = True
        for idx, raw_item in enumerate(plan_spec["tasks"]):
            if isinstance(raw_item, str):
                plan_items.append({"name": raw_item, "options": {}})
            elif isinstance(raw_item, dict) and raw_item.get("name"):
                plan_items.append({
                    "name": str(raw_item["name"]),
                    "options": dict(raw_item.get("options") or {}),
                    "override": raw_item.get("override"),
                })
            else:
                raise CliError(f"invalid task entry at plan.tasks[{idx}]", code="invalid_plan")
    elif preset_name:
        source_kind = f"preset:{preset_name}"
        expanded = resolve_preset_tasks(interface, preset_name)
        plan_items = expanded["tasks"]
    elif task_names:
        source_kind = "tasks"
        plan_items = [{"name": name, "options": {}} for name in task_names]
    elif instance_name:
        source_kind = f"instance:{instance_name}"
        _, plan_items, inst_global = resolve_instance_plan(
            root, interface, instance_name, include_dev=include_dev
        )
        base_global.update(inst_global)
    else:
        raise CliError(
            "nothing to run: pass <task>..., --preset <name>, --plan <file|->, or --instance <name>",
            code="missing_tasks",
        )

    if not plan_items:
        raise CliError("resolved task list is empty", code="empty_plan")

    if cli_global_opts:
        base_global.update(cli_global_opts)

    ctrl_name = controller_name or default_controller_name(interface)
    res_name = resource_name or default_resource_name(interface)

    # Validate controller & resource exist in interface.json
    ctrl_names = [c["name"] for c in interface.get("controllers", [])]
    if ctrl_name and ctrl_names and ctrl_name not in ctrl_names:
        raise CliError(
            f"unknown controller '{ctrl_name}'",
            code="unknown_controller",
            details={"available_controllers": ctrl_names},
        )

    # Resolve task defs upfront so multi-task --opt flags can be routed to matching tasks
    # (while still failing loudly if an option does not belong to any task in the plan).
    resolved_items: list[tuple[dict[str, Any], dict[str, Any], set[str]]] = []
    all_options = interface.get("options", {})
    res_def = next((r for r in interface.get("resources", []) if r.get("name") == res_name), None)
    ctrl_def = next((c for c in interface.get("controllers", []) if c.get("name") == ctrl_name), None)
    shared_scope_keys: list[str] = []
    for opt_list in ((res_def or {}).get("option", []), (ctrl_def or {}).get("option", [])):
        for k in opt_list:
            option_keys_recursive(k, all_options, shared_scope_keys)

    for item in plan_items:
        task_def = resolve_task_def(interface, item["name"], include_dev=include_dev)
        keys = list(shared_scope_keys)
        for k in task_def.get("option", []):
            option_keys_recursive(k, all_options, keys)
        resolved_items.append((item, task_def, set(keys)))

    scoped_cli_opts: dict[str, dict[str, Any]] = {}
    unscoped_cli_opts: dict[str, Any] = {}
    for raw_k, raw_v in (cli_task_opts or {}).items():
        if ":" in raw_k:
            t_prefix, opt_k = raw_k.split(":", 1)
            scoped_cli_opts.setdefault(t_prefix.strip(), {})[opt_k.strip()] = raw_v
        else:
            unscoped_cli_opts[raw_k] = raw_v

    if len(resolved_items) > 1 and unscoped_cli_opts:
        union_allowed: set[str] = set()
        for _, _, allowed_set in resolved_items:
            union_allowed.update(allowed_set)
        for opt_k in unscoped_cli_opts:
            if opt_k not in union_allowed:
                raise CliError(
                    f"option '{opt_k}' is not valid for any task in this plan",
                    code="unknown_option",
                    details={"allowed_options": sorted(union_allowed)},
                )

    compiled_tasks: list[dict[str, Any]] = []
    for item, task_def, allowed_set in resolved_items:
        merged_opts = dict(item.get("options") or {})
        if len(resolved_items) == 1:
            merged_opts.update(unscoped_cli_opts)
        else:
            for opt_k, opt_v in unscoped_cli_opts.items():
                if opt_k in allowed_set:
                    merged_opts[opt_k] = opt_v
        if task_def["name"] in scoped_cli_opts:
            merged_opts.update(scoped_cli_opts[task_def["name"]])
        if task_def.get("short_name") and task_def["short_name"] in scoped_cli_opts:
            merged_opts.update(scoped_cli_opts[task_def["short_name"]])

        merged_raw_override = item.get("override")
        if raw_override:
            if isinstance(merged_raw_override, dict):
                merged_raw_override = deep_merge_objects(merged_raw_override, raw_override)
            else:
                merged_raw_override = raw_override

        compiled = compile_task_override(
            interface,
            task_def,
            task_options=merged_opts,
            global_options=base_global,
            raw_override=merged_raw_override,
            controller_name=ctrl_name,
            resource_name=res_name,
        )
        compiled_tasks.append(compiled)

    plan_payload = {
        "source": source_kind,
        "controller": ctrl_name,
        "resource": res_name,
        "stop_on_error": bool(stop_on_error),
        "global_options": {
            k: _plain_option_value(normalize_option_value(k, interface["options"][k], v))
            for k, v in base_global.items()
            if k in interface.get("options", {})
        },
        "tasks": compiled_tasks,
    }
    canonical = json.dumps(plan_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    plan_payload["plan_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return plan_payload
