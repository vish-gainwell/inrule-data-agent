"""Optional request configuration for embedding without process env mutation."""
from contextlib import contextmanager
from contextvars import ContextVar
import os

_values = ContextVar("data_agent_configuration", default=None)


def is_configured() -> bool:
    return _values.get() is not None


def get(name, default=None):
    values = _values.get()
    if values is None or name.startswith("KUBERNETES_") or name == "DATA_AGENT_BUILD_SHA":
        return os.environ.get(name, default)
    return values.get(name, default)


@contextmanager
def configured(values):
    token = _values.set(values)
    try:
        yield
    finally:
        _values.reset(token)
