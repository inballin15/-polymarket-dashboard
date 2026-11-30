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

from .config import ROOT, STATE_PATH

log = logging.getLogger("arbbot")
BRANCH = "bot-state"
_last = {"t": 0.0}


def _git(*args: str, input: str | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, input=input, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()[:200]}")
    return r.stdout.strip()


def publish(force: bool = False, min_interval: float = 120.0, path: Path = STATE_PATH) -> bool:
    if not os.getenv("GITHUB_ACTIONS") or not path.exists():
        return False
    if not force and time.time() - _last["t"] < min_interval:
        return False
    try:
        blob = _git("hash-object", "-w", str(path))
        tree = _git("mktree", input=f"100644 blob {blob}\tstate.json\n")
        commit = _git("-c", "user.name=arbbot", "-c", "user.email=arbbot@users.noreply.github.com",
                      "commit-tree", tree, "-m", "bot state")
        _git("push", "-q", "-f", "origin", f"{commit}:refs/heads/{BRANCH}")
        _last["t"] = time.time()
        return True
    except Exception as e:  # never let publishing break trading
        log.warning("publish failed: %s", e)
        return False
