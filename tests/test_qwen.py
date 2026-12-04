import json
import signal
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from repofix.budget import BudgetStop, ComparisonBudget
from repofix.loop import run_loop
from repofix.qwen import QwenConfigurationError, make_qwen_next_action, read_qwen_base_url


def test_invalid_qwen_url_reports_setting_name_without_exposing_its_value(monkeypatch):
    invalid_url = "[https://example.invalid](https://example.invalid)"
    monkeypatch.setenv("REPOFIX_QWEN_BASE_URL", invalid_url)
    with pytest.raises(QwenConfigurationError, match="REPOFIX_QWEN_BASE_URL must be a plain HTTPS URL") as error:
        read_qwen_base_url({"base_url": "https://example.invalid/v1"})
    assert invalid_url not in str(error.value)


def test_qwen_loop_returns_tool_result_with_the_original_call_id(tmp_path):
    (tmp_path / "sample.py").write_text("value = 1\n", encoding="utf-8")
    requested_call = SimpleNamespace(
        id="call_123",
        function=SimpleNamespace(name="read_file", arguments='{"relative_path":"sample.py"}'),
    )
    assistant_action = SimpleNamespace(role="assistant", tool_calls=[requested_call], content=None)
    assistant_stop = SimpleNamespace(role="assistant", tool_calls=None, content="value is 1")
    responses = iter((assistant_action, assistant_stop))
    requests = []

    def create(**request):
        requests.append({**request, "messages": list(request["messages"])})
        return SimpleNamespace(choices=[SimpleNamespace(message=next(responses))])

    client = Mock()
    client.chat.completions.create.side_effect = create
    messages = [{"role": "user", "content": "Read sample.py"}]
    tools = [{"type": "function", "function": {"name": "read_file"}}]
    decide = make_qwen_next_action(client, "qwen-test-model", messages, tools)

    result = run_loop(
        tmp_path, decide, max_steps=2, allowed_paths=[], expected_versions={}, test_profiles={},
    )

    read_result = {"status": "ok", "content": "value = 1\n", "error_code": None,
                   "line_range": {"start_line": 1, "end_line": 1, "requested_end_line": None,
                                  "partial_last_line": False, "truncated": False}}
    assert result == {
        "stop_reason": "finished",
        "observations": [{"name": "read_file", "arguments": {"relative_path": "sample.py"}, "result": read_result}],
    }
    assert len(requests) == 2
    assert requests[0] == {
        "model": "qwen-test-model",
        "messages": messages,
        "tools": tools,
        "parallel_tool_calls": False,
    }
    conversation = requests[1]["messages"]
    assert conversation[:-1] == [*messages, assistant_action]
    assert conversation[-1]["role"] == "tool"
    assert conversation[-1]["tool_call_id"] == "call_123"
    assert json.loads(conversation[-1]["content"]) == read_result
    assert messages == [{"role": "user", "content": "Read sample.py"}]


def test_qwen_rejects_more_than_one_tool_call_in_one_reply():
    client = Mock()
    message = SimpleNamespace(tool_calls=[object(), object()])
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
    )
    decide = make_qwen_next_action(client, "qwen-test-model", [], [])

    with pytest.raises(ValueError):
        decide([])


def test_malformed_tool_arguments_receive_feedback_and_use_one_step(tmp_path, monkeypatch):
    client = Mock()
    call = SimpleNamespace(id="truncated", function=SimpleNamespace(name="apply_patch", arguments='{"edits":['))
    broken = SimpleNamespace(message=SimpleNamespace(tool_calls=[call]), finish_reason="tool_calls")
    finished = SimpleNamespace(message=SimpleNamespace(tool_calls=[]), finish_reason="stop")
    client.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[broken]), SimpleNamespace(choices=[finished]),
    ]
    execute = Mock(side_effect=AssertionError("malformed arguments must not execute a tool"))
    monkeypatch.setattr("repofix.loop.run_tool", execute)
    decide = make_qwen_next_action(client, "fixture", [], [])

    outcome = run_loop(tmp_path, decide, max_steps=2, allowed_paths=[], expected_versions={}, test_profiles={})
    assert outcome["stop_reason"] == "finished"
    assert client.chat.completions.create.call_count == 2
    execute.assert_not_called()
    [observation] = outcome["observations"]
    result = observation["result"]
    assert result["error_code"] == "invalid_tool_arguments"
    assert result["content"]["json_position"] == len(call.function.arguments)
    feedback = client.chat.completions.create.call_args.kwargs["messages"][-1]
    assert feedback["tool_call_id"] == "truncated"
    assert json.loads(feedback["content"]) == result


def completion_with_usage(prompt=92, output=8, finish_reason="stop"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[]), finish_reason=finish_reason)],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=output, total_tokens=prompt + output,
                              prompt_tokens_details=SimpleNamespace(cached_tokens=3),
                              completion_tokens_details=SimpleNamespace(reasoning_tokens=2)),
    )


@pytest.mark.parametrize(("requested", "output_limit", "effective"), [(None, 1800, None), (768, 1800, 768), (768, 800, 400)])
def test_thinking_budget_is_optional_on_the_wire_and_bounded_by_the_output_limit(requested, output_limit, effective):
    import httpx2
    from openai import OpenAI

    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "fixture", "object": "chat.completion", "model": "qwen4-max", "created": 0,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 8, "total_tokens": 58,
                      "completion_tokens_details": {"reasoning_tokens": 2}},
        })

    budget = ComparisonBudget()
    with OpenAI(base_url="https://example.invalid/v1", api_key="fixture",
                http_client=httpx2.Client(transport=httpx2.MockTransport(respond))) as client:
        decide = make_qwen_next_action(client, "qwen4-max", [{"role": "user", "content": "Repair"}], [],
                                       max_tokens=output_limit, budget=budget, thinking_budget=requested)
        assert decide([]) is None

    [body] = sent
    [entry] = budget.report()["model_usage"]
    assert body["max_tokens"] == output_limit
    assert body.get("thinking_budget") == entry.get("thinking_budget") == effective
    assert ("thinking_budget" in body) == ("thinking_budget" in entry) == (effective is not None)
    assert "reasoning_effort" not in body
    assert entry["usage"]["reasoning_tokens"] == 2


def test_comparison_reserves_input_and_stops_before_an_extra_request():
    client = Mock()
    client.chat.completions.create.return_value = completion_with_usage(prompt=250, output=20)
    budget = ComparisonBudget(total_tokens=480)
    decide = make_qwen_next_action(client, "fixture", [{"role": "user", "content": "你好"}], [],
                                   max_tokens=1800, budget=budget)
    assert decide([]) is None
    with pytest.raises(BudgetStop, match="token_budget"):
        decide([])

    client.chat.completions.create.assert_called_once()
    report = budget.report()
    [request] = report["model_usage"]
    assert request["estimated_prompt_tokens"] > 256
    assert client.chat.completions.create.call_args.kwargs["max_tokens"] == 480 - request["estimated_prompt_tokens"]
    assert request["finish_reason"] == "stop" and request["tool_call_count"] == 0
    assert report["usage"] == {"prompt_tokens": 250, "completion_tokens": 20, "total_tokens": 270,
                               "cached_prompt_tokens": 3, "reasoning_tokens": 2}
    assert report["model_requests"] == 1 and not report["usage_uncertain"]


@pytest.mark.parametrize("missing", ["usage", "response"])
def test_uncertain_model_usage_preserves_the_known_subtotal(missing, monkeypatch):
    client = Mock()
    without_usage = completion_with_usage(finish_reason="length")
    without_usage.usage = None
    client.chat.completions.create.side_effect = [
        completion_with_usage(), without_usage if missing == "usage" else ConnectionError("lost response"),
    ]
    times = iter((10.0, 10.25, 11.0, 11.5))
    monkeypatch.setattr("repofix.qwen.monotonic", lambda: next(times))
    budget = ComparisonBudget()
    decide = make_qwen_next_action(client, "fixture", [], [], max_tokens=1800, budget=budget)
    assert decide([]) is None
    if missing == "usage":
        with pytest.raises(BudgetStop, match="model_usage_missing"):
            decide([])
    else:
        with pytest.raises(ConnectionError, match="lost response"):
            decide([])

    report = budget.report()
    assert report["model_requests"] == 2
    assert report["usage_uncertain"] and report["usage"] is None
    assert report["known_usage"]["total_tokens"] == 100
    first, last = report["model_usage"]
    assert first["duration_seconds"] == 0.25 and first["status"] == "metered"
    assert last["duration_seconds"] == 0.5 and last["usage"] is None
    if missing == "usage":
        assert (last["status"], last["finish_reason"], last["tool_call_count"]) == ("usage_missing", "length", 0)
    else:
        assert (last["status"], last["finish_reason"], last["tool_call_count"]) == ("response_missing", None, None)


def test_metered_overrun_stops_before_proposal_is_returned():
    client = Mock()
    client.chat.completions.create.return_value = completion_with_usage(prompt=510, output=2)
    budget = ComparisonBudget(total_tokens=500)
    decide = make_qwen_next_action(client, "fixture", [], [], max_tokens=1800, budget=budget)
    with pytest.raises(BudgetStop, match="token_budget_exceeded"):
        decide([])
    assert budget.report()["usage"]["total_tokens"] == 512


def test_repeated_requests_use_measured_input_and_reserve_unmetered_exposure():
    budget = ComparisonBudget(total_tokens=16000)
    messages = [{"role": "user", "content": "source " * 800}]
    first = budget.begin_request(messages, [], 1800)
    budget.record_response(first, completion_with_usage(prompt=1320, output=50))
    second = budget.begin_request(messages, [], 1800)
    assert 1320 < second["estimated_prompt_tokens"] < first["estimated_prompt_tokens"] // 2
    # The second request may have run remotely, so its potential usage still reserves budget.
    ledger = budget.report()
    reserved = ledger["budget"]["unmetered_reserved_tokens"]
    assert reserved == first["estimated_prompt_tokens"] + 1800
    assert ledger["usage"] is None and ledger["known_usage"]["total_tokens"] == 1370
    later = budget.begin_request(messages, [], 16000)
    assert later["max_output_tokens"] == 16000 - reserved - 1370 - later["estimated_prompt_tokens"]


def test_old_source_is_compacted_without_changing_recorded_tool_results(tmp_path):
    for index in range(4):
        (tmp_path / f"sample{index}.py").write_text(f"source_{index} = 1\n")
    sent = []

    def create(**request):
        sent.append([json.loads(item["content"]) for item in request["messages"]
                     if isinstance(item, dict) and item["role"] == "tool"])
        index = len(sent) - 1
        if index == 4:
            return completion_with_usage()
        args = json.dumps({"relative_path": f"sample{index}.py"})
        call = SimpleNamespace(id=f"fixture{index}", function=SimpleNamespace(name="read_file", arguments=args))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]),
                                                        finish_reason="tool_calls")])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    decide = make_qwen_next_action(client, "fixture", [], [])
    result = run_loop(tmp_path, decide, max_steps=5, allowed_paths=[], expected_versions={}, test_profiles={})
    assert result["observations"][0]["result"]["content"] == "source_0 = 1\n"
    assert sent[-1][0]["source"] == "sample0.py" and "omitted" in sent[-1][0]["content"]
    assert [item["content"] for item in sent[-1][1:]] == [f"source_{index} = 1\n" for index in range(1, 4)]


def test_final_revision_compacts_only_reads_invalidated_by_an_applied_patch(monkeypatch):
    budget = ComparisonBudget()
    begin_request = budget.begin_request
    sent = []
    names = ["read_file", "read_file", "apply_patch"]

    def create(**request):
        sent.append(request)
        response = completion_with_usage()
        if names:
            name = names.pop(0)
            response.choices[0].message.tool_calls = [
                SimpleNamespace(id=f"call-{len(sent)}", function=SimpleNamespace(name=name, arguments="{}")),
            ]
        return response

    def enforce_budget(messages, tools, limit, **options):
        if "final model request" in messages[-1].get("content", "") and any(
            isinstance(item, dict) and "stale source text" in item.get("content", "") for item in messages
        ):
            raise BudgetStop("token_budget")
        return begin_request(messages, tools, limit, **options)

    monkeypatch.setattr(budget, "begin_request", enforce_budget)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    decide = make_qwen_next_action(client, "fixture", [{"role": "user", "content": "Fix"}],
                                  [{"function": {"name": "apply_patch"}}], max_tokens=1800, budget=budget)
    old_read = {"name": "read_file", "arguments": {"relative_path": "changed.py"},
                "result": {"status": "ok", "content": "stale source text"}}
    current_read = {"name": "read_file", "arguments": {"relative_path": "other.py"},
                    "result": {"status": "ok", "content": "current related code"}}
    patch_result = {"name": "apply_patch", "result": {
        "status": "ok", "content": ["changed.py"], "visible_test": {"content": {"test_exit_code": 1}},
    }}
    decide([])
    decide([old_read])
    decide([old_read, current_read])
    decide([old_read, current_read, patch_result], revision_turn=True)

    last = [json.loads(item["content"]) for item in sent[-1]["messages"]
            if isinstance(item, dict) and item["role"] == "tool"]
    assert len(sent) == len(budget.requests) == 4
    assert last[0]["source"] == "changed.py" and "omitted" in last[0]["content"]
    assert last[1]["content"] == "current related code"
    assert last[2] == patch_result["result"]
    assert budget.requests[-1]["revision_omitted_stale_reads"] == 1
    assert old_read["result"]["content"] == "stale source text"


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="requires a POSIX interval timer")
def test_provider_deadline_interrupts_a_blocking_call_and_restores_the_alarm():
    previous_handler = signal.getsignal(signal.SIGALRM)
    calls = []

    def create(**_):
        calls.append("started")
        Event().wait(2)
        calls.append("returned")
        return completion_with_usage()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    budget = ComparisonBudget(timeout_seconds=0.15)
    decide = make_qwen_next_action(client, "fixture", [], [], max_tokens=1800, budget=budget)
    with pytest.raises(BudgetStop, match="time_budget"):
        decide([])

    assert calls == ["started"]
    assert budget.report()["usage_uncertain"]
    [request] = budget.report()["model_usage"]
    assert request["duration_seconds"] > 0 and request["status"] == "response_missing"
    assert request["finish_reason"] is None and request["tool_call_count"] is None
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGALRM) is previous_handler
