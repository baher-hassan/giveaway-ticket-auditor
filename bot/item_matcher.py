"""Shared Adopt Me shorthand aliases, multi-query generation, and fuzzy Elvebredd candidate scoring."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Curated unambiguous Adopt Me community shorthand -> exact Elvebredd catalog names.
# Intentionally omits genuinely ambiguous words ("bat", "dragon", "stand", "bear", "fox")
# so context-dependent shorthand flows through Tier 2 Gemini disambiguation instead.
CURATED_ITEM_ALIASES: dict[str, str] = {
    # Potions
    "ride pot": "Ride A Pet Potion Forever",
    "ride potion": "Ride A Pet Potion Forever",
    "r pot": "Ride A Pet Potion Forever",
    "r potion": "Ride A Pet Potion Forever",
    "rp": "Ride A Pet Potion Forever",
    "ride-a-pet-potion": "Ride A Pet Potion Forever",
    "ride a pet potion": "Ride A Pet Potion Forever",
    "fly pot": "Fly A Pet Potion Forever",
    "fly potion": "Fly A Pet Potion Forever",
    "f pot": "Fly A Pet Potion Forever",
    "f potion": "Fly A Pet Potion Forever",
    "fp": "Fly A Pet Potion Forever",
    "fly-a-pet-potion": "Fly A Pet Potion Forever",
    "fly a pet potion": "Fly A Pet Potion Forever",
    "age pot": "Age-Up Potion",
    "age up pot": "Age-Up Potion",
    "age up potion": "Age-Up Potion",
    # High-volume pet abbreviations
    "ssbd": "Strawberry Shortcake Bat Dragon",
    "ccbd": "Chocolate Chip Bat Dragon",
    "fbd": "Fairy Bat Dragon",
    "kanga": "Kangaroo",
    "uni": "Unicorn",
    "evil uni": "Evil Unicorn",
    "frost uni": "Frost Unicorn",
    "balloon uni": "Balloon Unicorn",
    "arctic rein": "Arctic Reindeer",
    "arctic reindeer": "Arctic Reindeer",
    "dalm": "Dalmatian",
    "hedgie": "Hedgehog",
    "flam": "Flamingo",
    "croc": "Crocodile",
    "ele": "Elephant",
    "pep penguin": "Peppermint Penguin",
    "peppermint": "Peppermint Penguin",
    "blazing": "Blazing Lion",
    "king monkey": "Monkey King",
    "shadow": "Shadow Dragon",
    "frost": "Frost Dragon",
    "bat drag": "Bat Dragon",
    "albino": "Albino Monkey",
    "turk": "Turkey",
    "turt": "Turtle",
    # Common non-pet item wordings
    "classic trading stand": "Classic Trade Stand",
    "trading stand": "Classic Trade Stand",
    "trade stand": "Classic Trade Stand",
    "lemonade stand": "Lemonade Stand",
    "hotdog stand": "Hotdog Stand",
    "hot dog stand": "Hotdog Stand",
    "magic door": "Magic House Door",
}

_NON_PET_KEYWORDS: frozenset[str] = frozenset(
    {
        "stand",
        "potion",
        "pot",
        "egg",
        "car",
        "vehicle",
        "stroller",
        "toy",
        "wear",
        "hat",
        "wings",
        "door",
        "sticker",
        "box",
        "chest",
        "food",
        "grappler",
        "balloon",
        "plush",
        "leash",
        "rattle",
        "propeller",
        "scooter",
        "skateboard",
        "snowboard",
        "hoverboard",
        "bike",
        "bicycle",
        "motorcycle",
        "train",
        "plane",
        "helicopter",
        "boat",
        "carriage",
        "sleigh",
        "cape",
        "glasses",
        "crown",
        "collar",
        "shoes",
        "boots",
        "backpack",
        "bag",
        "bow",
        "scarf",
        "necklace",
        "certificate",
        "pass",
    }
)

_STOPWORDS: frozenset[str] = frozenset(
    {"a", "an", "the", "of", "for", "and", "in", "on", "to", "with", "pet", "adopt", "me", "x"}
)

_STEM_REPLACEMENTS: dict[str, str] = {
    "trading": "trade",
    "flying": "fly",
    "riding": "ride",
    "dancing": "dance",
    "glowing": "glow",
    "golden": "gold",
    "flaming": "flame",
    "blazing": "blaze",
    "sparkling": "sparkle",
    "frosted": "frost",
    "iced": "ice",
    "christmas": "xmas",
    "halloween": "spooky",
    "potions": "potion",
    "stands": "stand",
    "eggs": "egg",
    "boxes": "box",
    "wings": "wing",
    "dragons": "dragon",
    "unicorns": "unicorn",
    "monkeys": "monkey",
    "penguins": "penguin",
    "bears": "bear",
    "foxes": "fox",
    "cats": "cat",
    "dogs": "dog",
    "bats": "bat",
    "cows": "cow",
    "turtles": "turtle",
    "kangaroos": "kangaroo",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_LEADING_QTY_RE = re.compile(r"^\s*\d+\s*x\s+", re.IGNORECASE)


def normalize_compact(text: str) -> str:
    """Lowercase alphanumeric-only normalization."""
    return "".join(_TOKEN_RE.findall((text or "").lower()))


def normalize_slug(text: str) -> str:
    """Lowercase space-collapsed normalization suitable for alias lookup keys."""
    cleaned = _LEADING_QTY_RE.sub("", (text or "").strip())
    tokens = _TOKEN_RE.findall(cleaned.lower())
    return " ".join(tokens)


def stem_token(token: str) -> str:
    """Apply lightweight deterministic stemming for Adopt Me item words."""
    t = token.lower().strip()
    if not t:
        return ""
    if t in _STEM_REPLACEMENTS:
        return _STEM_REPLACEMENTS[t]
    if len(t) > 5 and t.endswith("ing"):
        return t[:-3]
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 4 and t.endswith("es") and not t.endswith(("ses", "xes", "zes")):
        return t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def tokenize(text: str) -> list[str]:
    cleaned = _LEADING_QTY_RE.sub("", (text or "").strip())
    return _TOKEN_RE.findall(cleaned.lower())


def tokenize_stemmed(text: str) -> list[str]:
    return [stem_token(t) for t in tokenize(text) if t]


def resolve_curated_alias(item_name: str) -> str | None:
    """Return canonical Elvebredd name if `item_name` matches a curated shorthand alias."""
    raw_lower = _LEADING_QTY_RE.sub("", (item_name or "").strip()).lower()
    if raw_lower in CURATED_ITEM_ALIASES:
        return CURATED_ITEM_ALIASES[raw_lower]
    slug = normalize_slug(item_name)
    if slug in CURATED_ITEM_ALIASES:
        return CURATED_ITEM_ALIASES[slug]
    return None


def generate_search_queries(
    item_name: str,
    *,
    search_hints: list[str] | None = None,
    exact_target: str | None = None,
    max_queries: int = 6,
) -> list[str]:
    """Generate a prioritized, deduplicated list of Elvebredd search box queries (max 6)."""
    effective_exact = (exact_target or "").strip()
    source_name = effective_exact or item_name

    queries: list[str] = []
    seen: set[str] = set()

    def _push(q: str) -> None:
        cleaned = re.sub(r"\s+", " ", _LEADING_QTY_RE.sub("", (q or "").strip())).strip()
        if not cleaned or len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            queries.append(cleaned)

    # 1. Curated alias (if any) & target/raw name
    if not effective_exact:
        alias = resolve_curated_alias(source_name)
        if alias:
            _push(alias)
    _push(source_name)

    # 2. Pass-1 Gemini search hints (only for non-exact searches)
    if not effective_exact:
        for hint in search_hints or []:
            if isinstance(hint, str):
                _push(hint)

    # 3. Stemmed full phrase (e.g. "classic trading stand" -> "classic trade stand")
    raw_tokens = tokenize(source_name)
    stemmed_tokens = [stem_token(t) for t in raw_tokens]
    if stemmed_tokens:
        _push(" ".join(stemmed_tokens))

    # 4. Two-word sub-phrases for 3+ word queries (last two, first+last, first two)
    content_stemmed = [t for t in stemmed_tokens if t and t not in _STOPWORDS]
    if len(content_stemmed) >= 3:
        _push(f"{content_stemmed[-2]} {content_stemmed[-1]}")
        _push(f"{content_stemmed[0]} {content_stemmed[-1]}")
        _push(f"{content_stemmed[0]} {content_stemmed[1]}")

    # 5. Distinctive individual tokens (longest first, >= 4 chars)
    distinctive = sorted(
        {t for t in content_stemmed if len(t) >= 4},
        key=lambda tok: (-len(tok), content_stemmed.index(tok)),
    )
    for tok in distinctive:
        _push(tok)

    return queries[: max(1, int(max_queries))]


def generate_fallback_prefix_queries(
    item_name: str,
    *,
    already_tried: set[str] | None = None,
    max_queries: int = 4,
) -> list[str]:
    """Generate prefix/suffix probes for typo'd words when normal search finds no plausible items."""
    raw_tokens = tokenize(item_name)
    content = [t for t in raw_tokens if t and t not in _STOPWORDS and len(t) >= 4]
    if not content:
        return []

    top_tokens = sorted(
        dict.fromkeys(content),
        key=lambda tok: (-len(tok), content.index(tok)),
    )[:2]

    seen: set[str] = {q.strip().lower() for q in (already_tried or set()) if q and q.strip()}
    probes: list[str] = []

    def _push(q: str) -> None:
        cleaned = q.strip().lower()
        if len(cleaned) < 3 or cleaned in seen:
            return
        seen.add(cleaned)
        probes.append(cleaned)

    for tok in top_tokens:
        if len(tok) >= 5:
            _push(tok[:4])
        if len(tok) >= 4:
            _push(tok[:3])
        if len(tok) >= 6:
            _push(tok[-4:])

    return probes[: max(1, int(max_queries))]


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _char_similarity(a: str, b: str) -> float:
    na = normalize_compact(a)
    nb = normalize_compact(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    max_len = max(len(na), len(nb))
    return max(0.0, 1.0 - (_levenshtein(na, nb) / float(max_len)))


def _token_similarity(query: str, candidate: str) -> float:
    q_toks = [t for t in tokenize_stemmed(query) if t not in _STOPWORDS]
    c_toks = [t for t in tokenize_stemmed(candidate) if t not in _STOPWORDS]
    if not q_toks or not c_toks:
        return _char_similarity(query, candidate)

    # Soft token matching (exact stem = 1.0, prefix/edit similarity >= 0.72 counts proportionally)
    matched_q = 0.0
    used_c: set[int] = set()
    for qt in q_toks:
        best_sim = 0.0
        best_idx = -1
        for idx, ct in enumerate(c_toks):
            if idx in used_c:
                continue
            if qt == ct:
                sim = 1.0
            elif (len(qt) >= 4 and ct.startswith(qt)) or (len(ct) >= 4 and qt.startswith(ct)):
                sim = min(len(qt), len(ct)) / float(max(len(qt), len(ct)))
                sim = max(sim, 0.85)
            else:
                sim = _char_similarity(qt, ct)
            if sim > best_sim:
                best_sim = sim
                best_idx = idx
        if best_idx >= 0:
            ct_best = c_toks[best_idx]
            min_len = min(len(qt), len(ct_best))
            min_sim = 0.68 if (min_len >= 6 and qt[0] == ct_best[0]) else 0.72
            if best_sim >= min_sim:
                matched_q += best_sim
                used_c.add(best_idx)

    precision = matched_q / float(len(c_toks))
    recall = matched_q / float(len(q_toks))
    if precision + recall == 0:
        return 0.0
    return (2.0 * precision * recall) / (precision + recall)


def _query_prefers_pets(query: str) -> bool:
    raw_toks = set(tokenize(query)) | set(tokenize_stemmed(query))
    return not bool(raw_toks & _NON_PET_KEYWORDS)


def score_single_candidate(
    query: str,
    candidate_name: str,
    *,
    data_type: str = "",
    search_hints: list[str] | None = None,
) -> float:
    """Compute a similarity score in [0.0, 1.0] between a requested item and an Elvebredd tile."""
    references = [query, *(h for h in (search_hints or []) if isinstance(h, str) and h.strip())]
    alias = resolve_curated_alias(query)
    if alias:
        references.insert(0, alias)

    cand_lower = candidate_name.strip().lower()
    cand_compact = normalize_compact(candidate_name)
    cand_stemmed = " ".join(tokenize_stemmed(candidate_name))

    best = 0.0
    for ref in references:
        ref_clean = _LEADING_QTY_RE.sub("", ref.strip())
        if not ref_clean:
            continue
        if cand_lower == ref_clean.lower() or (cand_compact and cand_compact == normalize_compact(ref_clean)):
            best = 1.0
            break
        ref_stemmed = " ".join(tokenize_stemmed(ref_clean))
        if ref_stemmed and ref_stemmed == cand_stemmed:
            best = max(best, 0.96)
            continue

        tok_sim = _token_similarity(ref_clean, candidate_name)
        char_sim = _char_similarity(ref_clean, candidate_name)
        combined = (0.68 * tok_sim) + (0.32 * char_sim)

        # Acronym / initialism check (e.g. "ssbd" -> "Strawberry Shortcake Bat Dragon")
        ref_compact = normalize_compact(ref_clean)
        initials = "".join(t[0] for t in tokenize(candidate_name) if t)
        if len(ref_compact) >= 3 and ref_compact == initials:
            combined = max(combined, 0.92)

        best = max(best, combined)

    if data_type.strip().lower() == "pets" and _query_prefers_pets(query) and 0.40 <= best < 0.99:
        best = min(0.99, best + 0.02)

    return round(min(1.0, max(0.0, best)), 4)


@dataclass
class CandidateMatch:
    name: str
    data_type: str
    score: float
    query_used: str = ""


@dataclass
class MatchDecision:
    mode: str  # "exact" | "high_fuzzy" | "ambiguous" | "no_match"
    winner: CandidateMatch | None
    candidates: list[CandidateMatch]


def evaluate_candidates(
    query: str,
    raw_candidates: list[dict[str, Any]],
    *,
    search_hints: list[str] | None = None,
    exact_target: str | None = None,
    top_k: int = 12,
) -> MatchDecision:
    """Rank candidate tiles from Elvebredd and decide exact, high-fuzzy, ambiguous, or no-match."""
    # Deduplicate by normalized alt name, keeping best-scored entry
    deduped: dict[str, CandidateMatch] = {}
    prefer_pets = _query_prefers_pets(exact_target or query)

    for entry in raw_candidates:
        name = str(entry.get("name") or entry.get("alt") or "").strip()
        if not name:
            continue
        dtype = str(entry.get("data_type") or entry.get("dataType") or entry.get("type") or "").strip().lower()
        q_used = str(entry.get("query_used") or entry.get("queryUsed") or "")
        if exact_target and exact_target.strip():
            score = score_single_candidate(exact_target, name, data_type=dtype)
        else:
            score = score_single_candidate(query, name, data_type=dtype, search_hints=search_hints)
        key = f"{name.lower()}|{dtype}"
        prev = deduped.get(key)
        if prev is None or score > prev.score:
            deduped[key] = CandidateMatch(name=name, data_type=dtype, score=score, query_used=q_used)

    ranked = sorted(
        deduped.values(),
        key=lambda c: (
            -c.score,
            0 if (prefer_pets and c.data_type == "pets") else 1,
            len(c.name),
            c.name.lower(),
        ),
    )
    if not ranked:
        return MatchDecision(mode="no_match", winner=None, candidates=[])

    top = ranked[0]
    second_score = ranked[1].score if len(ranked) > 1 else 0.0
    margin = round(top.score - second_score, 4)

    # Exact match (or exact match to one of the explicit hints / exact_target)
    if top.score >= 0.999:
        return MatchDecision(mode="exact", winner=top, candidates=ranked[:top_k])

    if exact_target and exact_target.strip():
        return MatchDecision(mode="no_match", winner=None, candidates=ranked[:top_k])

    # High-confidence unambiguous fuzzy match (e.g. "Classic Trading Stand" -> "Classic Trade Stand")
    q_tokens = [t for t in tokenize(exact_target or query) if t not in _STOPWORDS]
    is_specific_query = len(q_tokens) >= 2 or (len(q_tokens) == 1 and len(q_tokens[0]) >= 6)
    if is_specific_query and top.score >= 0.86 and (len(ranked) == 1 or margin >= 0.12):
        return MatchDecision(mode="high_fuzzy", winner=top, candidates=ranked[:top_k])

    # Ambiguous / medium-confidence: hand top candidates to Layer 2 Gemini disambiguation
    plausible = [c for c in ranked if c.score >= 0.42][:top_k]
    if not plausible and len(ranked) > 0:
        # Short slang / partial word may have lower string score against full multi-word name
        plausible = ranked[:top_k]
    if plausible:
        return MatchDecision(mode="ambiguous", winner=None, candidates=plausible)

    return MatchDecision(mode="no_match", winner=None, candidates=[])


def is_safe_to_learn_alias(
    raw_name: str,
    matched_name: str,
    *,
    match_mode: str = "",
    is_generic_shorthand: bool = False,
) -> bool:
    """Return True only when `raw_name -> matched_name` is unambiguous enough to reuse globally."""
    if is_generic_shorthand:
        return False
    raw_slug = normalize_slug(raw_name)
    matched_slug = normalize_slug(matched_name)
    if not raw_slug or not matched_slug or raw_slug == matched_slug:
        return False
    if raw_slug in CURATED_ITEM_ALIASES:
        return False

    q_tokens = [t for t in tokenize(raw_name) if t not in _STOPWORDS]
    if not q_tokens:
        return False

    # Never globally alias a single generic word that is merely a substring of many items
    if len(q_tokens) == 1:
        tok = q_tokens[0]
        if len(tok) < 6:
            return False
        # Require high character similarity (typo of a single-word item like "kangaro" -> "kangaroo")
        if _char_similarity(raw_name, matched_name) < 0.80:
            return False
        return True

    # Multi-word input: require strong similarity or high-confidence fuzzy/hint/gemini match
    if match_mode in {"high_fuzzy", "hint", "exact_alias", "gemini_high"}:
        return score_single_candidate(raw_name, matched_name) >= 0.65
    return False
