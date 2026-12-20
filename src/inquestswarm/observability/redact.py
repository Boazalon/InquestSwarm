"""Secret protection for everything that leaves the process as a trace.

The repository is public and a trace is stored by a third party, so nothing that looks like a credential may be sent. Three layers:

1. exact values: every environment variable whose name says "key", "secret", "token", "password" or "credential" (value of at least 8
   characters), plus any value passed in explicitly, is replaced wherever it appears inside a string;
2. shapes: well-known credential formats (OpenRouter and Langfuse keys, ``Bearer`` / ``Basic`` authorization values) are replaced
   even when the value was never in the environment;
3. names: the value of a mapping key such as ``authorization``, ``api_key`` or ``password`` is replaced whatever it contains.

Long strings are cut (a trace is not a log archive). Redaction never raises: a value it cannot handle becomes its ``repr`` cut short.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"
MAX_STRING = 6000
MAX_ITEMS = 60
MAX_DEPTH = 8

_SECRET_ENV_NAME = re.compile(r"(?i)(api[_-]?key|app[_-]?key|secret|token|passw|credential)")
_SECRET_KEY_NAME = re.compile(r"(?i)^(authorization|proxy-authorization|x-api-key|api[_-]?key|apikey|secret|password|passwd|"
                              r"credentials?|.*_secret|.*_password|.*_api_key|access_token|refresh_token|auth_token|id_token|"
                              r"bearer|.*_secret_key)$")
_SHAPES = tuple(re.compile(p) for p in (
    r"sk-or-v1-[A-Za-z0-9]{6,}",  # OpenRouter
    r"[sp]k-lf-[A-Za-z0-9-]{6,}",  # Langfuse secret / public key
    r"sk-[A-Za-z0-9_-]{20,}",  # OpenAI-style keys
    r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}",
    r"(?i)\bBasic\s+[A-Za-z0-9+/=]{12,}",
))


class Redactor:
    """Callable with the signature Langfuse expects for ``mask`` (``mask(data=...)``), also usable directly."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        # longest first, so a secret that contains another one is replaced as a whole
        self._secrets = sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True)

    @classmethod
    def from_env(cls, env: Mapping[str, str], extra: Iterable[str] = ()) -> Redactor:
        found = [v for k, v in env.items() if _SECRET_ENV_NAME.search(k) and v]
        return cls([*found, *extra])

    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, REDACTED)
        for shape in _SHAPES:
            value = shape.sub(REDACTED, value)
        if len(value) > MAX_STRING:
            value = f"{value[:MAX_STRING]}...[{len(value) - MAX_STRING} more characters cut]"
        return value

    def value(self, data: Any, _depth: int = 0) -> Any:
        """A copy of ``data`` that is safe to send: strings cleaned, secret-named keys blanked, size bounded."""
        try:
            if isinstance(data, str):
                return self.text(data)
            if data is None or isinstance(data, (bool, int, float)):
                return data
            if _depth >= MAX_DEPTH:
                return self.text(repr(data)[:200])
            if isinstance(data, Mapping):
                out: dict[str, Any] = {}
                for i, (k, v) in enumerate(data.items()):
                    if i >= MAX_ITEMS:
                        out["..."] = f"{len(data) - MAX_ITEMS} more keys cut"
                        break
                    key = self.text(str(k))
                    out[key] = REDACTED if _SECRET_KEY_NAME.match(str(k)) and v else self.value(v, _depth + 1)
                return out
            if isinstance(data, (list, tuple, set, frozenset)):
                items = [self.value(v, _depth + 1) for v in list(data)[:MAX_ITEMS]]
                if len(data) > MAX_ITEMS:
                    items.append(f"... {len(data) - MAX_ITEMS} more items cut")
                return items
            if hasattr(data, "model_dump"):  # pydantic models
                return self.value(data.model_dump(), _depth + 1)
            return self.text(repr(data)[:500])
        except Exception:  # redaction must never be the reason a run fails, nor let the raw value through
            return REDACTED

    def __call__(self, *, data: Any, **_: Any) -> Any:
        return self.value(data)
