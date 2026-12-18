# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

"""Workspace Unicode emoji identities."""

import importlib.resources
import json
import re

NAMES_BY_CODE = json.loads(
    importlib.resources.files("workspace.common")
    .joinpath("unicode_emoji.json")
    .read_text(encoding="utf-8")
)["workspace"]
CODE_BY_NAME = {name: code for code, names in NAMES_BY_CODE.items() for name in names}
CODE_BY_NAME.update(
    {
        "".join(chr(int(point, 16)) for point in code.split("-")): code
        for code in NAMES_BY_CODE
    }
)


def code_for_name(name: str) -> str | None:
    symbol = name.replace("\ufe0f", "")
    if symbol in CODE_BY_NAME:
        return CODE_BY_NAME[symbol]
    shortcode = re.sub(r"[\s-]+", "_", name.strip().lower().strip(":"))
    shortcode = re.sub(r"_+", "_", shortcode).strip("_")
    return CODE_BY_NAME.get(shortcode)


def normalize_name(name: str) -> str:
    code = code_for_name(name)
    return NAMES_BY_CODE[code][0] if code is not None else name


def normalize_code(code: str) -> str:
    return "-".join(
        f"{int(point, 16):04x}" for point in code.split("-") if int(point, 16) != 0xFE0F
    )


def name_for_code(code: str, name: str) -> str:
    code = normalize_code(code)
    names = NAMES_BY_CODE.get(code)
    if names is not None:
        return names[0]
    # Keep an unknown provider code distinct from known Workspace shortcodes.
    return "".join(chr(int(point, 16)) for point in code.split("-"))
