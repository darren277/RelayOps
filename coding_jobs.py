"""Coding-bot jobs: one launcher for every trigger.

Triggers (all end in `launch(spec)`):
  - GlitchTip webhook   (/glitchtip)          source="glitchtip"   ref = GlitchTip issue id
  - OpenProject rules   (/openproject)        source="openproject" ref = work package id
  - the org layer       (POST /coding-jobs)   source="org"         ref = the org's job id

A job is a k8s Job in the agents namespace. Its state lives on the Job itself:
  labels       app=<CODING_BOT_DEPLOYMENT>, coding-source, coding-ref (both sanitised)
  annotations  repo, base, branch, title
  result       the bot writes one JSON line to /dev/termination-log ({"result": "pr", "pr_url": ...}),
               which k8s keeps on the pod status: `status(ref)` reads it back. No extra database.

What the bot may do, whoever triggered it:
  - only repos in CODING_BOT_REPOS (comma-separated owner/name; empty = nothing runs);
  - push one new branch `bot/<source>/<ref>` and open a PR against the base branch. It never merges,
    and the base branch is never pushed to.
Text that reaches the model or the PR body (GlitchTip messages, work package descriptions) is
passed through `scrub()` first: best-effort removal of PHI-shaped strings. It isn't a guarantee,
so keep real patient data out of error messages at the source too.

Where jobs run: CODING_BOT_RUNNER = "k8s" (default: Jobs in the agents namespace) or "docker" (local
containers on the same machine, coding_docker.py). Both keep the same labels, result line and dedupe.

Pure functions (no settings, no k8s) come first so they can be tested without a cluster.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

SOURCES = ("glitchtip", "openproject", "org")
MAX_PROMPT = 24_000          # chars; k8s env values have practical limits, and the model needs focus
MAX_TITLE = 200
REPO_RX = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
BRANCH_RX = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")


# ---------------------------------------------------------------- pure helpers

def sanitize_ref(value: Any, limit: int = 40) -> str:
    """A string that is safe as a k8s label value and inside a Job name (RFC 1123: lowercase
    alphanumerics and '-', starting and ending alphanumeric)."""
    s = re.sub(r"[^a-z0-9-]+", "-", str(value).lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:limit].strip("-")
    if not s:
        raise ValueError(f"reference {value!r} has no usable characters")
    return s


def job_name_prefix(deployment: str, source: str, ref: str) -> str:
    """generateName for the Job: k8s appends 5 characters, and names are capped at 63."""
    base = sanitize_ref(f"{deployment}-{source}-{ref}", limit=56)
    return base + "-"


def allowed_repos(raw: Optional[str]) -> set[str]:
    return {r.strip() for r in (raw or "").split(",") if r.strip()}


def check_repo(repo: str, allow: set[str]) -> str:
    repo = (repo or "").strip()
    if not REPO_RX.match(repo):
        raise ValueError(f"repo {repo!r} must look like owner/name")
    if repo not in allow:
        raise PermissionError(f"repo {repo} is not in CODING_BOT_REPOS")
    return repo


_PHI = [
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[email]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[ssn]"),
    (re.compile(r"(?<!\w)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}\b"), "[phone]"),
    (re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b"), "[date]"),
    (re.compile(r"\b\d{1,2}/\d{1,2}/(?:19|20)\d{2}\b"), "[date]"),
    (re.compile(r"\b\d{7,}\b"), "[number]"),
    (re.compile(r"(?i)\b(patient|name|dob|mrn|health_card|phn)(\s*[=:]\s*)('[^']*'|\"[^\"]*\"|\S+)"), r"\1\2[redacted]"),
]


def scrub(text: Any) -> str:
    """Best-effort PHI removal for text that leaves the cluster (to the model, or into a PR)."""
    s = "" if text is None else str(text)
    for rx, repl in _PHI:
        s = rx.sub(repl, s)
    return s


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 40] + "\n... [cut to fit] ..."


def make_spec(*, source: str, ref: Any, repo: str, title: str, instructions: str, allow: set[str],
              base: Optional[str] = None, extra_pr_body: str = "") -> dict:
    """Validate a job request from any trigger and build what the bot needs. Raises ValueError /
    PermissionError: callers turn those into a 4xx."""
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    repo = check_repo(repo, allow)
    ref = sanitize_ref(ref)
    if base is not None and (not BRANCH_RX.match(base) or base.startswith("bot/")):
        raise ValueError(f"base branch {base!r} isn't allowed")
    title = clip(" ".join(scrub(title).split()) or f"{source} {ref}", MAX_TITLE)
    instructions = scrub(instructions).strip()
    if not instructions:
        raise ValueError("instructions are empty")
    prompt = clip(
        f"Task ({source} {ref}): {title}\n\n{instructions}\n\n"
        "Work only inside this repository. Make the smallest change that resolves the task, add or "
        "update tests for it, and run the existing tests if you can. Don't edit CI configuration, "
        "secrets or deployment files. If the task can't be done safely, make no changes.",
        MAX_PROMPT)
    body = clip(f"Automated change from the coding bot.\n\nSource: {source} `{ref}`\n\n"
                f"{instructions}\n\n{scrub(extra_pr_body)}".rstrip() + "\n\n"
                "The bot opens PRs only; a person reviews and merges.", MAX_PROMPT)
    return {"source": source, "ref": ref, "repo": repo, "base": base, "title": title,
            "branch": f"bot/{source}/{ref}", "prompt": prompt, "pr_body": body}


def glitchtip_instructions(issue: dict, event: Optional[dict]) -> tuple[str, str]:
    """(title, instructions) from GlitchTip's issue and latest-event JSON."""
    title = issue.get("title") or "Unknown error"
    lines = [f"Fix this production error.", f"Culprit: {issue.get('culprit') or 'unknown'}",
             f"Level: {issue.get('level') or 'error'}; seen {issue.get('count') or '?'} times."]
    for entry in (event or {}).get("entries", []) or []:
        if entry.get("type") != "exception":
            continue
        for exc in (entry.get("data") or {}).get("values", []) or []:
            lines.append(f"\nException: {exc.get('type')}: {exc.get('value')}\nStack trace (most recent last):")
            for fr in ((exc.get("stacktrace") or {}).get("frames") or [])[-25:]:
                lines.append(f"  {fr.get('filename')}:{fr.get('lineno')} in {fr.get('function')}")
                if fr.get("context_line"):
                    lines.append(f"    {str(fr['context_line']).strip()}")
    return title, "\n".join(lines)


def _dig(obj: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return None
        obj = obj[part]
    return obj


def match_openproject(work_package: dict, rules: list[dict]) -> Optional[dict]:
    """The first rule whose `match` fields all equal the work package's (dotted paths into the
    webhook's work_package JSON, e.g. "_links.type.title": "Bug", "customField7": true).
    Returns {"repo", "base"} or None. A rule names its repo directly ("repo") or reads it from a
    work package field ("repo_from"); either way it still has to be in CODING_BOT_REPOS."""
    for rule in rules or []:
        match = rule.get("match") or {}
        if not match:
            continue            # a rule with no conditions would fire on every work package
        if all(_dig(work_package, k) == v for k, v in match.items()):
            repo = rule.get("repo") or _dig(work_package, rule.get("repo_from", "") or "_")
            if isinstance(repo, dict):          # OP custom option fields come as {"title": ...}
                repo = repo.get("title")
            if repo:
                return {"repo": str(repo), "base": rule.get("base")}
    return None


def openproject_instructions(wp: dict) -> tuple[str, str]:
    desc = _dig(wp, "description.raw") or ""
    typ = _dig(wp, "_links.type.title") or "work package"
    return (wp.get("subject") or f"work package {wp.get('id')}",
            f"OpenProject {typ} #{wp.get('id')}: {wp.get('subject') or ''}\n\n{desc}".strip())


def job_summary(job: Any, pods: list) -> dict:
    """Status of one Job (kubernetes client objects) for the API: phase, and the bot's result."""
    md, st = job.metadata, job.status
    phase = ("running" if st.active else "succeeded" if st.succeeded else "failed" if st.failed else "pending")
    result = None
    for pod in pods:
        for cs in (pod.status.container_statuses or []) if pod.status else []:
            term = cs.state.terminated if cs.state else None
            if term and term.message:
                try:
                    result = json.loads(term.message.strip().splitlines()[-1])
                except ValueError:
                    result = {"result": "unreadable", "message": term.message[-500:]}
    ann, lab = md.annotations or {}, md.labels or {}
    return {"job": md.name, "source": lab.get("coding-source"), "ref": lab.get("coding-ref"),
            "repo": ann.get("coding/repo"), "base": ann.get("coding/base") or None,
            "branch": ann.get("coding/branch"), "title": ann.get("coding/title"), "phase": phase,
            "created_at": md.creation_timestamp.isoformat() if md.creation_timestamp else None,
            "result": result}


# ---------------------------------------------------------------- cluster side

NAMESPACE = "agents"


def _docker_runner():
    """The docker runner module when CODING_BOT_RUNNER=docker, else None (k8s)."""
    import os
    if os.environ.get("CODING_BOT_RUNNER", "k8s").lower() == "docker":
        import coding_docker
        return coding_docker
    return None


def _k8s():
    from kubernetes import client, config
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client


def _jobs(client, selector: str) -> list:
    return client.BatchV1Api().list_namespaced_job(namespace=NAMESPACE, label_selector=selector).items


def launch(spec: dict) -> dict:
    """Create the k8s Job for a validated spec (from make_spec). Idempotent per (source, ref): an
    existing Job for the same ref, running or finished, isn't launched again (OpenProject updates and
    webhook retries would otherwise start a second paid run)."""
    if _docker_runner():
        return _docker_runner().launch(spec)
    from settings import (CODING_BOT_DEPLOYMENT, CODING_BOT_IMAGE_FULL, GH_EMAIL, GH_USER,
                          CODING_BOT_CODEX_ARGS)
    client = _k8s()
    sel = f"app={CODING_BOT_DEPLOYMENT},coding-source={spec['source']},coding-ref={spec['ref']}"
    existing = _jobs(client, sel)
    if existing:
        return {"status": "exists", "job": existing[0].metadata.name, "ref": spec["ref"]}

    def env(name, value):
        return client.V1EnvVar(name=name, value=value)

    def secret(name, sec, key):
        return client.V1EnvVar(name=name, value_from=client.V1EnvVarSource(
            secret_key_ref=client.V1SecretKeySelector(name=sec, key=key)))

    labels = {"app": CODING_BOT_DEPLOYMENT, "coding-source": spec["source"], "coding-ref": spec["ref"]}
    job = client.V1Job(
        metadata=client.V1ObjectMeta(
            generate_name=job_name_prefix(CODING_BOT_DEPLOYMENT, spec["source"], spec["ref"]),
            labels=labels,
            annotations={"coding/repo": spec["repo"], "coding/base": spec["base"] or "",
                         "coding/branch": spec["branch"], "coding/title": spec["title"]}),
        spec=client.V1JobSpec(
            backoff_limit=0,                     # a retry is a second paid model run
            ttl_seconds_after_finished=7 * 24 * 3600,   # kept for status reads and dedupe
            active_deadline_seconds=1800,
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels=labels),
                spec=client.V1PodSpec(
                    restart_policy="Never",
                    automount_service_account_token=False,
                    containers=[client.V1Container(
                        name="agent", image=CODING_BOT_IMAGE_FULL,
                        termination_message_policy="File",
                        env=[env("TASK_SOURCE", spec["source"]), env("TASK_REF", spec["ref"]),
                             env("REPO", spec["repo"]), env("BASE_BRANCH", spec["base"] or ""),
                             env("BRANCH", spec["branch"]), env("TASK_TITLE", spec["title"]),
                             env("TASK_PROMPT", spec["prompt"]), env("PR_BODY", spec["pr_body"]),
                             env("GH_USER", GH_USER), env("GH_EMAIL", GH_EMAIL),
                             env("CODEX_ARGS", CODING_BOT_CODEX_ARGS),
                             secret("GH_PAT", "coding-bot-gh", "pat"),
                             secret("OPENAI_API_KEY", "coding-bot-openai", "api-key")],
                        resources=client.V1ResourceRequirements(
                            requests={"cpu": "250m", "memory": "512Mi"},
                            limits={"cpu": "1", "memory": "2Gi"}),
                    )],
                ),
            ),
        ),
    )
    created = client.BatchV1Api().create_namespaced_job(namespace=NAMESPACE, body=job)
    return {"status": "launched", "job": created.metadata.name, "ref": spec["ref"]}


def status(source: str, ref: str) -> Optional[dict]:
    if _docker_runner():
        return _docker_runner().status(source, ref)
    from settings import CODING_BOT_DEPLOYMENT
    client = _k8s()
    jobs = _jobs(client, f"app={CODING_BOT_DEPLOYMENT},coding-source={source},coding-ref={sanitize_ref(ref)}")
    if not jobs:
        return None
    job = jobs[0]
    pods = client.CoreV1Api().list_namespaced_pod(namespace=NAMESPACE,
                                                  label_selector=f"job-name={job.metadata.name}").items
    return job_summary(job, pods)


def list_jobs(source: Optional[str] = None, limit: int = 100) -> list[dict]:
    if _docker_runner():
        return _docker_runner().list_jobs(source, limit)
    from settings import CODING_BOT_DEPLOYMENT
    client = _k8s()
    sel = f"app={CODING_BOT_DEPLOYMENT}" + (f",coding-source={source}" if source else "")
    jobs = sorted(_jobs(client, sel), key=lambda j: j.metadata.creation_timestamp or 0, reverse=True)[:limit]
    core = client.CoreV1Api()
    out = []
    for j in jobs:
        pods = core.list_namespaced_pod(namespace=NAMESPACE, label_selector=f"job-name={j.metadata.name}").items
        out.append(job_summary(j, pods))
    return out


def pr_checks(repo: str, sha: str, token: Optional[str]) -> Optional[dict]:
    """CI on the PR head: {"state": success|failure|pending, "total": n, ...} from GitHub's check
    runs. Recorded by the org as evidence; it never merges anything."""
    if not (token and sha and REPO_RX.match(repo or "")):
        return None
    import requests
    r = requests.get(f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs",
                     headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                     timeout=15)
    if r.status_code != 200:
        return {"state": "unknown", "error": r.status_code}
    runs = r.json().get("check_runs", [])
    done = [c for c in runs if c.get("status") == "completed"]
    bad = [c["name"] for c in done if c.get("conclusion") not in ("success", "neutral", "skipped")]
    state = "pending" if len(done) < len(runs) else "failure" if bad else "success" if runs else "none"
    return {"state": state, "total": len(runs), "failed": bad}
