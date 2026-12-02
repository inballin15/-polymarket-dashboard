"""Publish the latest bot state for the app every couple of minutes while a run is going.

The state is pushed as a single commit to the `bot-state` branch (force-pushed, so it never
grows history and never triggers a site rebuild). The app reads it straight from GitHub's API,
so results show up within ~2 minutes instead of only when a run ends.
Only active on GitHub Actions; a no-op elsewhere.
"""
from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path

from .config import ROOT, STATE_PATH, remote_enabled

log = logging.getLogger("arbbot")
BRANCH = "bot-state"
HISTORY_PATH = ROOT / "data" / "odds_history.jsonl"   # our own sports-odds history (grows over time)
_last = {"t": 0.0}


def restore_history(path: Path = HISTORY_PATH) -> None:
    """Fresh GitHub runners start empty: bring back the history saved with the last state."""
    if path.exists() or not remote_enabled():
        return
    try:
        _git("fetch", "-q", "--depth=1", "origin", BRANCH)
        text = _git("show", f"FETCH_HEAD:{path.name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n")
    except Exception:
        pass  # nothing saved yet


def _git(*args: str, input: str | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, input=input, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()[:200]}")
    return r.stdout.strip()


def fetch_published() -> dict | None:
    """The latest state any instance of the bot published (bot-state branch), or None."""
    import json
    try:
        _git("fetch", "-q", "--depth=1", "origin", BRANCH)
        return json.loads(_git("show", "FETCH_HEAD:state.json"))
    except Exception:
        return None


def server_alive(max_age_seconds: float = 300) -> bool:
    """Is an always-on server instance running (published within the last few minutes)?"""
    from datetime import datetime, timezone
    s = fetch_published()
    if not s or s.get("host") != "server" or not s.get("updated_at"):
        return False
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(s["updated_at"])).total_seconds()
    return age < max_age_seconds


def publish(force: bool = False, min_interval: float = 120.0, path: Path = STATE_PATH) -> bool:
    if not remote_enabled() or not path.exists():
        return False
    if not force and time.time() - _last["t"] < min_interval:
        return False
    try:
        blob = _git("hash-object", "-w", str(path))
        entries = f"100644 blob {blob}\tstate.json\n"
        if HISTORY_PATH.exists():
            entries += f"100644 blob {_git('hash-object', '-w', str(HISTORY_PATH))}\t{HISTORY_PATH.name}\n"
        tree = _git("mktree", input=entries)
        commit = _git("-c", "user.name=arbbot", "-c", "user.email=arbbot@users.noreply.github.com",
                      "commit-tree", tree, "-m", "bot state")
        _git("push", "-q", "-f", "origin", f"{commit}:refs/heads/{BRANCH}")
        _last["t"] = time.time()
        return True
    except Exception as e:  # never let publishing break trading
        log.warning("publish failed: %s", e)
        return False
