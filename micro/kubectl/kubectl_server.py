"""
kubectl_server.py

Read-only kubectl HTTP sidecar.  Adapted from local_mcp_server/kubectl_server.py
for container deployment — binds to 0.0.0.0 and relies on in-cluster RBAC
rather than a local kubeconfig.

Endpoints
---------
POST /kubectl
    Body: { "args": "get pods", "namespace": "default", "output_format": "json" }
    Returns: { "stdout": "...", "stderr": "...", "returncode": 0 }

GET /health
    Returns: { "status": "ok" }
"""

import os
import subprocess
from flask import Flask, request, jsonify

app = Flask(__name__)

KUBECTL_PATH = os.environ.get("KUBECTL_PATH", "")
PORT = int(os.environ.get("KUBECTL_SERVER_PORT", 5125))

# ---------------------------------------------------------------------------
# Safety allowlist — identical to the Windows sidecar
# ---------------------------------------------------------------------------

_SAFE_VERBS = {
    "get", "describe", "logs", "top", "explain", "diff",
    "version", "cluster-info", "api-resources", "api-versions",
    "config",
}

_WRITE_VERBS = {
    "apply", "create", "delete", "edit", "label", "annotate", "patch",
    "replace", "scale", "rollout", "expose", "run", "set", "taint",
    "cordon", "uncordon", "drain", "port-forward", "cp", "exec",
    "attach", "auth", "certificate", "debug",
}

_CONFIG_SAFE_SUBCOMMANDS = {
    "get-contexts", "get-clusters", "get-users", "current-context", "view",
}

_CONFIG_WRITE_SUBCOMMANDS = {
    "set-cluster", "set-credentials", "set-context", "set", "unset",
    "use-context", "rename-context", "delete-cluster", "delete-context", "delete-user",
}


def _check_safety(parts: list[str]) -> tuple[bool, str]:
    if not parts:
        return False, "No arguments provided."

    verb = parts[0].lower()

    if verb in _WRITE_VERBS:
        return False, f"'{verb}' is a write/mutating verb — this server is read-only."

    if verb not in _SAFE_VERBS:
        return (
            False,
            f"Verb '{verb}' is not in the permitted list. "
            f"Allowed: {', '.join(sorted(_SAFE_VERBS))}",
        )

    if verb == "config":
        sub = parts[1].lower() if len(parts) > 1 else ""
        if not sub:
            return False, "kubectl config requires a subcommand."
        if sub in _CONFIG_WRITE_SUBCOMMANDS:
            return False, f"'kubectl config {sub}' is a write operation — not permitted."
        if sub not in _CONFIG_SAFE_SUBCOMMANDS:
            return (
                False,
                f"'kubectl config {sub}' is not permitted. "
                f"Allowed: {', '.join(sorted(_CONFIG_SAFE_SUBCOMMANDS))}",
            )

    return True, ""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/kubectl", methods=["POST"])
def run_kubectl():
    body = request.get_json(force=True)
    args = body.get("args", "").strip()
    namespace = body.get("namespace")
    all_namespaces = body.get("all_namespaces", False)
    output_format = body.get("output_format")

    parts = args.split() if args else []
    ok, err = _check_safety(parts)
    if not ok:
        return jsonify({"error": err}), 400

    cmd = [KUBECTL_PATH] + parts

    if namespace and "-n" not in parts and "--namespace" not in parts:
        cmd += ["-n", namespace]
    elif all_namespaces and "--all-namespaces" not in parts and "-A" not in parts:
        cmd.append("--all-namespaces")

    if output_format and "-o" not in parts and "--output" not in parts:
        cmd += ["-o", output_format]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
        return jsonify({
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(),
            "returncode": result.returncode,
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Command timed out after 60s."}), 504
    except FileNotFoundError:
        return jsonify({"error": f"'{KUBECTL_PATH}' not found — is kubectl on PATH?"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, debug=False)
