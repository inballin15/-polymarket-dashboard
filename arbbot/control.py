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
  arbbot: go live            (real money; needs connected + funded exchanges and approved pairs)
  arbbot: go paper           (back to pretend money)
  arbbot: set | max_trade | 25      (also: max_day, min_edge)
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from .config import KILL_SWITCH_PATH, RESUME_PATH, ROOT, STATE_PATH

PAIRS_PATH = ROOT / "pairs.yaml"
CONFIG_PATH = ROOT / "config.yaml"
# app setting -> (config section, key, min, max)
SETTINGS = {
    "max_trade": ("risk", "max_usd_per_trade", 1, 1000),
    "max_day": ("risk", "max_usd_per_day", 1, 10000),
    "min_edge": ("arb", "min_edge", 0.005, 0.2),
    "max_total": ("risk", "max_open_exposure", 10, 100000),
    "max_weekly_loss": ("risk", "max_weekly_loss", 5, 10000),
    "auto_max_trade": ("autopilot", "max_usd_per_trade", 1, 1000),
}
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
    if cmd in ("pause", "resume", "run", "go live", "go paper"):
        return cmd, []
    if cmd == "set":
        if len(args) != 2 or args[0] not in SETTINGS:
            raise ControlError(f"Expected: arbbot: set | <{'|'.join(SETTINGS)}> | <number>")
        try:
            float(args[1])
        except ValueError:
            raise ControlError("The value must be a number.")
        return cmd, args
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


def _set_config_line(section: str, key: str, value: str, path: Path) -> None:
    """Change one `key: value` line inside `section:` keeping comments and layout."""
    lines = path.read_text().splitlines(keepends=True)
    in_sec = False
    for i, line in enumerate(lines):
        if re.match(r"^\S", line):
            in_sec = line.split(":")[0].strip() == section
        elif in_sec and re.match(rf"^\s+{re.escape(key)}\s*:", line):
            m = re.match(rf"^(\s+{re.escape(key)}\s*:\s*)([^#\n]*?)(\s*#.*)?(\n?)$", line)
            lines[i] = f"{m.group(1)}{value}{m.group(3) or ''}{m.group(4)}"
            path.write_text("".join(lines))
            return
    raise ControlError(f"{section}.{key} not found in config.yaml")


def set_mode(mode: str, path: Path = CONFIG_PATH, pairs_path: Path = PAIRS_PATH) -> str:
    text = path.read_text()
    new = re.sub(r"^mode:\s*\w+", f"mode: {mode}", text, count=1, flags=re.M)
    path.write_text(new)
    if mode == "live":
        return ("Real trading is ON. The bot trades real money on its own, within your limits, as soon as "
                "both exchanges are connected and funded. Until then it practices with pretend money.")
    return "Practice only: the bot now uses pretend money. Open trades still settle normally."


def set_setting(name: str, value: str, path: Path = CONFIG_PATH) -> str:
    section, key, lo, hi = SETTINGS[name]
    v = float(value)
    if not lo <= v <= hi:
        raise ControlError(f"{name} must be between {lo} and {hi}.")
    _set_config_line(section, key, f"{v:g}", path)
    label = {"max_trade": "Max per trade", "max_day": "Max per day", "min_edge": "Minimum profit per contract",
             "max_total": "Max money in trades at once", "max_weekly_loss": "Weekly loss limit",
             "auto_max_trade": "Max per auto-checked trade"}[name]
    shown = f"{v * 100:g}¢" if name == "min_edge" else f"${v:g}"
    return f"{label} set to {shown}."


def pause(path: Path = KILL_SWITCH_PATH) -> str:
    path.write_text("Paused from the phone app. Submit 'arbbot: resume' to start again.\n")
    return "Paused. The bot will stop trading within about a minute (it keeps updating the app)."


def resume(path: Path = KILL_SWITCH_PATH, state_path: Path = STATE_PATH, resume_path: Path = RESUME_PATH) -> str:
    from datetime import datetime, timezone
    resume_path.write_text(datetime.now(timezone.utc).isoformat() + "\n")  # running bot clears its halt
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
    if cmd == "go live":
        return cmd, set_mode("live")
    if cmd == "go paper":
        return cmd, set_mode("paper")
    if cmd == "set":
        return cmd, set_setting(args[0], args[1])
    k, pm = args
    if cmd == "reject":
        return cmd, set_pair(k, pm, approved=False, rejected=True, note=note)
    return cmd, set_pair(k, pm, approved=True, invert=cmd == "approve-inverted", note=note)
