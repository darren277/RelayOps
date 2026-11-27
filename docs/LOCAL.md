# Running RelayOps locally (no Kubernetes)

Everything runs in Docker Desktop on one machine. Coding-bot jobs are local containers
(`CODING_BOT_RUNNER=docker`, `coding_docker.py`); the outside world reaches only two webhook paths
through a Cloudflare Tunnel. Nothing runs while the machine is asleep: webhooks sent then are lost
(GlitchTip and OpenProject don't retry for long), so treat this as "best effort" until it moves to an
always-on box.

## 1. `.env` additions

```
CODING_BOT_REPOS=ArsMedicaTech/testing          # owner/name, comma-separated; empty = the bot never runs
CODING_JOBS_TOKEN=<python -c "import secrets; print(secrets.token_urlsafe(32))">
OP_WEBHOOKS_SIGN=<the secret set on the OpenProject webhook>   # without it, OpenProject can't start coding jobs
CODING_BOT_OP_RULES=[{"match": {"_links.type.title": "Bug", "_links.status.title": "Ready for bot"}, "repo": "ArsMedicaTech/testing"}]
# already there: CODING_BOT_GH (PAT: contents + pull requests on those repos only), CODING_BOT_OPENAI_API_KEY,
# GLITCHTIP_*, OPENPROJECT_*, GH_USER, GH_EMAIL
```

## 2. Build and start

```
docker build -t coding-bot:local micro/coding
docker compose -f docker-compose.local.yml up -d --build
curl -s -H "Authorization: Bearer $CODING_JOBS_TOKEN" http://localhost:5081/coding-jobs     # {"jobs": []}
```

## 3. Tunnel (public webhooks)

Your domain's DNS has to be on Cloudflare (free plan). Then follow the comments in
`deploy/cloudflared/config.example.yml`, save it as `config.yml` with the tunnel's credentials JSON
beside it, and:

```
docker compose -f docker-compose.local.yml --profile tunnel up -d
curl -i https://relayops.example.com/dashboard      # 404 from Cloudflare: only the webhooks are public
```

Point the webhooks at it:
- GlitchTip: `https://relayops.example.com/glitchtip?token=<GLITCHTIP_WEBHOOK_TOKEN>&repo=<owner/name>`
- OpenProject: `https://relayops.example.com/openproject`, with the webhook secret = `OP_WEBHOOKS_SIGN`

## 4. The org layer (local_mcp_server)

`data/orgs/<org>/coding.toml`:

```
runner = "relayops"
url = "http://localhost:5081"
[repos."ArsMedicaTech/testing"]
```

and `RELAYOPS_CODING_TOKEN=<CODING_JOBS_TOKEN>` in `deploy/agent/.env`. The org talks to the `api`
service directly; nothing about it goes through the tunnel.

## Notes
- Jobs: `docker ps -a --filter label=app=coding-bot`. Each has 2 GB / 1 CPU and a 30-minute deadline;
  finished ones are removed after 7 days.
- The Slack adapter needs nothing here: it connects out to Slack.
- Kubernetes still works: the chart sets nothing for `CODING_BOT_RUNNER`, which defaults to `k8s`.
