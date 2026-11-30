"""Phone-friendly remote control.

The dashboard's buttons open a pre-filled GitHub issue. When the repo owner submits it,
.github/workflows/control.yml runs `python -m arbbot control "<issue title>"`, which applies
the command here, commits the change, comments the result and closes the issue.

Issue titles (case-insensitive):
  arbbot: pause
  arbbot: resume
  arbbot: run
  arbbot: approve | <kalshi ticker> | <polymarket slug>
  arbbot: approve-inverted | <kalshi ticker> | <polymarket slug>
  arbbot: reject | <kalshi ticker> | <polymarket slug>
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from .config import KILL_SWITCH_PATH, ROOT, STATE_PATH

PAIRS_PATH = ROOT / "pairs.yaml"
_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")


class ControlError(ValueError):
    pass


def parse(title: str) -> tuple[str, list[str]]:
    t = title.strip()
    m = re.match(r"^\s*arbbot\s*:\s*(.+)$", t, re.I)
    if not m:
        raise ControlError("Not an arbbot command. Titles start with 'arbbot:'.")
    parts = [p.strip() for p in m.group(1).split("|")]
    cmd, args = parts[0].lower(), parts[1:]
    if cmd in ("pause", "resume", "run"):
        return cmd, []
    if cmd in ("approve", "approve-inverted", "reject"):
        if len(args) != 2 or not all(_SAFE_ID.match(a) for a in args):
            raise ControlError("Expected: arbbot: approve | <kalshi ticker> | <polymarket slug>")
        return cmd, args
    raise ControlError(f"Unknown command '{cmd}'. Use pause, resume, run, approve, approve-inverted or reject.")


def _load_pairs(path: Path) -> tuple[str, list[dict]]:
    text = path.read_text() if path.exists() else "pairs: []\n"
    header = text[: text.find("pairs:")] if "pairs:" in text else ""
    data = yaml.safe_load(text) or {}
    return header, list(data.get("pairs") or [])


def _save_pairs(path: Path, header: str, pairs: list[dict]):
    body = yaml.safe_dump({"pairs": pairs}, sort_keys=False, allow_unicode=True, width=1000)
    path.write_text(header + body)


def set_pair(kalshi: str, polymarket: str, *, approved: bool, invert: bool = False,
             rejected: bool = False, note: str = "", path: Path = PAIRS_PATH) -> str:
    header, pairs = _load_pairs(path)
    entry = next((p for p in pairs if p.get("kalshi") == kalshi and p.get("polymarket") == polymarket), None)
    if entry is None:
        entry = {"kalshi": kalshi, "polymarket": polymarket}
        pairs.append(entry)
    entry.update(invert=bool(invert), approved=bool(approved))
    if rejected:
        entry["rejected"] = True
    else:
        entry.pop("rejected", None)
    if note:
        entry["note"] = note
    _save_pairs(path, header, pairs)
    if rejected:
        return f"Rejected {polymarket} ⇄ {kalshi}. It won't be proposed or traded again."
    side = " (inverted: Polymarket YES = Kalshi NO)" if invert else ""
    return f"Approved {polymarket} ⇄ {kalshi}{side}. It can now be traded live."


def pause(path: Path = KILL_SWITCH_PATH) -> str:
    path.write_text("Paused from the phone app. Submit 'arbbot: resume' to start again.\n")
    return "Paused. The bot will stop trading within about a minute (it keeps updating the app)."


def resume(path: Path = KILL_SWITCH_PATH, state_path: Path = STATE_PATH) -> str:
    msg = []
    if path.exists():
        path.unlink()
        msg.append("Resumed")
    if state_path.exists():
        s = json.loads(state_path.read_text())
        if s.get("halted"):
            msg.append(f"cleared safety halt ({s.get('halt_reason', '')[:120]})")
            s["halted"], s["halt_reason"] = False, ""
            state_path.write_text(json.dumps(s, indent=1))
    return (". ".join(msg) or "The bot wasn't paused") + ". Trading continues on the next cycle."


def apply(title: str, note: str = "") -> tuple[str, str]:
    """Returns (command, human message). 'run' is handled by the workflow itself."""
    cmd, args = parse(title)
    if cmd == "pause":
        return cmd, pause()
    if cmd == "resume":
        return cmd, resume()
    if cmd == "run":
        return cmd, "Starting a scan now. Results show up in the app in a few minutes."
    k, pm = args
    if cmd == "reject":
        return cmd, set_pair(k, pm, approved=False, rejected=True, note=note)
    return cmd, set_pair(k, pm, approved=True, invert=cmd == "approve-inverted", note=note)
