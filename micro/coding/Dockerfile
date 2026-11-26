FROM node:22-slim

# util-linux provides runuser: the model runs as the unprivileged `node` user (see entrypoint.sh)
RUN apt-get update && apt-get install -y --no-install-recommends \
      git curl ca-certificates jq python3 util-linux \
    && rm -rf /var/lib/apt/lists/*

# Headless agent — Codex CLI (swap for @anthropic-ai/claude-code if you prefer)
RUN npm install -g @openai/codex

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /workspace

WORKDIR /workspace
ENTRYPOINT ["/entrypoint.sh"]
