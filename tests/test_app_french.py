"""No sentence of the program should reach the window in English."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from snipe_rugg.app.french import french

SOURCES = Path(__file__).parent.parent / "src/snipe_rugg"


@pytest.mark.parametrize(("english", "expected"), [
    ("Ink: 1,244 trades sampled (3% of the period); identifying pools", "Ink : échantillon de 1,244 échanges (3 % de la période) ; identifie les pools"),
    ("its owner can create more tokens, change the tax", "son propriétaire peut créer de nouveaux tokens, changer la taxe"),
    ("its code can block wallets, and who may do it is unknown", "son code permet de bloquer des wallets, et on ne sait pas qui peut le faire"),
    ("10 wallets among those seen lately hold 31% of the supply, contracts that may be lockers or other pools 12%",
     "10 des wallets vus récemment détiennent 31 % des tokens, et des contrats (verrous ou autres pools) 12 %"),
    ("bought within the same second (RUN0, RUN1 and 3 more)", "ont acheté à la même seconde (RUN0, RUN1 et 3 autres)"),
    ("No chain called 'inkk'. Did you mean: ink?", ("Aucune chaîne ne s'appelle 'inkk'. Peut-être : ink ? "
     "Une chaîne absente de la liste peut être donnée par l'adresse d'un de ses nœuds (https://...).")),
    ("something new", "something new"),
])
def test_wording(english: str, expected: str) -> None:
    assert french(english) == expected


def _sentences(file: str, function: str) -> list[str]:
    """First texts given to `function` in a source file, their variables replaced by a number."""
    found = []
    for node in ast.walk(ast.parse((SOURCES / file).read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name == function:
            found += [_plain(part) for argument in node.args for part in ast.walk(argument) if isinstance(part, ast.Constant | ast.JoinedStr)]
    return [text for text in found if " " in text]


def _plain(node: ast.expr) -> str:
    if isinstance(node, ast.JoinedStr):
        return "".join(str(p.value) if isinstance(p, ast.Constant) else _value(p) for p in node.values)
    return str(node.value) if isinstance(node, ast.Constant) else ""


def _value(node: ast.expr) -> str:
    """What a variable part looks like once written."""
    assert isinstance(node, ast.FormattedValue)
    if isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") == "count":
        return f"7 {ast.literal_eval(node.value.args[1])}s"
    known = {"cannot": "cannot", "seen": "nobody sold it yet", "whose": "the 10 largest wallets", "listed": "block wallets", "on_sales": "7% on sales"}
    if isinstance(node.value, ast.Name) and node.value.id in known:
        return known[node.value.id]
    return "7%" if node.format_spec and "%" in ast.unparse(node.format_spec) else "7"


@pytest.mark.parametrize(("file", "function"), [
    ("radar/safety.py", "Check"), ("doctor.py", "Check"), ("radar/runners.py", "report"), ("radar/scan.py", "report"),
    ("radar/validate.py", "report"), ("radar/hot.py", "report"), ("radar/autopilot.py", "_report"), ("radar/watch.py", "_report"),
])
def test_every_message_has_its_translation(file: str, function: str) -> None:
    whole = [text for text in _sentences(file, function) if len(re.findall(r"[a-z]{2,}", text)) > 2]
    assert whole
    left = [text for text in whole if french(text) == text and not any(text != other and text in other for other in whole)]
    assert left == []
