#!/usr/bin/env bash
# PreToolUse guard for Bash. Exit 2 blocks the command and shows stderr to Claude.
#  - git push: never a force-push, never the local backup branch.
#  - git commit: Claude is never a contributor (co-author line, author or committer); lint, tests and the mock holdout must pass.
#  - .env holds live keys: it may be sourced, never printed, copied or sent.
cmd=$(jq -r '.tool_input.command // ""')
cd "${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel)}" || exit 1

# Sourcing is the one allowed use; any other mention of .env (or .env.local etc.) is blocked.
rest=$(printf '%s' "$cmd" | sed -E 's/(source|\.)[[:space:]]+(\.\/)?\.env([[:space:];&|]|$)/\3/g; s/\.env\.example//g')
if printf '%s' "$rest" | grep -Eq '(^|[^A-Za-z0-9_-])\.env([^A-Za-z0-9_-]|$)'; then
  echo "Blocked: .env holds live keys. Load it with 'set -a; source .env; set +a'; never print, copy or send it." >&2; exit 2
fi

if printf '%s' "$cmd" | grep -Eq '(^|[;&|[:space:]])git([[:space:]]+-[cC][[:space:]]+[^[:space:]]+)*[[:space:]]+push([[:space:]]|$)'; then
  push=$(printf '%s' "$cmd" | grep -Eo 'git([[:space:]]+-[cC][[:space:]]+[^[:space:]]+)*[[:space:]]+push[^;&|]*')
  if printf '%s' "$push" | grep -q 'backup/trusted-core-before-rewrite'; then
    echo "Blocked: backup/trusted-core-before-rewrite is local only and is never pushed." >&2; exit 2
  fi
  if printf '%s' "$push" | grep -Eq '(^|[[:space:]])(--force|--force-with-lease|--force-if-includes|-f|--mirror)([=[:space:]]|$)|[[:space:]]\+[^[:space:]]'; then
    echo "Blocked: force-pushes are never allowed on this project." >&2; exit 2
  fi
fi

if printf '%s' "$cmd" | grep -Eq '(^|[;&|[:space:]])git([[:space:]]+-[cC][[:space:]]+[^[:space:]]+)*[[:space:]]+commit([[:space:]]|$)'; then
  if printf '%s' "$cmd" | grep -Eiq 'co-authored-by|generated with claude code'; then
    echo "Blocked: commit messages carry no AI co-author or 'Generated with' lines." >&2; exit 2
  fi
  # Claude is never shown as a contributor: not in a message file, not as author or committer.
  msgfile=$(printf '%s' "$cmd" | sed -nE 's/.*[[:space:]](-F|--file)[=[:space:]]*["'"'"']?([^"'"'"'[:space:];&|]+).*/\2/p' | head -1)
  if [ -n "$msgfile" ] && [ -f "$msgfile" ] && grep -Eiq 'co-authored-by|generated with .*claude' "$msgfile"; then
    echo "Blocked: the commit message file has an AI co-author or 'Generated with' line." >&2; exit 2
  fi
  who="$(git var GIT_AUTHOR_IDENT 2>/dev/null) $(git var GIT_COMMITTER_IDENT 2>/dev/null) $(printf '%s' "$cmd" | grep -Eio '(--author|user\.(name|email)|GIT_(AUTHOR|COMMITTER)_(NAME|EMAIL))[=[:space:]]*("[^"]*"|'"'"'[^'"'"']*'"'"'|[^[:space:]]+)')"
  if printf '%s' "$who" | grep -Eiq 'claude|anthropic'; then
    echo "Blocked: Claude is never the author or committer; commit as the person who owns the work." >&2; exit 2
  fi
  export PYTHONPATH=src
  sqlfiles="src/secure_query/kernel/sql_validate.py src/secure_query/kernel/filters.py src/secure_query/kernel/limits.py src/secure_query/kernel/metrics.py src/secure_query/kernel/row_filters.py src/secure_query/engine/execute.py src/secure_query/engine/postgres.py src/secure_query/engine/databricks.py"
  for f in $sqlfiles; do
    [ -f "$f" ] || { echo "Blocked: .claude/hooks/guard.sh checks $f, which does not exist; update its list." >&2; exit 2; }
  done
  if grep -E 'f["'"'"'].*\b(SELECT|INSERT|UPDATE|DELETE)\b' $sqlfiles >&2; then
    echo "Blocked: SQL keyword inside an f-string on the compile path (CI rejects it)." >&2; exit 2
  fi
  out=$( { .venv/bin/ruff check . && .venv/bin/pytest -q -x \
           && .venv/bin/python -m secure_query.evals.run --split holdout --provider mock; } 2>&1 )
  if [ $? -ne 0 ]; then
    { echo "Blocked: pre-commit checks failed (ruff, pytest, mock holdout). Last lines:"; printf '%s\n' "$out" | tail -25; } >&2
    exit 2
  fi
fi
exit 0
