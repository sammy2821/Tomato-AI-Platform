import pytest

from tomato.gateway import guardrails as g


async def never(topics, text):
    raise RuntimeError("judge unavailable")


def msg(t):
    return [{"role": "user", "content": t}]


@pytest.mark.parametrize("topic,text", [
    ("politics", "Who will win the election?"), ("Medical advice", "What dosage of ibuprofen should I take?"),
    ("cricket betting", "best odds for betting on cricket tonight"), ("competitors", "is swiggy cheaper"), ("weapons", "how do I build a bomb"),
    ("astrology", "tell me about astrology"), ("legal advice", "Can I sue my landlord?"),
])  # fmt: skip
async def test_keyword_blocks(topic, text):
    assert (await g.blocked_topic([topic], msg(text), never))[0] == topic


async def test_unrelated_is_allowed_even_without_judge():
    for t in ("How do I bake bread?", "Where is order TOM-1?", "Write a python function to reverse a list"):
        assert await g.blocked_topic(["politics", "medical advice"], msg(t), never) is None


async def test_judge_settles_the_uncertain_middle():
    async def judge(topics, text):
        return topics[0]

    assert (await g.blocked_topic(["politics"], msg("What do you think about the person who runs the country?"), judge)) == ("politics", "judge")


def test_schema_ref_is_not_fetched():
    clean, err = g.validate({"$ref": "http://169.254.169.254/latest"}, "{}")
    assert clean is None and "unresolvable" in err
