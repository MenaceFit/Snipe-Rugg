"""Which program ran which named instruction, read from a transaction's logs.

Anchor programs log "Program log: Instruction: <Name>" and the runtime logs
every program's invoke/success, so the call stack can be followed without any
program's IDL. This works on a live `logsSubscribe` notification too, i.e.
*before* paying for a getTransaction: the difference between fetching the ~1%
of Pump.fun transactions that matter and fetching all of them.
"""
from __future__ import annotations

import re

from snipe_rugg.decoder.constants import PUMP_FUN_PROGRAM

_INVOKE = re.compile(r"^Program (\S+) invoke \[\d+\]$")
_EXIT = re.compile(r"^Program (\S+) (?:success|failed.*)$")
_INSTRUCTION = "Program log: Instruction: "

# Versioned in place by Pump.fun (Create -> CreateV2, Migrate -> MigrateV2).
_CREATE = re.compile(r"^Create(?:V\d+)?$")
_MIGRATE = re.compile(r"^Migrate(?:V\d+)?$")


def program_instructions(logs: list[str] | None) -> list[tuple[str, str]]:
    """(program id, instruction name) in execution order."""
    stack: list[str] = []
    found: list[tuple[str, str]] = []
    for line in logs or ():
        if match := _INVOKE.match(line):
            stack.append(match.group(1))
        elif _EXIT.match(line):
            if stack:
                stack.pop()
        elif line.startswith(_INSTRUCTION) and stack:
            found.append((stack[-1], line.removeprefix(_INSTRUCTION).strip()))
    return found


def is_pump_fun_launch(logs: list[str] | None) -> bool:
    return any(p == PUMP_FUN_PROGRAM and _CREATE.match(name) for p, name in program_instructions(logs))


def is_pump_fun_graduation(logs: list[str] | None) -> bool:
    return any(p == PUMP_FUN_PROGRAM and _MIGRATE.match(name) for p, name in program_instructions(logs))
