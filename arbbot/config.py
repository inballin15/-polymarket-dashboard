"""Configuration loading (config.yaml + pairs.yaml + environment)."""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "docs" / "data" / "state.json"
CANDIDATES_PATH = ROOT / "docs" / "data" / "candidates.json"
LABELS_PATH = ROOT / "data" / "labeled_pairs.csv"
MODEL_PATH = ROOT / "models" / "matcher.pkl"
KILL_SWITCH_PATH = ROOT / "KILL_SWITCH"


def host() -> str:
    """'server' (always-on server), 'github' (GitHub Actions) or 'local'."""
    if os.getenv("ARBBOT_SERVER"):
        return "server"
    return "github" if os.getenv("GITHUB_ACTIONS") else "local"


def remote_enabled() -> bool:
    """Sync phone commands from GitHub and publish results for the app (server or GitHub Actions)."""
    return host() != "local"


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
        return KILL_SWITCH_PATH.exists() or _truthy(os.getenv("BOT_HALT"))


RESUME_PATH = ROOT / "resume.txt"
SYNCED_FILES = ("config.yaml", "pairs.yaml")


def sync_from_main() -> bool:
    """On GitHub Actions, pull the phone's latest commands into this running bot:
    config.yaml (go live/paper, limits), pairs.yaml (approvals), KILL_SWITCH (pause) and
    resume.txt (resume). Returns True when something changed. Safe to call every cycle."""
    if not remote_enabled():
        return False

    def git(*a, check=True):
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=30, check=check)

    try:
        git("fetch", "-q", "--depth=1", "origin", "main")
    except Exception:
        return False  # offline for a moment: keep current settings
    changed = False
    for name in SYNCED_FILES:
        r = git("show", f"FETCH_HEAD:{name}", check=False)
        path = ROOT / name
        if r.returncode == 0 and (not path.exists() or path.read_text() != r.stdout):
            path.write_text(r.stdout)
            changed = True
    for path in (KILL_SWITCH_PATH, RESUME_PATH):
        r = git("show", f"FETCH_HEAD:{path.name}", check=False)
        if r.returncode == 0:
            if not path.exists() or path.read_text() != r.stdout:
                path.write_text(r.stdout)
                changed = True
        elif path.exists():
            path.unlink()
            changed = True
    return changed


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
