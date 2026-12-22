"""Settings come from a file people copy and fill in, or leave as it is."""
from __future__ import annotations

from pathlib import Path

import pytest

from snipe_rugg.config import Settings

EXAMPLE = Path(__file__).parent.parent / ".env.example"


@pytest.fixture(autouse=True)
def _nothing_from_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
        monkeypatch.delenv(name, raising=False)


def _load(path: Path | None) -> Settings:
    return Settings(_env_file=path)  # type: ignore[call-arg]


def test_the_example_copied_as_it_is_changes_nothing() -> None:
    assert _load(EXAMPLE) == _load(None)


def test_the_example_tells_about_every_setting() -> None:
    names = {line.partition("=")[0] for line in EXAMPLE.read_text(encoding="utf-8").splitlines() if "=" in line and line[0] != "#"}
    assert names == {name.upper() for name in Settings.model_fields}


def test_a_file_from_an_earlier_release_still_loads(tmp_path: Path) -> None:
    old = tmp_path / ".env"
    old.write_text("DISCORD_TOKEN=abc\nDISCORD_ALERT_CHANNEL_ID=\nREDIS_URL=redis://localhost\nDEX_API_KEY=\nENVIRONMENT=development\n")
    settings = _load(old)
    assert (settings.discord_token, settings.discord_alert_channel_id) == ("abc", None)
