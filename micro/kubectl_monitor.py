"""
monitor.py

Periodic Kubernetes health monitor.  Runs as a cron-style loop inside the
kubectl-monitor container, alongside kubectl_server.py.

Flow per tick
-------------
1. For each watched namespace, call the kubectl sidecar:
     GET pods / deployments / statefulsets / daemonsets  (JSON)
2. Evaluate each resource against a simple health check.
3. For any unhealthy resource, walk a diagnostic tree to gather context:
     - Describe the resource  (events, conditions)
     - Tail recent pod logs    (last 50 lines of each failing container)
     - Check node pressure     (if pod is Pending)
4. POST a structured incident payload to RelayOps /k8s-event so it can
   fan out to Slack + OpenProject exactly like the GlitchTip route does.

Environment variables
---------------------
KUBECTL_SERVER_URL   URL of the kubectl sidecar  (default: http://localhost:5125)
RELAYOPS_URL         RelayOps base URL            (required)
RELAYOPS_SECRET      Shared HMAC secret           (optional, for request signing)
WATCH_NAMESPACES     Comma-separated list         (default: "default")
POLL_INTERVAL        Seconds between full sweeps  (default: 60)
LOG_LEVEL            Python logging level         (default: INFO)
"""

import json
import logging
import os
import time
import hashlib
import hmac
from dataclasses import dataclass, field
from typing import Optional

import requests

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

KUBECTL_SERVER_URL  = os.environ.get("KUBECTL_SERVER_URL", "http://localhost:5125")
RELAYOPS_URL        = os.environ.get("RELAYOPS_URL", "").rstrip("/")
RELAYOPS_SECRET     = os.environ.get("RELAYOPS_SECRET", "")
WATCH_NAMESPACES    = [n.strip() for n in os.environ.get("WATCH_NAMESPACES", "default").split(",")]
POLL_INTERVAL       = int(os.environ.get("POLL_INTERVAL", "60"))
LOG_LEVEL           = os.environ.get("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("k8s-monitor")


# ---------------------------------------------------------------------------
# Dedup: avoid re-firing for the same resource in the same bad state
# In production, replace with a Redis SET or a small DB table.
# ---------------------------------------------------------------------------

_fired: dict[str, str] = {}   # resource_key -> last_fired_reason


def _dedup_key(namespace: str, kind: str, name: str) -> str:
    return f"{namespace}/{kind}/{name}"


def _already_fired(key: str, reason: str) -> bool:
    """Returns True if we already sent an alert for this exact (key, reason)."""
    return _fired.get(key) == reason


def _mark_fired(key: str, reason: str):
    _fired[key] = reason


def _clear_fired(key: str):
    """Call when a resource returns to healthy so it can re-alert on next failure."""
    _fired.pop(key, None)


# ---------------------------------------------------------------------------
# kubectl sidecar helpers
# ---------------------------------------------------------------------------

def _kubectl(args: str, namespace: str = None, output_format: str = "json") -> dict:
    """POST to the kubectl sidecar and return parsed JSON or raw stdout."""
    body = {"args": args, "output_format": output_format}
    if namespace:
        body["namespace"] = namespace
    try:
        resp = requests.post(
            f"{KUBECTL_SERVER_URL}/kubectl",
            json=body,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        log.error("kubectl sidecar call failed (%s %s): %s", args, namespace, e)
        return {}

    if data.get("returncode", 1) != 0:
        log.warning("kubectl %s [ns=%s] rc=%s stderr=%s",
                    args, namespace, data.get("returncode"), data.get("stderr", "")[:200])
        return {}

    stdout = data.get("stdout", "")
    if output_format == "json" and stdout:
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"raw": stdout}
    return {"raw": stdout}


def _kubectl_text(args: str, namespace: str = None) -> str:
    """Like _kubectl but returns raw text (for describe / logs)."""
    body = {"args": args}
    if namespace:
        body["namespace"] = namespace
    try:
        resp = requests.post(f"{KUBECTL_SERVER_URL}/kubectl", json=body, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        return data.get("stdout", "") or data.get("stderr", "")
    except Exception as e:
        log.error("kubectl text call failed (%s): %s", args, e)
        return ""


# ---------------------------------------------------------------------------
# Health check primitives
# ---------------------------------------------------------------------------

@dataclass
class Issue:
    namespace: str
    kind: str          # Deployment | StatefulSet | DaemonSet | Pod
    name: str
    reason: str        # short machine-readable label
    detail: str        # human-readable summary
    severity: str = "error"   # "error" | "warning"
    diagnostic: dict = field(default_factory=dict)


def _check_deployment(item: dict, namespace: str) -> Optional[Issue]:
    meta   = item.get("metadata", {})
    name   = meta.get("name", "?")
    status = item.get("status", {})

    desired    = item.get("spec", {}).get("replicas", 1)
    ready      = status.get("readyReplicas", 0) or 0
    available  = status.get("availableReplicas", 0) or 0
    conditions = status.get("conditions", [])

    # Unavailable condition takes priority
    for c in conditions:
        if c.get("type") == "Available" and c.get("status") != "True":
            return Issue(
                namespace=namespace, kind="Deployment", name=name,
                reason="unavailable",
                detail=f"{name}: Available=False — {c.get('message', 'no message')}",
            )

    if ready < desired:
        return Issue(
            namespace=namespace, kind="Deployment", name=name,
            reason="pods_not_ready",
            detail=f"{name}: {ready}/{desired} pods ready",
            severity="warning" if ready > 0 else "error",
        )

    return None


def _check_pod(item: dict, namespace: str) -> Optional[Issue]:
    meta   = item.get("metadata", {})
    name   = meta.get("name", "?")
    status = item.get("status", {})
    phase  = status.get("phase", "Unknown")

    if phase in ("Running", "Succeeded"):
        return None

    # Check container statuses for CrashLoopBackOff / OOMKilled / ImagePullBackOff
    for cs in status.get("containerStatuses", []):
        waiting = cs.get("state", {}).get("waiting", {})
        terminated = cs.get("state", {}).get("terminated", {})

        reason = waiting.get("reason") or terminated.get("reason", "")
        if reason in ("CrashLoopBackOff", "OOMKilled", "Error",
                      "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError"):
            return Issue(
                namespace=namespace, kind="Pod", name=name,
                reason=reason.lower(),
                detail=f"{name}: container '{cs['name']}' in state {reason}",
                severity="error",
            )

    if phase in ("Failed", "Unknown", "Pending"):
        return Issue(
            namespace=namespace, kind="Pod", name=name,
            reason=f"phase_{phase.lower()}",
            detail=f"{name}: phase={phase}",
            severity="warning" if phase == "Pending" else "error",
        )

    return None


def _check_statefulset(item: dict, namespace: str) -> Optional[Issue]:
    meta    = item.get("metadata", {})
    name    = meta.get("name", "?")
    status  = item.get("status", {})
    desired = item.get("spec", {}).get("replicas", 1)
    ready   = status.get("readyReplicas", 0) or 0

    if ready < desired:
        return Issue(
            namespace=namespace, kind="StatefulSet", name=name,
            reason="replicas_not_ready",
            detail=f"{name}: {ready}/{desired} replicas ready",
            severity="warning" if ready > 0 else "error",
        )
    return None


def _check_daemonset(item: dict, namespace: str) -> Optional[Issue]:
    meta   = item.get("metadata", {})
    name   = meta.get("name", "?")
    status = item.get("status", {})

    desired          = status.get("desiredNumberScheduled", 0)
    ready            = status.get("numberReady", 0) or 0
    misscheduled     = status.get("numberMisscheduled", 0) or 0

    if misscheduled > 0:
        return Issue(
            namespace=namespace, kind="DaemonSet", name=name,
            reason="misscheduled",
            detail=f"{name}: {misscheduled} misscheduled pods",
        )
    if desired > 0 and ready < desired:
        return Issue(
            namespace=namespace, kind="DaemonSet", name=name,
            reason="pods_not_ready",
            detail=f"{name}: {ready}/{desired} pods ready",
            severity="warning" if ready > 0 else "error",
        )
    return None


# ---------------------------------------------------------------------------
# Diagnostic tree
# ---------------------------------------------------------------------------

def _run_diagnostics(issue: Issue) -> dict:
    """
    Given a detected issue, gather supporting context via the kubectl sidecar.
    Returns a dict that will be attached to the RelayOps payload.
    """
    diag = {}
    ns   = issue.namespace
    kind = issue.kind.lower()   # deployment | pod | statefulset | daemonset
    name = issue.name

    # 1. describe — events + conditions for every resource type
    diag["describe"] = _kubectl_text(f"describe {kind} {name}", namespace=ns)

    # 2. Pod logs — only relevant if the issue is a Pod or a Deployment/SS/DS
    #    (in the latter case, find the failing pod first)
    if issue.kind == "Pod":
        diag["logs"] = _kubectl_text(f"logs {name} --tail=50 --all-containers=true", namespace=ns)

    elif issue.kind in ("Deployment", "StatefulSet", "DaemonSet"):
        # Find pods owned by this resource via label selector
        owner_data = _kubectl(f"get {kind} {name}", namespace=ns)
        selector   = (
            owner_data
            .get("spec", {})
            .get("selector", {})
            .get("matchLabels", {})
        )
        if selector:
            label_str = ",".join(f"{k}={v}" for k, v in selector.items())
            pods_data = _kubectl(f"get pods -l {label_str}", namespace=ns)
            failing_pods = []
            for p in pods_data.get("items", []):
                pod_issue = _check_pod(p, ns)
                if pod_issue:
                    failing_pods.append(p["metadata"]["name"])

            if failing_pods:
                diag["failing_pods"] = failing_pods
                # Grab logs from the first failing pod (cap at 3 to stay terse)
                for pod_name in failing_pods[:3]:
                    log_key = f"logs_{pod_name}"
                    diag[log_key] = _kubectl_text(
                        f"logs {pod_name} --tail=50 --all-containers=true --previous=true",
                        namespace=ns,
                    )

    # 3. Node pressure — useful context when pods are Pending
    if issue.reason in ("phase_pending",):
        nodes_data = _kubectl("get nodes")
        node_issues = []
        for node in nodes_data.get("items", []):
            node_name = node["metadata"]["name"]
            for cond in node.get("status", {}).get("conditions", []):
                if cond["type"] in ("MemoryPressure", "DiskPressure", "PIDPressure") \
                        and cond["status"] == "True":
                    node_issues.append(f"{node_name}: {cond['type']}")
        if node_issues:
            diag["node_pressure"] = node_issues

    return diag


# ---------------------------------------------------------------------------
# RelayOps reporter
# ---------------------------------------------------------------------------

def _report_to_relayops(issue: Issue):
    if not RELAYOPS_URL:
        log.warning("RELAYOPS_URL not set — printing incident instead")
        log.info("INCIDENT: %s", issue)
        return

    payload = {
        "source":     "kubernetes",
        "namespace":  issue.namespace,
        "kind":       issue.kind,
        "name":       issue.name,
        "reason":     issue.reason,
        "detail":     issue.detail,
        "severity":   issue.severity,
        "diagnostic": issue.diagnostic,
    }

    headers = {"Content-Type": "application/json"}
    if RELAYOPS_SECRET:
        body_bytes = json.dumps(payload).encode()
        sig = hmac.new(RELAYOPS_SECRET.encode(), body_bytes, hashlib.sha256).hexdigest()
        headers["X-RelayOps-Signature"] = sig

    try:
        resp = requests.post(
            f"{RELAYOPS_URL}/k8s-event",
            json=payload,
            headers=headers,
            timeout=15,
        )
        log.info("Reported %s/%s to RelayOps: HTTP %s", issue.kind, issue.name, resp.status_code)
    except Exception as e:
        log.error("Failed to report to RelayOps: %s", e)


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------

RESOURCE_CHECKS = [
    ("get deployments",  _check_deployment),
    ("get statefulsets", _check_statefulset),
    ("get daemonsets",   _check_daemonset),
    ("get pods",         _check_pod),
]


def sweep_namespace(namespace: str):
    log.debug("Sweeping namespace: %s", namespace)

    for kubectl_args, check_fn in RESOURCE_CHECKS:
        data = _kubectl(kubectl_args, namespace=namespace)
        items = data.get("items", [])

        for item in items:
            name = item.get("metadata", {}).get("name", "?")
            key  = _dedup_key(namespace, kubectl_args.split()[1].rstrip("s"), name)

            issue = check_fn(item, namespace)

            if issue is None:
                # Resource is healthy — clear any previous alert so it can re-fire
                _clear_fired(key)
                continue

            if _already_fired(key, issue.reason):
                log.debug("Suppressing duplicate alert for %s (%s)", key, issue.reason)
                continue

            log.info("Issue detected: %s", issue.detail)
            issue.diagnostic = _run_diagnostics(issue)
            _report_to_relayops(issue)
            _mark_fired(key, issue.reason)


def run_monitor():
    log.info(
        "kubectl monitor starting — namespaces=%s interval=%ds",
        WATCH_NAMESPACES, POLL_INTERVAL,
    )
    while True:
        for ns in WATCH_NAMESPACES:
            try:
                sweep_namespace(ns)
            except Exception as e:
                log.error("Sweep failed for namespace %s: %s", ns, e)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run_monitor()
