""""""
import hmac

from settings import MALFORMED_REQUEST, NO_SUCH_ENDPOINT, SUCCESS, SLACK_UNREACHABLE, PORT, PROJECT_IDS_DICT, TASK_TYPES
from settings import GITHUB_REPO_OWNER, GITHUB_REPO_NAME, GITHUB_TOKEN
from settings import OPENPROJECT_URL, OPENPROJECT_API_KEY
from settings import GLITCHTIP_WEBHOOK_TOKEN
from tools.helpers.op import OpenProject, Project, WorkPackage

from webhooks.webhooks import openIssueWebhook, closeIssueWebhook, reopenIssueWebhook, create_sendgrid_issue_webhook
from webhooks.webhooks import updatedWorkPackageWebhook

from tasks import process_llm, launch_coding_job, launch_glitchtip_job
import coding_jobs
from settings import CODING_JOBS_TOKEN, CODING_BOT_OP_RULES, coding_bot_repos, GITHUB_TOKEN as _GH_TOKEN
from settings import OP_WEBHOOKS_SIGN
import hashlib

import json

import gc

import uuid


op = OpenProject(url=OPENPROJECT_URL, api_key=OPENPROJECT_API_KEY)

import requests

from flask import Flask, redirect, request, make_response, jsonify, g, render_template

app = Flask(__name__)


@app.route('/')
def index():
    return render_template("index.html")

@app.route('/endpoints')
def list_routes():
    output = []
    for rule in app.url_map.iter_rules():
        methods = ','.join(rule.methods - {'HEAD', 'OPTIONS'})
        route_info = f"{rule.rule} [{methods}] → {rule.endpoint}"
        output.append(route_info)
    return "<pre>" + "\n".join(sorted(output)) + "</pre>"


@app.route("/login")
def login():
    return render_template("login.html")

@app.route("/signup")
def signup():
    return render_template("signup.html")


endpoint_case_switch = {
    'open': lambda req: openIssueWebhook(issue=dict(issue=req.json['issue'])).post(),
    'opened': lambda req: openIssueWebhook(issue=dict(issue=req.json['issue'])).post(),
    'closed': lambda req: closeIssueWebhook(issue=dict(issue=req.json['issue'])).post(),
    'reopen': lambda req: reopenIssueWebhook(issue=dict(issue=req.json['issue'])).post()
}

def handle_sendgrid_event(event, event_type):
    unique_id = str(uuid.uuid4())
    g.unique_event_id = unique_id

    webhook = create_sendgrid_issue_webhook(
        event_type,
        event['email'],
        event.get('reason', 'no reason'),
        unique_id
    )
    status = webhook.post()

    del webhook
    gc.collect()

    return status

sendgrid_endpoint_case_switch = {
    event_type: lambda event, et=event_type: handle_sendgrid_event(event, et)
    for event_type in [
        'dropped', 'bounce', 'click', 'open', 'deferred',
        'delivered', 'spamreport', 'unsubscribed'
    ]
}



#@app.route('/github', methods=['POST'])
def github_case_switch():
    result = NO_SUCH_ENDPOINT
    action = request.json.get('action')
    if action:
        status_code = endpoint_case_switch.get(action, lambda r: 400)(request)
    else:
        zen = request.json.get('zen')
        if zen == 'Practicality beats purity.':
            result = 'Testing Webhook'
            status_code = 200
        else:
            print('action missing from payload')
            print(request.json)
            result = MALFORMED_REQUEST
            status_code = 400

    if status_code == 200:
        result = SUCCESS
    elif result != NO_SUCH_ENDPOINT:
        result = SLACK_UNREACHABLE
        status_code = 500
    elif status_code == 400:
        print("Something else wrong with request:")
        print(action)

    response = make_response(jsonify(result), status_code)

    response.headers["Content-Type"] = "application/json"
    return response

def create_issue_on_github(title, body):
    url = f"https://api.github.com/repos/{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}/issues"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }
    data = {
        "title": title,
        "body": body,
        # Optionally labels, assignees, etc.
        # "labels": ["slack-created", ...],
        # "assignees": ["your-github-username"],
    }
    response = requests.post(url, headers=headers, json=data)
    if response.status_code not in [200, 201]:
        print("Error creating GitHub issue:", response.text)
        return False
    else:
        return True

#@app.route("/slack/githubissue", methods=["POST"])
def slack_github_issue():
    user_text = request.form.get("text", "")
    user_id = request.form.get("user_id", "")

    issue_title = user_text if user_text else "New Issue from Slack"
    issue_body = f"Created by Slack user <@{user_id}>"
    result = create_issue_on_github(issue_title, issue_body)
    if not result:
        return jsonify({"response_type": "ephemeral", "text": "Error creating issue on GitHub"}), 500

    return jsonify({"response_type": "ephemeral", "text": f"Your issue was created on GitHub: {issue_title}"}), 200



def create_new_task(title: str, project_name: str):
    project_id = PROJECT_IDS_DICT[project_name]
    project_search = Project(dict(id=project_id))

    try:
        project = op.get_project_service().find(project_search)
        if project is None:
            raise Exception(f"Project not found: {project_name}")
    except Exception as e:
        raise Exception(f"Failed to fetch project. {e}")
    try:
        task = op.get_work_package_service().create(
            WorkPackage(
                dict(
                    subject=title,
                    project=dict(href=f"/api/v3/projects/{project_id}", title=project_name),
                    type=dict(href=f"/api/v3/types/{TASK_TYPES['task']}", title="task"),
                    description="This is a test task."
                )
            )
        )
        if task is None:
            raise Exception(f"Failed to create task: {title}")
    except Exception as e:
        raise Exception(f"Failed to create task. {e}")
    return task


def _op_signature_ok(raw: bytes):
    """OpenProject signs webhook bodies with the webhook secret: X-OP-Signature: sha1=<hmac-sha1 hex>.
    None when no secret is configured, else whether the signature checks out."""
    if not OP_WEBHOOKS_SIGN:
        return None
    expected = "sha1=" + hmac.new(OP_WEBHOOKS_SIGN.encode(), raw, hashlib.sha1).hexdigest()
    return hmac.compare_digest(request.headers.get("X-OP-Signature", ""), expected)


@app.route("/openproject", methods=["POST"])
def open_project():
    signed = _op_signature_ok(request.get_data())
    if signed is False:
        return jsonify({"error": "bad signature"}), 401
    json_data = request.get_json(silent=True) or {}

    action = json_data.get('action')
    if not action:
        return jsonify({"response_type": "ephemeral", "text": "No action provided"}), 400

    work_package = json_data.get('work_package')

    if signed is None and action in ('work_package:created', 'work_package:updated'):
        print("[openproject] OP_WEBHOOKS_SIGN unset: coding bot trigger skipped for an unsigned delivery")
    if signed and action in ('work_package:created', 'work_package:updated') and isinstance(work_package, dict):
        try:
            _maybe_start_op_coding_job(work_package)
        except Exception as e:      # the bot is optional; never break the existing webhook handling
            print(f"[openproject] coding bot trigger failed: {e}")

    if action == 'work_package:created':
        subject = work_package.get('subject')
        print(f"New task created: {subject}")
        # TODO: Do other stuff...
    if action == 'work_package:updated':
        status_code = updatedWorkPackageWebhook(
            issue=dict(work_package=work_package)
        ).post()

        return jsonify({"status": status_code}), 200

    project_title = 'unknown'

    return jsonify({"response_type": "ephemeral", "text": f"Testing: {project_title}"}), 200

#@app.route("/slack/openproject", methods=["POST"])
def slack_openproject():
    user_text = request.form.get("text", "")
    user_id = request.form.get("user_id", "")

    task_title = user_text if user_text else "New Task from Slack"
    project_title = "Scrum project"
    result = create_new_task(task_title, project_title)
    if not result:
        return jsonify({"response_type": "ephemeral", "text": "Error creating project on OpenProject"}), 500

    return jsonify({"response_type": "ephemeral", "text": f"Your task {task_title} was created on OpenProject: {project_title}"}), 200


#@app.route("/slack/llm_create_task", methods=["POST"])
def slack_llm_create_task():
    user_text = request.form.get("text", "")
    user_id = request.form.get("user_id", "")
    response_url = request.form.get("response_url", "")

    prompt = user_text if user_text else "Test prompt from Slack"

    task = process_llm.delay('llm_create_task', prompt, response_url)
    print('task', task)

    # 3) Return a quick 200 to Slack to avoid timeout
    return jsonify({
        "response_type": "ephemeral",
        "text": "Working on your request... I'll be back with an answer shortly."
    }), 200


#@app.route('/slack/llm_wiki', methods=['POST'])
def slack_llm_wiki():
    user_text = request.form.get("text", "")
    user_id = request.form.get("user_id", "")
    response_url = request.form.get("response_url", "")

    prompt = user_text if user_text else "Test prompt from Slack"

    task = process_llm.delay('llm_wiki', prompt, response_url)
    print('task', task)

    # 3) Return a quick 200 to Slack to avoid timeout
    return jsonify({
        "response_type": "ephemeral",
        "text": "Working on your request... I'll be back with an answer shortly."
    }), 200

"""
app_k8s_route.py

Drop this into app.py alongside the /glitchtip route.
Receives structured incident payloads from monitor.py and fans out to:
    A) Slack notification
    B) OpenProject bug WP  (deduped on namespace/kind/name/reason)
    C) LLM triage agent    (stubbed — same pattern as /glitchtip)

Payload shape from monitor.py
------------------------------
{
    "source":     "kubernetes",
    "namespace":  "production",
    "kind":       "Deployment",
    "name":       "reasoning-engine",
    "reason":     "pods_not_ready",
    "detail":     "reasoning-engine: 0/2 pods ready",
    "severity":   "error",
    "diagnostic": {
        "describe":        "...",
        "failing_pods":    ["reasoning-engine-abc-123"],
        "logs_reasoning-engine-abc-123": "..."
    }
}
"""

# ── Imports to add at the top of app.py ──────────────────────────────────────
# from webhooks.k8s import create_k8s_webhook    # see webhooks/k8s.py below
# (or inline the Slack post here if you prefer not to add another webhook module)

import hashlib, hmac as hmaclib

# ── In-process dedup (same pattern as GlitchTip) ─────────────────────────────
_k8s_resource_to_wp: dict[str, int] = {}

def _k8s_dedup_key(namespace, kind, name, reason):
    return f"{namespace}/{kind}/{name}/{reason}"


def _get_or_create_k8s_bug_wp(namespace, kind, name, reason, detail, diagnostic):
    """Returns (wp_id, created: bool). Deduped on namespace/kind/name/reason."""
    key = _k8s_dedup_key(namespace, kind, name, reason)
    if key in _k8s_resource_to_wp:
        return _k8s_resource_to_wp[key], False

    from llm.outputs.op import create_new_task
    from settings import TASK_TYPES, PROJECT_IDS_DICT

    bug_type_id = TASK_TYPES.get('bug')
    if bug_type_id is None:
        raise ValueError("TASK_TYPES['bug'] not configured")

    # Truncate diagnostic text so the WP description stays readable
    diag_summary = ""
    if diagnostic.get("describe"):
        diag_summary += f"**kubectl describe:**\n```\n{diagnostic['describe'][:1000]}\n```\n\n"
    for k, v in diagnostic.items():
        if k.startswith("logs_") and v:
            diag_summary += f"**{k}:**\n```\n{str(v)[:500]}\n```\n\n"

    description_raw = (
        f"**Source:** Kubernetes  \n"
        f"**Namespace:** `{namespace}`  \n"
        f"**Kind:** {kind}  \n"
        f"**Resource:** `{name}`  \n"
        f"**Reason:** `{reason}`  \n\n"
        f"{detail}\n\n"
        f"{diag_summary}"
    )

    class _BugType:
        id = bug_type_id

    wp = create_new_task(
        title=f"[K8S] {kind}/{name} — {reason}",
        project_name=list(PROJECT_IDS_DICT.keys())[0],
        type=_BugType(),
        description=dict(
            format='markdown',
            raw=description_raw,
            html=f'<p>{description_raw}</p>',
        ),
    )

    wp_id = wp.id if wp and hasattr(wp, 'id') else None
    if wp_id:
        _k8s_resource_to_wp[key] = wp_id

    return wp_id, True


def _post_k8s_slack(namespace, kind, name, reason, detail, severity, diagnostic):
    """Post a Slack notification directly (no full webhook factory needed)."""
    import json, requests
    from settings import SLACK_RELAY_ENDPOINT

    emoji = ":rotating_light:" if severity == "error" else ":warning:"
    failing = diagnostic.get("failing_pods", [])
    pod_note = f"\n*Failing pods:* {', '.join(f'`{p}`' for p in failing)}" if failing else ""

    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"{emoji} *Kubernetes {severity.upper()}* — `{namespace}/{kind}/{name}`",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"{detail}{pod_note}",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Reason:* `{reason}`",
            },
        },
        {"type": "divider"},
    ]

    resp = requests.post(
        SLACK_RELAY_ENDPOINT,
        headers={"Content-Type": "application/json"},
        data=json.dumps({"blocks": blocks}),
    )
    return resp.status_code


# ── Optional: verify HMAC signature from monitor.py ──────────────────────────

def _verify_signature(request_obj) -> bool:
    import os
    secret = os.environ.get("RELAYOPS_SECRET", "")
    if not secret:
        return True   # signing not configured — allow all

    sig = request_obj.headers.get("X-RelayOps-Signature", "")
    body = request_obj.get_data()
    expected = hmaclib.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


# ── Route ─────────────────────────────────────────────────────────────────────

@app.route('/k8s-event', methods=['POST'])
def k8s_event_listener():
    """
    Receives Kubernetes incident payloads from the kubectl monitor container.
    """
    if not _verify_signature(request):
        return jsonify({"error": "invalid signature"}), 401

    payload = request.get_json(silent=True)
    if not payload or payload.get("source") != "kubernetes":
        return jsonify({"error": "invalid payload"}), 400

    namespace  = payload.get("namespace", "default")
    kind       = payload.get("kind", "Unknown")
    name       = payload.get("name", "unknown")
    reason     = payload.get("reason", "unknown")
    detail     = payload.get("detail", "")
    severity   = payload.get("severity", "error")
    diagnostic = payload.get("diagnostic", {})

    results = {}

    # ── A) Slack ──────────────────────────────────────────────────────────
    try:
        slack_status = _post_k8s_slack(namespace, kind, name, reason, detail, severity, diagnostic)
        results['slack'] = slack_status
    except Exception as e:
        print(f"[k8s-event] Slack failed: {e}")
        results['slack'] = 'error'

    # ── B) OpenProject bug WP ─────────────────────────────────────────────
    try:
        wp_id, created = _get_or_create_k8s_bug_wp(
            namespace, kind, name, reason, detail, diagnostic
        )
        results['work_package'] = {'id': wp_id, 'created': created}
    except Exception as e:
        print(f"[k8s-event] WP creation failed: {e}")
        results['work_package'] = 'error'
        wp_id = None

    # ── C) LLM triage (stubbed — same activation pattern as /glitchtip) ───
    # Uncomment once llm_investigate_k8s endpoint exists in tasks.py:
    #
    # if wp_id:
    #     agent_prompt = (
    #         f"A Kubernetes {severity} was detected.\n"
    #         f"Namespace: {namespace}, Kind: {kind}, Name: {name}\n"
    #         f"Reason: {reason}\nDetail: {detail}\n"
    #         f"WP id: {wp_id}\n\n"
    #         f"Diagnostic context:\n{json.dumps(diagnostic, indent=2)[:2000]}\n\n"
    #         "Please analyse the logs and describe output, identify the root cause, "
    #         "and update the OpenProject work package with your findings."
    #     )
    #     process_llm.delay('llm_investigate_k8s', agent_prompt, '')
    #     results['agent'] = 'dispatched'

    results['agent'] = 'stubbed'

    return jsonify({"status": "ok", "results": results}), 200


#@app.route('/sendgrid-events', methods=['POST'])
def sendgrid_event_listener():
    events = request.get_json()
    for event in events:
        event_type = event.get('event')

        print(f"Event: {event.get('event')} for {event.get('email')}")
        if event.get('event') == 'dropped': print(f"Reason: {event.get('reason')}")

        handler = sendgrid_endpoint_case_switch.get(event_type)

        if handler:
            status_code = handler(event)
            print(f"SLACK SEND STATUS CODE [{g.unique_event_id}]: {status_code}")
        else:
            print(f"No handler for event type: {event_type}")
    return jsonify({"status": "ok"}), 200


"""
Drop this route handler into app.py.

Prerequisites
-------------
1.  webhooks/glitchtip.py is present (new file).
2.  settings.py has GLITCHTIP_BASE_URL, GLITCHTIP_API_KEY, and
    TASK_TYPES includes 'bug'.
3.  llm/outputs/op.py's create_new_task is importable (it already is).
4.  A dedup table or dict exists (see IssueTracker below).

Place the import block near the top of app.py alongside the other webhook
imports, and register the route anywhere in the routes section.
"""

# ── Imports to add at the top of app.py ────────────────────────────────────

from webhooks.glitchtip import create_glitchtip_webhook
# process_llm is already imported in app.py via: from tasks import process_llm


# ── In-process dedup store ──────────────────────────────────────────────────
# Keeps (glitchtip_issue_id → openproject_wp_id) in memory.
# Replace with a DB-backed store (e.g. a small SQLite table or Redis key)
# once you move to multi-process / multi-replica deployment.

_glitchtip_issue_to_wp: dict[str, int] = {}


# ── Helper: create or return existing bug WP ───────────────────────────────

def _get_or_create_bug_wp(issue_id: str, title: str, culprit: str,
                           level: str, project_name: str,
                           count: int, permalink: str):
    """
    Returns (wp_id, created: bool).
    Uses the in-process dedup dict to avoid filing duplicate WPs for the
    same GlitchTip issue.
    """
    if issue_id in _glitchtip_issue_to_wp:
        return _glitchtip_issue_to_wp[issue_id], False

    from llm.outputs.op import create_new_task
    from settings import TASK_TYPES, PROJECT_IDS_DICT

    bug_type_id = TASK_TYPES.get('bug')
    if bug_type_id is None:
        raise ValueError("TASK_TYPES['bug'] not configured in settings.py")

    description_raw = (
        f"**Level:** {level}  \n"
        f"**Culprit:** `{culprit}`  \n"
        f"**Occurrences:** {count}  \n"
        f"**GlitchTip link:** {permalink}  \n"
    )

    # create_new_task lives in llm/outputs/op.py and accepts **attrs that
    # are forwarded to parse_task(); type= takes a WorkPackageType-like
    # object with an .id attribute.
    class _BugType:
        id = bug_type_id

    wp = create_new_task(
        title=f"[BUG] {title}",
        project_name=list(PROJECT_IDS_DICT.keys())[0],  # default project
        type=_BugType(),
        description=dict(
            format='markdown',
            raw=description_raw,
            html=f'<p>{description_raw}</p>',
        ),
    )

    wp_id = wp.id if wp and hasattr(wp, 'id') else None
    if wp_id:
        _glitchtip_issue_to_wp[issue_id] = wp_id

    return wp_id, True


# ── Route ───────────────────────────────────────────────────────────────────

@app.route('/glitchtip', methods=['POST'])
def glitchtip_event_listener():
    """
    Receives GlitchTip (or Sentry-compatible) error webhook payloads.

    Fan-out:
        A) Slack notification  (synchronous — fast)
        B) OpenProject bug WP  (synchronous — deduped)
        C) LLM triage agent    (async Celery task — stubbed until agent
                                endpoint exists in tasks.py)

    GlitchTip webhook configuration:
        URL:    https://<your-domain>/glitchtip
        Events: Issue created / Issue reopened  (tick both)
    """
    payload = request.get_json(silent=True)
    if not payload:
        return jsonify({"error": "empty or non-JSON payload"}), 400

    token = request.args.get('token', '')
    repo = request.args.get('repo', '')

    if not token:
        return jsonify({"error": "missing token"}), 400
    if not repo:
        return jsonify({"error": "missing repo"}), 400

    if not hmac.compare_digest(token, GLITCHTIP_WEBHOOK_TOKEN):
        return jsonify({"error": "unauthorized"}), 401

    try:
        repo = coding_jobs.check_repo(repo, coding_bot_repos())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403

    # ── Extract fields from payload ─────────────────────────────────────
    issue_id     = str(payload.get('id', ''))
    title        = payload.get('title', 'Unknown error')
    culprit      = payload.get('culprit', 'unknown')
    level        = payload.get('level', 'error')
    count        = int(payload.get('count', 1))
    permalink    = payload.get('permalink', '')
    project_info = payload.get('project', {})
    project_name = project_info.get('name', 'unknown')

    if not issue_id:
        return jsonify({"error": "missing issue id"}), 400

    # Determine event type: GlitchTip doesn't always include an explicit
    # event key, so we derive it from the status field.
    status     = payload.get('status', 'unresolved')
    event_type = 'new_issue' if status == 'unresolved' else status

    results = {}

    # ── A) Slack notification ────────────────────────────────────────────
    try:
        webhook = create_glitchtip_webhook(
            event_type=event_type,
            issue_id=issue_id,
            title=title,
            culprit=culprit,
            level=level,
            project_name=project_name,
            count=count,
            permalink=permalink,
        )
        slack_status = webhook.post()
        results['slack'] = slack_status
    except Exception as e:
        print(f"[glitchtip] Slack notification failed: {e}")
        results['slack'] = 'error'

    # ── B) OpenProject bug WP (deduped) ──────────────────────────────────
    try:
        wp_id, created = _get_or_create_bug_wp(
            issue_id=issue_id,
            title=title,
            culprit=culprit,
            level=level,
            project_name=project_name,
            count=count,
            permalink=permalink,
        )
        results['work_package'] = {'id': wp_id, 'created': created}
    except Exception as e:
        print(f"[glitchtip] OpenProject WP creation failed: {e}")
        results['work_package'] = 'error'
        wp_id = None

    # ── C) LLM triage agent (Celery, async) ──────────────────────────────
    # Stubbed: uncomment once 'llm_investigate_error' endpoint exists in
    # tasks.py and the agent toolset (GlitchTip detail reader +
    # GitHub code search + update_work_package) is wired up.
    #
    # if wp_id:
    #     agent_prompt = (
    #         f"A new {level} error was detected in project '{project_name}'.\n"
    #         f"Title: {title}\n"
    #         f"Culprit: {culprit}\n"
    #         f"GlitchTip link: {permalink}\n"
    #         f"OpenProject WP id: {wp_id}\n\n"
    #         "Please: (1) fetch the full GlitchTip report, "
    #         "(2) search the GitHub repo for the culprit file/function, "
    #         "(3) summarise findings and update the OpenProject work package."
    #     )
    #     process_llm.delay('llm_investigate_error', agent_prompt, '')
    #     results['agent'] = 'dispatched'
    if wp_id and event_type == 'new_issue':
        launch_glitchtip_job.delay(issue_id=issue_id, repo=repo)
        results['agent'] = 'dispatched'
    else:
        results['agent'] = 'skipped'

    return jsonify({"status": "ok", "results": results}), 200


# Pretty print backup JSONs...
# ── Coding bot: OpenProject trigger and the org layer's API ─────────────────

def _maybe_start_op_coding_job(work_package: dict):
    try:
        rules = json.loads(CODING_BOT_OP_RULES or "[]")
    except ValueError:
        print("[openproject] CODING_BOT_OP_RULES is not valid JSON; trigger disabled")
        return None
    hit = coding_jobs.match_openproject(work_package, rules)
    if not hit:
        return None
    title, instructions = coding_jobs.openproject_instructions(work_package)
    spec = coding_jobs.make_spec(source="openproject", ref=work_package.get("id"), repo=hit["repo"],
                                 base=hit.get("base"), title=title, instructions=instructions,
                                 allow=coding_bot_repos())
    launch_coding_job.delay(spec)
    print(f"[openproject] coding bot dispatched for work package {work_package.get('id')}")
    return spec["ref"]


def _coding_auth():
    """Bearer CODING_JOBS_TOKEN, or None when it checks out (a response otherwise)."""
    if not CODING_JOBS_TOKEN:
        return jsonify({"error": "coding jobs API disabled (CODING_JOBS_TOKEN unset)"}), 503
    got = request.headers.get("Authorization", "")
    if not hmac.compare_digest(got, f"Bearer {CODING_JOBS_TOKEN}"):
        return jsonify({"error": "unauthorized"}), 401
    return None


@app.route('/coding-jobs', methods=['POST'])
def coding_jobs_create():
    """The org layer asks for a job. Body: {ref, repo, title, instructions, base?}. Always source=org."""
    denied = _coding_auth()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    try:
        spec = coding_jobs.make_spec(source="org", ref=body.get("ref", ""), repo=body.get("repo", ""),
                                     base=body.get("base") or None, title=body.get("title", ""),
                                     instructions=body.get("instructions", ""), allow=coding_bot_repos())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    launch_coding_job.delay(spec)
    return jsonify({"status": "accepted", "source": "org", "ref": spec["ref"], "branch": spec["branch"]}), 202


def _with_checks(s):
    res = (s or {}).get("result") or {}
    if s and res.get("result") == "pr" and res.get("head_sha"):
        try:
            s["checks"] = coding_jobs.pr_checks(s["repo"], res["head_sha"], _GH_TOKEN)
        except Exception as e:
            s["checks"] = {"state": "unknown", "error": str(e)[:200]}
    return s


@app.route('/coding-jobs/<source>/<ref>', methods=['GET'])
def coding_jobs_status(source, ref):
    denied = _coding_auth()
    if denied:
        return denied
    if source not in coding_jobs.SOURCES:
        return jsonify({"error": "unknown source"}), 400
    try:
        s = coding_jobs.status(source, ref)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if s is None:
        return jsonify({"status": "unknown", "source": source, "ref": ref}), 404
    return jsonify(_with_checks(s)), 200


@app.route('/coding-jobs', methods=['GET'])
def coding_jobs_list():
    """Recent jobs from every trigger, so the org can show GlitchTip/OpenProject PRs for review too."""
    denied = _coding_auth()
    if denied:
        return denied
    source = request.args.get("source") or None
    if source and source not in coding_jobs.SOURCES:
        return jsonify({"error": "unknown source"}), 400
    return jsonify({"jobs": [_with_checks(j) for j in coding_jobs.list_jobs(source)]}), 200


@app.route('/backups/<folder>/<filename>')
def backups(folder, filename):
    if filename not in [
        'project_roles.json',
        'projects.json',
        'queries.json',
        'relations.json',
        'types.json',
        'users.json',
        'versions.json',
        'work_packages.json',
        'grids.json'
    ]:
        raise Exception("No such file.")
    with open(f'output/{folder}/{filename}', 'r', encoding='utf-8') as f:
        data = json.load(f)
    return jsonify(data)


@app.route('/op_grid')
def op_grid():
    return render_template('op_grid.html')


from dashboard import register_dash_app

@app.route('/dashboard')
def render_dashboard():
    return redirect('/dash')


dash_app = register_dash_app(app)

#application = DispatcherMiddleware(app, {'/dash': dash_app.server})

application = dash_app

if __name__ == '__main__':
    #run_simple('0.0.0.0', PORT, application, use_reloader=True, use_debugger=True)
    application.run('0.0.0.0', PORT, debug=True)
