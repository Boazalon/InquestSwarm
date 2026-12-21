"""The LangGraph / CrewAI comparison: three identical cases in each framework, judged and saved.

    uv run --group comparison --env-file .env python -m inquestswarm.evaluation.compare --model <model>

Every run is one Langfuse trace with its own run ID, and its trace ID is saved with the result. A live comparison does
not start without the Langfuse keys, unless ``--no-langfuse`` says so.

Each of the six runs gets its own gateway, budget of 12 model-call attempts, MCP server and investigation state.
The runs alternate between the frameworks, so a slow period at the provider does not fall on one side only. The
ground truth is read after each run, by the same deterministic scorer as the application.

Results go to ``<out>/<comparison id>/``: ``results.json`` (conditions and every run) and ``summary.md``. Each run has
its own log under ``--log-dir``. Results produced with an injected model are labelled ``mocked``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, TextIO

from inquestswarm.comparison.case_run import BUDGET_PER_RUN, comparison_config
from inquestswarm.comparison.execute import CASES, FRAMEWORK_MODULES, Case, ComparisonResult, execute
from inquestswarm.evaluation.cli import (
    DEFAULT_DB,
    DEFAULT_MODEL,
    EXIT_FAILED,
    EXIT_PASSED,
    EXIT_SETUP,
    GatewayFactory,
    SetupError,
    gateway_factory_from_env,
    new_run_id,
)
from inquestswarm.evaluation.judge import DEFAULT_EXPECTED, Judgment, judge
from inquestswarm.llm import CallBudget, ModelGateway
from inquestswarm.mcp_tools.client import McpToolbox
from inquestswarm.observability import Tracer, build_tracer

DEFAULT_OUT = "docs/evidence/comparison"


async def _run_one(framework: str, case: Case, *, gateway: ModelGateway, run_id: str, db_path: Path,
                   server_log: TextIO, tracer: Tracer) -> ComparisonResult:
    try:
        async with McpToolbox.open(db_path, run_id=run_id, errlog=server_log) as toolbox:
            return await execute(framework, case.case_id, gateway=gateway, toolbox=toolbox, run_id=run_id,
                                 controlled_flaw=case.controlled_flaw, tracer=tracer)
    finally:
        await gateway.aclose()  # this run's gateway, in this run's event loop


def _record(case: Case, result: ComparisonResult, judgment: Judgment) -> dict[str, Any]:
    u = result.usage
    return {
        "scenario": case.scenario, "case_id": case.case_id, "framework": result.framework, "run_id": result.run_id,
        "trace_id": result.trace_id, "controlled_flaw": case.controlled_flaw, "flaw_injected": result.controlled_flaw, "status": result.status,
        "error": result.error, "task_success": judgment.verdict, "judgment": judgment.reason,
        "calls": result.calls, "denied_calls": result.denied, "successful_calls": u.calls,
        "prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens, "reasoning_tokens": u.reasoning_tokens,
        "total_tokens": u.total_tokens, "truncated_replies": u.truncated_replies, "model_seconds": round(u.model_seconds, 2),
        "elapsed_s": round(result.elapsed_s, 2), "revisions": result.revisions,
        "handoffs": [asdict(h) for h in result.handoffs], "answer": result.answer, "problems": result.problems,
        "tool_failures": result.tool_failures,
        "verdicts": [v.model_dump() for r in result.reviews for v in r.verdicts],
        "findings": [f.model_dump() for f in result.findings],
        "calls_by_agent": {a: {"calls": t.calls, "total_tokens": t.total_tokens} for a, t in result.usage_by_agent.items()},
    }


def _git_revision() -> str:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], capture_output=True, text=True, cwd=Path(__file__).parent,
                              check=False).stdout.strip()

    head = git("rev-parse", "--short", "HEAD") or "unknown"
    return f"{head} (uncommitted changes)" if git("status", "--porcelain", "--untracked-files=no") else head


def _conditions(model: str, db_path: Path) -> dict[str, Any]:
    config = comparison_config()
    return {"model": model, "budget_per_run": BUDGET_PER_RUN, "max_output_tokens": config.max_tokens, "temperature": 0.0,
            "max_revision_rounds": config.max_rounds, "max_repairs": config.max_repairs,
            "max_task_steps": config.max_task_steps, "gateway_attempts_per_call": 2, "database": db_path.name,
            "git_revision": _git_revision(),
            "versions": {p: version(p) for p in ("langgraph", "crewai", "openai", "mcp")}}


def _summary(saved: dict[str, Any]) -> str:
    c = saved["conditions"]
    lines = [f"# Framework comparison {saved['comparison_id']}", "",
             f"Label: **{saved['label']}**. Started {saved['started_at']}. Model `{c['model']}`, budget {c['budget_per_run']} calls "
             f"per run, {c['max_output_tokens']} output tokens, temperature {c['temperature']}, revision `{c['git_revision']}`, "
             f"langgraph {c['versions']['langgraph']}, crewai {c['versions']['crewai']}.", "",
             "Calls include provider retries. Tokens are those of successful calls. Elapsed is the wall time of the investigation, "
             "without starting the MCP server.", "",
             "| Case | Framework | Task success | Status | Calls | Prompt tok | Completion tok | Total tok | Elapsed s | Revisions "
             "| Langfuse trace ID |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in saved["runs"]:
        flaw = " (flaw)" if r["flaw_injected"] else ""
        lines.append(f"| {r['scenario']} | {r['framework']}{flaw} | {r['task_success']} | {r['status']} | {r['calls']} | "
                     f"{r['prompt_tokens']} | {r['completion_tokens']} | {r['total_tokens']} | {r['elapsed_s']} | {r['revisions']} | "
                     f"{r['trace_id'] or 'off'} |")
    lines += ["", "| Framework | Passed | Calls | Total tok | Elapsed s |", "|---|---|---|---|---|"]
    for framework in FRAMEWORK_MODULES:
        runs = [r for r in saved["runs"] if r["framework"] == framework]
        if runs:
            lines.append(f"| {framework} | {sum(r['task_success'] == 'passed' for r in runs)}/{len(runs)} | "
                         f"{sum(r['calls'] for r in runs)} | {sum(r['total_tokens'] for r in runs)} | "
                         f"{round(sum(r['elapsed_s'] for r in runs), 1)} |")
    failed = [r for r in saved["runs"] if r["task_success"] != "passed"]
    if failed:
        lines += ["", "## Runs that did not pass", ""]
        lines += [f"- {r['scenario']} {r['framework']} (`{r['run_id']}`): {r['error'] or r['judgment']}" for r in failed]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, *, gateway_factory: GatewayFactory | None = None, out: TextIO | None = None,
         env: Mapping[str, str] | None = None, tracer: Tracer | None = None) -> int:
    out = out or sys.stdout
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="python -m inquestswarm.evaluation.compare", description="LangGraph vs CrewAI")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--expected", default=str(DEFAULT_EXPECTED), help="ground truth, read only after each run")
    parser.add_argument("--model", default=env.get("INQUEST_MODEL", DEFAULT_MODEL))
    parser.add_argument("--framework", choices=list(FRAMEWORK_MODULES), help="only this framework")
    parser.add_argument("--case", choices=[c.scenario for c in CASES], help="only this scenario")
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--log-dir", default="logs")
    parser.add_argument("--no-langfuse", action="store_true", help="run without tracing although the comparison requires it")
    args = parser.parse_args(argv)

    def say(text: str) -> None:
        out.write(text + "\n")
        out.flush()

    db_path = Path(args.db)
    if not db_path.exists():
        say(f"Database not found: {db_path}\nCreate it with: uv run python -m inquestswarm.synthetic.generate "
            f"--db {db_path} --expected eval/expected.json")
        return EXIT_SETUP
    try:
        factory = gateway_factory or gateway_factory_from_env(env)
    except SetupError as exc:
        say(str(exc))
        return EXIT_SETUP
    tracer = tracer if tracer is not None else build_tracer(env, disabled=args.no_langfuse)
    if gateway_factory is None and not tracer.enabled and not args.no_langfuse:  # before any call is paid for
        say(f"Langfuse tracing is {tracer.description}.\nSet LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and LANGFUSE_HOST, or pass "
            "--no-langfuse to run untraced. No model request has been sent.")
        return EXIT_SETUP

    frameworks = [args.framework] if args.framework else list(FRAMEWORK_MODULES)
    cases = [c for c in CASES if args.case in (None, c.scenario)]
    comparison_id = "cmp-" + new_run_id().removeprefix("run-")
    folder, log_dir = Path(args.out) / comparison_id, Path(args.log_dir)
    folder.mkdir(parents=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, Any] = {"comparison_id": comparison_id, "label": "mocked" if gateway_factory else "live",
                             "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
                             "conditions": _conditions(args.model, db_path), "runs": []}
    saved["conditions"]["tracing"] = "langfuse" if tracer.enabled else "off"
    say(f"Comparison {comparison_id} ({saved['label']}): {len(cases) * len(frameworks)} run(s), model {args.model}, "
        f"at most {BUDGET_PER_RUN} model calls each")
    say(f"Langfuse: {tracer.description}")

    logger = logging.getLogger("inquestswarm")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        for case in cases:
            for framework in frameworks:
                run_id = f"{comparison_id}-{case.scenario}-{framework}"
                handler = logging.FileHandler(log_dir / f"{run_id}.log")
                handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
                logger.addHandler(handler)
                try:
                    gateway = factory(CallBudget(BUDGET_PER_RUN, run_id=run_id), args.model)
                    with open(log_dir / f"{run_id}.server.log", "w") as server_log:
                        result = asyncio.run(_run_one(framework, case, gateway=gateway, run_id=run_id, db_path=db_path,
                                                      server_log=server_log, tracer=tracer))
                finally:
                    tracer.flush()  # an interrupted comparison keeps the traces of the runs it finished
                    logger.removeHandler(handler)
                    handler.close()
                judgment = judge(result, Path(args.expected))  # the ground truth is read here, after the run
                record = _record(case, result, judgment)
                saved["runs"].append(record)
                # Written after every run: an interrupted comparison keeps what it has already paid for.
                (folder / "results.json").write_text(json.dumps(saved, indent=2) + "\n")
                (folder / "summary.md").write_text(_summary(saved))
                say(f"  {case.scenario} {framework:9} task={judgment.verdict:10} status={result.status:16} calls={result.calls:2} "
                    f"tokens={record['total_tokens']:6} elapsed={record['elapsed_s']}s")
    finally:
        logger.setLevel(previous_level)
        tracer.shutdown()
    say(f"Saved: {folder / 'summary.md'}")
    return EXIT_PASSED if all(r["task_success"] == "passed" for r in saved["runs"]) else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
