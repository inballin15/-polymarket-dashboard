"""Configuration loading (config.yaml + pairs.yaml + environment)."""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "docs" / "data" / "state.json"
CANDIDATES_PATH = ROOT / "docs" / "data" / "candidates.json"
LABELS_PATH = ROOT / "data" / "labeled_pairs.csv"
MODEL_PATH = ROOT / "models" / "matcher.pkl"
KILL_SWITCH_PATH = ROOT / "KILL_SWITCH"


def _truthy(v: str | None) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Pair:
    kalshi: str
    polymarket: str
    invert: bool = False
    approved: bool = False
    rejected: bool = False
    note: str = ""


@dataclass
class Config:
    raw: dict
    pairs: list[Pair] = field(default_factory=list)

    def get(self, section: str, key: str, default=None):
        return (self.raw.get(section) or {}).get(key, default)

    @property
    def live(self) -> bool:
        """Live when config says `mode: live` (switched from the app with "Go live").
        Setting the LIVE_TRADING secret/env to "false" is an extra override that forces paper."""
        return self.raw.get("mode") == "live" and os.getenv("LIVE_TRADING", "").strip().lower() != "false"

    @property
    def mode_label(self) -> str:
        if self.live:
            return "live"
        if self.raw.get("mode") == "live":
            return "paper (live blocked: LIVE_TRADING secret is 'false')"
        return "paper"

    @property
    def polymarket_venue(self) -> str:
        v = str((self.raw.get("polymarket") or {}).get("venue", "us")).lower()
        return "international" if v.startswith("int") else "us"

    @property
    def halted_by_switch(self) -> bool:
        return KILL_SWITCH_PATH.exists() or _truthy(os.getenv("BOT_HALT")) or _remote_kill_switch()


_remote_cache = {"t": 0.0, "v": False}


def _remote_kill_switch() -> bool:
    """On GitHub Actions, also see a pause made from the phone *during* a run:
    check whether KILL_SWITCH exists on origin/main (cached for 30s)."""
    if not os.getenv("GITHUB_ACTIONS"):
        return False
    if time.time() - _remote_cache["t"] < 30:
        return _remote_cache["v"]
    try:
        subprocess.run(["git", "fetch", "-q", "--depth=1", "origin", "main"], cwd=ROOT, timeout=20,
                       check=True, capture_output=True)
        r = subprocess.run(["git", "cat-file", "-e", "FETCH_HEAD:KILL_SWITCH"], cwd=ROOT, capture_output=True)
        _remote_cache["v"] = r.returncode == 0
    except Exception:
        pass  # network hiccup: keep the last known value
    _remote_cache["t"] = time.time()
    return _remote_cache["v"]


def load_config(config_path: Path | None = None, pairs_path: Path | None = None) -> Config:
    config_path = config_path or ROOT / "config.yaml"
    pairs_path = pairs_path or ROOT / "pairs.yaml"
    raw = yaml.safe_load(config_path.read_text()) or {}
    pairs: list[Pair] = []
    if pairs_path.exists():
        for p in (yaml.safe_load(pairs_path.read_text()) or {}).get("pairs") or []:
            if p.get("kalshi") and p.get("polymarket"):
                pairs.append(Pair(
                    kalshi=str(p["kalshi"]).strip(),
                    polymarket=str(p["polymarket"]).strip(),
                    invert=bool(p.get("invert", False)),
                    approved=bool(p.get("approved", False)) and not p.get("rejected"),
                    rejected=bool(p.get("rejected", False)),
                    note=str(p.get("note", "")),
                ))
    return Config(raw=raw, pairs=pairs)
