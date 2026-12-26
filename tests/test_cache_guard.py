"""The labelled pairs that justify the cache design: high recall on paraphrases, zero wrong answers on traps."""

import json
from pathlib import Path

import pytest

from tomato.common.embeddings import similarity
from tomato.gateway.cache import cacheable, same_question, scope_of, semantic_ok

PAIRS = json.loads((Path(__file__).parent / "cache_pairs.json").read_text())
THRESHOLD = 0.88


def hit(a, b):
    return semantic_ok(a) and semantic_ok(b) and similarity(a, b) >= THRESHOLD and same_question(a, b)


@pytest.mark.parametrize("a,b", PAIRS["different"])
def test_never_serves_a_wrong_answer(a, b):
    assert not hit(a, b) and not hit(b, a)


def test_similarity_alone_would_be_unsafe():
    assert max(similarity(a, b) for a, b in PAIRS["different"]) > 0.98


def test_paraphrase_recall():
    hits = [hit(a, b) for a, b in PAIRS["same"]]
    assert sum(hits) / len(hits) >= 0.85, [p for p, h in zip(PAIRS["same"], hits, strict=True) if not h]


@pytest.mark.parametrize(
    "a,b",
    [
        ("When was Einstein born?", "Where was Einstein born?"),
        ("What is 12 + 3?", "What is 12 * 3?"),
        ("What is 12 + 3?", "What is 12 - 3?"),
        ("Do dogs bite men?", "Do men bite dogs?"),
        ("Is it safe?", "Is it not safe?"),
        ("Why can I cancel?", "Why can't I cancel?"),
        ("Who are you?", "How are you?"),
    ],
)
def test_guard_rejects(a, b):
    assert not same_question(a, b)


def body(text, **kw):
    return {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": text}], **kw}


def test_time_sensitive_and_tool_requests_bypass():
    assert cacheable(body("What is the capital of France?"))
    assert not cacheable(body("What is the weather today?"))
    assert not cacheable(body("What is the capital of France?", tools=[{}]))


def test_personal_questions_are_scoped_to_the_end_user():
    assert scope_of(body("where is my order", user="a"), "r") != scope_of(body("where is my order", user="b"), "r")
    assert scope_of(body("what is a refund", user="a"), "r") == scope_of(body("what is a refund", user="b"), "r")
