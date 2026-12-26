"""Semantic cache. A hit needs BOTH embedding similarity >= threshold AND the lexical guard to agree.

Embeddings alone are unsafe: "cancel AFTER the food is prepared" vs "BEFORE" scores 0.98, higher than
most genuine paraphrases (measured in tests/cache_pairs.json). So `same_question` also requires the words
that carry meaning to be the same.

That rule doubles as the index: entries store a hash of their sorted content words, so a lookup reads only
the few entries that could pass, and computes an embedding only when there is one. Most misses cost a single
indexed query, however large the cache grows.
"""

import hashlib
import json
import re
import unicodedata

import numpy as np

from ..common.embeddings import embed

_BYPASS = re.compile(
    r"\b(today|tonight|tomorrow|yesterday|now|current(ly)?|latest|recent(ly)?|live|weather|this (week|month|year)|"
    r"random(ly)?|another|surprise me|news)\b|आज|कल|अभी",
    re.I,
)
_PERSONAL = re.compile(r"\b(i|me|my|mine|we|our)\b", re.I)
_TOKEN = re.compile(r"\d+(?:[.,:]\d+)*|[^\W\d_]+|[+*/=<>^%$€₹|&{}]|(?<=[\d\s])-(?=[\d\s])")
_RELATION = {"to", "from", "than", "before", "after", "vs", "versus", "over", "under", "by", "into", "between"}

# Words that never change what is being asked. Deliberately absent: negations, before/after, numbers, and the
# question words who/when/where/why ("when was X born" is not "where was X born").
_FILLER = set(
    "a an the of for in on at to from than by into with and or is are was were be been do does did can could would should will "
    "shall may i me my we our you your it its this that these those what whats which how s re ll m tell explain describe give "
    "show please kindly hey hi hello about want need know like get take there have has some any actually just exactly "
    "different_ city means mean definition define let help im id "
    "step steps process procedure way ways possible possibly quickly detail details information question wondering".split()
)
_SYNONYM = {
    "reach": "contact", "summary": "summarise", "summarize": "summarise", "modify": "change", "update": "change", "edit": "change",
    "purchase": "buy", "begin": "start", "large": "big", "price": "cost", "resolve": "fix", "repair": "fix", "obtain": "receive",
    "dont": "not", "doesnt": "not", "cant": "not", "cannot": "not", "isnt": "not",
    "arent": "not", "wont": "not", "no": "not", "never": "not", "without": "not", "nt": "not", "t": "not", "colour": "color",
    "versus": "vs",
}  # fmt: skip
SEMANTIC_MAX_WORDS = 120  # beyond this the 256-token embedder may truncate; exact match only


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3 and not w.endswith("ss"):
            w = w[: -len(suf)]
            break
    return w.rstrip("e") if len(w) > 3 else w


def content_words(text: str) -> list[str]:
    words = [w.lower() for w in _TOKEN.findall(text.replace("’", "'"))]
    words = [_SYNONYM.get(w, w) for w in words if w not in _FILLER]
    return [_stem(w) if w.isalpha() else w for w in words]


def same_question(a: str, b: str) -> bool:
    wa, wb = content_words(a), content_words(b)
    if wa == wb:
        return bool(wa)
    if sorted(wa) != sorted(wb):
        return False
    # Same words, different order: fine for "France's capital", wrong for "INR to USD".
    relational = _RELATION & {w.lower() for w in re.findall(r"[A-Za-z]+", a + " " + b)}
    return len(wa) <= 2 and not relational


def semantic_ok(text: str) -> bool:
    """The English embedding model maps other scripts mostly to [UNK], so those get exact matching only."""
    if len(text.split()) > SEMANTIC_MAX_WORDS:
        return False
    return all(not c.isalpha() or "LATIN" in unicodedata.name(c, "") for c in text)


def cacheable(body: dict) -> bool:
    msgs = body["messages"]
    last = msgs[-1]
    return (
        last.get("role") == "user"
        and isinstance(last.get("content"), str)
        and not body.get("tools")
        and not body.get("logprobs")
        and (body.get("temperature") or 0) <= 1
        and not _BYPASS.search(last["content"])
    )


def scope_of(body: dict, route: str) -> str:
    """Everything that shapes the answer except the last user message must match exactly."""
    last = body["messages"][-1]["content"]
    parts = {
        "route": route,
        "context": body["messages"][:-1],
        "params": {k: body.get(k) for k in ("temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "seed", "response_format")},
        # "Where is my order?" must not leak between two end users of the same team.
        "user": body.get("user") if _PERSONAL.search(last) else None,
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _hash(q: str) -> str:
    return hashlib.sha256(" ".join(q.split()).encode()).hexdigest()


def _vec(v) -> str:
    return "[" + ",".join(map(repr, v.tolist())) + "]"


async def _hit(pg, entry_id) -> dict:
    return await pg.fetchval("UPDATE semantic_cache SET hits = hits + 1 WHERE id=$1 RETURNING response", entry_id)


def _words_key(q: str) -> str | None:
    words = content_words(q) if semantic_ok(q) else None
    return hashlib.sha256(" ".join(sorted(words)).encode()).hexdigest() if words else None


async def lookup(pg, team_id, scope: str, query: str, threshold: float):
    """-> (response | None, similarity | None)"""
    qh, words = _hash(query), _words_key(query)
    rows = await pg.fetch(
        "SELECT id, query, query_hash = $3 AS exact, embedding::real[] AS vec FROM semantic_cache "
        "WHERE team_id=$1 AND scope=$2 AND (query_hash=$3 OR words=$4) AND expires_at > now() ORDER BY exact DESC, created_at DESC LIMIT 20",
        team_id, scope, qh, words,
    )  # fmt: skip
    if rows and rows[0]["exact"]:
        return await _hit(pg, rows[0]["id"]), 1.0
    candidates = [r for r in rows if same_question(query, r["query"])]
    if not candidates:
        return None, None
    v = await embed(query)
    sim, best = max((float(v @ np.asarray(r["vec"], dtype=np.float32)), r["id"]) for r in candidates)
    return (await _hit(pg, best) if sim >= threshold else None), sim


async def store(pg, team_id, scope: str, query: str, response: dict, ttl_s: int):
    choice = response["choices"][0]
    if choice.get("finish_reason") != "stop" or not choice["message"].get("content") or choice["message"].get("tool_calls"):
        return
    words = _words_key(query)
    vec = _vec(await embed(query)) if words else None
    await pg.execute(
        "INSERT INTO semantic_cache (team_id, scope, query, query_hash, words, embedding, response, expires_at) "
        "VALUES ($1,$2,$3,$4,$8,$5::text::vector,$6, now() + make_interval(secs => $7)) "
        "ON CONFLICT (team_id, scope, query_hash) DO UPDATE SET response=EXCLUDED.response, expires_at=EXCLUDED.expires_at, created_at=now()",
        team_id, scope, query, _hash(query), vec, response, float(ttl_s), words,
    )  # fmt: skip
