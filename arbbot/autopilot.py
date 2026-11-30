"""Autopilot: decide, without a human, whether a matched pair is safe to trade.

A pair is auto-verified only if ALL of these hold:
  1. the market titles match very strongly (ML score >= autopilot.min_match_prob);
  2. the official settlement rules of both markets match too: the first rule sentence of each
     is run through the same matcher, including its hard vetoes for different people, numbers,
     dates, directions and kinds of event;
  3. the two markets close within autopilot.max_close_gap_days of each other;
  4. the money isn't locked up longer than autopilot.max_days_to_close.

Auto-verified pairs are traded with smaller size limits than pairs you approved yourself.
"""
from __future__ import annotations

import re
from datetime import datetime

from .matcher import (DOWN_WORDS, MONTHS, PREDICATES, UP_WORDS, MatchModel, _is_year, entities, months,
                      normalize, numbers, tokens)
from .models import Market, now_utc
from .polymarket_us import resolution_sentence

_K_RESOLVES = re.compile(r",?\s*then\s+the\s+market\s+resolves\s+to\s+(yes|no)\.?.*$", re.I | re.S)


def kalshi_rule_sentence(rules: str) -> str:
    """'If X is Time Person of the Year for 2026, then the market resolves to Yes.' -> 'If X is ... 2026'"""
    first = re.split(r"(?<=[a-z0-9)%])\.\s", (rules or "").strip(), maxsplit=1)[0]
    first = _K_RESOLVES.sub("", first)
    return re.sub(r"\s+", " ", first).strip(" ,.")


def pm_rule_sentence(rules: str) -> str:
    return resolution_sentence(rules or "")


_TIME_OF_DAY = re.compile(r"\b\d{1,2}(:\d{2})?\s*(am|pm|a\.m\.|p\.m\.)\s*(et|est|edt|ct|pt|utc)?\b", re.I)
_SEASON = re.compile(r"\b(\d{4})\s*[-–/]\s*(\d{2})\b")
# words that are capitalized or present on one side only without changing the bet
_FILLER = {"pro", "professional", "official", "officially", "game", "market", "outcome", "yes", "no", "if",
           "the", "season", "regular", "et", "est", "edt", "pm", "am", "time", "originally", "scheduled",
           "listing", "event", "instrument", "first", "index", "update"}
_MONTH_WORDS = {**{m: m for m in MONTHS}, **{m[:3]: m for m in MONTHS}, "sept": "september"}


def _clean(text: str) -> str:
    t = _TIME_OF_DAY.sub(" ", text)
    t = _SEASON.sub(lambda m: f"{m.group(1)}-{m.group(1)[:2]}{m.group(2)}", t)  # 2026-27 -> 2026-2027
    return t


def _name_tokens(text: str) -> set[str]:
    out = set()
    for e in entities(text):
        e = _MONTH_WORDS.get(e, e)  # exact month words only ("Mark" is not March)
        if e not in _FILLER:
            out.add(e)
    return out


def rules_agree(a: str, b: str) -> tuple[bool, str]:
    """Do two settlement-rule sentences agree on everything that decides the bet?"""
    a, b = _clean(a), _clean(b)
    qa = {n for n in numbers(a) if not _is_year(n)}
    qb = {n for n in numbers(b) if not _is_year(n)}
    if qa != qb:
        return False, f"numbers differ ({', '.join(sorted(qa ^ qb))})"
    ya = {n for n in numbers(a) if _is_year(n)}
    yb = {n for n in numbers(b) if _is_year(n)}
    if ya and yb and not (ya & yb):
        return False, "years differ"
    ma, mb = months(a), months(b)
    if ma and mb and ma != mb:
        return False, "dates differ"
    ta, tb = set(tokens(a)), set(tokens(b))
    pa = {PREDICATES[w] for w in ta if w in PREDICATES}
    pb = {PREDICATES[w] for w in tb if w in PREDICATES}
    if pa != pb:
        return False, f"different kind of event ({', '.join(sorted(pa ^ pb))})"
    if ((ta & UP_WORDS) and (tb & DOWN_WORDS) and not (ta & DOWN_WORDS)) or \
       ((ta & DOWN_WORDS) and (tb & UP_WORDS) and not (tb & DOWN_WORDS)):
        return False, "opposite directions"
    norm_a, norm_b = _full_months(normalize(a)), _full_months(normalize(b))
    na, nb = _name_tokens(a), _name_tokens(b)
    short, short_norm, long_, long_text, long_norm = (
        (na, norm_a, nb, b, norm_b) if len(na) <= len(nb) else (nb, norm_b, na, a, norm_a))
    # every name in the shorter rule must appear in the longer one ...
    missing = [n for n in short if not _mentions(long_norm, n)]
    # ... and the longer rule's subject (its first-named person/team) must appear in the shorter one
    missing += [n for n in _subject(long_text) if not _mentions(short_norm, n)]
    if missing:
        return False, f"names differ ({', '.join(missing[:3])})"
    sa, sb = _suffixes(a), _suffixes(b)
    if sa != sb:  # "Donald Trump" vs "Donald Trump Jr." are different people
        return False, f"names differ ({', '.join(sorted(sa ^ sb))})"
    return True, "rules agree"


def _suffixes(text: str) -> set[str]:
    return {m.lower().rstrip(".") for m in re.findall(r"\b(Jr\.?|Sr\.?|II|III|IV)(?=[\s,.)]|$)", text)}


def _full_months(t: str) -> str:
    return re.sub(r"\b(jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\b\.?",
                  lambda m: _MONTH_WORDS.get(m.group(1), m.group(1)), t)


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"\b{re.escape(name)}", text) is not None


def _subject(text: str) -> list[str]:
    """First run of capitalized words, e.g. 'Chuba Hubbard' in 'If Chuba Hubbard records ...'."""
    m = re.search(r"\b((?:[A-Z][\w.'&-]*\s?){1,4})", re.sub(r"^\s*(If|Will|This market)\s+", "", text))
    words = [w.lower().strip(".'") for w in (m.group(1).split() if m else [])]
    return [w for w in words if len(w) > 2 and w not in _FILLER and w not in _MONTH_WORDS][:3]


def _days(a: datetime | None, b: datetime | None) -> float | None:
    if not a or not b:
        return None
    return abs((a - b).total_seconds()) / 86400


def verify(pm: Market, k: Market, title_prob: float, ap: dict, model: MatchModel,
           now: datetime | None = None) -> tuple[bool, str, float]:
    """Returns (ok, short reason, rules match score)."""
    now = now or now_utc()
    if title_prob < ap.get("min_match_prob", 0.97):
        return False, "titles not a strong enough match", 0.0
    pm_rule = pm_rule_sentence(pm.extra.get("rules", ""))
    k_rule = kalshi_rule_sentence(k.extra.get("rules", ""))
    if len(pm_rule) < 15 or len(k_rule) < 15:
        return False, "settlement rules missing", 0.0
    ok, why = rules_agree(pm_rule, k_rule)
    rules_p = 1.0 if ok else 0.0
    if not ok:
        return False, f"settlement rules: {why}", rules_p
    gap = _days(pm.close_time, k.close_time)
    if gap is not None and gap > ap.get("max_close_gap_days", 21):
        return False, f"close dates {gap:.0f} days apart", rules_p
    closes = [t for t in (pm.close_time, k.close_time) if t]
    if closes:
        days_left = (max(closes) - now).total_seconds() / 86400
        if days_left > ap.get("max_days_to_close", 120):
            return False, f"money locked {days_left:.0f} days", rules_p
    return True, "verified: titles and settlement rules match", rules_p
