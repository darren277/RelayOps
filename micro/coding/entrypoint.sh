#!/usr/bin/env bash
set -euo pipefail

: "${TASK_ID:?missing}"
: "${OPENAI_API_KEY:?missing}"
: "${GH_PAT:?missing}"
: "${REPO:?missing}"  # owner/name
: "${TASK_API:?missing}"

# 1. Fetch task context from your service
CTX=$(curl -fsSL -H "Authorization: Bearer $TASK_API_TOKEN" \
  "$TASK_API/tasks/$TASK_ID")
TITLE=$(jq -r .title <<<"$CTX")
BODY=$(jq -r .description <<<"$CTX")

# 2. Clone with token auth
# no mint_token.py, no .pem mount
TOKEN="${GH_PAT}"

git clone "https://x-access-token:${TOKEN}@github.com/${REPO}.git" repo
# ...or username form: https://${BOT_USER}:${TOKEN}@github.com/${REPO}.git
git config user.name "amt-bot"
git config user.email "<the bot account's email or its noreply git email>"

cd repo

BRANCH="task/${TASK_ID}"
git checkout -b "$BRANCH"

# 3. Run the agent headless
codex exec "Fix the following issue.\n\nTitle: ${TITLE}\n\n${BODY}"

# 4. Commit + push (bail if no changes)
if git diff --quiet && git diff --cached --quiet; then
  echo "No changes produced"; exit 1
fi
git add -A
git commit -m "Resolve task ${TASK_ID}: ${TITLE}"
git push origin "$BRANCH"

# 5. Open PR
curl -fsSL -X POST \
  -H "Authorization: Bearer $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${REPO}/pulls" \
  -d "$(jq -n --arg t "Task ${TASK_ID}: ${TITLE}" \
            --arg h "$BRANCH" --arg b "Automated fix for task ${TASK_ID}\n\n${BODY}" \
            '{title:$t, head:$h, base:"main", body:$b}')"
