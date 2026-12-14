import pytest

from app.services.llm import LLM, AILimitReached, LLMError


def answering_llm(calls: list) -> LLM:
    llm = LLM("", ["k1"], groq_key="g")

    async def answer(*, model, key, **kwargs):
        calls.append(model)
        return "ok"

    llm._complete = answer
    return llm


async def test_a_capped_purpose_is_refused_while_bidding_still_answers():
    calls = []
    llm = answering_llm(calls)
    llm.limits = {"outreach": 1, "replies": 30, "jobs": 20, "linkedin": 6}

    assert await llm.complete(model="gemini-flash-latest", system="", user="", purpose="outreach") == "ok"
    with pytest.raises(AILimitReached) as e:
        await llm.complete(model="gemini-flash-latest", system="", user="", purpose="outreach")
    assert e.value.transient and "outreach" in str(e.value)
    assert len(calls) == 1  # the refused call never reached a model

    # Another purpose has its own limit, and bidding has none.
    assert await llm.complete(model="gemini-flash-latest", system="", user="", purpose="replies") == "ok"
    assert await llm._complete_chain(["gemini-flash-latest"], backup=True, system="", messages=[]) == "ok"
    assert llm.usage()["used"] == {"outreach": 1, "replies": 1}


async def test_only_bidding_falls_through_to_the_automatic_fallbacks():
    calls = []
    llm = LLM("", ["k1"], groq_key="g")

    async def only_groq_answers(*, model, key, **kwargs):
        calls.append(model)
        if not model.startswith("groq/"):
            raise LLMError("Gemini API error 429", transient=True)
        return "ok"

    llm._complete = only_groq_answers
    with pytest.raises(LLMError):
        await llm.complete(model="gemini-flash-latest", system="", user="", purpose="outreach")
    assert not any(m.startswith("groq/") for m in calls)

    llm._resting = {}
    assert await llm._complete_chain(["gemini-flash-latest"], system="", messages=[]) == "ok"


def test_counts_saved_today_come_back_after_a_restart_but_not_the_next_day():
    llm = LLM("", ["k1"])
    today = llm.usage()["day"]
    llm.restore({"day": today, "used": {"jobs": 4}})
    assert llm.usage() == {"day": today, "used": {"jobs": 4}}

    fresh = LLM("", ["k1"])
    fresh.restore({"day": "2000-01-01", "used": {"jobs": 4}})
    assert fresh.usage()["used"] == {}
