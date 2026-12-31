"""Player YAML schema, validation, writer and reader.

Stdlib only. The writer emits the shape of ``tools/ap_local_session.build_player_yaml`` (same lines, same order)
followed by the player options; the reader accepts only that shape. Hidden and dev options (HIDDEN_FIXED,
suppress_spare_coins, dev_allow_keep_rewards, test_placement_*) are never shown or written, and
``vanilla_rewards: keep`` is not offered.

Player names follow Archipelago's own rule (``bridge.slot_key``): 1-16 characters of any kind (spaces, dots, Unicode,
``{number}``-style placeholders), not exactly "Archipelago", no control characters. A name that is not a plain word is
written as a double-quoted YAML string so a YAML parser reads back exactly the same text. Paths never use the name
itself, only ``slot_key(name)``.
"""

from __future__ import annotations

import json
import re

from bridge.slot_key import slot_name_error

GAME = "PRAGMATA"
DEFAULT_DESCRIPTION = "PRAGMATA local isolated session"  # identical to build_player_yaml
NAME_MAX = 16

SCHEMA = [
    {
        "key": "progression_balancing", "label": "Progression balancing", "type": "range",
        "help": "Higher means you get stuck less often waiting for other players. Only matters with more than one "
                "player; it does nothing in a solo game. 50 is the Archipelago default.",
        "min": 0, "max": 99, "default": 50,
    },
    {
        "key": "accessibility", "label": "Accessibility", "type": "choice",
        "help": "Full (recommended): every check can be reached. Minimal: only the goal is guaranteed reachable, "
                "and some checks may be impossible.",
        "choices": [("full", "Full"), ("minimal", "Minimal")], "default": "full",
    },
    {
        "key": "scan_upgrades", "label": "Scan upgrades", "type": "choice",
        "help": "How Object Scan and Bot Scan are obtained. With Scan: they unlock on their own once you get the story "
                "Scan ability. In pool: both become randomized items.",
        "choices": [("with_scan", "With Scan"), ("in_pool", "In pool")], "default": "with_scan",
    },
    {
        "key": "stamp_club_checks", "label": "Stamp Club checks", "type": "toggle",
        "help": "Stamp Club cells and bingo rewards are checks (69 checks). "
                "Off: the Stamp Club stays exactly like the normal game.",
        "default": True,
    },
    {
        "key": "training_sim_checks", "label": "Training sim checks", "type": "toggle",
        "help": "Each training sim's clear is one check (30 checks). Individual sim objectives are not checks yet. "
                "Off: no sim checks and Training Data is not randomized.",
        "default": True,
    },
    {
        "key": "data_log_checks", "label": "Data log checks", "type": "toggle",
        "help": "Every data log is a check (53 checks). Off: data logs stay like the normal game.",
        "default": True,
    },
    {
        "key": "early_abilities", "label": "Early abilities", "type": "multi",
        "help": "Tick the abilities Archipelago should place among your first checks. None ticked: normal placement.",
        "choices": [("Ability: Overdrive", "Overdrive Protocol"), ("Ability: Lim Eraser", "Lim Eraser"),
                    ("Ability: Cleanse", "Cleanse"), ("Ability: Deletion Protocol", "Deletion Protocol")],
        "default": [],
    },
]
_BY_KEY = {o["key"]: o for o in SCHEMA}
_WRITE_ORDER = ["progression_balancing", "accessibility", "scan_upgrades", "stamp_club_checks", "training_sim_checks",
                "data_log_checks", "early_abilities"]
# Options hidden from players (world options.py Visibility.none): never written, so the world defaults apply.
# A hand-edited YAML that still names them is accepted only with exactly these values.
HIDDEN_FIXED = {"location_set": "default_enabled", "item_pool_mode": "proven_broad", "vanilla_rewards": "suppress",
                "lunafilament_pickups": False}

_PLAIN_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")
_YAML_WORDS = frozenset(("y", "n", "yes", "no", "on", "off", "true", "false", "null", "nan", "inf"))


class YamlError(ValueError):
    """Unreadable or unsupported player YAML."""


def defaults() -> dict:
    return {o["key"]: (list(o["default"]) if isinstance(o["default"], list) else o["default"]) for o in SCHEMA}


def validate_name(name) -> list:
    err = slot_name_error(name)
    return [err] if err else []


def _yaml_name(name: str) -> str:
    """The name as a YAML scalar: plain for a simple word, else a double-quoted JSON string (valid YAML, UTF-8 kept)."""
    if _PLAIN_NAME_RE.match(name) and name.lower() not in _YAML_WORDS:
        return name
    return json.dumps(name, ensure_ascii=False)


def validate(values: dict, name: str | None = None) -> list:
    """Error strings for ``values`` (and ``name`` when given); empty means valid. Unknown keys are errors."""
    errors = []
    if name is not None:
        errors += validate_name(name)
    for key, val in values.items():
        opt = _BY_KEY.get(key)
        if opt is None:
            errors.append(f"unknown or hidden option {key!r}")
        elif opt["type"] == "choice":
            if val not in [c[0] for c in opt["choices"]]:
                errors.append(f"{key}: {val!r} is not one of {[c[0] for c in opt['choices']]}")
        elif opt["type"] == "toggle":
            if not isinstance(val, bool):
                errors.append(f"{key}: must be true or false")
        elif opt["type"] == "multi":
            allowed = [c[0] for c in opt["choices"]]
            if not isinstance(val, list) or any(v not in allowed for v in val) or len(set(val)) != len(val):
                errors.append(f"{key}: must be a list of unique values from {allowed}")
        elif opt["type"] == "range":
            if isinstance(val, bool) or not isinstance(val, int) or not opt["min"] <= val <= opt["max"]:
                errors.append(f"{key}: must be an integer {opt['min']}-{opt['max']}")
    return errors


def _scalar(v) -> str:
    if isinstance(v, list):
        return json.dumps(v)  # JSON flow list = valid YAML (item names contain ':')
    return ("true" if v else "false") if isinstance(v, bool) else str(v)


def to_yaml(name: str, values: dict, description: str | None = None) -> str:
    merged = {**defaults(), **values}
    errors = validate(merged, name)
    if errors:
        raise YamlError("; ".join(errors))
    desc = DEFAULT_DESCRIPTION if description is None else description
    if not isinstance(desc, str) or not desc.strip() or any(ord(c) < 0x20 for c in desc):
        raise YamlError("description must be a non-empty single line")
    if re.search(r"[:#'\"{}\[\],&*!|>%@`]", desc) or desc != desc.strip():
        desc = json.dumps(desc)  # JSON strings are valid YAML double-quoted scalars
    out = f"name: {_yaml_name(name)}\ngame: {GAME}\ndescription: {desc}\n{GAME}:\n"
    for key in _WRITE_ORDER:
        out += f"  {key}: {_scalar(merged[key])}\n"
    return out


def _strip_comment(line: str) -> str:
    quote = None
    skip = False
    for i, ch in enumerate(line):
        if skip:
            skip = False
        elif quote:
            if ch == "\\" and quote == '"':
                skip = True
            elif ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _unquote(raw: str, where: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        if raw[0] == '"':
            try:
                out = json.loads(raw)
            except ValueError:
                raise YamlError(f"{where}: bad quoted string") from None
            return out
        return raw[1:-1].replace("''", "'")
    if raw and raw[0] in "'\"":
        raise YamlError(f"{where}: unterminated quote")
    return raw


def from_yaml(text: str):
    """Parse the exact shape ``to_yaml`` writes. Returns ``(name, values)``; raises YamlError otherwise."""
    top = {}
    values = {}
    in_block = False
    for n, raw in enumerate(text.lstrip("﻿").splitlines(), 1):
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        if "\t" in line[: len(line) - len(line.lstrip())]:
            raise YamlError(f"line {n}: tabs are not allowed")
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if body in ("---", "..."):
            if top or values or in_block:
                raise YamlError(f"line {n}: multiple documents are not supported")
            continue
        key, sep, rest = body.partition(":")
        if not sep or not key or (rest and not rest.startswith(" ")):
            raise YamlError(f"line {n}: expected 'key: value'")
        key = _unquote(key, f"line {n}")
        rest = rest.strip()
        if indent == 0:
            if key == GAME:
                if rest:
                    raise YamlError(f"line {n}: the {GAME!r} block must be a mapping")
                if in_block:
                    raise YamlError(f"line {n}: duplicate {GAME!r} block")
                in_block = True
            elif key in ("name", "game", "description"):
                if key in top:
                    raise YamlError(f"line {n}: duplicate {key!r}")
                top[key] = _unquote(rest, f"line {n}")
                in_block = False
            else:
                raise YamlError(f"line {n}: unsupported top-level key {key!r}")
        else:
            if not in_block:
                raise YamlError(f"line {n}: indented line outside the {GAME!r} block")
            if key in HIDDEN_FIXED:
                hid = _unquote(rest, f"line {n}")
                if hid.lower() != _scalar(HIDDEN_FIXED[key]):
                    raise YamlError(f"line {n}: {key} is fixed at {_scalar(HIDDEN_FIXED[key])!r}")
                continue
            opt = _BY_KEY.get(key)
            if opt is None:
                raise YamlError(f"line {n}: unsupported option {key!r}")
            if key in values:
                raise YamlError(f"line {n}: duplicate option {key!r}")
            val = _unquote(rest, f"line {n}")
            if opt["type"] == "multi":
                try:
                    val = json.loads(rest)
                except ValueError:
                    raise YamlError(f"line {n}: {key} must be a list like [\"Ability: Cleanse\"]") from None
            elif opt["type"] == "toggle":
                low = val.lower()
                if low not in ("true", "false"):
                    raise YamlError(f"line {n}: {key} must be true or false")
                val = low == "true"
            elif opt["type"] == "range":
                if not re.fullmatch(r"\d{1,3}", val):
                    raise YamlError(f"line {n}: {key} must be an integer")
                val = int(val)
            values[key] = val
    if "name" not in top:
        raise YamlError("missing 'name'")
    if top.get("game") != GAME:
        raise YamlError(f"'game' must be {GAME!r}")
    if not in_block:
        raise YamlError(f"missing {GAME!r} block")
    errors = validate(values, top["name"])
    if errors:
        raise YamlError("; ".join(errors))
    return top["name"], {**defaults(), **values}
