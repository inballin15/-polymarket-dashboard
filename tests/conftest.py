import pytest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _practice_orders_always_fill(monkeypatch):
    """Practice randomly misses some fills (realism); tests need repeatable results."""
    import arbbot.bot as b
    monkeypatch.setattr(b.random, "random", lambda: 0.0)
