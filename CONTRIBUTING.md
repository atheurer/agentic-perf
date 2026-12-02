# Contributing to agentic-perf

## Quick Start

```bash
git clone https://github.com/dustinblack/agentic-perf.git
cd agentic-perf
./scripts/dev-setup.sh    # Install hooks + dev dependencies
./scripts/validate.sh     # Verify everything works
```

`scripts/dev-setup.sh` installs the hashed development lockfile, installs the
project without resolving dependencies separately, and runs both the dependency
preflight and `pip check`. Keep local and CI environments tied to that lockfile.

## Development Workflow

1. **Create a feature branch** from `main`
2. **Make changes** — write tests alongside code, update docs
3. **Commit** — the pre-commit hook validates what you staged
   ([details](docs/development.md#hooks-and-validation)).
4. **Push and open a PR**

## AI-Assisted Development

We embrace AI-assisted development. This project is built with AI coding
agents, and we encourage contributors to use AI tools effectively.

**Required:**
- Tag AI-assisted commits with `AI-assisted-by:` (see
  [docs/development.md](docs/development.md#ai-attribution)); never use a
  placeholder or an example value.
- Review all AI-generated code before committing — you are responsible
  for what you submit
- Follow [AGENTS.md](AGENTS.md) standards — AI agents working on this
  project should read it first

**Git hooks enforce quality automatically.** When a check fails the commit is
rejected; the agent (or human) sees the output, fixes it, and commits again. The
hook also prints soft warnings that never block a commit: `scope-check` for new
code that is not modular and `context-check` for guidance that outgrows its size
budget. Both are described in [docs/development.md](docs/development.md#scope-check).

## Scripts

| Script | Purpose | When to use |
|---|---|---|
| `scripts/dev-setup.sh` | Install hooks + deps | Once after clone |
| `scripts/dependency_preflight.py` | Check installed OpenTelemetry and test-client versions | After dependency changes |
| `scripts/lint.sh` | Run ruff lint + format check across the repository | Full local check |
| `scripts/test.sh` | Run the full pytest suite serially with coverage | Debugging / serial check |
| `scripts/test-parallel.sh` | Run the full pytest suite with isolated workers | Full local check; CI |
| `scripts/audit.sh` | Run audit & trace verification suite | Periodic / before audit gate |
| `scripts/validate.sh` | Run lint + the full serial test suite | Manual full validation |

CI runs `scripts/lint.sh` and `scripts/test-parallel.sh`, plus security checks,
for pull requests targeting `main` or `local-pr-tests`.

## Dependency Lockfiles

Development and CI installs use `requirements-dev.lock`. Runtime deployment can
use `requirements.lock`. Regenerate both files with `pip-compile` after changing
`pyproject.toml`, then run `./scripts/dev-setup.sh` before committing:

```bash
python -m pip install pip-tools
pip-compile --generate-hashes --no-strip-extras \
  --output-file=requirements.lock pyproject.toml
pip-compile --extra=dev --extra=gemini --extra=openai \
  --extra=telemetry --extra=telemetry-export --generate-hashes \
  --no-strip-extras --output-file=requirements-dev.lock pyproject.toml
./scripts/dev-setup.sh
```

## Code Standards

- **Python 3.12+** with type hints on all function signatures
- **Line length:** 88 characters (ruff enforced)
- **Formatter:** `ruff format`
- **Linter:** `ruff check`
- **Tests:** pytest + pytest-asyncio + pytest-cov
- **Coverage:** the threshold is `fail_under` in `pyproject.toml`

See [AGENTS.md](AGENTS.md) for the core rules and a map to the detailed
docs; key file paths are in [docs/development.md](docs/development.md#key-file-paths).

## Reviewing Changes

See [docs/reviewing.md](docs/reviewing.md) for project-specific guidance on
reviewing orchestration, configuration, and agent workflow changes.

## Agent Skills

Repository-scoped contributor skills live under `.agents/skills/`. They are
separate from `skills/`, which contains runtime capabilities loaded by
agentic-perf agents. Each is a short pointer into the docs plus a helper
script; the docs hold the guidance, so it works without a skill-aware harness.
How all of this is organized and maintained: [docs/agent-context.md](docs/agent-context.md).

- [PR cycle](.agents/skills/agentic-perf-pr-cycle/SKILL.md) —
  `pr-cycle` reports PR and check state; the workflow is in
  [docs/pr-workflow.md](docs/pr-workflow.md).
- [Orchestration development](.agents/skills/agentic-perf-orchestration/SKILL.md)
  — `trace-contract` lists where a contract name appears; the review criteria
  are in [docs/reviewing.md](docs/reviewing.md).

## Commit Messages

Use conventional commits with thorough descriptions:

```
type(scope): brief description

Detailed explanation of the change, rationale, and trade-offs.

Closes #N
```

AI-assisted commits get their `AI-assisted-by:` trailer from
`scripts/ai-attribution mark`; do not write it by hand.

**Types:** `feat`, `fix`, `docs`, `test`, `refactor`, `chore`

## Adding a Benchmark Harness

The project's design is validated by how easy it is to add a new harness.
See [docs/adding-a-harness.md](docs/adding-a-harness.md) for the guide.
If adding a harness requires changing agent prompts or the orchestrator,
something is in the wrong layer.

## License

By contributing, you agree that your contributions will be licensed
under the Apache License 2.0.
