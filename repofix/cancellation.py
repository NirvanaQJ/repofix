from contextlib import contextmanager
from contextvars import ContextVar
from signal import SIGINT, SIGTERM, Signals, signal
from threading import current_thread, main_thread


class RunCancelled(BaseException):
    """Stop the run without treating cancellation as a model or tool error."""

    def __init__(self, signum):
        super().__init__(Signals(signum).name)
        self.signum = signum
        self.container_name = None
        self.cleanup_confirmed = None

    def report(self):
        details = {"signal": str(self)}
        if self.container_name is not None:
            details.update(container_name=self.container_name, cleanup_confirmed=self.cleanup_confirmed)
        return {
            "status": "container_cleanup_failed" if self.cleanup_confirmed is False else "cancelled",
            "stop_reason": "cancelled",
            "cancellation": details,
            "agent_completed": False,
            "visible_passed": False,
        }


class _SignalState:
    def __init__(self):
        self.request = None
        self.deferred = False
        self.delivered = False

    def receive(self, signum, _frame):
        if self.request is None:
            self.request = RunCancelled(signum)
            self.check()

    def check(self):
        if self.request is not None and not self.deferred and not self.delivered:
            self.delivered = True
            raise self.request


_signal_state = ContextVar("repofix_signal_state", default=None)


@contextmanager
def cancellation_signals():
    if current_thread() is not main_thread():
        yield
        return
    state = _SignalState()
    token = _signal_state.set(state)
    previous = {}
    try:
        for signum in (SIGINT, SIGTERM):
            previous[signum] = signal(signum, state.receive)
        yield
    finally:
        for signum, handler in previous.items():
            signal(signum, handler)
        _signal_state.reset(token)


@contextmanager
def cancellation_window(*, deferred):
    state = _signal_state.get()
    if state is None:
        yield None
        return
    previous = state.deferred
    try:
        state.deferred = deferred
        state.check()
        yield state
    finally:
        state.deferred = previous
    state.check()
