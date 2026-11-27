#!/usr/bin/env bash
# Coding bot: one task -> one branch -> one PR. Never merges, never pushes to the base branch.
#
# Everything about the task arrives in env vars built by coding_jobs.launch() (already scrubbed):
#   TASK_SOURCE TASK_REF REPO BRANCH TASK_TITLE TASK_PROMPT PR_BODY [BASE_BRANCH] [CODEX_ARGS]
# Secrets: GH_PAT (push + PR), OPENAI_API_KEY (the model).
#
# The model runs as the unprivileged `node` user with a clean environment: it gets OPENAI_API_KEY
# and nothing else, can't read PID 1's environment (GH_PAT), and the clone has no stored token.
#
# Result: one JSON line in /dev/termination-log, which k8s keeps on the pod status for
# coding_jobs.status(): {"result": "pr"|"no_changes"|"failed", ...}. "no_changes" exits 0 so the
# Job isn't retried (a retry is another paid model run).
set -euo pipefail

: "${TASK_SOURCE:?missing}" "${TASK_REF:?missing}" "${REPO:?missing}" "${BRANCH:?missing}"
: "${TASK_TITLE:?missing}" "${TASK_PROMPT:?missing}" "${PR_BODY:?missing}"
: "${GH_PAT:?missing}" "${OPENAI_API_KEY:?missing}" "${GH_USER:?missing}" "${GH_EMAIL:?missing}"

TERM_LOG="${TERM_LOG:-/dev/termination-log}"   # docker runner: a file read back with docker cp
STAGE=start
result() { jq -cn "$@" > "$TERM_LOG" 2>/dev/null || true; }
trap 'rc=$?; [ $rc -ne 0 ] && result --arg s "$STAGE" --arg c "$rc" "{result:\"failed\", stage:\$s, code:(\$c|tonumber)}"' EXIT

case "$BRANCH" in bot/*) ;; *) echo "branch must start with bot/"; exit 2 ;; esac

AUTH="Authorization: Basic $(printf 'x-access-token:%s' "$GH_PAT" | base64 -w0)"
gitauth() { git -c http.extraHeader="$AUTH" "$@"; }   # token only on this command line, never in .git/config

STAGE=clone
cd /workspace
gitauth clone --quiet "https://github.com/${REPO}.git" repo
cd repo
git config --global --add safe.directory '*'
git config user.name "$GH_USER"
git config user.email "$GH_EMAIL"

BASE="${BASE_BRANCH:-}"
if [ -z "$BASE" ]; then
  BASE=$(git symbolic-ref --short refs/remotes/origin/HEAD | sed 's#^origin/##')
fi
if [ "$BRANCH" = "$BASE" ]; then echo "refusing to work on the base branch"; exit 2; fi
git checkout --quiet "$BASE"
git checkout --quiet -b "$BRANCH"

STAGE=agent
chown -R node:node /workspace/repo
# shellcheck disable=SC2086  # CODEX_ARGS is a deliberate word list
timeout --kill-after=30 "${AGENT_TIMEOUT_S:-1500}" \
  runuser -u node -- env -i HOME=/home/node PATH="$PATH" OPENAI_API_KEY="$OPENAI_API_KEY" \
  codex exec ${CODEX_ARGS:---full-auto} "$TASK_PROMPT"
chown -R root:root /workspace/repo

STAGE=commit
git add -A
if git diff --cached --quiet; then
  echo "No changes produced"
  result --arg b "$BASE" '{result:"no_changes", base:$b}'
  trap - EXIT
  exit 0
fi
git commit --quiet -m "${TASK_TITLE}" -m "Coding bot: ${TASK_SOURCE} ${TASK_REF}"
SHA=$(git rev-parse HEAD)

STAGE=push
gitauth push --quiet origin "HEAD:refs/heads/${BRANCH}"

STAGE=pr
PR=$(curl -fsSL -X POST \
  -H "Authorization: Bearer ${GH_PAT}" -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${REPO}/pulls" \
  -d "$(jq -n --arg t "$TASK_TITLE" --arg h "$BRANCH" --arg base "$BASE" --arg b "$PR_BODY" \
        '{title:$t, head:$h, base:$base, body:$b}')")
PR_URL=$(jq -r .html_url <<<"$PR")
PR_NUM=$(jq -r .number <<<"$PR")

result --arg u "$PR_URL" --arg n "$PR_NUM" --arg s "$SHA" --arg b "$BASE" --arg br "$BRANCH" \
  '{result:"pr", pr_url:$u, pr_number:($n|tonumber), head_sha:$s, base:$b, branch:$br}'
trap - EXIT
echo "Opened $PR_URL"
