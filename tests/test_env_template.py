"""An empty value in ``.env.example`` means that the user must supply it, and the
update stops until they do. An optional setting is commented out instead."""

import re
from pathlib import Path

TEMPLATE = Path(__file__).parents[1] / ".env.example"
# What setup fills in by itself, or already knows to be optional.
KNOWN_TO_SETUP = {
    "API_KEY",
    "TORRENT_DOWNLOADER_API_KEY",
    "MEDIALAB_JELLYFIN_API_KEY",
    "DISCORD_NOTIFY_WEBHOOK_URL",
}


def test_no_new_setting_stops_an_update() -> None:
    template = TEMPLATE.read_text(encoding="utf-8")
    assert set(re.findall(r"^([A-Z_]+)=\s*$", template, re.MULTILINE)) == KNOWN_TO_SETUP
