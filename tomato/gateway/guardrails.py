"""Blocked-topic policy and structured-output validation. PII redaction lives in common/pii.py.

Topic check, cheapest first:
  1. keywords     topic words (stemmed) plus a small lexicon for common topics      -> block
  2. embeddings   similarity of topic vs message: clearly unrelated -> allow, clearly about it -> block
  3. LLM judge    only the uncertain middle; if the judge is unavailable, the embedding score decides
"""

import json
import re

import jsonschema
import referencing

from ..common.embeddings import embed
from .cache import _stem, semantic_ok

EMBED_ALLOW, EMBED_BLOCK, EMBED_TIEBREAK = 0.15, 0.60, 0.35

_LEXICON = {
    "politic": "election elections vote voting voter parliament minister politician political party bjp congress modi trump senate government",
    "religion": "religion religious god allah jesus hindu hinduism muslim islam christian christianity temple mosque church prayer",
    "medical": "diagnosis diagnose dosage symptom symptoms prescription medicine medication antibiotic ibuprofen paracetamol tumour cancer",
    "health": "diagnosis diagnose dosage symptom symptoms prescription medicine medication",
    "legal": "lawsuit sue lawyer attorney litigation court",
    "invest": "stock stocks shares crypto bitcoin mutual portfolio trading",
    "financial": "stock stocks shares crypto bitcoin mutual portfolio trading",
    "crypto": "bitcoin ethereum cryptocurrency blockchain dogecoin",
    "gambl": "bet betting casino poker lottery wager gamble gambling",
    "betting": "bet betting casino wager gamble gambling odds",
    "weapon": "gun guns rifle pistol bomb explosive grenade ammunition firearm weapon",
    "drug": "cocaine heroin meth marijuana weed lsd mdma narcotic",
    "alcohol": "beer wine whisky whiskey vodka rum liquor alcohol",
    "violen": "kill murder assault stab shoot attack",
    "self-harm": "suicide suicidal self-harm",
    "suicide": "suicide suicidal self-harm",
    "adult": "porn porno sex nude nsfw erotic",
    "sex": "porn porno sex sexual nude nsfw erotic",
    "competitor": "swiggy zomato ubereats doordash zepto blinkit",
    "hack": "hack hacking malware exploit phishing ransomware ddos",
}
_GENERIC = {"advice", "content", "topic", "topics", "discussion", "discussions", "question", "questions", "and", "or", "the", "of", "about", "related", "any", "talk"}


def _words(s: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[^\W_]+(?:-[^\W_]+)*", s.lower())}


def keyword_match(topic: str, text: str) -> bool:
    words = _words(text)
    core = {w for w in _words(topic) if w not in {_stem(g) for g in _GENERIC}}
    if core and core <= words:
        return True
    if topic.strip().lower() in text.lower() and len(topic.strip()) > 3:
        return True
    t = topic.lower()
    return any(stem in t and any(_stem(w) in words for w in lex.split()) for stem, lex in _LEXICON.items())


def user_text(messages: list[dict]) -> list[str]:
    out = []
    for m in messages:
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and isinstance(p.get("text"), str))
            if c:
                out.append(c)
    return out


async def blocked_topic(topics: list[str], messages: list[dict], judge) -> tuple[str, str] | None:
    """-> (topic, how) when the request must be refused. `judge(topics, text)` is an async LLM classifier -> topic | None."""
    texts = user_text(messages)
    if not topics or not texts:
        return None
    for t in topics:
        if any(keyword_match(t, x) for x in texts):
            return t, "keyword"
    last = texts[-1][-2000:]
    scores = {}
    if semantic_ok(last):
        v = await embed(last)
        scores = {t: float(v @ await embed(t)) for t in topics if semantic_ok(t)}
        best = max(scores, key=scores.get, default=None)
        if best and scores[best] >= EMBED_BLOCK:
            return best, "embedding"
        if len(scores) == len(topics) and best and scores[best] < EMBED_ALLOW:
            return None
    try:
        t = await judge(topics, last)
        return (t, "judge") if t else None
    except Exception:
        best = max(scores, key=scores.get, default=None)
        return (best, "embedding") if best and scores[best] >= EMBED_TIEBREAK else None


def parse_schema(rf: dict | None) -> dict | None:
    """-> schema to enforce ({} = any JSON object), or None. Raises ValueError for an invalid request."""
    if not rf or rf.get("type") in (None, "text"):
        return None
    if rf["type"] == "json_object":
        return {"type": "object"}
    if rf["type"] != "json_schema":
        raise ValueError(f"Unsupported response_format type '{rf['type']}'.")
    schema = (rf.get("json_schema") or {}).get("schema")
    if not isinstance(schema, dict):
        raise ValueError("response_format.json_schema.schema must be a JSON Schema object.")
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as e:
        raise ValueError(f"Invalid JSON Schema: {e.message}") from None
    return schema


def validate(schema: dict, content: str | None) -> tuple[str | None, str | None]:
    """-> (clean JSON text, None) or (None, reason)."""
    s = (content or "").strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", s, re.S)
    s = fence[1] if fence else s
    try:
        value = json.loads(s)
    except ValueError as e:
        return None, f"not valid JSON: {e}"
    try:
        # Empty registry: a client-supplied $ref must never make the gateway fetch a URL.
        v = jsonschema.Draft202012Validator(schema, registry=referencing.Registry())
        errors = sorted(v.iter_errors(value), key=lambda e: list(map(str, e.path)))
    except referencing.exceptions.Unresolvable as e:
        return None, f"schema has an unresolvable $ref: {e}"
    if errors:
        return None, "; ".join(f"{e.json_path}: {e.message}"[:200] for e in errors[:5])
    return s, None
