"""Coding-bot jobs as local Docker containers (CODING_BOT_RUNNER=docker), for running RelayOps on one
machine (a laptop) instead of a Kubernetes cluster. Same contract as the k8s runner in coding_jobs.py:
launch(spec) / status(source, ref) / list_jobs(source).

- One container per job, named like the k8s Job, labelled app / coding-source / coding-ref (dedupe:
  a ref that already has a container, running or finished, isn't launched again) plus coding/* labels
  for repo, base, branch and title.
- Limits: 2 GB memory, 1 CPU, 512 pids, no-new-privileges. A 30-minute deadline is enforced here
  (status/list kill a container running longer) and inside the bot (AGENT_TIMEOUT_S around the model).
- Secrets come from this process's environment (CODING_BOT_GH, CODING_BOT_OPENAI_API_KEY) and are
  passed as `-e NAME` so their values never appear on a command line. Task text is passed the same way.
- The result is the bot's JSON line, written to RESULT_PATH inside the container and read back with
  `docker cp` after it exits. No bind mounts, so this works the same when the caller itself runs in a
  container that talks to the host's Docker socket.
- Finished containers are kept 7 days (status reads, dedupe), then removed by list_jobs().
"""

from __future__ import annotations

import io
import json
import os
import secrets
import subprocess
import tarfile
from datetime import datetime, timezone
from typing import Optional

from coding_jobs import job_name_prefix, sanitize_ref

DEADLINE_S = 1800
RETAIN_S = 7 * 24 * 3600
RESULT_PATH = "/tmp/coding-result.json"
DOCKER = os.environ.get("DOCKER_BIN", "docker")


def _run(args: list[str], env: Optional[dict] = None, timeout: int = 60) -> subprocess.CompletedProcess:
    """Tests replace this."""
    return subprocess.run([DOCKER, *args], env=env, capture_output=True, timeout=timeout)


def _out(args: list[str], **kw) -> str:
    r = _run(args, **kw)
    if r.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {(r.stderr or b'').decode(errors='replace').strip()[-400:]}")
    return (r.stdout or b"").decode(errors="replace")


def _deployment() -> str:
    from settings import CODING_BOT_DEPLOYMENT
    return CODING_BOT_DEPLOYMENT or "coding-bot"


def _find(labels: dict) -> list[dict]:
    args = ["ps", "-aq", "--no-trunc"] + [a for k, v in labels.items() for a in ("--filter", f"label={k}={v}")]
    ids = _out(args).split()
    return json.loads(_out(["inspect", *ids])) if ids else []


def _ts(s: Optional[str]) -> Optional[datetime]:
    if not s or s.startswith("0001-"):
        return None
    s = s.rstrip("Z")
    if "." in s:                       # docker gives nanoseconds; Python takes microseconds
        head, frac = s.split(".", 1)
        s = f"{head}.{frac[:6]}"
    try:
        return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _result(name: str) -> Optional[dict]:
    r = _run(["cp", f"{name}:{RESULT_PATH}", "-"])
    if r.returncode != 0 or not r.stdout:
        return None
    try:
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
            member = tar.getmembers()[0]
            raw = tar.extractfile(member).read().decode(errors="replace").strip()
        return json.loads(raw.splitlines()[-1]) if raw else None
    except (tarfile.TarError, IndexError, ValueError, AttributeError):
        return {"result": "unreadable"}


def _summary(c: dict, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    name = c["Name"].lstrip("/")
    lab, st = c["Config"].get("Labels") or {}, c["State"]
    started = _ts(st.get("StartedAt"))
    result = None
    if st.get("Running"):
        phase = "running"
        if started and (now - started).total_seconds() > DEADLINE_S:
            _run(["kill", name])
            phase, result = "failed", {"result": "failed", "stage": "deadline"}
    elif st.get("Status") == "created":
        phase = "pending"
    else:
        result = _result(name)
        phase = "succeeded" if st.get("ExitCode") == 0 else "failed"
    created = _ts(c.get("Created"))
    return {"job": name, "source": lab.get("coding-source"), "ref": lab.get("coding-ref"),
            "repo": lab.get("coding/repo"), "base": lab.get("coding/base") or None,
            "branch": lab.get("coding/branch"), "title": lab.get("coding/title"), "phase": phase,
            "created_at": created.isoformat() if created else None, "result": result}


def launch(spec: dict) -> dict:
    from settings import CODING_BOT_CODEX_ARGS, CODING_BOT_IMAGE_FULL, GH_EMAIL, GH_USER
    dep = _deployment()
    existing = _find({"app": dep, "coding-source": spec["source"], "coding-ref": spec["ref"]})
    if existing:
        return {"status": "exists", "job": existing[0]["Name"].lstrip("/"), "ref": spec["ref"]}
    gh, oai = os.environ.get("CODING_BOT_GH"), os.environ.get("CODING_BOT_OPENAI_API_KEY")
    if not (gh and oai):
        raise RuntimeError("CODING_BOT_GH and CODING_BOT_OPENAI_API_KEY must be set for the docker runner")
    name = job_name_prefix(dep, spec["source"], spec["ref"]) + secrets.token_hex(3)[:5]
    task_env = {"TASK_SOURCE": spec["source"], "TASK_REF": spec["ref"], "REPO": spec["repo"],
                "BASE_BRANCH": spec["base"] or "", "BRANCH": spec["branch"], "TASK_TITLE": spec["title"],
                "TASK_PROMPT": spec["prompt"], "PR_BODY": spec["pr_body"], "GH_USER": GH_USER or "relayops-bot",
                "GH_EMAIL": GH_EMAIL or "relayops-bot@users.noreply.github.com",
                "CODEX_ARGS": CODING_BOT_CODEX_ARGS, "TERM_LOG": RESULT_PATH,
                "AGENT_TIMEOUT_S": str(DEADLINE_S - 300), "GH_PAT": gh, "OPENAI_API_KEY": oai}
    labels = {"app": dep, "coding-source": spec["source"], "coding-ref": spec["ref"], "coding/repo": spec["repo"],
              "coding/base": spec["base"] or "", "coding/branch": spec["branch"], "coding/title": spec["title"]}
    args = (["run", "-d", "--name", name, "--memory", "2g", "--cpus", "1", "--pids-limit", "512",
             "--security-opt", "no-new-privileges"]
            + [a for k, v in labels.items() for a in ("--label", f"{k}={v}")]
            + [a for k in task_env for a in ("-e", k)]          # values come from env=, never argv
            + [CODING_BOT_IMAGE_FULL])
    _out(args, env={**os.environ, **task_env})
    return {"status": "launched", "job": name, "ref": spec["ref"]}


def status(source: str, ref: str) -> Optional[dict]:
    found = _find({"app": _deployment(), "coding-source": source, "coding-ref": sanitize_ref(ref)})
    return _summary(found[0]) if found else None


def list_jobs(source: Optional[str] = None, limit: int = 100) -> list[dict]:
    now = datetime.now(timezone.utc)
    sel = {"app": _deployment(), **({"coding-source": source} if source else {})}
    out = []
    for c in sorted(_find(sel), key=lambda c: c.get("Created") or "", reverse=True):
        finished = _ts(c["State"].get("FinishedAt"))
        if not c["State"].get("Running") and finished and (now - finished).total_seconds() > RETAIN_S:
            _run(["rm", c["Name"].lstrip("/")])
            continue
        if len(out) < limit:
            out.append(_summary(c, now))
    return out
