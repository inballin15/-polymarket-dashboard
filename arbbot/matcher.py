"""Cross-venue market matching.

Stage 1 (recall):   TF-IDF cosine similarity proposes a few Kalshi candidates per
                    Polymarket market.
Stage 2 (precision): a logistic-regression classifier scores each candidate pair
                    on pair-level features (token overlap, numbers, dates, entities,
                    direction words...). It trains on your labels in
                    data/labeled_pairs.csv (`python -m arbbot label` / `train`).
                    Until trained, a hand-tuned prior with the same features is used.
"""
from __future__ import annotations

import csv
import math
import pickle
import re
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from .config import LABELS_PATH, MODEL_PATH
from .models import Market, parse_time

STOP = set("""a an the will be is are was of in on at to for by and or with from as this that
 what which who whom whose when where how does do did before after than then it its into over
 under end market price yes no between""".split())

ALIASES = {
    "btc": "bitcoin", "eth": "ethereum", "sol": "solana", "fed": "federalreserve",
    "fomc": "federalreserve", "gop": "republican", "dem": "democrat", "democrats": "democrat",
    "republicans": "republican", "us": "usa", "u.s.": "usa", "united states": "usa",
    "nyc": "newyorkcity", "new york city": "newyorkcity", "pres": "president",
    "bps": "basispoints", "bp": "basispoints",
}
UP_WORDS = {"above", "over", "higher", "more", "greater", "exceed", "exceeds", "hike", "increase", "rise", "up", "atleast"}
DOWN_WORDS = {"below", "under", "lower", "less", "fewer", "cut", "decrease", "fall", "down", "atmost"}
PHRASES = {"at least": "atleast", "or more": "atleast", "or higher": "atleast", "or above": "atleast",
           "at most": "atmost", "or fewer": "atmost", "or less": "atmost", "or lower": "atmost",
           "less than": "less", "more than": "more", "fewer than": "fewer"}
# What has to happen for YES. Different predicates = different events, even with the
# same names/years (e.g. "win the nomination" vs "run for the nomination").
PREDICATES = {
    "run": "run", "runs": "run", "running": "run", "candidacy": "run", "announce": "run", "enter": "run",
    "qualify": "qualify", "qualifies": "qualify", "runoff": "qualify", "advance": "qualify", "advances": "qualify",
    "playoffs": "playoffs", "playoff": "playoffs", "reach": "qualify", "reaches": "qualify", "make": "qualify",
    "nomination": "nomination", "nominee": "nomination", "nominated": "nomination", "primary": "primary",
    "caucus": "primary", "appear": "run", "ballot": "run", "list": "run", "woman": "group", "generation": "group",
    "vice": "vice", "vp": "vice", "resign": "leave", "leave": "leave", "out": "leave", "fired": "leave",
    "impeached": "impeach", "impeach": "impeach", "convicted": "convict", "indicted": "indict",
    "semifinal": "semifinal", "semifinals": "semifinal", "quarterfinal": "quarterfinal",
    "mvp": "mvp", "podium": "podium", "top": "top", "visit": "visit", "meet": "meet",
    "pole": "pole", "relegated": "relegated", "promoted": "promoted", "person": "person",
    # stat lines: "50+ rushing yards" and "50+ receiving yards" are different bets
    "rushing": "rushing", "receiving": "receiving", "passing": "passing", "receptions": "receptions",
    "rebounds": "rebounds", "assists": "assists", "points": "points", "touchdown": "touchdowns",
    "touchdowns": "touchdowns", "goals": "goals", "strikeouts": "strikeouts", "hits": "hits",
    "threes": "threes", "steals": "steals", "blocks": "blocks", "sacks": "sacks", "saves": "saves",
    "margin": "margin", "ranked": "ranked", "seed": "seed", "division": "division", "conference": "conference",
    # school names: "Texas" vs "Texas A&M" vs "Texas Tech" are different teams
    "a&m": "school_am", "tech": "school_tech",
    # placings: winning is not the same as being a finalist, runner-up or third
    "finalist": "finalist", "finalists": "finalist", "selected": "finalist", "shortlist": "finalist",
    "runner": "place", "second": "place", "third": "place", "fourth": "place", "place": "place",
    # market structure: a range bucket, a threshold and a "most" ranking are different bets
    "between": "range", "atleast": "threshold", "atmost": "threshold", "most": "most",
}
MONTHS = {m: i for i, m in enumerate(
    "january february march april may june july august september october november december".split(), 1)}
NUM_RE = re.compile(r"\d+(?:[.,]\d+)?")

FEATURES = ["tok_jacc", "tok_cos", "char_jacc", "num_jacc", "num_conflict", "ent_jacc",
            "date_gap", "date_missing", "dir_conflict", "len_ratio", "month_conflict", "ent_conflict",
            "pred_conflict", "ent_missing", "num_extra"]


def normalize(text: str) -> str:
    t = text.lower().replace("’", "'")
    for k, v in ALIASES.items():
        if " " in k or "." in k:
            t = t.replace(k, v)
    for k, v in PHRASES.items():
        t = t.replace(k, v)
    t = re.sub(r"\$?(\d+(?:\.\d+)?)\s*k\b", lambda m: str(int(float(m.group(1)) * 1000)), t)
    t = re.sub(r"(\d),(\d{3})", r"\1\2", t)
    t = re.sub(r"#\s*(\d+)", r"\1", t)
    t = re.sub(r"(\d+(?:\.\d+)?)\s*\+", r"atleast \1", t)  # "50+" == "at least 50"
    return t


def tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9.%&]+", normalize(text)):
        w = w.strip(".")
        w = ALIASES.get(w, w)
        if w and w not in STOP:
            out.append(w)
    return out


def numbers(text: str) -> set[str]:
    nums = set()
    for n in NUM_RE.findall(normalize(text)):
        try:
            v = float(n.replace(",", ""))
        except ValueError:
            continue
        nums.add(f"{v:g}")
    return nums


def entities(text: str) -> set[str]:
    """Capitalized names and short acronyms (AI, ETF...), normalized through ALIASES."""
    words = re.findall(r"\b[A-Z][a-zA-Z]{2,}\b|\b[A-Z]{2,}\b", text)
    return {ALIASES.get(w.lower(), w.lower()) for w in words} - {"will", "the", "who", "what", "which", "time"}


def months(text: str) -> set[int]:
    t = text.lower()
    return {v for k, v in MONTHS.items() if re.search(rf"\b{k[:3]}(?:{k[3:]})?\b", t)}


def _is_year(n: str) -> bool:
    return n.isdigit() and 1990 <= int(n) <= 2100


def _jacc(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if (a or b) else 0.0


def _char_ngrams(text: str, n: int = 3) -> set[str]:
    t = " ".join(tokens(text))
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))}


def pair_features(a_text: str, b_text: str, a_close: datetime | None, b_close: datetime | None) -> list[float]:
    ta, tb = tokens(a_text), tokens(b_text)
    sa, sb = set(ta), set(tb)
    cos = len(sa & sb) / math.sqrt(len(sa) * len(sb)) if sa and sb else 0.0
    na, nb = numbers(a_text), numbers(b_text)
    # years appear everywhere; a conflict means the non-year numbers (strikes, counts) differ
    qa, qb = {n for n in na if not _is_year(n)}, {n for n in nb if not _is_year(n)}
    num_conflict = 1.0 if ((qa - qb) and (qb - qa)) else 0.0
    # one side has a number the other lacks ("#2 ranked" vs "#1 ranked", "4,000+ yards" vs "yards")
    num_extra = 1.0 if (qa ^ qb) and not num_conflict else 0.0
    ua, ub = sa & UP_WORDS, sb & UP_WORDS
    da, db = sa & DOWN_WORDS, sb & DOWN_WORDS
    dir_conflict = 1.0 if ((ua and db and not da) or (da and ub and not ua)) else 0.0
    ma, mb = months(a_text), months(b_text)
    month_conflict = 1.0 if (ma and mb and not (ma & mb)) else 0.0
    if a_close and b_close:
        gap = abs((a_close - b_close).total_seconds()) / 86400
        # end dates are often placeholders on both venues -> capped, soft signal
        date_gap, date_missing = math.log1p(min(gap, 90)), 0.0
    else:
        date_gap, date_missing = 0.0, 1.0
    # each side names someone/something the other doesn't (e.g. Newsom vs Harris)
    ea, eb = entities(a_text), entities(b_text)
    ent_conflict = 1.0 if ((ea - eb - sb) and (eb - ea - sa)) else 0.0
    # one side names something the other never mentions (e.g. "Pritzker" vs "a woman")
    ent_missing = float(len((ea - eb - sb) | (eb - ea - sa)) > 0)
    pa = {PREDICATES[w] for w in sa if w in PREDICATES}
    pb = {PREDICATES[w] for w in sb if w in PREDICATES}
    pred_conflict = 1.0 if (pa ^ pb) else 0.0
    la, lb = len(ta) or 1, len(tb) or 1
    return [
        _jacc(sa, sb), cos, _jacc(_char_ngrams(a_text), _char_ngrams(b_text)),
        _jacc(na, nb), num_conflict, _jacc(entities(a_text), entities(b_text)),
        date_gap, date_missing, dir_conflict, min(la, lb) / max(la, lb), month_conflict, ent_conflict,
        pred_conflict, ent_missing, num_extra,
    ]


VETO_IDX = [FEATURES.index(f) for f in ("num_conflict", "dir_conflict", "month_conflict", "ent_conflict", "pred_conflict")]

# Hand-tuned prior (used until you train on your own labels).
PRIOR_W = np.array([3.0, 3.5, 3.0, 1.5, -4.0, 1.5, -0.35, -0.3, -4.5, 0.5, -3.0, -4.5, -5.0, -2.0, -4.5])
PRIOR_B = -4.6


class MatchModel:
    def __init__(self):
        self.clf = None
        self.source = "prior"
        if MODEL_PATH.exists():
            try:
                with open(MODEL_PATH, "rb") as f:
                    saved = pickle.load(f)
                if saved.get("features") == FEATURES:
                    self.clf = saved["model"]
                    self.source = f"trained ({saved.get('n', '?')} labels)"
            except Exception:  # corrupt/incompatible model -> fall back to prior
                self.clf = None

    def predict(self, feats: list[list[float]]) -> np.ndarray:
        X = np.asarray(feats, dtype=float)
        if len(X) == 0:
            return np.zeros(0)
        if self.clf is not None:
            p = self.clf.predict_proba(X)[:, 1]
        else:
            p = 1 / (1 + np.exp(-(X @ PRIOR_W + PRIOR_B)))
        # Hard vetoes: these mean "different bet" no matter how similar the wording is,
        # so they cap the score below any sane threshold (also for a trained model).
        veto = X[:, VETO_IDX].max(axis=1) > 0
        return np.where(veto, np.minimum(p, 0.5), p)


@dataclass
class Candidate:
    pm: Market
    k: Market
    similarity: float
    prob: float
    features: list[float]

    def to_dict(self) -> dict:
        return {
            "pm_id": self.pm.id, "pm_text": self.pm.text, "pm_url": self.pm.url,
            "pm_close": self.pm.close_time.isoformat() if self.pm.close_time else None,
            "k_id": self.k.id, "k_text": self.k.text, "k_url": self.k.url,
            "k_close": self.k.close_time.isoformat() if self.k.close_time else None,
            "similarity": round(self.similarity, 3), "prob": round(float(self.prob), 3),
            "pm_yes": self.pm.yes_ask, "k_yes": self.k.yes_ask,
            "pm_rules": self.pm.extra.get("rules", ""), "k_rules": self.k.extra.get("rules", ""),
        }


def find_candidates(pm_markets: list[Market], k_markets: list[Market], min_similarity: float = 0.3,
                    per_market: int = 3, model: MatchModel | None = None) -> list[Candidate]:
    from sklearn.feature_extraction.text import TfidfVectorizer

    if not pm_markets or not k_markets:
        return []
    model = model or MatchModel()
    docs = [" ".join(tokens(m.text)) for m in pm_markets + k_markets]
    vec = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, min_df=1)
    X = vec.fit_transform(docs)
    P, K = X[: len(pm_markets)], X[len(pm_markets):]
    sims = (P @ K.T).tocsr()

    pairs: list[tuple[Market, Market, float]] = []
    for i in range(sims.shape[0]):
        row = sims.getrow(i)
        if row.nnz == 0:
            continue
        order = np.argsort(-row.data)[:per_market]
        for j in order:
            s = float(row.data[j])
            if s >= min_similarity:
                pairs.append((pm_markets[i], k_markets[row.indices[j]], s))

    feats = [pair_features(p.text, k.text, p.close_time, k.close_time) for p, k, _ in pairs]
    probs = model.predict(feats)
    cands = [Candidate(p, k, s, float(pr), f) for (p, k, s), pr, f in zip(pairs, probs, feats)]
    cands.sort(key=lambda c: -c.prob)
    return cands


# ---------- training ----------
LABEL_FIELDS = ["pm_text", "k_text", "pm_close", "k_close", "label", "pm_id", "k_id"]


def append_label(c: dict, label: int):
    LABELS_PATH.parent.mkdir(parents=True, exist_ok=True)
    new = not LABELS_PATH.exists()
    with open(LABELS_PATH, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LABEL_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"pm_text": c["pm_text"], "k_text": c["k_text"], "pm_close": c.get("pm_close") or "",
                    "k_close": c.get("k_close") or "", "label": int(label),
                    "pm_id": c.get("pm_id", ""), "k_id": c.get("k_id", "")})


def train(min_labels: int = 20) -> str:
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import cross_val_score

    if not LABELS_PATH.exists():
        return f"No labels yet at {LABELS_PATH}. Run `python -m arbbot label` first."
    rows = list(csv.DictReader(open(LABELS_PATH)))
    X = [pair_features(r["pm_text"], r["k_text"], parse_time(r["pm_close"]), parse_time(r["k_close"])) for r in rows]
    y = [int(r["label"]) for r in rows]
    if len(rows) < min_labels or len(set(y)) < 2:
        return f"Need >= {min_labels} labels with both matches and non-matches (have {len(rows)}, classes {sorted(set(y))})."
    clf = LogisticRegression(C=1.0, class_weight="balanced", max_iter=2000)
    folds = min(5, min(y.count(0), y.count(1)))
    report = ""
    if folds >= 2:
        acc = cross_val_score(clf, X, y, cv=folds, scoring="precision")
        report = f" | {folds}-fold CV precision {acc.mean():.2f} ± {acc.std():.2f}"
    clf.fit(X, y)
    MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(MODEL_PATH, "wb") as f:
        pickle.dump({"model": clf, "features": FEATURES, "n": len(rows)}, f)
    weights = ", ".join(f"{n}={w:+.2f}" for n, w in zip(FEATURES, clf.coef_[0]))
    return f"Trained on {len(rows)} labels ({sum(y)} matches){report}\nWeights: {weights}"
