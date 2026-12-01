"""Single-user context for a locally hosted trading application.

The public build intentionally has no end-user login or subscription system.
All local requests therefore share one owner context, while broker credentials
remain managed by the broker adapters and account registry.
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LocalContext:
    owner_id: str = "local"


def get_local_context(*_args: Any, **_kwargs: Any) -> LocalContext:
    """Return the sole local operator context; request headers are ignored."""
    return LocalContext()


def get_local_owner(*_args: Any, **_kwargs: Any) -> str:
    """Return the fixed owner key used for local state and broker accounts."""
    return "local"

