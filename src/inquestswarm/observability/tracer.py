"""Tracing of one investigation run, behind one small interface.

``Tracer`` is a null object: every method does nothing, so the workflow, the gateway and the MCP client call it unconditionally and a
run without Langfuse behaves exactly as before. ``LangfuseTracer`` implements it with the Langfuse SDK. The rest of the code never
imports ``langfuse``.

What a trace of one run contains (one Langfuse trace, one ``run_id``):

    investigation <case>                  the run: model, budget, final status, tokens, elapsed time
      agent  lead_investigator:plan       one observation per agent task (plan, T1..., route, review-N, report)
        generation  <agent>:<phase>       one per model attempt: model, parameters, messages, usage, finish reason, errors
        tool        <mcp tool>            one per MCP tool call: role, arguments, evidence id, rows, duration, errors
        event       delegation, ...       handoffs (delegation, referral, dismissal, revision) and other notable steps

The ``run_id`` is the Langfuse session id, part of the trace name and the seed of the trace id, so the CLI output, the logs and the
trace can be matched in both directions. Every string that leaves the process goes through ``Redactor`` first. A failure inside the
tracing code is logged and swallowed: tracing must never change the outcome of an investigation.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from contextvars import ContextVar
from typing import Any

from inquestswarm.observability.redact import Redactor

logger = logging.getLogger("inquestswarm.observability")

ERROR, WARNING = "ERROR", "WARNING"
# Events that are kept in the Langfuse trace as observations of their own. The ones that duplicate a span (task start/end, the tool
# calls, the run itself) are left out: the span already carries their data and timing.
SPANNED_EVENTS = frozenset({"run_start", "run_end", "task_start", "task_end", "tool_selected", "tool_result"})
HANDOFF_EVENTS = frozenset({"delegation", "referral_raised", "referral_lookup", "referral_duplicate", "referral_dismissed",
                            "referral_skipped", "referral_unresolved", "dismissal_overruled", "revision_requested",
                            "coverage_gap", "finding_withdrawn"})


class Handle:
    """One open observation. ``finish`` ends it (once); ``close`` ends it as unfinished if nobody did."""

    def finish(self, output: Any = None, *, level: str | None = None, message: str | None = None,
               usage: Mapping[str, int] | None = None, metadata: Mapping[str, Any] | None = None) -> None:
        return None

    def close(self) -> None:
        return None


NULL_HANDLE = Handle()


class Tracer:
    """The no-op tracer and the interface of every tracer."""

    enabled = False
    trace_id: str | None = None
    description = "off"

    def run(self, run_id: str, **info: Any) -> AbstractContextManager[Handle]:
        return contextlib.nullcontext(NULL_HANDLE)

    def agent(self, name: str, **metadata: Any) -> AbstractContextManager[Handle]:
        return contextlib.nullcontext(NULL_HANDLE)

    def generation(self, name: str, *, model: str, messages: Any, params: Mapping[str, Any],
                   metadata: Mapping[str, Any] | None = None) -> Handle:
        return NULL_HANDLE

    def tool(self, name: str, arguments: Mapping[str, Any], **metadata: Any) -> Handle:
        return NULL_HANDLE

    def event(self, name: str, *, level: str | None = None, **metadata: Any) -> None:
        return None

    def flush(self) -> None:
        return None

    def shutdown(self) -> None:
        return None


NullTracer = Tracer


def _guarded(method: Callable[..., Any]) -> Callable[..., Any]:
    """Run a tracing method; on any error log it once per method and return a harmless result."""

    def wrapper(self: LangfuseTracer, *args: Any, **kwargs: Any) -> Any:
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            self._note_failure(method.__name__, exc)
            return NULL_HANDLE if method.__name__ in {"generation", "tool"} else None

    wrapper.__name__ = method.__name__
    return wrapper


class _LangfuseHandle(Handle):
    def __init__(self, tracer: LangfuseTracer, observation: Any, label: str) -> None:
        self._tracer, self._obs, self._label, self._ended = tracer, observation, label, False

    def finish(self, output: Any = None, *, level: str | None = None, message: str | None = None,
               usage: Mapping[str, int] | None = None, metadata: Mapping[str, Any] | None = None) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            r = self._tracer.redactor
            fields: dict[str, Any] = {}
            if output is not None:
                fields["output"] = r.value(output)
            if level:
                fields["level"] = level
            if message:
                fields["status_message"] = r.text(str(message))[:500]
            if usage:
                fields["usage_details"] = dict(usage)
            if metadata:
                fields["metadata"] = r.value(dict(metadata))
            if fields:
                self._obs.update(**fields)
        except Exception as exc:
            self._tracer._note_failure(f"{self._label}.finish", exc)
        finally:
            try:
                self._obs.end()
            except Exception as exc:
                self._tracer._note_failure(f"{self._label}.end", exc)

    def close(self) -> None:
        self.finish(level=WARNING, message="observation was not finished by its owner")


class LangfuseTracer(Tracer):
    enabled = True

    def __init__(self, client: Any, *, redactor: Redactor, host: str = "", propagate: Callable[..., Any] | None = None) -> None:
        self.client, self.redactor, self.host = client, redactor, host
        self._propagate = propagate
        self._root: Any = None
        self._current: ContextVar[Any] = ContextVar("inquestswarm_langfuse_parent", default=None)
        self._failed: set[str] = set()
        self.trace_id = None
        self.description = f"Langfuse ({host or 'default host'})"

    # --- construction ---------------------------------------------------------------------------------

    @classmethod
    def create(cls, *, public_key: str, secret_key: str, host: str = "", env: Mapping[str, str] | None = None, **client_options: Any) -> LangfuseTracer:
        """Build the SDK client. ``client_options`` pass through to ``Langfuse`` (tests inject a span exporter and a tracer provider)."""
        from langfuse import Langfuse, propagate_attributes

        ensure_otel_enabled()
        redactor = Redactor.from_env(env if env is not None else os.environ, extra=[secret_key, public_key])
        options: dict[str, Any] = {"public_key": public_key, "secret_key": secret_key, "mask": redactor, **client_options}
        if host:
            options["base_url"] = host
        return cls(Langfuse(**options), redactor=redactor, host=host, propagate=propagate_attributes)

    def _note_failure(self, where: str, exc: Exception) -> None:
        if where not in self._failed:  # once per place: a broken backend must not flood the log
            self._failed.add(where)
            logger.warning("langfuse tracing failed in %s (%s: %s); the investigation continues", where, type(exc).__name__, str(exc)[:160])

    # --- helpers --------------------------------------------------------------------------------------

    def _parent(self) -> Any:
        return self._current.get() or self._root

    def _start(self, name: str, as_type: str, **fields: Any) -> Any:
        r = self.redactor
        safe = {k: (r.value(v) if k in {"input", "metadata", "model_parameters"} else v) for k, v in fields.items() if v is not None}
        return self._parent().start_observation(name=r.text(name), as_type=as_type, **safe)

    # --- the run and the agents -----------------------------------------------------------------------

    @contextlib.contextmanager
    def run(self, run_id: str, **info: Any) -> Iterator[Handle]:
        """The root of the trace. Everything started inside it, in any asyncio task, belongs to the same trace."""
        stack = contextlib.ExitStack()
        try:
            from langfuse import Langfuse

            self.trace_id = Langfuse.create_trace_id(seed=run_id)  # deterministic: the run ID finds the trace
            if self._propagate:  # trace-level attributes bypass the SDK's mask, so they are cleaned (and bounded to 200 characters) here
                clean = lambda value: self.redactor.text(str(value))[:200]  # noqa: E731
                stack.enter_context(self._propagate(
                    session_id=clean(run_id), trace_name=clean(f"inquestswarm {run_id}"), tags=["inquestswarm", clean(f"case:{info.get('case_id')}")],
                    metadata={"run_id": clean(run_id), "case_id": clean(info.get("case_id")), "model": clean(info.get("model"))}))
            root = self.client.start_observation(
                trace_context={"trace_id": self.trace_id}, name=f"investigation {info.get('case_id')}", as_type="span",
                input=self.redactor.value(info), metadata=self.redactor.value({"run_id": run_id}))
            handle = _LangfuseHandle(self, root, "run")
            self._root = root
            token = self._current.set(root)
        except Exception as exc:
            self._note_failure("run", exc)
            self.trace_id = None  # this run has no trace
            stack.close()
            yield NULL_HANDLE
            return
        logger.info("run_id=%s langfuse_trace_id=%s tracing on (%s)", run_id, self.trace_id, self.description)
        try:
            yield handle
        except BaseException as exc:
            handle.finish(level=ERROR, message=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            handle.close()
            self._current.reset(token)
            self._root = None  # an observation made after the run must not join its trace
            stack.close()

    @contextlib.contextmanager
    def agent(self, name: str, **metadata: Any) -> Iterator[Handle]:
        """One agent task or node as a child of the current observation; model calls and tools started inside nest under it."""
        try:
            if self._parent() is None:
                raise LookupError("no run is active")
            handle = _LangfuseHandle(self, self._start(name, "agent", metadata=metadata), name)
            token = self._current.set(handle._obs)
        except Exception as exc:
            self._note_failure("agent", exc)
            yield NULL_HANDLE
            return
        try:
            yield handle
        except BaseException as exc:
            handle.finish(level=ERROR, message=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            handle.close()
            self._current.reset(token)

    # --- leaves ---------------------------------------------------------------------------------------

    @_guarded
    def generation(self, name: str, *, model: str, messages: Any, params: Mapping[str, Any],
                   metadata: Mapping[str, Any] | None = None) -> Handle:
        if self._parent() is None:
            return NULL_HANDLE
        observation = self._start(name, "generation", model=model, input=messages, model_parameters=dict(params),
                                  metadata=dict(metadata or {}))
        return _LangfuseHandle(self, observation, "generation")

    @_guarded
    def tool(self, name: str, arguments: Mapping[str, Any], **metadata: Any) -> Handle:
        if self._parent() is None:
            return NULL_HANDLE
        return _LangfuseHandle(self, self._start(name, "tool", input=dict(arguments), metadata=metadata), "tool")

    @_guarded
    def event(self, name: str, *, level: str | None = None, **metadata: Any) -> None:
        if self._parent() is None:
            return
        meta = dict(metadata)
        if name in HANDOFF_EVENTS:
            meta["kind"] = "handoff"
        self._start(name, "event", metadata=meta, level=level)  # the SDK ends an event at once

    # --- delivery -------------------------------------------------------------------------------------

    def flush(self) -> None:
        try:
            self.client.flush()
        except Exception as exc:
            self._note_failure("flush", exc)

    def shutdown(self) -> None:
        try:
            self.client.shutdown()
        except Exception as exc:
            self._note_failure("shutdown", exc)


def ensure_otel_enabled() -> None:
    """Langfuse exports through OpenTelemetry, which stays silent when ``OTEL_SDK_DISABLED=true``.

    ``.env.example`` used to set it to keep third-party telemetry off for CrewAI. For the Langfuse path it would switch tracing off
    without a word, so it is cleared for this process; CrewAI's own telemetry has its own switch (``CREWAI_DISABLE_TELEMETRY``).
    """
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        logger.info("OTEL_SDK_DISABLED=true would silence Langfuse tracing; clearing it for this process")
        os.environ["OTEL_SDK_DISABLED"] = "false"


def build_tracer(env: Mapping[str, str], *, disabled: bool = False) -> Tracer:
    """The Langfuse tracer when both keys are configured, otherwise the null tracer (never an error: tracing is optional to run)."""
    if disabled:
        tracer = Tracer()
        tracer.description = "off (disabled by option)"
        return tracer
    public_key, secret_key = env.get("LANGFUSE_PUBLIC_KEY", ""), env.get("LANGFUSE_SECRET_KEY", "")
    if not (public_key and secret_key):
        tracer = Tracer()
        tracer.description = "off (LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are not both set)"
        return tracer
    host = env.get("LANGFUSE_HOST") or env.get("LANGFUSE_BASE_URL") or ""
    try:
        return LangfuseTracer.create(public_key=public_key, secret_key=secret_key, host=host, env=env)
    except Exception as exc:  # a misconfigured client must not stop the investigation
        logger.warning("langfuse tracing could not start (%s: %s); continuing without it", type(exc).__name__, str(exc)[:160])
        tracer = Tracer()
        tracer.description = f"off (could not start: {type(exc).__name__})"
        return tracer
