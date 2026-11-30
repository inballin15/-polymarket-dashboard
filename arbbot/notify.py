"""Phone push notifications via ntfy (https://ntfy.sh): free, no account.

Install the ntfy app, subscribe to a hard-to-guess topic name, and set the same
name as the NTFY_TOPIC secret. Anyone who knows the topic can read it, so make
it long and random. NTFY_SERVER can point at a self-hosted server.
"""
from __future__ import annotations

import logging
import os

import requests

log = logging.getLogger("arbbot")


def notify(title: str, message: str, priority: str = "default", tags: str = "") -> bool:
    topic = os.getenv("NTFY_TOPIC", "").strip()
    if not topic:
        return False
    server = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    try:
        r = requests.post(f"{server}/{topic}", data=message.encode("utf-8"), timeout=10, headers={
            "Title": title.encode("ascii", "ignore").decode(), "Priority": priority, "Tags": tags,
        })
        return r.ok
    except Exception as e:  # never let alerts break trading
        log.warning("notify failed: %s", e)
        return False
