"""Persistent settings for Mavens Clipboard.

JSON at ``~/.config/mavens-clipboard/settings.json``. Unknown keys are
ignored, missing keys fall back to defaults — the file survives version
upgrades in both directions. Writes are atomic.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass, fields
from pathlib import Path

log = logging.getLogger(__name__)


def _default_config_dir() -> Path:
    import os

    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mavens-clipboard"


@dataclass(frozen=True)
class Settings:
    max_items: int = 50
    max_item_bytes: int = 4 * 1024 * 1024  # Windows parity
    capture_images: bool = True
    auto_paste: bool = True
    panel_width: int = 700
    panel_height: int = 580
    theme: str = "dark"  # "light" | "dark" — the panel's color palette

    def __post_init__(self) -> None:
        if self.max_items < 1:
            raise ValueError("max_items must be at least 1")
        if self.max_item_bytes < 1:
            raise ValueError("max_item_bytes must be at least 1")
        if self.panel_width < 250 or self.panel_height < 250:
            raise ValueError("panel must be at least 250x250")
        if self.theme not in ("light", "dark"):
            raise ValueError("theme must be 'light' or 'dark'")


class SettingsStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else _default_config_dir() / "settings.json"
        self._fields = {f.name for f in fields(Settings)}

    def load(self) -> Settings:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return Settings()
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("could not read %s (%s); using defaults", self._path, exc)
            return Settings()
        known = {k: v for k, v in raw.items() if k in self._fields}
        try:
            return Settings(**known)
        except (TypeError, ValueError) as exc:
            log.warning("invalid settings in %s (%s); using defaults",
                        self._path, exc)
            return Settings()

    def save(self, settings: Settings) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(dataclasses.asdict(settings), indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self._path)
