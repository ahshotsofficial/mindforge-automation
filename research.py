#!/usr/bin/env python3
"""
Mindforge - Phase 2 Viral Research Engine
=========================================
A free, modular research layer for the daily 60-second psychology Shorts.

What it does
------------
1. Topic discovery          - public YouTube channel RSS + optional Data API v3
2. Competitor research      - titles, URLs, publish dates, public view counts
3. Outlier analysis         - transparent ratio/score against a channel median
4. Hook analysis            - reusable title/transcript opening patterns
5. Ranked topic suggestions - evidence-weighted, repeat-aware, explained

Design rules
------------
* Stdlib only. No paid services, no scraping, no new dependencies.
* Works with no API key: public RSS + manual candidates + Mindforge bank.
* `YOUTUBE_DATA_API_KEY` is optional and only used for public, read-only data.
* Never invents a statistic. Missing views stay `null` and every estimate is
  labelled as an estimate.
* Never writes `state.json`, `content_map.json` or `uploads.json`.
* Every write is atomic (`*.tmp` + os.replace) and corrupt JSON is backed up as
  `*.corrupt` before it is replaced.
* Any network/parse/API failure is collected as a warning; the run still
  produces a report and Phase 1 generation keeps working.

CLI
---
    python research.py                  # online: RSS (+ API when key is set)
    python research.py --offline        # no network at all
    python research.py --json           # print the whole report
    python research.py --outdir demo    # write latest.json elsewhere
    python research.py --no-persist     # dry run, nothing written

Integration contract
--------------------
`generate.py` only reads `content/research/latest.json` when it is:
  * schema_version == 1,
  * generated within the last 3 days (UTC),
  * valid JSON with at least one topic.
It may then pick a row whose `in_bank` and `accepted` are both true and whose
bank topic is not already blocked by `content_map.json`; the separately capped
`recommendations` list is preferred, with `topics` as a fallback for older
reports. Otherwise Phase 1 selection runs exactly as before.
`MF_RESEARCH=0` disables the whole integration.
"""

import argparse
import json
import math
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONTENT_DIR = ROOT / "content"
RESEARCH_DIR = CONTENT_DIR / "research"
RESEARCH_CONFIG_FILE = CONTENT_DIR / "research_config.json"
RESEARCH_HISTORY_FILE = CONTENT_DIR / "research_history.json"
RESEARCH_LATEST_FILE = RESEARCH_DIR / "latest.json"
RESEARCH_MANUAL_FILE = RESEARCH_DIR / "manual_candidates.json"

SCHEMA_VERSION = 1
RSS_BASE = "https://www.youtube.com/feeds/videos.xml?channel_id="
API_BASE = "https://www.googleapis.com/youtube/v3"
DEFAULT_TIMEOUT = 12
DEFAULT_USER_AGENT = "mindforge-research/1.0 (+free public RSS/API research)"
BLOCKED_STATUSES = ("proven", "made", "remix")

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _as_int(value, default=0):
    if value is None:
        return default
    try:
        return int(float(str(value).replace(",", "").strip()))
    except (TypeError, ValueError):
        return default


def _as_float(value, default=None):
    if value is None:
        return default
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() not in ("0", "false", "off", "no", "")


def _is_false_value(value):
    """True for boolean/numeric false and string spellings of false."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        return value.strip().lower() in ("", "false", "0", "off", "no")
    return False


def _as_text(value, default=""):
    """Return a stripped string only when the value really is a string."""
    if isinstance(value, str):
        return value.strip()
    return default


def _as_dict(value):
    """Return the value only when it is a dict, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def _read_json_file(path):
    """Return (dict|None, reason). Never raises."""
    p = Path(path)
    if not p.exists():
        return None, "missing"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        return None, "invalid: %s" % exc
    if not isinstance(data, dict):
        return None, "not_an_object"
    return data, None


def _backup_if_corrupt(path):
    """Preserve an unreadable JSON file as *.corrupt before overwriting it."""
    p = Path(path)
    try:
        if not p.exists():
            return
        json.loads(p.read_text(encoding="utf-8"))
        return
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    try:
        if p.exists():
            p.with_name(p.name + ".corrupt").write_bytes(p.read_bytes())
    except OSError:
        pass


def _atomic_write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _utcnow():
    return datetime.now(timezone.utc)


def _iso(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(text):
    """Parse an ISO-8601 timestamp/date into an aware UTC datetime."""
    if not text:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            dt = datetime.strptime(raw[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _median(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return float(vals[mid])
    return (float(vals[mid - 1]) + float(vals[mid])) / 2.0


def _clamp(value, low=0.0, high=100.0):
    return max(low, min(high, value))


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


# ---------------------------------------------------------------------------
# Configuration: defaults + tolerant deep merge
# ---------------------------------------------------------------------------
# Niche rules are deliberately data, not hard-coded branches: the defaults below
# can be overridden per deployment through `niche_rules` in research_config.json.
NICHE_PRIORITY_KEYWORDS = [
    "psychology", "psychological", "brain", "cognitive", "neuroscience",
    "emotion", "emotional", "feelings", "mental", "therapy", "trauma",
    "anxiety", "depression", "procrastination", "habit", "habits",
    "relationship", "relationships", "dating", "attachment", "mindfulness",
    "dopamine", "serotonin", "mindset", "adhd", "autism", "ptsd",
    "self compassion", "self esteem", "emotional intelligence",
    "self improvement", "mental health", "nervous system", "dysregulation",
    "touch starved", "self worth", "intimacy", "healing", "psychopathy",
    "psychopath", "psychiatry", "psychiatric", "maslow", "small talk",
    # Strong individual concepts. These are specific enough to pass on their
    # own; they do not need a second, unrelated signal.
    "gaslighting", "gaslight", "gaslit",
    "narcissist", "narcissistic", "narcissistic abuse",
    "narcissistic relationship", "narcissistic parent",
    "love bombing", "love bomb", "love bombed",
    "borderline", "borderline personality",
    "borderline personality disorder", "bpd",
    "codependency", "codependent", "codependence", "enabler",
    "emotional maturity", "emotionally mature", "emotionally immature",
    "emotional abuse", "emotionally abusive", "toxic relationship",
    "trauma bond", "trauma bonding", "attachment style",
    "attachment theory", "avoidant attachment", "anxious attachment",
    "inner child", "self sabotage", "self sabotaging",
    "people pleasing", "people pleaser", "over friendly",
    "betrayed", "betrayal trauma", "nervous breakdown",
    "make friends", "making friends",
    "know yourself", "self knowledge", "self awareness",
    "parenting style", "child development",
]

NICHE_POSITIVE_KEYWORDS = [
    "behavior", "behaviour", "bias", "biases", "decision", "decisions",
    "memory", "forget", "sleep", "stress", "focus", "attention",
    "motivation", "productivity", "confidence", "esteem", "improvement",
    "discipline", "willpower", "gratitude", "empathy", "resilience",
    "loneliness", "boundary", "boundaries", "love", "communication",
    "personality", "introvert", "extrovert", "narcissism", "grief", "fear",
    "anger", "shame", "guilt", "jealousy", "happiness", "wellbeing",
    "well being", "growth", "goal", "goals", "learning", "creativity",
    "intelligence", "iq", "eq", "negativity", "optimism", "pessimism",
    "positive", "negative", "thought", "thoughts", "intrusive", "worth",
    "worthless", "self", "identity", "belonging", "connection", "trust",
    "betrayal", "forgiveness", "regret", "courage", "perfectionism",
    "burnout", "overwhelm", "calm", "breathing", "meditation", "journaling",
    "consistency", "routine", "energy", "rest", "recovery", "pain",
    "pleasure", "desire", "craving", "addiction", "impulse", "self control",
    "self discipline", "mind", "friendship", "breakup", "divorce", "social",
    "novelty", "reward",
]

# Hard exclusions are reserved for topics that are clearly outside the niche.
# Entertainment words are handled softly below so a genuine psychology angle
# (for example, "the psychology of music") is not discarded automatically.
NICHE_EXCLUDE_KEYWORDS = [
    "gaming", "gamer", "gamers", "gta", "minecraft", "fortnite",
    "roblox", "valorant", "esports", "gameplay", "twitch", "streamer",
    "playstation", "xbox", "nintendo", "steam deck", "video game",
    "video games", "call of duty", "league of legends", "elden ring",
    "world of warcraft", "destiny 2", "among us",
    "kardashian", "taylor swift", "beyonce", "drake", "paparazzi",
    "red carpet", "reality show", "love island", "reaction video",
    "vlog", "unboxing",
]

# These words are not automatically outside the niche: gossip, celebrity and
# pranks can be legitimate social-psychology subjects. They are rejected unless
# the candidate frames them as psychology/behaviour or supplies a specific
# psychology concept. Celebrity *names* above remain unconditional hard
# exclusions.
NICHE_CONTEXTUAL_EXCLUDE_KEYWORDS = ["celebrity", "gossip", "prank"]

NICHE_NEGATIVE_KEYWORDS = [
    "movie", "movies", "film", "films", "series", "episode", "trailer",
    "music", "album", "song", "songs", "rapper", "singer", "concert",
    "sports", "football", "basketball", "soccer", "nba", "nfl", "cricket",
    "olympics", "wrestling", "ufc", "boxing", "meme", "memes", "drama",
    "review", "netflix", "anime", "manga", "tv show", "television",
    "box office",
]

# Broad words are useful supporting signals but are never specific enough to
# accept a topic on their own. A deployment can override the list through
# `niche_rules.broad_keywords`.
NICHE_BROAD_KEYWORDS = [
    "brain", "mental", "health", "dating", "relationship", "relationships",
    "emotion", "emotional", "feelings", "mind", "self", "social", "love",
    "fear", "pain", "pleasure", "desire", "energy", "growth", "goal",
    "goals", "learning", "confidence", "motivation", "focus", "attention",
    "memory", "behavior", "behaviour", "thought", "thoughts", "stress",
    "sleep", "rest", "recovery", "calm", "trust", "connection", "identity",
    "personality", "happiness", "wellbeing", "communication", "boundary",
    "boundaries", "life", "people", "human", "psychology", "psychological",
    "positive", "negative", "thought", "thoughts", "worth",
]

GENERIC_BANK_TOKENS = {
    "effect", "rule", "bias", "theory", "principle", "state", "trap",
    "loop", "spiral", "need", "paradox", "illusion", "error", "fallacy",
    "phenomenon",
}

# Tokens that are common enough to appear in unrelated titles. A BANK concept
# whose only surviving distinctive token is one of these must not be matched by
# that token alone: "choice" in a dating title is not "The Paradox of Choice".
# Exact phrase matches still pass because they are handled before token overlap.
AMBIGUOUS_BANK_TOKENS = {
    "choice", "choices", "spotlight", "comparison", "growth", "progress",
    "control", "power", "labeling", "labelling", "rule", "fresh", "start",
    "affluence", "transparency", "residue", "stacking", "bundling",
    "breathing", "spike", "secret", "mechanics", "myth", "state", "effect",
    "ikea", "flow", "takeaway", "effort", "time", "anchor", "contagion",
}

# Curated aliases let a natural phrasing reach the right BANK concept without
# weakening the single-token ambiguity guard above. Each alias is matched as a
# contiguous run of stemmed tokens, so "anchor effect" maps to Anchoring while
# a bare "anchor" (a boat anchor, a news anchor) still does not.
BANK_TOPIC_ALIASES = {
    "Anchoring": ("anchor effect", "anchoring effect"),
    "Platonic Cueing / Power Posing": ("power posing", "platonic cueing"),
    "Emotional Labeling (Affect Labeling)": (
        "emotional labeling", "affect labeling"),
    "Self-Compassion Beats Self-Criticism": (
        "self compassion", "self criticism"),
    "The Fundamental Need for Autonomy": ("need for autonomy",),
    "The Two-Minute Rule": ("two minute rule",),
    "The Peak-End Rule": ("peak end rule",),
    "The Dunning-Kruger Effect": ("dunning kruger",),
    "The Mere Exposure Effect": ("mere exposure",),
}

# Words such as "breakdown", "romance", "parenting" and "teachable" are real
# psychology subjects only in context. They are deliberately NOT standalone
# priority keywords: each one needs a psychology/relationship cue and is blocked
# by a clearly unrelated cue (an engine breakdown, a romance scam, a puppy).
CONTEXTUAL_SIGNAL_RULES = {
    "breakdown": {
        "require_any": (
            "emotional", "mental", "nervous", "psychological", "stress",
            "burnout", "depression", "anxiety", "grief", "importance",
            "why", "how",
        ),
        "block_any": (
            "engine", "market", "server", "car", "vehicle", "budget",
            "machine", "system", "network", "stock", "price", "flight",
        ),
    },
    "romance": {
        "require_any": (
            "relationship", "relationships", "love", "dating", "intimacy",
            "attachment", "feel", "feels", "dead", "why", "how",
            "psychology", "partner", "marriage", "romantic",
        ),
        "block_any": (
            "scam", "fraud", "police", "recipe", "recipes", "novel", "book",
            "movie", "film", "review", "album", "song",
        ),
    },
    "romantic": {
        "require_any": (
            "relationship", "relationships", "love", "dating", "intimacy",
            "attachment", "feel", "feels", "dead", "why", "how",
            "psychology", "partner", "marriage",
        ),
        "block_any": (
            "scam", "fraud", "police", "recipe", "recipes", "novel", "book",
            "movie", "film", "review", "album", "song", "dinner",
        ),
    },
    "parenting": {
        "require_any": (
            "style", "styles", "child", "children", "kid", "kids", "parent",
            "parents", "psychology", "development", "attachment", "discipline",
            "why", "how",
        ),
        "block_any": (
            "puppy", "dog", "dogs", "cat", "cats", "pet", "pets", "kitten",
            "plant", "plants",
        ),
    },
    "teachable": {
        "require_any": (
            "moment", "moments", "children", "kids", "parents", "learning",
            "teach", "lesson", "lessons",
        ),
        "block_any": (
            "machine", "tutorial", "course", "courses", "sell", "platform",
            "tool", "software", "app", "teachably",
        ),
    },
}

# Negation / opposite-meaning cues. A candidate that explicitly contradicts or
# negates a concept ("why we don't have much choice") must not be mapped to the
# BANK by a single shared token. Exact phrase matches are unaffected.
NEGATION_CUES = (
    r"\bnot\b", r"\bno\b", r"\bnever\b", r"\bwithout\b", r"\black\b",
    r"\bless\b", r"\bdon'?t\b", r"\bdoesn'?t\b", r"\bisn'?t\b",
    r"\baren'?t\b", r"\bdidn'?t\b", r"\bmyth\b", r"\bwrong\b",
    r"\bstop\b", r"\bavoid\b", r"\bdebunk", r"\banti\b", r"\bopposite\b",
)

# Curated opposite-thesis patterns for concepts where a shared keyword is
# routinely used to argue the reverse. These are deliberately narrow.
OPPOSITE_BANK_PATTERNS = {
    "The Paradox of Choice": (
        r"\b(?:don'?t|do not|doesn'?t|does not)\s+have\s+(?:much|many|"
        r"enough|a lot of)\s+choice",
        r"\b(?:less|fewer|lack of|no)\s+choice",
    ),
    "Decision Fatigue": (
        r"\bmore\s+decisions?\s+(?:make|makes|made)\s+(?:you\s+)?"
        r"(?:better|sharper|faster)",
    ),
}

# Narrow psychology framing used to allow a contextual exclusion word (for
# example "The Psychology of Gossip") without reopening celebrity/news recaps.
PSYCHOLOGY_FRAMING_PATTERNS = (
    r"\bpsychology\b", r"\bpsychological\b",
    r"\bscience of\b", r"\bsocial science\b", r"\bbehavioral science\b",
    r"\bbehavioural science\b", r"\bbrain science\b",
    r"\bwhy we\b", r"\bwhy do we\b", r"\bwhat makes\b", r"\bthe brain\b",
    r"\bhuman behavior\b", r"\bhuman behaviour\b",
)


def default_config():
    return {
        "version": 1,
        "channel": "Mindforge",
        "niche": "psychology / human behavior explainers",
        "niche_keywords": [
            "psychology", "brain", "behavior", "behaviour", "mind", "habit",
            "motivation", "emotion", "focus", "memory", "decision", "bias",
            "productivity", "self improvement", "mental health", "neuroscience",
        ],
        "niche_rules": {
            "priority_keywords": list(NICHE_PRIORITY_KEYWORDS),
            "positive_keywords": list(NICHE_POSITIVE_KEYWORDS),
            "exclude_keywords": list(NICHE_EXCLUDE_KEYWORDS),
            "contextual_exclude_keywords": list(NICHE_CONTEXTUAL_EXCLUDE_KEYWORDS),
            "negative_keywords": list(NICHE_NEGATIVE_KEYWORDS),
            "broad_keywords": list(NICHE_BROAD_KEYWORDS),
            "min_relevance": 25.0,
            "negative_penalty": 15.0,
            "priority_weight": 45.0,
            "positive_weight": 28.0,
            "bank_bonus": 30.0,
            "explicit_bank_bonus": 60.0,
        },
        "competitors": [],
        "limits": {
            "last_n": 30,
            "rss_entries_per_channel": 15,
            "min_samples_for_outlier": 3,
            "timeout_seconds": DEFAULT_TIMEOUT,
            "max_recommendations": 10,
            "history_limit": 90,
            "recency_half_life_days": 30,
            "outlier_score_cap": 6.0,
            "max_videos": 200,
        },
        "thresholds": {
            "outlier_multiple": 3.0,
            "shorts_only": False,
            "max_seconds": 180,
        },
        "weights": {
            "audience_interest": 0.30,
            "recency": 0.20,
            "outlier": 0.25,
            "niche_relevance": 0.15,
            "repetition_penalty": 0.10,
        },
        "sources": {
            "rss": True,
            "youtube_api": True,
            "manual": True,
        },
        "discovery": {
            "enabled": False,
            "queries": ["psychology shorts", "human behavior explained"],
            "max_queries": 1,
            "max_results": 10,
        },
        "request": {
            "user_agent": DEFAULT_USER_AGENT,
            "api_enabled": True,
        },
    }


def _deep_merge(base, override):
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _as_keyword_list(value, default):
    """Return a clean, de-duplicated lowercase keyword list.

    A list (including an intentional empty list) is honoured so a deployment can
    disable a rule set. Only a non-list value falls back to the defaults.
    """
    if not isinstance(value, list):
        return list(default)
    cleaned, seen = [], set()
    for item in value:
        text = re.sub(r"\s+", " ", str(item or "").strip().lower())
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned


def _normalise_config(cfg):
    provided = cfg if isinstance(cfg, dict) else {}
    provided_rules = provided.get("niche_rules")
    cfg = _deep_merge(default_config(), provided)
    for section in ("limits", "thresholds", "weights", "sources",
                    "discovery", "request"):
        if not isinstance(cfg.get(section), dict):
            cfg[section] = default_config()[section]

    weights = {}
    for key, value in default_config()["weights"].items():
        raw = _as_float(cfg["weights"].get(key), value)
        weights[key] = max(0.0, raw if raw is not None else value)
    if sum(weights.values()) <= 0:
        weights = default_config()["weights"]
    cfg["weights"] = weights

    limits = default_config()["limits"]
    for key in ("last_n", "rss_entries_per_channel", "min_samples_for_outlier",
                "history_limit", "max_videos"):
        cfg["limits"][key] = max(1, _as_int(cfg["limits"].get(key), limits[key]))
    cfg["limits"]["timeout_seconds"] = max(
        1, _as_int(cfg["limits"].get("timeout_seconds"),
                   limits["timeout_seconds"]))
    cfg["limits"]["max_recommendations"] = max(
        1, _as_int(cfg["limits"].get("max_recommendations"),
                   limits["max_recommendations"]))
    cfg["limits"]["recency_half_life_days"] = max(
        1, _as_float(cfg["limits"].get("recency_half_life_days"),
                     limits["recency_half_life_days"]))
    cfg["limits"]["outlier_score_cap"] = max(
        1.01, _as_float(cfg["limits"].get("outlier_score_cap"),
                        limits["outlier_score_cap"]))

    thresholds = default_config()["thresholds"]
    cfg["thresholds"]["outlier_multiple"] = max(
        1.0, _as_float(cfg["thresholds"].get("outlier_multiple"),
                       thresholds["outlier_multiple"]))
    cfg["thresholds"]["max_seconds"] = max(
        1, _as_int(cfg["thresholds"].get("max_seconds"),
                   thresholds["max_seconds"]))
    cfg["thresholds"]["shorts_only"] = _as_bool(
        cfg["thresholds"].get("shorts_only"), False)

    for key, value in default_config()["sources"].items():
        cfg["sources"][key] = _as_bool(cfg["sources"].get(key), value)

    if not isinstance(cfg.get("niche_keywords"), list):
        cfg["niche_keywords"] = default_config()["niche_keywords"]
    cfg["niche_keywords"] = [str(x).strip() for x in cfg["niche_keywords"]
                             if str(x).strip()]

    rule_defaults = default_config()["niche_rules"]
    raw_rules = cfg.get("niche_rules")
    rules = _deep_merge(rule_defaults, raw_rules if isinstance(raw_rules, dict) else {})
    for key in ("priority_keywords", "positive_keywords", "exclude_keywords",
                "contextual_exclude_keywords", "negative_keywords",
                "broad_keywords"):
        rules[key] = _as_keyword_list(rules.get(key), rule_defaults[key])
    rules["min_relevance"] = round(_clamp(
        _as_float(rules.get("min_relevance"), rule_defaults["min_relevance"])), 1)
    for key in ("negative_penalty", "priority_weight", "positive_weight",
                "bank_bonus", "explicit_bank_bonus"):
        rules[key] = round(max(
            0.0, _as_float(rules.get(key), rule_defaults[key])), 1)
    if not isinstance(provided_rules, dict) or not provided_rules:
        # Explicit, documented migration: a legacy config that only defines
        # `niche_keywords` keeps influencing live relevance by treating those
        # words as priority signals. Production configs already set
        # `niche_rules`, so their behaviour is unchanged.
        merged = list(rules["priority_keywords"])
        seen = {keyword.lower() for keyword in merged}
        for keyword in cfg["niche_keywords"]:
            low = str(keyword).strip().lower()
            if low and low not in seen:
                merged.append(low)
                seen.add(low)
        rules["priority_keywords"] = _as_keyword_list(
            merged, rule_defaults["priority_keywords"])
    cfg["niche_rules"] = rules

    competitors = []
    for item in cfg.get("competitors") or []:
        if not isinstance(item, dict):
            continue
        channel_id = str(item.get("channel_id") or "").strip()
        if not channel_id:
            continue
        competitors.append({
            "name": str(item.get("name") or item.get("handle") or channel_id).strip(),
            "handle": str(item.get("handle") or "").strip(),
            "channel_id": channel_id,
        })
    cfg["competitors"] = competitors

    if not isinstance(cfg.get("discovery", {}).get("queries"), list):
        cfg["discovery"]["queries"] = default_config()["discovery"]["queries"]
    cfg["discovery"]["queries"] = [str(q).strip() for q in
                                   cfg["discovery"]["queries"] if str(q).strip()]
    cfg["discovery"]["enabled"] = _as_bool(
        cfg["discovery"].get("enabled"), False)
    cfg["discovery"]["max_queries"] = max(
        1, _as_int(cfg["discovery"].get("max_queries"), 1))
    cfg["discovery"]["max_results"] = max(
        1, _as_int(cfg["discovery"].get("max_results"), 10))
    cfg["request"]["user_agent"] = str(
        cfg["request"].get("user_agent") or DEFAULT_USER_AGENT)
    cfg["request"]["api_enabled"] = _as_bool(
        cfg["request"].get("api_enabled"), True)
    return cfg


def load_config(path=None):
    """Load research_config.json over the built-in defaults. Never raises."""
    data, reason = _read_json_file(path or RESEARCH_CONFIG_FILE)
    if data is None and reason not in (None, "missing"):
        print("[warn] research config unreadable (%s); using defaults." % reason,
              file=sys.stderr)
    return _normalise_config(data or {})


# ---------------------------------------------------------------------------
# HTTP (single seam so tests can inject fake responses)
# ---------------------------------------------------------------------------
def default_http_get(url, timeout=DEFAULT_TIMEOUT, headers=None):
    req = urllib.request.Request(
        url, headers=headers or {"User-Agent": DEFAULT_USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


def default_http_get_json(url, timeout=DEFAULT_TIMEOUT, headers=None):
    raw = default_http_get(url, timeout=timeout, headers=headers)
    data = json.loads(raw.decode("utf-8", "replace"))
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        message = err.get("message") if isinstance(err, dict) else str(err)
        raise ValueError("api_error: %s" % message)
    return data


def _http(config, http_get=None):
    return http_get or default_http_get


def _http_json(config, http_get_json=None):
    return http_get_json or default_http_get_json


def _request_headers(config):
    return {"User-Agent": config["request"]["user_agent"]}


# ---------------------------------------------------------------------------
# Public YouTube channel RSS (free, no key, no quota)
# ---------------------------------------------------------------------------
def parse_rss(xml_text, channel=None):
    """Parse an Atom feed into normalised video records.

    RSS exposes title, video id, publish date and view count. It does NOT
    expose duration, so `duration_seconds` stays `None` (never guessed).
    Raises ValueError/ET.ParseError for malformed XML; callers catch it.
    """
    channel = channel or {}
    root = ET.fromstring(xml_text)
    feed_title = (root.findtext("atom:title", default="", namespaces=NS) or "").strip()
    channel_name = (channel.get("name") or feed_title
                    or channel.get("channel_id") or "unknown")
    channel_id = channel.get("channel_id") or ""
    videos = []

    for entry in root.findall("atom:entry", NS):
        video_id = (entry.findtext("yt:videoId", default="", namespaces=NS) or "").strip()
        title = (entry.findtext("atom:title", default="", namespaces=NS) or "").strip()
        if not video_id or not title:
            continue
        published = (entry.findtext("atom:published", default="", namespaces=NS) or "").strip()
        link = ""
        for node in entry.findall("atom:link", NS):
            if node.get("rel") == "alternate" and node.get("href"):
                link = node.get("href")
                break
        if not link:
            link = "https://www.youtube.com/watch?v=%s" % video_id

        stats = entry.find("media:group/media:community/media:statistics", NS)
        if stats is None:
            stats = entry.find("media:group/media:statistics", NS)
        if stats is None:
            stats = entry.find("media:statistics", NS)
        views = _as_int(stats.get("views"), None) if stats is not None else None

        videos.append({
            "channel": channel_name,
            "channel_id": channel_id or None,
            "video_id": video_id,
            "url": link,
            "title": title,
            "published_at": published or None,
            "views": views,
            "views_source": "rss" if views is not None else None,
            "duration_seconds": None,
            "is_short": None,
            "source": "rss",
        })
    return videos, feed_title


def fetch_rss(channel, config=None, http_get=None):
    """Return (videos, error). Any failure is reported, never raised."""
    config = config or default_config()
    channel_id = str((channel or {}).get("channel_id") or "").strip()
    if not channel_id:
        return [], "missing_channel_id"
    url = RSS_BASE + urllib.parse.quote(channel_id)
    try:
        raw = _http(config, http_get)(
            url, timeout=config["limits"]["timeout_seconds"],
            headers=_request_headers(config))
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        videos, _feed_title = parse_rss(text, channel)
        return videos[:config["limits"]["rss_entries_per_channel"]], None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
            OSError, ValueError, ET.ParseError, UnicodeError) as exc:
        return [], "%s: %s" % (type(exc).__name__, exc)


# ---------------------------------------------------------------------------
# Optional YouTube Data API v3 (public read-only, no OAuth)
# ---------------------------------------------------------------------------
_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?"
    r"(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$")


def parse_iso_duration(text):
    """ISO-8601 duration -> whole seconds, or None when unknown."""
    if not text:
        return None
    match = _DURATION_RE.match(str(text).strip())
    if not match:
        return None
    parts = {k: _as_float(v, 0.0) or 0.0 for k, v in match.groupdict().items()}
    seconds = (parts["days"] * 86400 + parts["hours"] * 3600
               + parts["minutes"] * 60 + parts["seconds"])
    return int(round(seconds))


def _api_url(resource, params):
    return "%s/%s?%s" % (API_BASE, resource, urllib.parse.urlencode(params))


def _uploads_playlist(channel_id):
    """UC... -> UU... saves a channels.list call (1 quota unit)."""
    if channel_id.startswith("UC") and len(channel_id) == 24:
        return "UU" + channel_id[2:]
    return None


def _video_from_api_item(item, config):
    """Build one video record from an API item, or None when unusable.

    API JSON is untrusted input: every nested object is type-checked instead of
    assumed to be a dict, so a malformed-but-valid response degrades to a
    skipped item rather than an AttributeError/TypeError.
    """
    item = _as_dict(item)
    snippet = _as_dict(item.get("snippet"))
    statistics = _as_dict(item.get("statistics"))
    details = _as_dict(item.get("contentDetails"))
    raw_id = item.get("id")
    if isinstance(raw_id, dict):
        video_id = raw_id.get("videoId")
    else:
        video_id = raw_id
    if not video_id:
        video_id = _as_dict(snippet.get("resourceId")).get("videoId")
    title = _as_text(snippet.get("title"))
    if not video_id or not title:
        return None
    views = _as_int(statistics.get("viewCount"), None)
    duration = parse_iso_duration(details.get("duration"))
    max_seconds = config["thresholds"]["max_seconds"]
    return {
        "channel": _as_text(snippet.get("channelTitle")) or "unknown",
        "channel_id": _as_text(snippet.get("channelId")) or None,
        "video_id": str(video_id),
        "url": "https://www.youtube.com/watch?v=%s" % video_id,
        "title": title,
        "published_at": _as_text(snippet.get("publishedAt")) or None,
        "views": views,
        "views_source": "youtube_api" if views is not None else None,
        "duration_seconds": duration,
        "is_short": (duration <= max_seconds) if duration is not None else None,
        "source": "youtube_api",
    }


def _videos_from_api_items(items, config):
    """Parse a videos.list items array.

    Returns (videos, malformed_count). A non-list payload is treated as one
    malformed item so callers can surface a warning without crashing.
    """
    if items is None:
        items = []
    if not isinstance(items, list):
        return [], 1
    videos, malformed = [], 0
    for item in items:
        if not isinstance(item, dict):
            malformed += 1
            continue
        video = _video_from_api_item(item, config)
        if video:
            videos.append(video)
        else:
            malformed += 1
    return videos, malformed


def fetch_api_channel(channel, config=None, api_key="", http_get_json=None):
    """Fetch recent uploads for one channel through the Data API.

    Returns (videos, error). Missing key is reported as `no_api_key`, not an
    exception. Quota-friendly: uploads playlist + batched videos.list.
    """
    config = config or default_config()
    if not api_key:
        return [], "no_api_key"
    channel_id = str((channel or {}).get("channel_id") or "").strip()
    playlist_id = _uploads_playlist(channel_id)
    if not playlist_id:
        return [], "unsupported_channel_id"
    get_json = _http_json(config, http_get_json)
    timeout = config["limits"]["timeout_seconds"]
    try:
        payload = get_json(_api_url("playlistItems", {
            "part": "snippet,contentDetails",
            "playlistId": playlist_id,
            "maxResults": min(50, config["limits"]["last_n"]),
            "key": api_key,
        }), timeout=timeout)
        if not isinstance(payload, dict):
            return [], "invalid_response"
        raw_items = payload.get("items")
        if raw_items is None:
            raw_items = []
        elif not isinstance(raw_items, list):
            return [], "invalid_response: items"
        ids, malformed = [], 0
        for item in raw_items:
            if not isinstance(item, dict):
                malformed += 1
                continue
            raw_details = item.get("contentDetails")
            if raw_details is not None and not isinstance(raw_details, dict):
                malformed += 1
                continue
            video_id = _as_dict(raw_details).get("videoId")
            if isinstance(video_id, str) and video_id.strip():
                ids.append(video_id.strip())
            else:
                malformed += 1
        if not ids:
            if malformed:
                return [], "invalid_response: malformed_items"
            return [], None
        videos, errors = [], []
        if malformed:
            errors.append("playlistItems:malformed_items: %d" % malformed)
        for start in range(0, len(ids), 50):
            batch = ids[start:start + 50]
            if not batch:
                continue
            try:
                data = get_json(_api_url("videos", {
                    "part": "snippet,statistics,contentDetails",
                    "id": ",".join(batch),
                    "key": api_key,
                }), timeout=timeout)
            except (urllib.error.URLError, urllib.error.HTTPError,
                    TimeoutError, OSError, ValueError,
                    json.JSONDecodeError, AttributeError, TypeError) as exc:
                errors.append("videos:%s: %s" % (type(exc).__name__, exc))
                continue
            if not isinstance(data, dict):
                errors.append("videos:invalid_response")
                continue
            batch_items = data.get("items")
            if batch_items is not None and not isinstance(batch_items, list):
                errors.append("videos:invalid_response: items")
                continue
            batch_videos, bad = _videos_from_api_items(batch_items, config)
            videos.extend(batch_videos)
            if bad:
                errors.append("videos:malformed_items: %d" % bad)
        return videos, ("; ".join(errors) if errors else None)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
            OSError, ValueError, json.JSONDecodeError,
            AttributeError, TypeError) as exc:
        return [], "%s: %s" % (type(exc).__name__, exc)


def discover_via_api(config, api_key="", http_get_json=None):
    """Keyword discovery through search.list (100 quota units per query).

    Disabled by default in research_config.json because it is the most
    expensive free-tier call. Returns (videos, errors, queries_used).
    """
    config = config or default_config()
    if not api_key:
        return [], ["no_api_key"], 0
    if not config["discovery"]["enabled"]:
        return [], [], 0
    get_json = _http_json(config, http_get_json)
    timeout = config["limits"]["timeout_seconds"]
    queries = config["discovery"]["queries"][:config["discovery"]["max_queries"]]
    ids, errors = [], []
    for query in queries:
        try:
            payload = get_json(_api_url("search", {
                "part": "snippet",
                "type": "video",
                "q": query,
                "order": "viewCount",
                "videoDuration": "short",
                "maxResults": min(50, config["discovery"]["max_results"]),
                "key": api_key,
            }), timeout=timeout)
            if not isinstance(payload, dict):
                errors.append("search:invalid_response")
                continue
            raw_items = payload.get("items")
            if raw_items is None:
                raw_items = []
            elif not isinstance(raw_items, list):
                errors.append("search:invalid_response: items")
                continue
            malformed = 0
            for item in raw_items:
                if not isinstance(item, dict):
                    malformed += 1
                    continue
                raw_id = item.get("id")
                if not isinstance(raw_id, dict):
                    malformed += 1
                    continue
                video_id = raw_id.get("videoId")
                if isinstance(video_id, str) and video_id.strip():
                    ids.append(video_id.strip())
                else:
                    malformed += 1
            if malformed:
                errors.append("search:malformed_items: %d" % malformed)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                OSError, ValueError, json.JSONDecodeError,
                AttributeError, TypeError) as exc:
            errors.append("search:%s: %s" % (type(exc).__name__, exc))
    ids = list(dict.fromkeys(ids))
    videos = []
    for start in range(0, len(ids), 50):
        batch = ids[start:start + 50]
        try:
            data = get_json(_api_url("videos", {
                "part": "snippet,statistics,contentDetails",
                "id": ",".join(batch),
                "key": api_key,
            }), timeout=timeout)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                OSError, ValueError, json.JSONDecodeError,
                AttributeError, TypeError) as exc:
            errors.append("videos:%s: %s" % (type(exc).__name__, exc))
            continue
        if not isinstance(data, dict):
            errors.append("videos:invalid_response")
            continue
        batch_items = data.get("items")
        if batch_items is not None and not isinstance(batch_items, list):
            errors.append("videos:invalid_response: items")
            continue
        batch_videos, bad = _videos_from_api_items(batch_items, config)
        videos.extend(batch_videos)
        if bad:
            errors.append("videos:malformed_items: %d" % bad)
    return videos, errors, len(queries)


# ---------------------------------------------------------------------------
# Manual / offline candidates
# ---------------------------------------------------------------------------
def load_manual_candidates(path=None, config=None):
    """Load user-supplied candidates. Missing views stay null."""
    config = config or default_config()
    max_seconds = config["thresholds"]["max_seconds"]
    data, reason = _read_json_file(path or RESEARCH_MANUAL_FILE)
    if data is None:
        if reason not in (None, "missing"):
            return [], ["manual_candidates: %s" % reason]
        return [], []
    raw = data.get("candidates")
    if not isinstance(raw, list):
        return [], ["manual_candidates: candidates must be a list"]
    videos, warnings = [], []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            warnings.append("manual_candidates[%d]: not an object" % index)
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            warnings.append("manual_candidates[%d]: missing title" % index)
            continue
        video_id = str(item.get("video_id") or "").strip() or None
        url = str(item.get("url") or "").strip()
        if not url and video_id:
            url = "https://www.youtube.com/watch?v=%s" % video_id
        views = _as_int(item.get("views"), None)
        duration = _as_int(item.get("duration_seconds"), None)
        videos.append({
            "channel": str(item.get("channel") or "manual").strip(),
            "channel_id": str(item.get("channel_id") or "").strip() or None,
            "video_id": video_id,
            "url": url or None,
            "title": title,
            "published_at": str(item.get("published_at") or "").strip() or None,
            "views": views,
            "views_source": "manual" if views is not None else None,
            "duration_seconds": duration,
            "is_short": (duration <= max_seconds) if duration is not None else None,
            "source": "manual",
            "transcript": str(item.get("transcript") or "").strip() or None,
            "bank_topic": str(item.get("bank_topic") or "").strip() or None,
        })
    return videos, warnings


# ---------------------------------------------------------------------------
# De-duplication (same video from RSS + API + manual)
# ---------------------------------------------------------------------------
def dedupe_videos(videos):
    """Merge duplicate video ids without inventing or maxing statistics."""
    order, merged = [], {}
    for video in videos or []:
        if not isinstance(video, dict):
            continue
        key = (video.get("video_id") or video.get("url")
               or "title:%s" % str(video.get("title") or "").strip().lower())
        if key not in merged:
            copy = dict(video)
            copy["sources"] = [video["source"]] if video.get("source") else []
            merged[key] = copy
            order.append(key)
            continue
        current = merged[key]
        for field in ("views", "duration_seconds", "published_at", "channel",
                      "channel_id", "url", "views_source", "transcript",
                      "bank_topic"):
            if current.get(field) in (None, "", []) and video.get(field) not in (None, "", []):
                current[field] = video[field]
        source = video.get("source")
        if source and source not in current["sources"]:
            current["sources"].append(source)
        if (video.get("views") is not None and current.get("views") is not None
                and video["views"] != current["views"]):
            current.setdefault("conflicts", []).append({
                "field": "views",
                "kept": current["views"],
                "seen": video["views"],
                "kept_source": current.get("views_source"),
                "seen_source": video.get("views_source"),
            })
    return [merged[key] for key in order]


# ---------------------------------------------------------------------------
# Outlier analysis (median baseline, transparent log score)
# ---------------------------------------------------------------------------
def outlier_score(views, median_views, cap=6.0):
    """100 * log(ratio) / log(cap), clamped 0-100.

    1x -> 0, 3x -> ~61, 6x -> 100. Returns None when the comparison is not
    possible instead of guessing a number.
    """
    if views is None or median_views is None:
        return None
    try:
        views = float(views)
        median_views = float(median_views)
        cap = float(cap)
    except (TypeError, ValueError):
        return None
    if median_views <= 0 or cap <= 1.0 or views < 0:
        return None
    ratio = views / median_views
    if ratio <= 0:
        return 0.0
    return round(_clamp(100.0 * math.log(ratio) / math.log(cap)), 1)


def analyse_outliers(videos, config=None):
    """Attach per-video outlier data and return channel summaries.

    Returns (videos, channels, warnings). A score is only produced when the
    channel has at least `min_samples_for_outlier` videos with view counts.
    """
    config = config or default_config()
    min_samples = config["limits"]["min_samples_for_outlier"]
    threshold = config["thresholds"]["outlier_multiple"]
    cap = config["limits"]["outlier_score_cap"]

    grouped = {}
    for video in videos or []:
        if not isinstance(video, dict):
            continue
        key = (video.get("channel_id") or video.get("channel")
               or "unknown")
        grouped.setdefault(key, []).append(video)

    channels, warnings = [], []
    for key, group in grouped.items():
        views_list = [v.get("views") for v in group if v.get("views") is not None]
        median_views = _median(views_list)
        sample_size = len(views_list)
        sources = sorted({str(v.get("source")) for v in group if v.get("source")})

        if sample_size < min_samples:
            channel_confidence = "insufficient"
            warnings.append(
                "Channel %s: %d video(s) with view counts (need %d for an outlier baseline)."
                % (key, sample_size, min_samples))
        elif sample_size >= 10:
            channel_confidence = "high"
        elif sample_size >= 5:
            channel_confidence = "medium"
        else:
            channel_confidence = "low"

        outlier_count = 0
        for video in group:
            views = video.get("views")
            if views is None:
                outlier = {
                    "median_views": median_views, "ratio": None, "score": None,
                    "is_outlier": False, "confidence": "none",
                    "note": "No public view count available; no outlier claim made.",
                }
            elif sample_size < min_samples:
                outlier = {
                    "median_views": median_views, "ratio": None, "score": None,
                    "is_outlier": False, "confidence": "insufficient",
                    "note": "Fewer than %d videos with views on this channel; ratio withheld." % min_samples,
                }
            elif not median_views or median_views <= 0:
                outlier = {
                    "median_views": median_views, "ratio": None, "score": None,
                    "is_outlier": False, "confidence": "none",
                    "note": "Channel median is zero; ratio withheld.",
                }
            else:
                ratio = round(float(views) / float(median_views), 3)
                score = outlier_score(views, median_views, cap)
                is_outlier = ratio >= threshold and views > 0
                if is_outlier:
                    outlier_count += 1
                outlier = {
                    "median_views": median_views,
                    "ratio": ratio,
                    "score": score,
                    "is_outlier": is_outlier,
                    "confidence": channel_confidence,
                    "note": "Estimate: views / channel median over the sampled uploads.",
                }
            video["outlier"] = outlier

        duration_known = any(v.get("duration_seconds") is not None for v in group)
        channels.append({
            "name": group[0].get("channel") or key,
            "channel_id": group[0].get("channel_id") or (key if str(key).startswith("UC") else None),
            "sources": sources,
            "videos_sampled": len(group),
            "views_available": sample_size,
            "median_views": median_views,
            "sample_size": sample_size,
            "outlier_count": outlier_count,
            "confidence": channel_confidence,
            "duration_known": duration_known,
            "note": ("Duration was available; Shorts status is an estimate by length."
                     if duration_known else
                     "RSS does not expose duration; Shorts status is unknown."),
        })
    channels.sort(key=lambda c: (c.get("views_available") or 0), reverse=True)
    return videos, channels, warnings


# ---------------------------------------------------------------------------
# Hook analysis (reusable structures, not copied scripts)
# ---------------------------------------------------------------------------
HOOK_PATTERNS = [
    {"id": "why", "label": "Why question", "category": "curiosity_gap",
     "regex": r"^\s*why\b", "structure": "Why + [surprising outcome]"},
    {"id": "how", "label": "How explanation", "category": "curiosity_gap",
     "regex": r"^\s*how\b", "structure": "How + [mechanism] works"},
    {"id": "what", "label": "What question", "category": "curiosity_gap",
     "regex": r"^\s*what\b", "structure": "What + [thing] actually does"},
    {"id": "nobody", "label": "Nobody / no one", "category": "contrarian",
     "regex": r"^\s*(nobody|no\s+one)\b", "structure": "Nobody + [tells you / talks about] + [topic]"},
    {"id": "stop", "label": "Direct command", "category": "pattern_interrupt",
     "regex": r"^\s*(stop|quit|don'?t)\b", "structure": "Stop + [common action] + do this instead"},
    {"id": "you", "label": "Second person", "category": "relatability",
     "regex": r"^\s*you(r)?\b", "structure": "You + [recognisable behaviour]"},
    {"id": "this", "label": "This is why", "category": "explanation",
     "regex": r"^\s*this\s+(is\s+)?(why|how)\b", "structure": "This is why + [familiar feeling]"},
    {"id": "secret", "label": "Secret / truth", "category": "curiosity_gap",
     "regex": r"\b(secret|truth|real reason|hidden)\b", "structure": "The [secret/truth] about + [topic]"},
    {"id": "number", "label": "Numbered list", "category": "listicle",
     "regex": r"^\s*\d+\s+\w+", "structure": "[N] + [things/ways/signs] + [outcome]"},
    {"id": "question", "label": "Question mark", "category": "question",
     "regex": r"\?\s*$", "structure": "[Open question]?"},
    {"id": "contrarian", "label": "Contrarian marker", "category": "contrarian",
     "regex": r"\b(wrong|myth|lie|never|isn'?t|is not|backwards)\b",
     "structure": "[Common belief] is wrong"},
    {"id": "authority", "label": "Research / authority", "category": "authority",
     "regex": r"\b(psychology|study|studies|research|science|scientists|brain)\b",
     "structure": "[Research/psychology] explains + [behaviour]"},
    {"id": "other", "label": "Other opening", "category": "other",
     "regex": "", "structure": "Unclassified opening"},
]


def _opening(video):
    """First 12 words of a manual transcript, else the title."""
    transcript = video.get("transcript")
    if transcript:
        first = re.split(r"(?<=[.!?])\s+", str(transcript).strip())[0]
        return " ".join(first.split()[:12])
    return str(video.get("title") or "").strip()


def analyse_hooks(videos, config=None):
    """Count reusable opening patterns and their measured view ratios."""
    config = config or default_config()
    analysed = [v for v in (videos or []) if isinstance(v, dict) and _opening(v)]
    has_transcripts = any(v.get("transcript") for v in analysed)
    matched_indexes = set()
    records = []

    for pattern in HOOK_PATTERNS:
        if not pattern["regex"]:
            continue
        matches = []
        for index, video in enumerate(analysed):
            if re.search(pattern["regex"], _opening(video), re.IGNORECASE):
                matches.append(video)
                matched_indexes.add(index)
        ratios = [v["outlier"]["ratio"] for v in matches
                  if isinstance(v.get("outlier"), dict)
                  and v["outlier"].get("ratio") is not None]
        scores = [v["outlier"]["score"] for v in matches
                  if isinstance(v.get("outlier"), dict)
                  and v["outlier"].get("score") is not None]
        examples = []
        for video in matches[:3]:
            examples.append({
                "video_id": video.get("video_id"),
                "title": video.get("title"),
                "views": video.get("views"),
            })
        records.append({
            "id": pattern["id"],
            "label": pattern["label"],
            "category": pattern["category"],
            "structure": pattern["structure"],
            "samples": len(matches),
            "share": round(len(matches) / float(len(analysed)), 3) if analysed else 0.0,
            "median_ratio": round(_median(ratios), 2) if _median(ratios) is not None else None,
            "median_outlier_score": round(_median(scores), 1) if _median(scores) is not None else None,
            "examples": examples,
        })

    unmatched = [video for index, video in enumerate(analysed)
                 if index not in matched_indexes]
    records.append({
        "id": "other",
        "label": "Other opening",
        "category": "other",
        "structure": "Unclassified opening",
        "samples": len(unmatched),
        "share": round(len(unmatched) / float(len(analysed)), 3) if analysed else 0.0,
        "median_ratio": None,
        "median_outlier_score": None,
        "examples": [{"video_id": v.get("video_id"), "title": v.get("title"),
                      "views": v.get("views")} for v in unmatched[:3]],
    })
    records.sort(key=lambda r: (-r["samples"], r["id"]))
    notes = [
        "Patterns are reusable structures, not copied scripts.",
        ("Opening lines use manual transcripts when supplied, otherwise titles."
         if has_transcripts else
         "Title-only analysis: free RSS does not provide transcripts."),
        "A pattern with no view ratios has no measured performance claim.",
    ]
    return {
        "analysed_videos": len(analysed),
        "fields": "titles+transcript_openings" if has_transcripts else "titles",
        "patterns": records,
        "top": records[:5],
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Repetition index (read-only view of Phase 1 data)
# ---------------------------------------------------------------------------
def load_repetition_index(content_map_path=None, state_path=None):
    """Read content_map.json + state.json without ever writing them."""
    content_map_path = content_map_path or (CONTENT_DIR / "content_map.json")
    state_path = state_path or (CONTENT_DIR / "state.json")
    blocked, statuses, last_dates = set(), {}, {}

    content_map, _reason = _read_json_file(content_map_path)
    if content_map:
        for topic, entry in (content_map.get("topics") or {}).items():
            if not isinstance(topic, str) or not isinstance(entry, dict):
                continue
            status = entry.get("status")
            if status in BLOCKED_STATUSES or entry.get("dates"):
                blocked.add(topic)
            if status:
                statuses[topic] = str(status)
            if entry.get("last_generated"):
                last_dates[topic] = str(entry["last_generated"])
            for date in entry.get("dates") or []:
                if date and (topic not in last_dates or str(date) > last_dates[topic]):
                    last_dates[topic] = str(date)

    state, _reason = _read_json_file(state_path)
    if state:
        for topic in state.get("used_topics") or []:
            if isinstance(topic, str) and topic:
                blocked.add(topic)
        for topic in (state.get("topics_by_date") or {}).values():
            if isinstance(topic, str) and topic:
                blocked.add(topic)
    return {
        "blocked_topics": sorted(blocked),
        "statuses": statuses,
        "last_dates": last_dates,
    }


def load_bank_topics():
    """Lazily read Mindforge BANK topics; empty list if unavailable."""
    try:
        import generate
        return [str(entry["topic"]) for entry in getattr(generate, "BANK", [])
                if isinstance(entry, dict) and entry.get("topic")]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Topic discovery + ranked recommendations
# ---------------------------------------------------------------------------
TOPIC_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "for",
    "with", "at", "by", "from", "is", "are", "was", "were", "be", "been",
    "being", "it", "this", "that", "these", "those", "you", "your", "we",
    "our", "they", "their", "i", "my", "me", "he", "she", "his", "her",
    "as", "if", "then", "than", "so", "not", "no", "do", "does", "did",
    "can", "could", "should", "would", "will", "just", "about", "into",
    "over", "after", "before", "when", "while", "how", "what", "who",
    "whom", "which", "all", "every", "more", "most", "very", "really",
    "actually", "here", "there", "get", "got", "make", "makes", "made",
    "one", "two", "new", "best", "top", "ever",
}


TOPIC_NOISE_WORDS = {
    "shorts", "video", "videos", "youtube", "subscribe", "official",
    "full", "episode", "episodes", "ep", "pt", "part", "parts", "clip",
    "clips", "hd", "4k", "lyrics", "audio", "mv", "teaser", "explained",
    "explains", "again", "feat", "ft",
}


_PUNCTUATION_MAP = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u2032": "'",
    "\u201c": '"', "\u201d": '"', "\u2013": " ", "\u2014": " ",
    "\u2026": " ",
})


def _normalise_text(value):
    """Fold unicode punctuation and accents into readable ASCII text."""
    text = str(value or "").translate(_PUNCTUATION_MAP)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", text).strip()


def _clean_title(title):
    text = _normalise_text(title)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[#@]\w+", " ", text)
    text = re.sub(r"[^0-9A-Za-z' ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def topic_tokens(title):
    tokens = re.findall(r"[A-Za-z0-9']+", _clean_title(title))
    out = []
    for token in tokens:
        low = token.lower().strip("'")
        if low.endswith("'s"):
            low = low[:-2]
        elif low.endswith("s'"):
            low = low[:-1]
        low = low.strip("'")
        if not low or low in TOPIC_STOPWORDS or low in TOPIC_NOISE_WORDS:
            continue
        if len(low) < 3 and not low.isdigit():
            continue
        out.append(low)
    return out


TOPIC_TRAILING_TRIM = {
    "shorts", "short", "video", "videos", "youtube", "subscribe", "official",
    "full", "episode", "episodes", "ep", "pt", "part", "parts", "clip",
    "clips", "hd", "4k", "lyrics", "audio", "mv", "teaser", "explained",
    "explains", "again", "feat", "ft",
}


def extract_topic(title):
    """Turn a video title into a readable subject label.

    Unicode punctuation and apostrophes are normalised first, then URLs,
    handles, bracketed asides and trailing channel boilerplate are removed.
    The label keeps the original wording instead of blindly taking the first
    four tokens, so contractions such as "Don't" stay readable.
    """
    text = _normalise_text(title)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[#@]\w+", " ", text)
    text = re.sub(r"[\(\[]\s*[^)\]]*[\)\]]", " ", text)
    text = re.split(r"\s*[|•·]\s*", text)[0]
    text = re.split(r"\s+[-\u2013\u2014]\s+", text)[0]
    text = re.sub(r"[^0-9A-Za-z' ]+", " ", text)
    words = [word for word in re.split(r"\s+", text) if word]
    while words and words[-1].lower().strip("'") in TOPIC_TRAILING_TRIM:
        words.pop()
    while words and words[0].lower().strip("'") in TOPIC_TRAILING_TRIM:
        words.pop(0)
    if not words:
        cleaned = _clean_title(title)
        return cleaned[:64] if cleaned else "Untitled topic"
    label = " ".join(words[:8])[:64].strip()
    return label[:1].upper() + label[1:]


def guess_topic(title):
    return extract_topic(title)


def _stem_token(token):
    """Conservative singular form used only for matching and de-duplication."""
    text = str(token or "").lower()
    if len(text) <= 3:
        return text
    if text.endswith("ies") and len(text) > 4:
        return text[:-3] + "y"
    if text.endswith("es") and text[-3:-2] in ("s", "x", "z"):
        return text[:-2]
    if text.endswith("ches") or text.endswith("shes"):
        return text[:-2]
    if text.endswith("s") and not text.endswith(("ss", "us", "is", "as", "os")):
        return text[:-1]
    return text


def _signal_key(keyword):
    return tuple(_stem_token(part) for part in str(keyword or "").split())


def _normalised_phrase(text):
    return " ".join(_stem_token(token) for token in topic_tokens(text))


def _stemmed_tokens(text):
    """Ordered stemmed tokens, used for contiguous natural-phrase matching."""
    return [_stem_token(token) for token in topic_tokens(text)]


def _contains_run(haystack, needle):
    """True when ``needle`` appears as a contiguous run inside ``haystack``."""
    if not needle or len(needle) > len(haystack):
        return False
    size = len(needle)
    return any(haystack[i:i + size] == needle
               for i in range(len(haystack) - size + 1))


def _contextual_signal_hits(text):
    """Return context-qualified psychology terms found in ``text``.

    These terms are intentionally absent from the standalone priority list.
    A hit requires a psychology/relationship cue and is cancelled by an
    unrelated cue, so "emotional breakdown" passes while "engine breakdown"
    does not.
    """
    blob = _clean_title(text).lower()
    hits = []
    for term, rule in CONTEXTUAL_SIGNAL_RULES.items():
        if not _keyword_present(blob, term):
            continue
        if any(_keyword_present(blob, word)
               for word in rule.get("block_any") or ()):
            continue
        if any(_keyword_present(blob, word)
               for word in rule.get("require_any") or ()):
            hits.append(term)
    return sorted(hits)


def _broad_token_set(broad_keywords):
    """Flatten configurable broad phrases into stemmed matching tokens."""
    tokens = set()
    for keyword in broad_keywords or []:
        tokens.update(_stem_token(part)
                      for part in str(keyword or "").split())
    return tokens


def _psychology_framing(text):
    """True when a title explicitly frames its subject as psychology."""
    blob = _clean_title(text).lower()
    return any(re.search(pattern, blob) for pattern in PSYCHOLOGY_FRAMING_PATTERNS)


def _has_negation(text):
    """True when a candidate explicitly negates or reverses a claim."""
    blob = _clean_title(text).lower()
    return any(re.search(pattern, blob) for pattern in NEGATION_CUES)


def _opposite_thesis(bank_topic, texts):
    """True when a candidate argues the known opposite of a BANK concept."""
    patterns = OPPOSITE_BANK_PATTERNS.get(bank_topic) or ()
    if not patterns:
        return False
    blobs = [_clean_title(text).lower() for text in texts]
    return any(re.search(pattern, blob)
               for pattern in patterns for blob in blobs)


def _match_bank_topic(topic, bank_topics, extra_texts=None,
                      broad_keywords=None):
    """Return (bank_topic, score) when the candidate genuinely maps to BANK.

    The extracted topic, the representative source title and every other source
    title in the cluster are evaluated as independent texts, so a genuine BANK
    subject is not missed merely because it appears later in a long title.

    Safeguards against semantic false positives:
    - broad (`brain`, `memory`, `social`, ...) and generic (`effect`, `bias`,
      ...) tokens cannot create a match on their own;
    - a single shared token only matches when the BANK concept is named by that
      one distinctive token (not an ambiguous word such as ``choice``);
    - a multi-word BANK concept cannot be reached by one of its words alone;
    - negated or explicitly opposite theses are not mapped by token overlap.

    Exact BANK phrases and strong multi-token matches are still preserved.
    """
    texts = [str(topic or "")]
    for extra in extra_texts or []:
        if isinstance(extra, (list, tuple, set)):
            texts.extend(str(item or "") for item in extra)
        else:
            texts.append(str(extra or ""))
    candidate_pairs = []
    for text in texts:
        sequence = _stemmed_tokens(text)
        tokens = set(sequence)
        if tokens:
            candidate_pairs.append((tokens, text, sequence))
    phrases = {_normalised_phrase(text) for text in texts
               if _normalised_phrase(text)}
    if not candidate_pairs:
        return None, 0.0

    broad_tokens = _broad_token_set(
        NICHE_BROAD_KEYWORDS if broad_keywords is None else broad_keywords)
    best, best_score = None, 0.0
    for bank_topic in bank_topics or []:
        bank_sequence = _stemmed_tokens(bank_topic)
        bank_tokens = set(bank_sequence)
        if not bank_tokens:
            continue
        bank_phrase = _normalised_phrase(bank_topic)
        if bank_phrase and bank_phrase in phrases:
            # Preserve exact genuine bank concepts even when the phrase contains
            # a broad word, for example "Sleep & Memory Consolidation".
            return bank_topic, 1.0
        if _opposite_thesis(bank_topic, texts):
            continue
        aliases = BANK_TOPIC_ALIASES.get(bank_topic) or ()
        bank_specific = (bank_tokens - broad_tokens) - GENERIC_BANK_TOKENS
        # Some concepts are themselves named with a negation word: "Ego
        # Depletion Myth" is the curated topic. In that case the cue belongs to
        # the concept and must not cancel the match.
        bank_has_negation = _has_negation(bank_topic)
        for candidate_tokens, candidate_text, candidate_sequence in candidate_pairs:
            # Negated/opposite theses are never mapped by phrase overlap,
            # unless the negation word is part of the BANK concept itself.
            if not bank_has_negation and _has_negation(candidate_text):
                continue
            # 1) Natural phrasing: the BANK phrase appears as a contiguous run
            #    ("how the paradox of choice works"). Extra words no longer
            #    break the match.
            if _contains_run(candidate_sequence, bank_sequence):
                if 1.0 > best_score:
                    best, best_score = bank_topic, 1.0
                continue
            # 2) Curated alias, e.g. "anchor effect" -> Anchoring.
            alias_hit = False
            for alias in aliases:
                if _contains_run(candidate_sequence, _stemmed_tokens(alias)):
                    if 0.98 > best_score:
                        best, best_score = bank_topic, 0.98
                    alias_hit = True
                    break
            if alias_hit:
                continue
            # 3) Order-independent full containment: every distinctive BANK
            #    token is present somewhere in the candidate.
            if bank_tokens <= candidate_tokens:
                score = min(0.97, 0.90 + 0.01 * len(bank_tokens))
                if score > best_score:
                    best, best_score = bank_topic, score
                continue
            # 4) Conservative partial overlap. A single ambiguous token never
            #    proves a multi-word concept, and a single shared token cannot
            #    reach a multi-token BANK topic.
            if not bank_specific:
                continue
            candidate_specific = ((candidate_tokens - broad_tokens)
                                  - GENERIC_BANK_TOKENS)
            if not candidate_specific:
                continue
            intersection = candidate_specific & bank_specific
            if not intersection:
                continue
            if len(intersection) == 1:
                only = next(iter(intersection))
                if only in AMBIGUOUS_BANK_TOKENS:
                    continue
                if len(bank_specific) > 1:
                    continue
            jaccard = len(intersection) / float(
                len(candidate_tokens | bank_tokens))
            containment = len(intersection) / float(
                min(len(candidate_tokens), len(bank_tokens)))
            score = max(jaccard, containment * 0.9)
            # A strong multi-token match is preserved even when broad words
            # make the raw containment ratio look weak: either the candidate's
            # specific tokens are all part of the bank concept, or every
            # specific bank token appears in the candidate.
            if (len(candidate_tokens) >= 2
                    and candidate_specific <= bank_specific):
                score = max(score, 0.9)
            if bank_specific <= candidate_specific:
                score = max(score, 0.9)
            if score > best_score:
                best, best_score = bank_topic, score
    if best_score >= 0.5:
        return best, round(best_score, 3)
    return None, round(best_score, 3)


def _keyword_present(text, keyword):
    """Word-boundary keyword match tolerant of common plural forms."""
    phrase = re.sub(r"\s+", " ", str(keyword or "").strip().lower())
    if not phrase:
        return False
    words = phrase.split(" ")
    last = words[-1]
    if last.endswith("y") and len(last) > 1 and last[-2] not in "aeiou":
        variants = [last, last[:-1] + "ies"]
    elif last.endswith(("s", "x", "z", "ch", "sh")):
        variants = [last, last + "es"]
    else:
        variants = [last, last + "s"]
    body = "(?:" + "|".join(re.escape(variant) for variant in variants) + ")"
    prefix = " ".join(words[:-1])
    if prefix:
        body = re.escape(prefix) + r"\s+" + body
    pattern = r"(?<![a-z0-9])" + body + r"(?![a-z0-9])"
    return re.search(pattern, text) is not None


def _keyword_hits(text, keywords):
    hits, seen = [], set()
    for keyword in keywords or []:
        cleaned = re.sub(r"\s+", " ", str(keyword or "").strip().lower())
        if not cleaned:
            continue
        if not _keyword_present(text, cleaned):
            continue
        key = _signal_key(cleaned)
        if key in seen:
            continue
        seen.add(key)
        hits.append(cleaned)
    return sorted(hits)


def _assess_niche(topic, text, config, bank_match=False, bank_score=0.0,
                  explicit_bank=False, primary_text=None, manual_texts=None,
                  bank_topic=None):
    """Score niche fit and explain the accept/reject decision.

    Acceptance requires at least one genuinely specific psychology concept or
    behaviour signal. Broad words (``brain``, ``memory``, ``social``, ...) never
    count as specific, whether they come from priority or positive keywords.
    Supporting context and genuine BANK matches can strengthen a specific
    concept but cannot replace it. Hard exclusions always run first, including
    for every manually supplied source title.
    """
    rules = config.get("niche_rules") or default_config()["niche_rules"]
    primary = primary_text if primary_text is not None else (text or "")
    blob = _clean_title("%s %s %s" % (topic or "", primary or "", text or "")).lower()
    primary_blob = _clean_title("%s %s" % (topic or "", primary or "")).lower()

    contextual_signal_hits = _contextual_signal_hits(primary_blob)
    priority_hits = sorted(set(_keyword_hits(blob, rules.get("priority_keywords")))
                           | set(contextual_signal_hits))
    positive_hits = _keyword_hits(blob, rules.get("positive_keywords"))
    exclude_hits = _keyword_hits(blob, rules.get("exclude_keywords"))
    primary_exclude = _keyword_hits(primary_blob, rules.get("exclude_keywords"))
    contextual_hits = _keyword_hits(
        blob, rules.get("contextual_exclude_keywords"))
    primary_contextual = _keyword_hits(
        primary_blob, rules.get("contextual_exclude_keywords"))
    negative_hits = _keyword_hits(blob, rules.get("negative_keywords"))

    broad_keys = {_signal_key(keyword)
                  for keyword in (rules.get("broad_keywords") or [])}
    specific_priority = [keyword for keyword in priority_hits
                         if _signal_key(keyword) not in broad_keys]
    specific_positive = [keyword for keyword in positive_hits
                         if _signal_key(keyword) not in broad_keys]
    broad_hits = sorted({
        keyword for keyword in priority_hits + positive_hits
        if _signal_key(keyword) in broad_keys
    })
    priority_keys = {_signal_key(keyword) for keyword in priority_hits}
    positive_keys = {_signal_key(keyword) for keyword in positive_hits}
    primary_exclude_keys = {_signal_key(keyword) for keyword in primary_exclude}
    secondary_exclude = [keyword for keyword in exclude_hits
                         if _signal_key(keyword) not in primary_exclude_keys]
    primary_contextual_keys = {_signal_key(keyword)
                               for keyword in primary_contextual}
    secondary_contextual = [keyword for keyword in contextual_hits
                            if _signal_key(keyword) not in primary_contextual_keys]

    framing = _psychology_framing(primary_blob)
    specific_evidence = specific_priority + specific_positive
    contextual_allowed = bool(
        primary_contextual and (framing or specific_evidence))
    contextual_specific = (primary_contextual
                           if primary_contextual and framing
                           and not specific_evidence else [])
    contextual_support = primary_contextual if contextual_allowed else []
    contextual_keys = {_signal_key(keyword)
                       for keyword in contextual_support}

    manual_hard, manual_contextual = [], []
    for manual_text in manual_texts or []:
        manual_blob = _clean_title(manual_text).lower()
        manual_hard.extend(_keyword_hits(
            manual_blob, rules.get("exclude_keywords")))
        manual_context = _keyword_hits(
            manual_blob, rules.get("contextual_exclude_keywords"))
        if not manual_context:
            continue
        manual_priority = sorted(
            set(_keyword_hits(manual_blob, rules.get("priority_keywords")))
            | set(_contextual_signal_hits(manual_blob)))
        manual_positive = _keyword_hits(
            manual_blob, rules.get("positive_keywords"))
        manual_specific = [
            keyword for keyword in manual_priority + manual_positive
            if _signal_key(keyword) not in broad_keys
        ]
        if not (_psychology_framing(manual_blob) or manual_specific):
            manual_contextual.extend(manual_context)

    priority_weight = _as_float(rules.get("priority_weight"), 45.0) or 0.0
    positive_weight = _as_float(rules.get("positive_weight"), 28.0) or 0.0
    negative_penalty = _as_float(rules.get("negative_penalty"), 15.0) or 0.0
    min_relevance = _as_float(rules.get("min_relevance"), 25.0) or 0.0

    score = min(len(priority_hits), 3) * priority_weight
    score += min(len(positive_hits), 3) * positive_weight
    contextual_evidence = contextual_specific or contextual_support
    score += min(len(contextual_evidence), 3) * positive_weight
    score -= min(len(negative_hits), 3) * negative_penalty
    if bank_match:
        score += _as_float(rules.get("bank_bonus"), 30.0) or 0.0
    if explicit_bank:
        score += _as_float(rules.get("explicit_bank_bonus"), 60.0) or 0.0
    score = round(_clamp(score), 1)

    signals = {
        "priority": priority_hits,
        "positive": positive_hits,
        "negative": negative_hits,
        "excluded": exclude_hits,
        "contextual_excluded": contextual_hits,
        "broad": broad_hits,
        "specific": sorted(set(specific_priority + specific_positive
                               + contextual_specific)),
        "contextual_specific": contextual_signal_hits,
        "secondary_excluded": secondary_exclude,
        "secondary_contextual": secondary_contextual,
        "manual_excluded": sorted(set(manual_hard + manual_contextual)),
    }

    genuine_bank = bool(bank_match and not explicit_bank)
    # A curated alias match (0.98) is as trustworthy as an exact phrase (1.0).
    # Order-independent containment tops out at 0.97 and partial overlap at
    # 0.90, so this threshold admits aliases without admitting fuzzy matches.
    exact_bank = bool(genuine_bank
                      and (_as_float(bank_score, 0.0) or 0.0) >= 0.98)
    # Phase 6A: one strong, specific concept is enough. Priority concepts are
    # curated psychology terms (gaslighting, maslow, love bombing, ...); broad
    # words are filtered out above and can never reach this set.
    strong_concept = bool(specific_priority)
    specific_present = bool(specific_priority or specific_positive
                            or contextual_specific or genuine_bank)
    signal_count = len(priority_keys | positive_keys | contextual_keys)
    if genuine_bank:
        signal_count += 1
    if framing:
        # A framing phrase is supporting context, not a specific concept.
        signal_count += 1
    core = specific_present and (
        signal_count >= 2 or strong_concept or explicit_bank or exact_bank)

    if manual_hard or manual_contextual:
        excluded = sorted(set(manual_hard + manual_contextual))
        reason = ("Rejected: outside the psychology niche (excluded signal in "
                  "manual candidate title: %s)." % ", ".join(excluded))
        return {"score": 0.0, "accepted": False, "reason": reason,
                "signals": signals}
    if primary_exclude:
        reason = ("Rejected: outside the psychology niche (excluded signal in "
                  "title: %s)." % ", ".join(primary_exclude))
        return {"score": 0.0, "accepted": False, "reason": reason,
                "signals": signals}
    if primary_contextual and not contextual_allowed:
        reason = ("Rejected: outside the psychology niche (contextual excluded "
                  "signal in title: %s)." % ", ".join(primary_contextual))
        return {"score": 0.0, "accepted": False, "reason": reason,
                "signals": signals}
    secondary_any = sorted(set(secondary_exclude + secondary_contextual))
    if secondary_any and not core:
        reason = ("Rejected: outside the psychology niche (excluded signal: %s)."
                  % ", ".join(secondary_any))
        return {"score": 0.0, "accepted": False, "reason": reason,
                "signals": signals}
    if not core:
        evidence = sorted(set(specific_priority + specific_positive
                              + contextual_specific))
        if evidence:
            detail = "only unsupported/weak signals: %s" % ", ".join(evidence)
        else:
            detail = "no specific psychology concept"
        reason = ("Rejected: needs one strong specific psychology concept or "
                  "two distinct supporting signals (%s)." % detail)
        return {"score": score, "accepted": False, "reason": reason,
                "signals": signals}
    if score < min_relevance:
        evidence = sorted(set(specific_priority + specific_positive
                              + contextual_specific))
        reason = ("Rejected: niche relevance %.1f/100 is below the %.1f minimum "
                  "(%s)." % (score, min_relevance, ", ".join(evidence)))
        return {"score": score, "accepted": False, "reason": reason,
                "signals": signals}

    matched = sorted(set(specific_priority + specific_positive
                         + contextual_specific))
    if not matched and genuine_bank:
        # Phase 6A: an accepted BANK match used to print an empty signal list.
        # Always name the concept that supplied the evidence.
        matched = ["BANK: %s" % (bank_topic or "curated topic")]
    if explicit_bank:
        reason = ("Accepted: explicit manual bank mapping to a curated Mindforge "
                  "topic, supported by: %s (relevance %.1f/100)."
                  % (", ".join(matched), score))
    else:
        reason = ("Accepted: psychology niche signals: %s (relevance %.1f/100)."
                  % (", ".join(matched), score))
    if secondary_any:
        reason += (" Excluded words appeared only in secondary sources: %s."
                   % ", ".join(secondary_any))
    return {"score": score, "accepted": True, "reason": reason,
            "signals": signals}


def _niche_vocab(config, bank_topics=None):
    """Niche vocabulary from the niche text + keywords only.

    Bank topics are deliberately excluded: otherwise every bank topic would
    score 100 on niche fit simply by being in the bank.
    """
    vocab = set(topic_tokens(config.get("niche") or ""))
    for keyword in config.get("niche_keywords") or []:
        vocab |= set(topic_tokens(keyword))
    return vocab


def _niche_score(topic, vocab, bank_match=False):
    tokens = set(topic_tokens(topic))
    if not tokens or not vocab:
        return 0.0
    overlap = len(tokens & vocab) / float(len(tokens))
    score = 100.0 * overlap
    if bank_match:
        score = min(100.0, score + 40.0)
    return round(_clamp(score), 1)


def _weighted_final(audience, recency, outlier, niche, repetition_penalty, weights):
    """Weighted average over available components; missing data is skipped."""
    pairs = [
        (weights.get("audience_interest", 0.0), audience),
        (weights.get("recency", 0.0), recency),
        (weights.get("outlier", 0.0), outlier),
        (weights.get("niche_relevance", 0.0), niche),
        (weights.get("repetition_penalty", 0.0),
         100.0 - repetition_penalty if repetition_penalty is not None else None),
    ]
    available = [(weight, score) for weight, score in pairs
                 if score is not None and weight > 0]
    if not available:
        return 0.0
    total_weight = sum(weight for weight, _score in available)
    if total_weight <= 0:
        return 0.0
    return round(_clamp(sum(weight * score for weight, score in available)
                        / total_weight), 1)


def _representative_title(group, config):
    """Pick the most informative title in a cluster, not just the top-view one.

    Titles with relevant psychology signals and no hard exclusions win over a
    higher-view title that is off-niche, so an unrelated word in one source
    title cannot disqualify an otherwise relevant cluster.
    """
    rules = config.get("niche_rules") or default_config()["niche_rules"]
    broad_keys = {_signal_key(keyword)
                  for keyword in (rules.get("broad_keywords") or [])}

    def strength(video):
        text = _clean_title(video.get("title")).lower()
        exclusions = _keyword_hits(text, rules.get("exclude_keywords"))
        contextual = _keyword_hits(
            text, rules.get("contextual_exclude_keywords"))
        contextual_unframed = bool(
            contextual and not _psychology_framing(text))
        priority = _keyword_hits(text, rules.get("priority_keywords"))
        positive = _keyword_hits(text, rules.get("positive_keywords"))
        specific = [keyword for keyword in priority + positive
                    if _signal_key(keyword) not in broad_keys]
        return (
            0 if (exclusions or contextual_unframed) else 1,
            len(specific),
            len(priority) + len(positive),
            video.get("views") if video.get("views") is not None else -1,
            str(video.get("published_at") or ""),
        )

    return max(group, key=strength)


def _topic_row(topic, group, config, repetition, bank_topics, vocab,
               global_max_median, now):
    weights = config["weights"]
    half_life = float(config["limits"]["recency_half_life_days"])
    views_list = [v.get("views") for v in group if v.get("views") is not None]
    median_views = _median(views_list)
    outlier_scores = [v["outlier"]["score"] for v in group
                      if isinstance(v.get("outlier"), dict)
                      and v["outlier"].get("score") is not None]
    outlier_count = sum(1 for v in group
                        if isinstance(v.get("outlier"), dict)
                        and v["outlier"].get("is_outlier"))

    audience = None
    if median_views is not None and global_max_median and global_max_median > 0:
        audience = round(_clamp(100.0 * math.log1p(max(0.0, median_views))
                                / math.log1p(global_max_median)), 1)

    published = [_parse_dt(v.get("published_at")) for v in group]
    published = [d for d in published if d is not None]
    newest = max(published) if published else None
    recency = None
    if newest is not None:
        age_days = max(0.0, (now - newest).total_seconds() / 86400.0)
        recency = round(_clamp(100.0 * (0.5 ** (age_days / half_life))), 1)

    outlier_component = round(_clamp(max(outlier_scores)), 1) if outlier_scores else None
    explicit_bank = next((v.get("bank_topic") for v in group
                          if v.get("bank_topic")), None)
    is_explicit = bool(explicit_bank and explicit_bank in (bank_topics or []))
    representative = _representative_title(group, config)
    primary_title = str(representative.get("title") or "")
    group_titles, manual_texts = [], []
    for video in group:
        title = str(video.get("title") or "").strip()
        if title and title not in group_titles:
            group_titles.append(title)
        is_manual = (video.get("source") == "manual"
                     or "manual" in (video.get("sources") or []))
        if is_manual and title and title not in manual_texts:
            manual_texts.append(title)
    rules = config.get("niche_rules") or default_config()["niche_rules"]
    broad_keywords = rules.get("broad_keywords") or []
    if is_explicit:
        bank_topic, bank_score = explicit_bank, 1.0
    else:
        bank_topic, bank_score = _match_bank_topic(
            topic, bank_topics, extra_texts=[primary_title] + group_titles,
            broad_keywords=broad_keywords)
    in_bank = bank_topic is not None
    blocked = bool(bank_topic and bank_topic in set(repetition.get("blocked_topics") or []))
    repetition_penalty = 100.0 if blocked else 0.0
    group_text = " ".join(group_titles)
    assessment = _assess_niche(topic, group_text, config,
                               bank_match=in_bank, bank_score=bank_score,
                               explicit_bank=is_explicit,
                               primary_text=primary_title,
                               manual_texts=manual_texts,
                               bank_topic=bank_topic)
    niche = assessment["score"]
    final = _weighted_final(audience, recency, outlier_component, niche,
                            repetition_penalty, weights)

    if len(views_list) >= 3:
        confidence = "high"
    elif len(views_list) >= 1:
        confidence = "medium"
    else:
        confidence = "low"

    ordered = sorted(group, key=lambda v: (
        v.get("views") if v.get("views") is not None else -1,
        str(v.get("published_at") or "")), reverse=True)
    source_titles, video_ids = [], []
    for video in ordered:
        title = str(video.get("title") or "").strip()
        if title and title not in source_titles and len(source_titles) < 3:
            source_titles.append(title)
        video_id = video.get("video_id")
        if video_id and video_id not in video_ids and len(video_ids) < 5:
            video_ids.append(video_id)

    reasons = []
    reasons.append("Aggregated from %d public video(s); %d have view counts."
                   % (len(group), len(views_list)))
    if audience is not None:
        reasons.append("Relative audience interest %.1f/100 (log-scaled view proxy)." % audience)
    if outlier_component is not None:
        best = max((v["outlier"]["ratio"] for v in group
                    if isinstance(v.get("outlier"), dict)
                    and v["outlier"].get("ratio") is not None), default=None)
        reasons.append("Best outlier score %.1f/100 at %sx the channel median."
                       % (outlier_component, best))
    if recency is not None:
        reasons.append("Recency %.1f/100; newest sampled upload %s."
                       % (recency, _iso(newest)))
    reasons.append("Niche fit %.1f/100 from configurable psychology keyword rules." % niche)
    reasons.append(assessment["reason"])
    if in_bank:
        reasons.append("Maps to bank topic '%s' (match %.2f); eligible for generation."
                       % (bank_topic, bank_score))
    else:
        reasons.append("No Mindforge bank topic matched; informational only.")
    if not assessment["accepted"]:
        reasons.append("Excluded from research recommendations by the niche filter.")
    if blocked:
        reasons.append("Repetition risk: '%s' is already marked %s; excluded from generation."
                       % (bank_topic,
                          repetition.get("statuses", {}).get(bank_topic, "used")))
    if not views_list:
        reasons.append("No public view counts were available; scores are incomplete.")

    return {
        "rank": None,
        "topic": topic,
        "bank_topic": bank_topic,
        "bank_match_score": bank_score,
        "in_bank": in_bank,
        "blocked": blocked,
        "accepted": assessment["accepted"],
        "rejection_reason": (None if assessment["accepted"]
                             else assessment["reason"]),
        "niche_signals": assessment["signals"],
        "scores": {
            "audience_interest": audience,
            "recency": recency,
            "outlier": outlier_component,
            "niche_relevance": niche,
            "repetition_penalty": repetition_penalty,
            "repetition_freedom": round(100.0 - repetition_penalty, 1),
            "final": final,
        },
        "confidence": confidence,
        "evidence": {
            "videos": len(group),
            "views_known": len(views_list),
            "outliers": outlier_count,
            "channels": len({str(v.get("channel_id") or v.get("channel") or "unknown")
                             for v in group}),
            "median_views": median_views,
            "newest_published_at": _iso(newest) if newest else None,
        },
        "source_titles": source_titles,
        "video_ids": video_ids,
        "reasons": reasons,
    }


def _dedupe_rows(rows):
    """Collapse near-duplicate topic rows while keeping their provenance."""
    kept = []
    for row in rows:
        tokens = set(topic_tokens(row["topic"]))
        duplicate = None
        for existing in kept:
            if _jaccard(tokens, set(topic_tokens(existing["topic"]))) >= 0.8:
                duplicate = existing
                break
        if duplicate is not None:
            duplicate["merged_count"] = duplicate.get("merged_count", 1) + 1
            duplicate.setdefault("merged_topics", []).append(row["topic"])
            continue
        kept.append(row)
    return kept


def rank_topics_detailed(videos, config=None, repetition=None, bank_topics=None,
                         now=None):
    """Rank topic clusters and return `(accepted, rejected)`.

    Accepted rows are safe to consider for generation; rejected rows are kept
    with a concrete `rejection_reason` so the filter is auditable.
    """
    config = config or default_config()
    repetition = repetition or load_repetition_index()
    bank_topics = bank_topics if bank_topics is not None else load_bank_topics()
    now = now or _utcnow()

    videos = [dict(v) for v in (videos or []) if isinstance(v, dict)]
    if any("outlier" not in v for v in videos):
        videos, _channels, _warnings = analyse_outliers(videos, config)

    groups = {}
    for video in videos:
        tokens = topic_tokens(video.get("title"))
        if not tokens:
            continue
        key = " ".join(tokens[:3])
        groups.setdefault(key, []).append(video)

    prepared = []
    for group in groups.values():
        best = _representative_title(group, config)
        display = extract_topic(best.get("title"))
        medians = _median([v.get("views") for v in group
                           if v.get("views") is not None])
        prepared.append((display, group, medians))
    global_max_median = max((m for _t, _g, m in prepared if m is not None), default=None)

    vocab = _niche_vocab(config, bank_topics)
    rows = []
    for display, group, _median_value in prepared:
        rows.append(_topic_row(display, group, config, repetition, bank_topics,
                               vocab, global_max_median, now))

    def sort_key(row):
        return (
            -(row["scores"]["final"] or 0.0),
            -(row["scores"]["outlier"] or 0.0),
            row["topic"].lower())
    accepted = _dedupe_rows(sorted(
        (row for row in rows if row.get("accepted")), key=sort_key))
    rejected = _dedupe_rows(sorted(
        (row for row in rows if not row.get("accepted")), key=sort_key))

    for index, row in enumerate(accepted, 1):
        row["rank"] = index
    for row in rejected:
        row["rank"] = None
    return accepted, rejected


def rank_topics(videos, config=None, repetition=None, bank_topics=None, now=None):
    """Rank accepted topic clusters with an explained, evidence-weighted score."""
    accepted, _rejected = rank_topics_detailed(
        videos, config=config, repetition=repetition,
        bank_topics=bank_topics, now=now)
    return accepted


def _video_niche_counts(videos, config, bank_topics):
    """Count individual videos that pass the same niche rules as clusters."""
    rules = config.get("niche_rules") or default_config()["niche_rules"]
    broad_keywords = rules.get("broad_keywords") or []
    relevant = irrelevant = 0
    for video in videos or []:
        explicit = video.get("bank_topic")
        is_explicit = bool(explicit and explicit in (bank_topics or []))
        title = str(video.get("title") or "")
        topic = extract_topic(title)
        if is_explicit:
            bank_topic, bank_score = explicit, 1.0
        else:
            bank_topic, bank_score = _match_bank_topic(
                topic, bank_topics, extra_texts=[title],
                broad_keywords=broad_keywords)
        is_manual = (video.get("source") == "manual"
                     or "manual" in (video.get("sources") or []))
        assessment = _assess_niche(
            topic, title, config, bank_match=bool(bank_topic),
            bank_score=bank_score, explicit_bank=is_explicit, primary_text=title,
            manual_texts=[title] if is_manual and title else None,
            bank_topic=bank_topic)
        if assessment["accepted"]:
            relevant += 1
        else:
            irrelevant += 1
    return relevant, irrelevant


def rank_bank_fallback(bank_topics, config=None, repetition=None, now=None):
    """Offline recommendations from unused Mindforge bank topics only.

    No view numbers are invented: audience/outlier/recency stay null and every
    row is clearly labelled `offline_bank_fallback` with low confidence.
    """
    config = config or default_config()
    repetition = repetition or load_repetition_index()
    bank_topics = bank_topics if bank_topics is not None else load_bank_topics()
    blocked = set(repetition.get("blocked_topics") or [])
    vocab = _niche_vocab(config, bank_topics)
    weights = config["weights"]
    rows = []

    for bank_topic in bank_topics:
        if bank_topic in blocked:
            continue
        niche = _niche_score(bank_topic, vocab, bank_match=True)
        final = _weighted_final(None, None, None, niche, 0.0, weights)
        rows.append({
            "rank": None,
            "topic": bank_topic,
            "bank_topic": bank_topic,
            "bank_match_score": 1.0,
            "in_bank": True,
            "blocked": False,
            "accepted": True,
            "rejection_reason": None,
            "niche_signals": {
                "priority": [], "positive": [], "negative": [], "excluded": [],
                "contextual_excluded": [], "broad": [], "specific": [],
                "secondary_excluded": [], "secondary_contextual": [],
                "manual_excluded": [],
            },
            "scores": {
                "audience_interest": None,
                "recency": None,
                "outlier": None,
                "niche_relevance": niche,
                "repetition_penalty": 0.0,
                "repetition_freedom": 100.0,
                "final": final,
            },
            "confidence": "low",
            "evidence": {
                "videos": 0, "views_known": 0, "outliers": 0, "channels": 0,
                "median_views": None, "newest_published_at": None,
            },
            "source_titles": [],
            "video_ids": [],
            "reasons": [
                "Offline fallback: no public video data was available.",
                "Ranked from unused Mindforge bank topics by niche fit and repetition only.",
                "No view statistics were available; this is a low-confidence suggestion.",
            ],
            "source": "offline_bank_fallback",
        })

    rows.sort(key=lambda row: (-(row["scores"]["final"] or 0.0), row["topic"].lower()))
    for index, row in enumerate(rows, 1):
        row["rank"] = index
    return rows


# ---------------------------------------------------------------------------
# Report orchestration
# ---------------------------------------------------------------------------
def _history_summary(report):
    return {
        "generated_at": report.get("generated_at"),
        "mode": report.get("mode"),
        "data_quality": report.get("data_quality"),
        "videos_total": (report.get("stats") or {}).get("videos_total", 0),
        "views_available": (report.get("stats") or {}).get("videos_with_views", 0),
        "videos_relevant": (report.get("stats") or {}).get("videos_relevant", 0),
        "videos_irrelevant": (report.get("stats") or {}).get("videos_irrelevant", 0),
        "topics_rejected": (report.get("stats") or {}).get("topics_rejected", 0),
        "outliers": (report.get("stats") or {}).get("outliers", 0),
        "channels": (report.get("stats") or {}).get("channels", 0),
        "top_topics": [
            {
                "topic": topic.get("topic"),
                "bank_topic": topic.get("bank_topic"),
                "in_bank": topic.get("in_bank"),
                "final": (topic.get("scores") or {}).get("final"),
            }
            for topic in (report.get("topics") or [])[:5]
        ],
        "warnings": len(report.get("warnings") or []),
    }


def save_report(report, latest_path, history_path, config):
    """Write latest.json + append to research_history.json, atomically."""
    _backup_if_corrupt(latest_path)
    _atomic_write_json(latest_path, report)

    data, reason = _read_json_file(history_path)
    if data is None:
        if reason not in (None, "missing"):
            _backup_if_corrupt(history_path)
        data = {
            "version": 1,
            "channel": report.get("channel"),
            "notes": ["Append-only log of research runs. Safe to delete."],
            "runs": [],
        }
    if not isinstance(data.get("runs"), list):
        data["runs"] = []
    data["runs"].append(_history_summary(report))
    limit = max(1, _as_int(config["limits"].get("history_limit"), 90))
    data["runs"] = data["runs"][-limit:]
    data["version"] = _as_int(data.get("version"), 1) or 1
    data["channel"] = data.get("channel") or report.get("channel")
    data["updated_at"] = report.get("generated_at")
    _atomic_write_json(history_path, data)
    return Path(latest_path), Path(history_path)


def run_research(offline=False, config_path=None, outdir=None, history_path=None,
                 manual_path=None, date_str=None, persist=True, http_get=None,
                 http_get_json=None, content_map_path=None, state_path=None,
                 now=None, env=None):
    """Run the whole research pipeline. Never raises for data/network issues.

    Returns the report dict. When `persist` is true it writes
    `<outdir>/latest.json` and appends to the research history file.
    """
    config = load_config(config_path)
    now = now or _utcnow()
    env = env if env is not None else os.environ
    api_key = str(env.get("YOUTUBE_DATA_API_KEY") or "").strip()
    warnings, notes, videos = [], [], []

    competitors = list(config.get("competitors") or [])
    timeout = config["limits"]["timeout_seconds"]

    # --- manual / offline candidates ---------------------------------------
    manual = []
    manual_summary = {"ok": True, "used": False, "count": 0,
                      "warnings": [], "note": ""}
    if config["sources"].get("manual"):
        manual, manual_warnings = load_manual_candidates(manual_path, config)
        videos.extend(manual)
        warnings.extend(manual_warnings)
        manual_summary.update({
            "used": bool(manual),
            "count": len(manual),
            "warnings": manual_warnings[:20],
        })
    else:
        manual_summary["note"] = "Manual candidates disabled in config."

    # --- free RSS ----------------------------------------------------------
    rss_summary = {
        "ok": True, "used": False, "channels_configured": len(competitors),
        "channels_ok": 0, "channels_failed": 0, "errors": [], "note": "",
    }
    if not config["sources"].get("rss"):
        rss_summary["note"] = "RSS disabled in config."
    elif offline:
        rss_summary["note"] = "Offline mode: RSS was not requested."
    elif not competitors:
        rss_summary["note"] = (
            "No competitors configured. Add public channel_id values to "
            "content/research_config.json.")
    else:
        for channel in competitors:
            channel_videos, error = fetch_rss(channel, config, http_get=http_get)
            if error:
                rss_summary["channels_failed"] += 1
                rss_summary["errors"].append("%s: %s" % (channel["channel_id"], error))
                warnings.append("RSS failed for %s (%s)." % (channel["channel_id"], error))
            else:
                rss_summary["channels_ok"] += 1
                if channel_videos:
                    rss_summary["used"] = True
                    videos.extend(channel_videos)
        rss_summary["ok"] = rss_summary["channels_failed"] == 0

    # --- optional Data API -------------------------------------------------
    api_summary = {
        "ok": True, "used": False, "reason": None, "channels_ok": 0,
        "channels_failed": 0, "discovery_used": False, "queries_used": 0,
        "errors": [], "note": "",
        "quota_note": "playlistItems/videos = 1 unit per call; search = 100 units per query.",
    }
    if not config["sources"].get("youtube_api") or not config["request"].get("api_enabled"):
        api_summary["reason"] = "disabled"
        api_summary["note"] = "YouTube Data API disabled in config."
    elif offline:
        api_summary["reason"] = "offline"
        api_summary["note"] = "Offline mode: API was not requested."
    elif not api_key:
        api_summary["reason"] = "no_api_key"
        api_summary["note"] = (
            "YOUTUBE_DATA_API_KEY is not set. Free RSS + manual candidates are "
            "used instead; this is optional.")
    else:
        for channel in competitors:
            channel_videos, error = fetch_api_channel(
                channel, config, api_key=api_key, http_get_json=http_get_json)
            if error:
                api_summary["channels_failed"] += 1
                api_summary["errors"].append("%s: %s" % (channel["channel_id"], error))
                warnings.append("API failed for %s (%s)." % (channel["channel_id"], error))
            else:
                api_summary["channels_ok"] += 1
            # A partial malformed response can still yield usable videos; keep
            # them even though the channel is counted as failed/warned above.
            if channel_videos:
                api_summary["used"] = True
                videos.extend(channel_videos)
        if config["discovery"].get("enabled"):
            found, errors, queries_used = discover_via_api(
                config, api_key=api_key, http_get_json=http_get_json)
            api_summary["queries_used"] = queries_used
            api_summary["discovery_used"] = queries_used > 0
            if found:
                api_summary["used"] = True
                videos.extend(found)
            if errors:
                api_summary["errors"].extend(errors)
                warnings.extend("Discovery: %s" % item for item in errors)
        elif not competitors:
            api_summary["note"] = (
                "API key present, but no competitors are configured and "
                "keyword discovery is disabled.")
        api_summary["ok"] = (api_summary["channels_failed"] == 0
                             and not api_summary["errors"])

    # --- analysis ----------------------------------------------------------
    videos = dedupe_videos(videos)
    videos, channels, outlier_warnings = analyse_outliers(videos, config)
    warnings.extend(outlier_warnings)

    outliers = [video for video in videos
                if isinstance(video.get("outlier"), dict)
                and video["outlier"].get("is_outlier")]
    outliers.sort(key=lambda video: (
        video["outlier"].get("score") or 0.0,
        video.get("views") or 0), reverse=True)

    hooks = analyse_hooks(videos, config)
    repetition = load_repetition_index(content_map_path, state_path)
    bank_topics = load_bank_topics()

    topics, rejected_topics = rank_topics_detailed(
        videos, config, repetition, bank_topics, now)
    if not videos:
        fallback = rank_bank_fallback(bank_topics, config, repetition, now)
        if fallback:
            topics = fallback
            rejected_topics = []
            notes.append(
                "No usable public video data; recommendations fall back to "
                "unused Mindforge bank topics with null statistics.")
    elif not topics:
        notes.append(
            "Videos were found but none passed the psychology niche filter. "
            "No research recommendation is available, so Phase 1 selection "
            "will be used.")
    videos_relevant, videos_irrelevant = _video_niche_counts(
        videos, config, bank_topics)

    max_topics = config["limits"]["max_recommendations"]
    topics_total = len(topics)
    rejected_total = len(rejected_topics)
    # Recommendations are selected from the full ranked list, then capped
    # independently. They must not disappear merely because a non-bank topic
    # occupies one of the capped `topics` slots.
    recommendations = [
        topic for topic in topics
        if topic.get("in_bank") is True and not topic.get("blocked")
        and topic.get("accepted") is True
    ][:max_topics]
    topics = topics[:max_topics]
    rejected_topics = rejected_topics[:max_topics]

    views_available = sum(1 for video in videos if video.get("views") is not None)
    if views_available >= 10 and outliers:
        data_quality = "high"
    elif views_available >= 3:
        data_quality = "medium"
    elif videos:
        data_quality = "low"
    else:
        data_quality = "none"

    network_used = bool(rss_summary["used"] or api_summary["used"])
    if offline:
        mode = "offline"
    elif network_used:
        mode = "online"
    elif manual:
        mode = "manual"
    else:
        mode = "offline"

    if not competitors:
        notes.append(
            "No competitor channels configured. Add public channel IDs to "
            "content/research_config.json or add manual candidates.")
    if not api_key:
        notes.append(
            "No YOUTUBE_DATA_API_KEY: durations and keyword discovery are "
            "unavailable. View counts from RSS are still real public data.")
    notes.extend([
        "Outlier score = 100 * log(views / channel median) / log(cap), "
        "clamped 0-100; a 3x video scores about 61, a 6x video scores 100.",
        "RSS exposes views but not duration, so Shorts status is unknown "
        "unless the optional API supplied duration.",
        "Niche filter: hard-excluded gaming/celebrity-name formats, narrowly "
        "framed contextual exclusions (gossip/celebrity/prank), soft-penalised "
        "entertainment words, and a requirement for at least one genuinely "
        "specific psychology concept. Broad words such as 'brain', 'memory' or "
        "even two broad words together are never enough. Rejections and signals "
        "are in rejected_topics.",
        "Only topics with in_bank=true, no repetition block and accepted=true "
        "may influence Phase 1 generation; everything else is informational. "
        "All lists are capped by limits.max_recommendations.",
        "Estimates are labelled. Missing statistics stay null and are never guessed.",
    ])

    max_videos = config["limits"]["max_videos"]
    report = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _iso(now),
        "run_for_date": date_str or _iso(now)[:10],
        "channel": config.get("channel"),
        "niche": config.get("niche"),
        "mode": mode,
        "data_quality": data_quality,
        "estimate_notice": (
            "All view-derived numbers are estimates calculated from public "
            "data available at run time. Missing statistics are null, never "
            "invented. A title alone is never treated as proof of virality."),
        "config": {
            "thresholds": config["thresholds"],
            "weights": config["weights"],
            "limits": {
                "last_n": config["limits"]["last_n"],
                "min_samples_for_outlier": config["limits"]["min_samples_for_outlier"],
                "max_recommendations": config["limits"]["max_recommendations"],
                "recency_half_life_days": config["limits"]["recency_half_life_days"],
                "outlier_score_cap": config["limits"]["outlier_score_cap"],
            },
            "niche_keywords": config["niche_keywords"],
            "niche_rules": config["niche_rules"],
            "competitors_configured": len(competitors),
            "discovery_enabled": bool(config["discovery"].get("enabled")),
            "api_key_present": bool(api_key),
        },
        "sources": {
            "rss": rss_summary,
            "youtube_api": api_summary,
            "manual": manual_summary,
        },
        "stats": {
            "videos_total": len(videos),
            "videos_with_views": views_available,
            "videos_with_duration": sum(1 for video in videos
                                        if video.get("duration_seconds") is not None),
            "videos_truncated": max(0, len(videos) - max_videos),
            "channels": len(channels),
            "outliers": len(outliers),
            "videos_relevant": videos_relevant,
            "videos_irrelevant": videos_irrelevant,
            "topics": len(topics),
            "topics_total": topics_total,
            "topics_rejected": len(rejected_topics),
            "topics_rejected_total": rejected_total,
            "recommendations": len(recommendations),
            "manual_candidates": len(manual),
        },
        "channels": channels,
        "videos": videos[:max_videos],
        "outliers": outliers[:50],
        "hooks": hooks,
        "topics": topics,
        "rejected_topics": rejected_topics,
        "recommendations": recommendations,
        "warnings": warnings[:50],
        "notes": notes,
    }

    if persist:
        latest_path = Path(outdir or RESEARCH_DIR) / "latest.json"
        history_target = Path(history_path or RESEARCH_HISTORY_FILE)
        try:
            saved_latest, saved_history = save_report(
                report, latest_path, history_target, config)
            report["output"] = {
                "latest": str(saved_latest),
                "history": str(saved_history),
            }
        except OSError as exc:
            message = "Could not persist research output (%s)." % exc
            warnings.append(message)
            report["warnings"] = warnings[:50]
            print("[warn] %s" % message, file=sys.stderr)
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Mindforge viral research engine (free RSS + optional API).")
    parser.add_argument("--offline", action="store_true",
                        help="do not touch the network")
    parser.add_argument("--config", help="path to research_config.json")
    parser.add_argument("--outdir", help="directory for latest.json")
    parser.add_argument("--history", help="path to research_history.json")
    parser.add_argument("--manual", help="path to manual_candidates.json")
    parser.add_argument("--date", help="label this run with a date (YYYY-MM-DD)")
    parser.add_argument("--no-persist", action="store_true",
                        help="build the report without writing files")
    parser.add_argument("--json", action="store_true",
                        help="print the full report as JSON")
    args = parser.parse_args(argv)

    outdir = Path(args.outdir) if args.outdir else RESEARCH_DIR
    history_path = args.history
    if not history_path:
        history_path = (outdir / "research_history.json"
                        if args.outdir else RESEARCH_HISTORY_FILE)

    report = run_research(
        offline=args.offline,
        config_path=args.config,
        outdir=outdir,
        history_path=history_path,
        manual_path=args.manual,
        date_str=args.date,
        persist=not args.no_persist,
    )

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    stats = report.get("stats") or {}
    print("[ok] research (%s, quality=%s): %d videos, %d outliers, %d topics"
          % (report.get("mode"), report.get("data_quality"),
             stats.get("videos_total", 0), stats.get("outliers", 0),
             stats.get("topics", 0)))
    if report.get("output"):
        print("     -> %s" % report["output"]["latest"])
        print("     -> %s" % report["output"]["history"])
    for topic in (report.get("recommendations") or [])[:3]:
        print("     #%d %s (final %.1f, confidence %s)"
              % (topic.get("rank") or 0, topic.get("topic"),
                 (topic.get("scores") or {}).get("final") or 0.0,
                 topic.get("confidence")))
    if not report.get("recommendations"):
        print("     (no in-bank recommendations; Phase 1 fallback will be used)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
