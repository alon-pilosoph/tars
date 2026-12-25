#!/usr/bin/env bash
# Everything CI runs that this machine can, before a push: a failure here is one that isn't emailed. The Playwright
# tests are only run with --browser, as they need their browser (npx playwright install chromium).
#   tools/ci.sh [--browser]
set -euo pipefail
cd "$(dirname "$0")/.."
say() { printf '\n== %s\n' "$*"; }
code=(src tests tools training evals examples)

say "chat-only: no extras"
uv sync -q --frozen
uv run --frozen pytest -q tests/test_chat_only_imports.py

say "lint"
uv sync -q --frozen --all-extras
uv run ruff check "${code[@]}"
uv run ruff format --check "${code[@]}"
for f in deploy/*.sh training/*/*.sh tools/*.sh; do bash -n "$f"; done

say "security"
requirements=$(mktemp)
trap 'rm -f "$requirements"' EXIT
uv export -q --frozen --all-extras --no-group security --no-hashes --no-emit-project -o "$requirements"
# What CI ignores, read from it.
ignored=$(grep -oE -- '--ignore-vuln [A-Z0-9-]+' .github/workflows/ci.yml || true)
# shellcheck disable=SC2086 - a flag and its value, or nothing
uv run --frozen --only-group security pip-audit -r "$requirements" --no-deps --disable-pip --progress-spinner off $ignored
uv run --frozen --only-group security bandit -r src examples tools -q --severity-level medium --confidence-level medium
uv sync -q --frozen --all-extras

say "web, and the site"
(
  cd webui
  npm ci --silent
  npm run lint
  npm run format:check
  npm test
  node stamp.mjs check
  npm run build
  npm audit --omit=dev --audit-level=high
  if [ "${1:-}" = --browser ]; then
    npx playwright test -c checks/e2e.config.ts
    npx playwright test -c checks/talk.config.ts
  fi
)

say "tests"
uv run --frozen pytest -q

say "all passed"
