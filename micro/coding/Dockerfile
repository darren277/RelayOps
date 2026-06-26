FROM node:22-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      git curl ca-certificates jq python3 \
    && rm -rf /var/lib/apt/lists/*

# Headless agent — Codex CLI (swap for @anthropic-ai/claude-code if you prefer)
RUN npm install -g @openai/codex

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

WORKDIR /workspace
ENTRYPOINT ["/entrypoint.sh"]
