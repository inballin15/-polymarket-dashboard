"""Shared data types."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

# A price ladder: list of (price in dollars 0..1, quantity in contracts), best first.
Ladder = list[tuple[float, float]]


@dataclass
class Market:
    venue: str                  # "polymarket" | "kalshi"
    id: str                     # Kalshi ticker | Polymarket slug
    text: str                   # full question text used for matching
    close_time: datetime | None
    url: str
    yes_ask: float | None = None
    no_ask: float | None = None
    volume: float = 0.0
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "venue": self.venue, "id": self.id, "text": self.text,
            "close_time": self.close_time.isoformat() if self.close_time else None,
            "url": self.url, "yes_ask": self.yes_ask, "no_ask": self.no_ask,
            "volume": self.volume,
        }


@dataclass
class Book:
    """Ask ladders for buying YES and buying NO on one market."""
    yes_asks: Ladder
    no_asks: Ladder
    yes_bids: Ladder = field(default_factory=list)
    no_bids: Ladder = field(default_factory=list)


def parse_time(v) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
