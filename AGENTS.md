# InquestSwarm — Agent Instructions

## Project
InquestSwarm is a multi-agent investigation system (Python CLI). Given a discrepancy between organizational data sources, a team of at least five agents investigates it, tests hypotheses and produces an evidence-based explanation. The engineering focus is applied AI engineering (agent coordination, tools, tracing, budget control, monitoring), not BI dashboards.

This is **Assignment 3, Exercise 2** of "Advanced Systems Development Using AI" (2026–2027). Scope: only this exercise. Do not touch other exercises or repositories.

## Source of truth
- The official Assignment 3 PDF (Exercise 2, pp. 5–8; video checklist; Submission, p. 11) is authoritative. It is not stored in this repo.
- Keep a short requirements record (source page/milestone, mandatory vs optional, acceptance condition, status, evidence) in `docs/`. Record interpretations of ambiguous wording and get approval before relying on them.
- Mandatory behavior, its verification, the video and the submission come first. Optional challenges and polish come last.

## Engineering and verification principles
- Simplest complete workflow that meets a requirement. Add a library, service or layer only for a concrete requirement or risk. Prefer deterministic code for validation and rule-based work; isolate external dependencies behind small interfaces.
- Before committing to a design, run the smallest feasibility check on the riskiest path (access, quota, region, hardware, model features).
- Match each check to a claim: unit (local rules), integration (component contracts), end-to-end (user path), acceptance (task result). A test double proves controlled behavior only; a real run is needed for provider behavior. Report the exact level and real outcome.
- Cover invalid/empty input, malformed model output, timeouts, quota exhaustion and partial failure. Report success only when the task check passes.
- Freeze experiment conditions (inputs, expected results, model/prompt settings, limits, cache policy) before a measured run. Keep expected answers out of prompts. Record failed runs and mark unavailable measurements. Save only evidence needed to reproduce a claim, labeled live / mocked / historical / pending, with date, revision and settings.
- Use the `logging` library from the first working path: timestamps, levels, run ID, component/tool/model, durations, exception details. Never `print` alone for diagnostics. Use one run ID across CLI output, logs, Langfuse and Datadog.
- Distinguish written, tested, verified and demonstrated. Never claim something works without running it.

## Git
- Work on `main`. Commit and push after every meaningful, verified change; one logical change per commit.
- Professional English Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`, `refactor:`, `chore:`). Describe what changed and why. **No milestone numbers** in messages.
- Author and committer: Boaz Alon. **No AI co-author trailers** or AI attribution of any kind.
- Never force-push or rewrite history without explicit approval.
- Changing repository visibility or collaborators requires approval. The repo is intentionally **public**.

## Secrets (the repository is public)
- Never commit secrets, API keys, tokens, `.env`, traces or logs containing them, or personal/career information.
- Keys live only in environment variables or an ignored `.env`. Commit `.env.example` with empty values.
- Keep secrets out of prompts, logs, traces, metrics tags, recordings and the submission ZIP. Check `git diff --staged` before every commit.

## Budget
- The course OpenRouter key has a limited balance shared with Assignment 4. Check balance before and after experiments and agree an allowance first.
- Use free or inexpensive tool-calling models, small inputs, output-token limits, timeouts and bounded retries. Count every model call, including retries and concurrent ones.
- No paid or external API calls, model inference, large downloads or dependency installs without explicit approval. Disk is tight; check free space first. All required services must work without a credit card.

## Approval required
Architecture and framework choice, task/domain choice, agent roles, model choice, new dependencies, spending budget, destructive operations, publication, visibility/collaborator changes. Present options with trade-offs and a recommendation first.

## Environment
- Python 3.12 (subject to dependency checks), `uv` for environments, Apple Silicon (arm64), 8 GB RAM.

## Communication
Reports to the student are in concise Hebrew; code, identifiers, commit messages and technical terms stay in English. Explain unfamiliar tools and significant trade-offs. Report changes and files, commands with actual outcomes, verified vs open requirements, Git state and the proposed next step.
