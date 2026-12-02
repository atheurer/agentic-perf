#!/usr/bin/env bash
# Install git hooks and verify development environment.
# Run this once after cloning the repository.
#
# Installs the development dependencies, then the git hooks (deterministic
# checks: lint, scoped tests, and the soft guidance checks), and verifies both
# before declaring success. A failure at any step reports what is missing and
# what to do next, so a half-set-up environment is never silent.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "=== agentic-perf Developer Setup ==="
echo ""

# Check required tools
echo "Step 1: Checking required tools..."
missing_tools=()

if ! command -v python3 &>/dev/null; then
    missing_tools+=("python3")
fi

if ! command -v git &>/dev/null; then
    missing_tools+=("git")
fi

if [ ${#missing_tools[@]} -gt 0 ]; then
    echo "ERROR: Missing required tools: ${missing_tools[*]}"
    echo ""
    echo "Required:"
    echo "  - Python 3.12+"
    echo "  - Git"
    exit 1
fi

# Check Python version
python_version=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
echo "  Python: ${python_version}"

if python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" 2>/dev/null; then
    echo "  ✓ Python version OK"
else
    echo "  ✗ Python 3.12+ required (found ${python_version})"
    exit 1
fi

echo ""
echo "Step 2: Installing dev dependencies..."
python3 -m pip install --no-deps -r "${repo_root}/requirements-dev.lock" --quiet
python3 -m pip install --no-deps -e "${repo_root}" --quiet

echo ""
echo "Step 3: Checking dependencies..."
python3 "${repo_root}/scripts/dependency_preflight.py"
python3 -m pip check

# Dependencies are in place before hooks go live, so a commit between a failed
# install and a successful one does not hit a hook whose tools are missing.
echo ""
echo "Step 4: Installing git hooks..."
"${repo_root}/.githooks/setup-hooks.sh"

echo ""
echo "Step 5: Verifying the checks..."
hook_path="$(git -C "${repo_root}" config --get core.hooksPath || true)"
if [[ "${hook_path}" != ".githooks" && "${hook_path}" != "${repo_root}/.githooks" ]]; then
    echo "  ✗ hooks are not active (core.hooksPath is '${hook_path:-unset}')"
    exit 1
fi
echo "  ✓ hooks are active (${hook_path})"

if ! command -v ruff &>/dev/null; then
    echo "  ✗ ruff is not on PATH; reinstall dependencies (step 2) or fix PATH"
    exit 1
fi
echo "  ✓ ruff is available ($(ruff --version 2>/dev/null || echo unknown))"

if [[ ! -x "${repo_root}/scripts/ai-attribution" ]]; then
    echo "  ✗ scripts/ai-attribution is not executable"
    exit 1
fi
echo "  ✓ scripts/ai-attribution is present"

echo ""
echo "✓ Developer setup complete."
echo ""
echo "Your commits are now checked before they land:"
echo "  - ruff lint and scoped tests for staged Python files (blocking)"
echo "  - AI attribution: AI-assisted-by trailers are added automatically on"
echo "    harnesses that report the model (Pi); on Claude Code and Codex see"
echo "    docs/development.md, \"AI attribution\", for the one-time approval"
echo "  - soft warnings (never block): scope-check (modularity), context-check"
echo "    (guidance size), test-guard (changed tests), guidance-check (prose"
echo "    that could be code)"
echo ""
echo "Next steps:"
echo "  1. Run ./scripts/validate.sh to verify everything works"
echo "  2. Read AGENTS.md for AI-assisted development guidelines"
