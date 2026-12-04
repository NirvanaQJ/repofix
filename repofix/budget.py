import json
import math
import signal
from contextlib import contextmanager
from threading import current_thread, main_thread
from time import monotonic


DEFAULT_RUN_SECONDS = 480
DEFAULT_TOTAL_TOKENS = 64000
PROMPT_OVERHEAD = 256
MIN_TOKENS_PER_BYTE = 0.35
PROMPT_ESTIMATE_MARGIN = 1.25
MODEL_REQUEST_SECONDS = 20
CLEANUP_SECONDS = 5


class BudgetStop(RuntimeError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason
        self.status = {
            "time_budget": "timeout", "token_budget": "incomplete",
            "token_budget_exceeded": "incomplete", "model_usage_missing": "usage_unavailable",
        }[reason]


def remaining_timeout(deadline, limit=None):
    if deadline is None:
        return limit
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise BudgetStop("time_budget")
    return min(remaining, limit) if limit is not None else remaining


@contextmanager
def provider_deadline(deadline):
    seconds = remaining_timeout(deadline)
    if (not hasattr(signal, "setitimer") or current_thread() is not main_thread()
            or any(signal.getitimer(signal.ITIMER_REAL))):
        yield
        return

    def expire(_signal, _frame):
        raise BudgetStop("time_budget")

    previous_handler = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def model_field(obj, field):
    return obj.get(field) if isinstance(obj, dict) else getattr(obj, field, None)


def valid_count(value):
    return type(value) is int and value >= 0


def report_usage(response):
    usage = model_field(response, "usage")
    prompt = model_field(usage, "prompt_tokens")
    completion = model_field(usage, "completion_tokens")
    total = model_field(usage, "total_tokens")
    if not all(map(valid_count, (prompt, completion, total))) or total != prompt + completion:
        return None
    result = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}
    cached = model_field(model_field(usage, "prompt_tokens_details"), "cached_tokens")
    reasoning = model_field(model_field(usage, "completion_tokens_details"), "reasoning_tokens")
    if valid_count(cached) and cached <= prompt:
        result["cached_prompt_tokens"] = cached
    if valid_count(reasoning) and reasoning <= completion:
        result["reasoning_tokens"] = reasoning
    return result


def json_model_message(message):
    if hasattr(message, "model_dump"):
        return message.model_dump(exclude_none=True)
    return vars(message)


class ComparisonBudget:
    def __init__(self, *, timeout_seconds=DEFAULT_RUN_SECONDS, total_tokens=DEFAULT_TOTAL_TOKENS,
                 model_request_timeout_seconds=MODEL_REQUEST_SECONDS):
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Run timeout must be finite and positive.")
        if type(total_tokens) is not int or total_tokens <= 0:
            raise ValueError("Total tokens must be a positive integer.")
        if (type(model_request_timeout_seconds) not in (int, float)
                or not 0 < model_request_timeout_seconds < float("inf")):
            raise ValueError("Model request timeout must be finite and positive.")
        self.timeout_seconds = timeout_seconds
        self.total_tokens = total_tokens
        self.model_request_timeout_seconds = model_request_timeout_seconds
        self.started_at = monotonic()
        self.deadline = self.started_at + timeout_seconds
        self.excluded_seconds = 0.0
        self.requests = []
        self.known_total = 0

    @contextmanager
    def operator_setup(self):
        remaining_timeout(self.deadline)
        started = monotonic()
        try:
            yield
        finally:
            elapsed = monotonic() - started
            self.deadline += elapsed
            self.excluded_seconds += elapsed

    def begin_request(self, messages, tools, max_output, *, require_full_output=False):
        serialized = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False,
                                separators=(",", ":"), default=json_model_message)
        prompt_bytes = len(serialized.encode("utf-8"))
        measured_ratios = [entry["usage"]["prompt_tokens"] / entry["prompt_bytes"]
                           for entry in self.requests if entry["usage"] is not None]
        ratio = max(MIN_TOKENS_PER_BYTE, max(measured_ratios) * PROMPT_ESTIMATE_MARGIN) if measured_ratios else 1
        estimated_input = math.ceil(prompt_bytes * ratio) + PROMPT_OVERHEAD
        available = self.total_tokens - self.known_total - self.unmetered_reservation()
        max_tokens = min(max_output, available - estimated_input)
        timeout = remaining_timeout(self.deadline, self.model_request_timeout_seconds)
        if max_tokens <= 0 or (require_full_output and max_tokens < max_output):
            raise BudgetStop("token_budget")
        entry = {"prompt_bytes": prompt_bytes, "estimated_prompt_tokens": estimated_input, "max_output_tokens": max_tokens,
                 "timeout_seconds": timeout, "duration_seconds": None, "status": "response_missing",
                 "finish_reason": None, "tool_call_count": None, "usage": None}
        self.requests.append(entry)
        return entry

    def unmetered_reservation(self):
        return sum(max(entry["prompt_bytes"] + PROMPT_OVERHEAD, entry["estimated_prompt_tokens"])
                   + entry["max_output_tokens"] for entry in self.requests if entry["usage"] is None)

    def record_response(self, entry, response):
        usage = report_usage(response)
        entry["usage"] = usage
        entry["status"] = "metered" if usage is not None else "usage_missing"
        if usage is not None:
            self.known_total += usage["total_tokens"]
        remaining_timeout(self.deadline)
        if usage is None:
            raise BudgetStop("model_usage_missing")
        if (self.known_total + self.unmetered_reservation() > self.total_tokens
                or usage["completion_tokens"] > entry["max_output_tokens"]):
            raise BudgetStop("token_budget_exceeded")

    def report(self):
        measured = [entry["usage"] for entry in self.requests if entry["usage"] is not None]
        uncertain = len(measured) != len(self.requests)
        totals = {field: sum(usage[field] for usage in measured) for field in ("prompt_tokens", "completion_tokens", "total_tokens")}
        for field in ("cached_prompt_tokens", "reasoning_tokens"):
            if measured and all(field in usage for usage in measured):
                totals[field] = sum(usage[field] for usage in measured)
        return {
            "budget": {"timeout_seconds": self.timeout_seconds, "total_tokens": self.total_tokens,
                       "model_request_timeout_seconds": self.model_request_timeout_seconds,
                       "prompt_reservation": "measured_token_ratio_with_margin",
                       "unmetered_reserved_tokens": self.unmetered_reservation()},
            "duration_seconds": max(monotonic() - self.started_at - self.excluded_seconds, 0.0),
            "model_requests": len(self.requests), "model_usage": self.requests,
            "usage": None if uncertain else totals, "known_usage": totals,
            "usage_uncertain": uncertain,
        }
