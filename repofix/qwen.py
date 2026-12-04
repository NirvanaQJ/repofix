import json
import os
import sys
import tomllib
from contextlib import nullcontext
from getpass import getpass
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from repofix.budget import BudgetStop, provider_deadline, remaining_timeout


LOCAL_QWEN_CONFIG = Path(__file__).resolve().parents[1] / ".repofix.local.toml"
RECOVERY_THINKING_TOKENS = 768
RETAINED_SOURCE_READS = 3


class QwenConfigurationError(ValueError):
    pass


class ModelTurnInterrupted(RuntimeError):
    def __init__(self, reason, *, incomplete_tool_call=False):
        super().__init__(reason)
        self.reason = reason
        self.incomplete_tool_call = incomplete_tool_call


def load_local_qwen_config():
    try:
        with LOCAL_QWEN_CONFIG.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise QwenConfigurationError("The local Qwen configuration is not valid TOML.") from error


def read_qwen_base_url(config=None):
    if config is None:
        config = load_local_qwen_config()
    base_url = os.getenv("REPOFIX_QWEN_BASE_URL")
    source = "REPOFIX_QWEN_BASE_URL" if base_url else ".repofix.local.toml base_url"
    base_url = base_url or config.get("base_url")
    if not base_url:
        print("Qwen Base URL: ", end="", flush=True, file=sys.stderr)
        base_url = input().strip()
        source = "Qwen Base URL"
    message = f"{source} must be a plain HTTPS URL without Markdown or credentials."
    if not isinstance(base_url, str) or any(character.isspace() for character in base_url.strip()):
        raise QwenConfigurationError(message)
    base_url = base_url.strip()
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError:
        raise QwenConfigurationError(message) from None
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.query or parsed.fragment or port == 0 or "\\" in base_url
    ):
        raise QwenConfigurationError(message)
    return base_url.rstrip("/")


def create_qwen_client(*, direct=False):
    from openai import DefaultHttpxClient, OpenAI

    config = load_local_qwen_config()
    base_url = read_qwen_base_url(config)
    model = os.getenv("REPOFIX_QWEN_MODEL") or config.get("model")
    if not model:
        print("Qwen model ID: ", end="", flush=True, file=sys.stderr)
        model = input().strip()
    if not isinstance(model, str) or not model.strip():
        raise QwenConfigurationError("Enter the model ID from your Model Studio account.")
    api_key = os.getenv("DASHSCOPE_API_KEY") or config.get("api_key")
    if not api_key:
        api_key = getpass("DashScope API key: ").strip()
    if not isinstance(api_key, str) or not api_key.strip():
        raise QwenConfigurationError("DashScope API key is required.")

    client_options = {"http_client": DefaultHttpxClient(timeout=20.0, trust_env=False)} if direct else {}
    client = OpenAI(api_key=api_key.strip(), base_url=base_url, timeout=20.0, max_retries=0, **client_options)
    return client, model.strip()


def make_qwen_next_action(client, model, messages, tools, *, max_tokens=None, budget=None, thinking_budget=None):
    conversation = list(messages)
    pending_call_id = None
    recovery_reason = None
    source_reads = []
    stale_source_reads = set()
    response_budget = {} if max_tokens is None else {"max_tokens": max_tokens}

    def omit_source(item, observation, explanation):
        return {**item, "content": json.dumps({
            "status": "ok", "source": observation.get("arguments", {}).get("relative_path"),
            "line_range": observation["result"].get("line_range"), "content": explanation,
        })}

    def output_limit(entry, *, incomplete_tool_call=False):
        nonlocal recovery_reason
        recovery_reason = "model_output_limit"
        if entry is not None:
            entry["interruption"] = recovery_reason
        return ModelTurnInterrupted(recovery_reason, incomplete_tool_call=incomplete_tool_call)

    def next_action(observations, *, patch_only=False, early_patch=False, revision_turn=False):
        nonlocal pending_call_id, recovery_reason
        if pending_call_id is not None:
            observation = observations[-1]
            conversation.append({
                "role": "tool",
                "tool_call_id": pending_call_id,
                "content": json.dumps(observation["result"], ensure_ascii=False),
            })
            if observation["name"] == "read_file" and observation["result"]["status"] == "ok":
                source_reads.append((len(conversation) - 1, observation))
                if len(source_reads) > RETAINED_SOURCE_READS:
                    index, older = source_reads.pop(0)
                    stale_source_reads.discard(index)
                    conversation[index] = omit_source(
                        conversation[index], older, "Older source excerpt omitted. Use read_file if the exact text is needed.",
                    )
            elif (observation["name"] == "apply_patch" and observation["result"]["status"] == "ok"
                  and isinstance(observation["result"]["content"], list)):
                changed_paths = observation["result"]["content"]
                stale_source_reads.update(
                    index for index, read in source_reads
                    if read.get("arguments", {}).get("relative_path") in changed_paths
                )
            pending_call_id = None

        request_messages, request_tools = conversation, tools
        retry_reason, recovery_reason = recovery_reason, None
        if retry_reason:
            retry = "The previous request did not produce a usable response. Return a concise tool call for the next repair step."
            if retry_reason == "model_output_limit":
                retry += " For a patch, use small exact replacements and return a complete tool argument object."
            request_messages = [*request_messages, {"role": "user", "content": retry}]
        if patch_only or early_patch or revision_turn:
            request_tools = [tool for tool in tools if tool["function"]["name"] == "apply_patch"]
            instruction = (
                "Submit a scoped candidate repair now using the exact source already provided. The controller will run "
                "the visible test and send its result if further repair is needed."
                if early_patch else
                "This is the final model request. Submit a scoped repair with apply_patch using the source already provided."
            )
            if revision_turn:
                instruction = (
                    "This is the final model request. The applied patch failed the visible test. "
                    "Use the failure and source excerpts already provided to revise the current workspace with "
                    "apply_patch. Preserve correct changes and include any related source changes needed by the repair."
                )
            request_messages = [*request_messages, {"role": "user", "content": instruction}]
        options = response_budget
        entry = None
        if budget is not None:
            try:
                entry = budget.begin_request(request_messages, request_tools, max_tokens,
                                             require_full_output=revision_turn and bool(stale_source_reads))
            except BudgetStop as error:
                if error.reason != "token_budget" or not revision_turn or not stale_source_reads:
                    raise
                request_messages = list(request_messages)
                for index, read in source_reads:
                    if index in stale_source_reads:
                        request_messages[index] = omit_source(
                            request_messages[index], read,
                            "Source excerpt predates an applied edit and was omitted. Use the latest visible failure feedback.",
                        )
                entry = budget.begin_request(request_messages, request_tools, max_tokens)
                entry["revision_omitted_stale_reads"] = len(stale_source_reads)
            if patch_only or early_patch or revision_turn:
                entry["patch_only"] = True
            if early_patch:
                entry["early_patch_turn"] = True
            if revision_turn:
                entry["revision_turn"] = True
            if retry_reason:
                entry["retry_after"] = retry_reason
            options = {"max_tokens": entry["max_output_tokens"], "timeout": entry["timeout_seconds"]}
            started = monotonic()
        effective = thinking_budget
        if retry_reason and (effective is not None or model.lower().startswith("qwen4-max")):
            effective = min(effective or RECOVERY_THINKING_TOKENS, RECOVERY_THINKING_TOKENS)
        if effective is not None:
            response_limit = options.get("max_tokens")
            if response_limit is not None:
                effective = min(effective, max(1, response_limit // 2))
            options = {**options, "extra_body": {"thinking_budget": effective}}
            if budget is not None:
                entry["thinking_budget"] = effective
        try:
            with provider_deadline(budget.deadline) if budget is not None else nullcontext():
                completion = client.chat.completions.create(
                    model=model, messages=request_messages, tools=request_tools, parallel_tool_calls=False, **options,
                )
        except Exception as error:
            if budget is not None:
                remaining_timeout(budget.deadline)
            sdk_timeout = getattr(sys.modules.get("openai"), "APITimeoutError", TimeoutError)
            if isinstance(error, (TimeoutError, sdk_timeout)):
                recovery_reason = "model_request_timeout"
                if budget is not None:
                    entry["interruption"] = recovery_reason
                raise ModelTurnInterrupted(recovery_reason) from error
            raise
        finally:
            if budget is not None:
                entry["duration_seconds"] = monotonic() - started
        if budget is not None:
            choices = getattr(completion, "choices", None)
            if choices:
                first_choice = choices[0]
                entry["finish_reason"] = getattr(first_choice, "finish_reason", None)
                reply = getattr(first_choice, "message", None)
                if reply is not None:
                    entry["tool_call_count"] = len(getattr(reply, "tool_calls", None) or ())
            budget.record_response(entry, completion)
        choice = completion.choices[0]
        message = choice.message
        calls = message.tool_calls or []
        capped = getattr(choice, "finish_reason", None) == "length"
        if not calls:
            if capped:
                raise output_limit(entry)
            return None
        if len(calls) != 1:
            raise ValueError
        call = calls[0]
        raw = call.function.arguments
        argument_error = None
        try:
            arguments = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as error:
            if capped:
                raise output_limit(entry, incomplete_tool_call=True) from error
            argument_error = {"message": "Resend complete tool arguments as a JSON object. Keep the edit small."}
            if isinstance(error, json.JSONDecodeError):
                argument_error.update(json_position=error.pos, argument_length=len(raw))
        else:
            if not isinstance(arguments, dict):
                if capped:
                    raise output_limit(entry, incomplete_tool_call=True)
                argument_error = {"message": "Tool arguments must be a JSON object."}
            elif capped and call.function.name == "apply_patch" and "edits" in arguments:
                edits = arguments["edits"]
                if not isinstance(edits, list) or not edits:
                    raise output_limit(entry, incomplete_tool_call=True)
        conversation.append(message)
        pending_call_id = call.id
        if argument_error is not None:
            return {"name": call.function.name, "argument_error": argument_error}
        return {"name": call.function.name, "arguments": arguments}

    return next_action
