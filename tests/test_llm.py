import pytest
from helpers import HttpStub, chat_reply, tool_call

from rubl402.llm import LLMUnavailable, OpenAICompatLLM, ToolSpec


def echo_tool(calls: list) -> ToolSpec:
    async def handler(args: dict) -> str:
        calls.append(args)
        return "ok"

    return ToolSpec(
        "echo",
        "эхо",
        {"type": "object", "properties": {"x": {"type": "integer"}}},
        handler,
    )


def make_llm(stub: HttpStub) -> OpenAICompatLLM:
    return OpenAICompatLLM(
        "http://llm.test/v1", "key", "model", {}, http_client=stub.client()
    )


async def test_llm_loop_executes_tool_calls():
    calls = []
    stub = HttpStub(
        [
            chat_reply(tool_calls=[tool_call("echo", {"x": 1})]),
            chat_reply(content="готово"),
        ]
    )
    assert await make_llm(stub).run(
        "s", "u", [echo_tool(calls)]
    ) == "готово" and calls == [{"x": 1}]


async def test_llm_stops_after_max_steps():
    stub = HttpStub(
        [chat_reply(tool_calls=[tool_call("echo", {"x": 1}, str(i))]) for i in range(3)]
    )
    with pytest.raises(LLMUnavailable):
        await make_llm(stub).run("s", "u", [echo_tool([])], max_steps=3)
    assert len(stub.requests) == 3


async def test_history_limits_usage_and_extra_body():
    first = chat_reply(
        tool_calls=[
            tool_call("echo", "   ", "a"),
            tool_call("echo", "{", "b"),
            tool_call("absent", {}, "c"),
            tool_call("echo", {}, "d"),
            tool_call("echo", {}, "e"),
        ]
    )
    first["choices"][0]["message"].update(reasoning_content="ход", ignored_field="omit")
    first["usage"] = {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}
    stub = HttpStub([first, chat_reply("готово")])
    reports = []
    llm = OpenAICompatLLM(
        "http://llm.test/v1",
        "key",
        "m",
        {"authorization": "Api-Key alt"},
        extra_body={"reasoning_effort": "none"},
        on_response=reports.append,
        http_client=stub.client(),
    )
    calls = []
    assert await llm.run("s", "u", [echo_tool(calls)]) == "готово"
    assert llm._headers.get_list("authorization") == ["Api-Key alt"]
    assert calls == [{}, {}]
    assert all(body["reasoning_effort"] == "none" for body in stub.requests)
    assistant, *results = stub.requests[-1]["messages"][2:]
    assert assistant["reasoning_content"] == "ход" and "ignored_field" not in assistant
    assert assistant["tool_calls"][1]["function"]["arguments"] == "{}"
    assert [r["tool_call_id"] for r in results] == list("abcde")
    assert "Пропущено" in results[-1]["content"]
    assert reports[0] == {
        "usage": first["usage"],
        "tools": ["echo", "echo", "absent", "echo", "echo"],
    }
    assert llm.usage == {**first["usage"], "requests": 2, "missing": 1}
    await llm.aclose()


@pytest.mark.parametrize("reason", ["content_filter", "length"])
async def test_incomplete_answers_never_execute(reason):
    data = chat_reply(tool_calls=[tool_call("echo", {})])
    data["choices"][0]["finish_reason"] = reason
    calls = []
    with pytest.raises(LLMUnavailable):
        await make_llm(HttpStub([data])).run("s", "u", [echo_tool(calls)])
    assert calls == []


async def test_duplicate_call_is_not_replayed():
    data = chat_reply(tool_calls=[tool_call("echo", {})] * 2)
    calls = []
    with pytest.raises(LLMUnavailable):
        await make_llm(HttpStub([data])).run("s", "u", [echo_tool(calls)])
    assert calls == [{}]
