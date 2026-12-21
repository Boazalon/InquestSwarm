"""InquestSwarm command line: run the five-agent investigation of one case, show progress, print the report,
then judge task success against the ground truth.

    uv run python -m inquestswarm.evaluation --case INV-1001      # one case
    uv run python -m inquestswarm.evaluation                      # interactive: choose cases from a menu

It lives under ``evaluation/`` on purpose: it is the one place that may read the expected answers, and it does so only
after the workflow has finished. The workflow, the agents and the MCP tools never see them.

Real runs need OPENROUTER_API_KEY (environment only, never printed or logged) and spend model calls from the shared
budget; ``--budget`` caps every model attempt, including retries.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TextIO

from inquestswarm.evaluation.judge import DEFAULT_EXPECTED, Judgment, judge
from inquestswarm.llm import CallBudget, ModelGateway
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.mcp_tools.reconcile import open_readonly
from inquestswarm.observability import Datadog, Tracer, build_datadog, build_tracer
from inquestswarm.workflow.config import WorkflowConfig
from inquestswarm.workflow.graph import InvestigationResult, InvestigationWorkflow
from inquestswarm.workflow.report import format_event, render_report
from inquestswarm.workflow.trace import TraceEvent

DEFAULT_DB = "data/inquest.db"
DEFAULT_MODEL = "openai/gpt-oss-20b"
DEFAULT_BUDGET = 60
GatewayFactory = Callable[[CallBudget, str], ModelGateway]
EXIT_PASSED, EXIT_FAILED, EXIT_SETUP, EXIT_NOT_JUDGED = 0, 1, 2, 3


class SetupError(Exception):
    pass


def new_run_id() -> str:
    return f"run-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def gateway_factory_from_env(env: Mapping[str, str]) -> GatewayFactory:
    key = env.get("OPENROUTER_API_KEY")
    if not key:
        raise SetupError("OPENROUTER_API_KEY is not set. Export it (or use `uv run --env-file .env ...`); "
                         "it is read from the environment only. No model request has been sent.")
    base_url = env.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    return lambda budget, model: ModelGateway(budget, model=model, api_key=key, base_url=base_url)


def list_cases(db_path: Path) -> list[tuple[str, str, str]]:
    conn = open_readonly(db_path)
    try:
        return [(r["case_id"], r["period"], r["question"])
                for r in conn.execute("SELECT case_id, period, question FROM investigation_cases ORDER BY case_id")]
    finally:
        conn.close()


async def run_case(case_id: str, *, db_path: Path, gateway: ModelGateway, run_id: str, config: WorkflowConfig,
                   fault: str | None, progress: Callable[[TraceEvent], None], server_log: TextIO,
                   tracer: Tracer | None = None) -> InvestigationResult:
    tracer = tracer or Tracer()
    gateway.tracer = tracer  # the one gateway every model request passes through traces every attempt
    try:
        async with McpToolbox.open(db_path, run_id=run_id, fault=fault, errlog=server_log, tracer=tracer) as toolbox:
            workflow = InvestigationWorkflow(gateway=gateway, toolbox=toolbox, run_id=run_id, config=config, progress=progress,
                                             tracer=tracer, trace_info={"fault": fault or "none"})
            return await workflow.run(case_id)
    finally:
        await gateway.aclose()  # this run's gateway, in this run's event loop


def render_judgment(j: Judgment) -> str:
    if j.verdict == "not_judged":
        return f"TASK SUCCESS: NOT JUDGED ({j.reason})"
    lines = [f"TASK SUCCESS: {j.verdict.upper()}"]
    for name, (ok, problems) in j.checks.items():
        lines.append(f"  [{'x' if ok else ' '}] {name}" + ("" if ok else "  - " + "; ".join(problems)))
    if not j.checks:
        lines.append(f"  {j.reason}")
    return "\n".join(lines)


def _exit_code(j: Judgment) -> int:
    return {"passed": EXIT_PASSED, "failed": EXIT_FAILED}.get(j.verdict, EXIT_NOT_JUDGED)


def main(argv: list[str] | None = None, *, gateway_factory: GatewayFactory | None = None,
         input_fn: Callable[[str], str] = input, out: TextIO | None = None, env: Mapping[str, str] | None = None,
         tracer: Tracer | None = None, datadog: Datadog | None = None) -> int:
    out = out or sys.stdout
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="inquestswarm", description="Multi-agent investigation of data discrepancies")
    parser.add_argument("--case", help="case ID, e.g. INV-1001; omit for the interactive menu")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--expected", default=str(DEFAULT_EXPECTED), help="ground truth, read only after the run")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="maximum model-call attempts per run")
    parser.add_argument("--model", default=env.get("INQUEST_MODEL", DEFAULT_MODEL))
    parser.add_argument("--fault", help="controlled tool failure: make this MCP tool fail on every call")
    parser.add_argument("--controlled-flaw", action="store_true", help="inject a labelled wrong intermediate result")
    parser.add_argument("--no-langfuse", action="store_true", help="do not send a Langfuse trace even if the keys are set")
    parser.add_argument("--no-datadog", action="store_true", help="do not send logs and metrics to Datadog even if the keys are set")
    parser.add_argument("--log-dir", default="logs")
    parser.add_argument("-v", "--verbose", action="store_true", help="also write logs to stderr")
    args = parser.parse_args(argv)

    def say(text: str = "") -> None:
        out.write(text + "\n")
        out.flush()

    db_path = Path(args.db)
    if not db_path.exists():
        say(f"Database not found: {db_path}\nCreate it with: uv run python -m inquestswarm.synthetic.generate "
            f"--db {db_path} --expected eval/expected.json")
        return EXIT_SETUP
    cases = list_cases(db_path)
    known = {c[0] for c in cases}
    if args.case and args.case not in known:
        say(f"{args.case!r} is not a known case; choose one of {sorted(known)}")
        return EXIT_SETUP
    try:
        factory = gateway_factory or gateway_factory_from_env(env)
    except SetupError as exc:
        say(str(exc))
        return EXIT_SETUP
    tracer = tracer if tracer is not None else build_tracer(env, disabled=args.no_langfuse)
    datadog = datadog if datadog is not None else build_datadog(env, disabled=args.no_datadog)
    flaw = args.controlled_flaw or env.get("INQUEST_CONTROLLED_FLAW", "").strip().lower() in {"1", "true", "yes"}
    config = WorkflowConfig(controlled_flaw=flaw)

    def one_run(case_id: str) -> int:
        run_id = new_run_id()
        log_dir = Path(args.log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_dir / f"{run_id}.log")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger = logging.getLogger("inquestswarm")
        previous_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        dd_handler = datadog.log_handler(run_id)  # collects this run's records; it is posted when the run is over
        if dd_handler is not None:
            logger.addHandler(dd_handler)
        stderr_handler = None
        started = time.perf_counter()
        if args.verbose:
            stderr_handler = logging.StreamHandler(sys.stderr)
            stderr_handler.setFormatter(handler.formatter)
            logger.addHandler(stderr_handler)
        say(f"\nRun ID: {run_id}   case {case_id}   model {args.model}   budget {args.budget} model calls")
        say(f"Logs: {log_dir / (run_id + '.log')}   fault: {args.fault or 'none'}   controlled flaw: {'ON' if flaw else 'off'}")
        say(f"Langfuse: {tracer.description}")
        say(f"Datadog: {datadog.description}\n")
        budget = CallBudget(args.budget, run_id=run_id)
        gateway = factory(budget, args.model)

        def progress(event: TraceEvent) -> None:
            if (line := format_event(event)) is not None:
                say(line)

        try:
            with open(log_dir / f"{run_id}.server.log", "w") as server_log:
                result = asyncio.run(run_case(case_id, db_path=db_path, gateway=gateway, run_id=run_id, config=config,
                                              fault=args.fault, progress=progress, server_log=server_log, tracer=tracer))
            say(render_report(result))
            if tracer.enabled:
                say(f"Langfuse trace: {tracer.trace_id}   (session id and trace name carry the run ID {run_id})")
            judgment = judge(result, Path(args.expected))  # the ground truth is read here, after the run
            say("\n" + render_judgment(judgment))
            if datadog.enabled:
                say(datadog.publish_run(result, judgment.verdict) + f"   (run {run_id}; the run ID is a log attribute, never a metric tag)")
            return _exit_code(judgment)
        except Exception:
            if datadog.enabled:  # a run that dies without a result is still a run, with the final status "crashed"
                say(datadog.publish_crash(case_id, time.perf_counter() - started))
            raise
        finally:
            if dd_handler is not None:
                logger.removeHandler(dd_handler)
                say(datadog.finish_logs(dd_handler))  # posts the buffered log records
            tracer.flush()  # a short-lived process must hand its spans over before it ends
            logger.removeHandler(handler)
            handler.close()
            if stderr_handler is not None:
                logger.removeHandler(stderr_handler)
            logger.setLevel(previous_level)

    try:
        return _dispatch(args, say, one_run, cases, known, input_fn)
    finally:
        tracer.shutdown()


def _dispatch(args: argparse.Namespace, say: Callable[[str], None], one_run: Callable[[str], int],
              cases: list[tuple[str, str, str]], known: set[str], input_fn: Callable[[str], str]) -> int:
    if args.case:
        return one_run(args.case)

    say("InquestSwarm: choose a case to investigate\n")
    for case_id, period, question in cases:
        say(f"  {case_id}  {period}  {question}")
    code = EXIT_PASSED
    while True:
        try:
            choice = input_fn("\nCase ID (q to quit): ").strip()
        except EOFError:
            break
        if choice.lower() in {"q", "quit", "exit", ""}:
            break
        if not re.fullmatch(r"INV-\d{4}", choice) or choice not in known:
            say(f"{choice!r} is not a known case; choose one of {sorted(known)}")
            continue
        code = one_run(choice)
    return code


if __name__ == "__main__":
    sys.exit(main())
