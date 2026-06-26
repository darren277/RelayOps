#!/usr/bin/env bash
set -euo pipefail

: "${TASK_ID:?missing}"
: "${OPENAI_API_KEY:?missing}"
: "${GH_PAT:?missing}"
: "${REPO:?missing}"
: "${GLITCHTIP_TOKEN:?missing}"
: "${GLITCHTIP_BASE_URL:?missing}"

# 1. Fetch full issue context from GlitchTip
CTX=$(curl -fsSL \
  -H "Authorization: Bearer ${GLITCHTIP_TOKEN}" \
  "${GLITCHTIP_BASE_URL}/api/0/issues/${TASK_ID}/")
TITLE=$(jq -r .title <<<"$CTX")
CULPRIT=$(jq -r .culprit <<<"$CTX")

# Fetch the latest event for full stack trace
EVENT=$(curl -fsSL \
  -H "Authorization: Bearer ${GLITCHTIP_TOKEN}" \
  "${GLITCHTIP_BASE_URL}/api/0/issues/${TASK_ID}/events/latest/")
STACKTRACE=$(jq -r '
  .entries[]
  | select(.type == "exception")
  | .data.values[]
  | "Exception: \(.type): \(.value)\n\nStacktrace:\n" +
    (.stacktrace.frames // []
     | reverse
     | map("  \(.filename):\(.lineno) in \(.function)\n    \(.context_line // "")")
     | join("\n"))
' <<<"$EVENT" 2>/dev/null || echo "No stacktrace available")

BODY="Culprit: ${CULPRIT}

${STACKTRACE}"

# 2. Clone with token auth
# no mint_token.py, no .pem mount
TOKEN="${GH_PAT}"

git clone "https://x-access-token:${TOKEN}@github.com/${REPO}.git" repo
# ...or username form: https://${BOT_USER}:${TOKEN}@github.com/${REPO}.git
git config user.name "amt-bot"
git config user.email "<the bot account's email or its noreply git email>"

cd repo
BRANCH="glitchtip/${TASK_ID}"
git checkout -b "$BRANCH"

# 3. Run the agent headless
codex exec "Fix the following production error in this codebase.\n\nTitle: ${TITLE}\n\n${BODY}"

# 4. Commit + push (bail if no changes)
if git diff --quiet && git diff --cached --quiet; then
  echo "No changes produced"; exit 1
fi
git add -A
git commit -m "Fix GlitchTip ${TASK_ID}: ${TITLE}"
git push origin "$BRANCH"

# 5. Open PR
curl -fsSL -X POST \
  -H "Authorization: Bearer $GH_PAT" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${REPO}/pulls" \
  -d "$(jq -n \
    --arg t "Fix GlitchTip ${TASK_ID}: ${TITLE}" \
    --arg h "$BRANCH" \
    --arg b "Automated fix for GlitchTip issue ${TASK_ID}\n\nCulprit: ${CULPRIT}\n\n${STACKTRACE}" \
    '{title:$t, head:$h, base:"main", body:$b}')"
