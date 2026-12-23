"""Changing a few settings of a .env file, and leaving everything else as it was."""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path


def update_env(file: Path, changes: Mapping[str, str]) -> None:
    """Rewritten next to itself and then swapped, so that it is never half there."""
    if any("\n" in value or "\r" in value for value in changes.values()):
        raise ValueError("a setting holds on one line")
    text = file.read_text(encoding="utf-8-sig") if file.exists() else ""
    lines, left = [], dict(changes)
    for line in text.splitlines():
        name = re.match(r"\s*(?:export\s+)?(\w+)\s*=", line)
        if name and name[1] in changes:
            if name[1] in left:
                lines.append(f"{name[1]}={left.pop(name[1])}")
            continue  # set twice: the last one would win over ours
        lines.append(line)
    lines += [f"{name}={value}" for name, value in left.items()]
    draft = file.with_name(file.name + ".new")
    draft.touch(mode=0o600)  # it may hold a token
    draft.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(draft, file)
