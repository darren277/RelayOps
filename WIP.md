# GlitchTip webhook integration — drop-in guide

## Files

| New/changed file | What it is |
|---|---|
| `webhooks/glitchtip.py` | `GlitchTipWebhook` class, factory, Slack template, `create_glitchtip_webhook()` |
| `app_glitchtip_route.py` | `/glitchtip` Flask route (copy contents into `app.py`) |
| `settings_additions.py` | Env vars + `TASK_TYPES` update to paste into `settings.py` |

---

## Step 1 — Copy the new webhook module

```
cp webhooks/glitchtip.py <repo>/webhooks/glitchtip.py
```

---

## Step 2 — Patch settings.py

Add to `.env`:
```
GLITCHTIP_BASE_URL=https://glitchtip.example.com
GLITCHTIP_API_KEY=<your bearer token>
```

Add to `settings.py` (near OPENPROJECT_* vars):
```python
GLITCHTIP_BASE_URL = os.environ.get("GLITCHTIP_BASE_URL", "")
GLITCHTIP_API_KEY  = os.environ.get("GLITCHTIP_API_KEY", "")
```

Update the existing `TASK_TYPES` dict to include the bug type.
Find the real ID with:
```
curl -H "Authorization: Basic $(echo -n apikey:<OPENPROJECT_API_KEY> | base64)" \
     https://op.arsmedicatech.com/api/v3/types
```
Then set:
```python
TASK_TYPES = {
    'task':      1,
    'milestone': 2,
    'bug':       <id from API>,
}
```

---

## Step 3 — Patch app.py

Near the top, add:
```python
from webhooks.glitchtip import create_glitchtip_webhook
```

Paste the route function (`glitchtip_event_listener`) and the helpers
(`_glitchtip_issue_to_wp`, `_get_or_create_bug_wp`) from
`app_glitchtip_route.py` into `app.py`.

---

## Step 4 — Point GlitchTip at your endpoint

In GlitchTip → Project Settings → Webhooks:
- URL: `https://<your-domain>/glitchtip`
- Events: **Issue created** + **Issue reopened** (both)

GlitchTip sends a POST with `Content-Type: application/json` — no
signature verification by default, add HMAC if you expose this publicly.

---

## Step 5 — Smoke test

```bash
curl -X POST https://<your-domain>/glitchtip \
  -H "Content-Type: application/json" \
  -d '{
    "id": "test-001",
    "title": "ValueError: test error",
    "culprit": "app/views.py in my_view",
    "level": "error",
    "status": "unresolved",
    "project": {"id": 1, "name": "my-project", "slug": "my-project"},
    "count": 1,
    "permalink": "https://glitchtip.example.com/issues/test-001"
  }'
```

Expected response:
```json
{"status": "ok", "results": {"slack": 200, "work_package": {"id": <wp_id>, "created": true}, "agent": "stubbed"}}
```

---

## Dedup behaviour

`_glitchtip_issue_to_wp` is an in-process dict — it survives reloads
within the same process but resets on restart and won't work across
multiple workers. For production, replace with a small table:

```sql
CREATE TABLE IF NOT EXISTS glitchtip_wp_map (
    glitchtip_issue_id TEXT PRIMARY KEY,
    openproject_wp_id  INTEGER NOT NULL,
    created_at         TIMESTAMPTZ DEFAULT now()
);
```
…and swap the dict lookups for `SELECT` / `INSERT` calls.

---

## C — LLM triage agent (next step)

The route already contains the Celery dispatch call, just commented out.
To activate it:

1. Add `llm_investigate_error` to `ENDPOINTS` in `tasks.py`:
```python
ENDPOINTS['llm_investigate_error'] = dict(
    prompt=(
        "You are a senior engineer triaging a production error. "
        "Use the available tools to: (1) fetch the full GlitchTip report, "
        "(2) search the GitHub repo for the culprit file and function, "
        "(3) update the OpenProject work package with your findings."
    ),
    tools=[fetch_glitchtip_detail_tool, search_github_code_tool, update_work_package_tool],
)
```

2. Implement three tools (all small):
   - `fetch_glitchtip_detail_tool` — GET `{GLITCHTIP_BASE_URL}/api/0/issues/{id}/events/`
   - `search_github_code_tool` — GitHub code search API (you already have GitHub auth)
   - `update_work_package_tool` — PATCH `/api/v3/work_packages/{id}` (mirrors create)

3. Uncomment the `process_llm.delay(...)` call in the route.
