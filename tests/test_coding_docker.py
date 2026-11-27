"""The local docker runner (coding_docker.py) against a fake `docker`: no daemon, no network.

    python -m pytest tests/test_coding_docker.py
"""
import io
import json
import sys
import tarfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.modules.setdefault("settings", types.SimpleNamespace())
import coding_docker as cd  # noqa: E402
import coding_jobs as cj  # noqa: E402

SECRET = "ghp_SECRET_SHOULD_NOT_LEAK"


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


class FakeDocker:
    def __init__(self):
        self.c, self.calls = {}, []

    def __call__(self, args, env=None, timeout=60):
        self.calls.append((list(args), dict(env or {})))
        cmd = args[0]
        ok = lambda out=b"": types.SimpleNamespace(returncode=0, stdout=out, stderr=b"")
        if cmd == "ps":
            filt = dict(a.split("=", 2)[1:] for a in args if a.startswith("label="))
            ids = [n for n, c in self.c.items() if all(c["Config"]["Labels"].get(k) == v for k, v in filt.items())]
            return ok("\n".join(ids).encode())
        if cmd == "inspect":
            return ok(json.dumps([self.c[i] for i in args[1:]]).encode())
        if cmd == "run":
            name = args[args.index("--name") + 1]
            labels = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "--label")
            now = datetime.now(timezone.utc)
            self.c[name] = {"Name": "/" + name, "Created": _iso(now), "Config": {"Labels": labels},
                            "State": {"Running": True, "Status": "running", "ExitCode": 0, "StartedAt": _iso(now),
                                      "FinishedAt": "0001-01-01T00:00:00Z"}}
            return ok(name.encode())
        if cmd == "cp":
            name = args[1].split(":")[0]
            data = self.c[name].get("result")
            if data is None:
                return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"no such file")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as t:
                raw = (json.dumps(data) + "\n").encode()
                info = tarfile.TarInfo("coding-result.json")
                info.size = len(raw)
                t.addfile(info, io.BytesIO(raw))
            return ok(buf.getvalue())
        if cmd in ("kill", "rm"):
            if cmd == "rm":
                self.c.pop(args[1], None)
            else:
                self.c[args[1]]["State"].update(Running=False, Status="exited", ExitCode=137)
            return ok()
        raise AssertionError(args)

    def finish(self, name, code=0, result=None, ago=timedelta(0)):
        st = self.c[name]["State"]
        st.update(Running=False, Status="exited", ExitCode=code, FinishedAt=_iso(datetime.now(timezone.utc) - ago))
        self.c[name]["result"] = result


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(cd, "_run", fake)
    monkeypatch.setitem(sys.modules, "settings", types.SimpleNamespace(
        CODING_BOT_DEPLOYMENT="coding-bot", CODING_BOT_IMAGE_FULL="coding-bot:local", GH_USER="bot",
        GH_EMAIL="bot@example.com", CODING_BOT_CODEX_ARGS="--full-auto"))
    monkeypatch.setenv("CODING_BOT_GH", SECRET)
    monkeypatch.setenv("CODING_BOT_OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("CODING_BOT_RUNNER", "docker")
    return fake


def spec(ref="J1"):
    return cj.make_spec(source="org", ref=ref, repo="a/b", title="Fix it", instructions="Do x.", allow={"a/b"})


def test_launch_passes_secrets_by_env_not_argv(docker):
    out = cj.launch(spec())                      # through the dispatcher in coding_jobs
    assert out["status"] == "launched" and out["job"].startswith("coding-bot-org-j1-")
    args, env = docker.calls[-1]
    assert args[0] == "run" and "coding-bot:local" == args[-1]
    assert SECRET not in " ".join(args) and "Do x." not in " ".join(args)
    assert env["GH_PAT"] == SECRET and "Do x." in env["TASK_PROMPT"] and env["TERM_LOG"] == cd.RESULT_PATH
    assert ["--memory", "2g"] == args[args.index("--memory"):args.index("--memory") + 2]
    assert "no-new-privileges" in args and "-e" in args
    assert cj.launch(spec())["status"] == "exists"           # dedupe per ref, running or finished


def test_missing_secrets_refuse(docker, monkeypatch):
    monkeypatch.delenv("CODING_BOT_GH")
    with pytest.raises(RuntimeError, match="CODING_BOT_GH"):
        cj.launch(spec())


def test_status_running_then_pr(docker):
    name = cj.launch(spec())["job"]
    s = cj.status("org", "J1")
    assert s["phase"] == "running" and s["branch"] == "bot/org/j1" and s["repo"] == "a/b" and s["result"] is None
    docker.finish(name, 0, {"result": "pr", "pr_url": "https://github.com/a/b/pull/3", "head_sha": "abc"})
    s = cj.status("org", "j1")
    assert s["phase"] == "succeeded" and s["result"]["pr_url"].endswith("/pull/3")
    assert cj.status("org", "nope") is None


def test_failure_and_no_result(docker):
    name = cj.launch(spec())["job"]
    docker.finish(name, 1, None)
    s = cj.status("org", "J1")
    assert s["phase"] == "failed" and s["result"] is None


def test_deadline_kills_long_runs(docker):
    name = cj.launch(spec())["job"]
    docker.c[name]["State"]["StartedAt"] = _iso(datetime.now(timezone.utc) - timedelta(seconds=cd.DEADLINE_S + 60))
    s = cj.status("org", "J1")
    assert s["phase"] == "failed" and s["result"]["stage"] == "deadline"
    assert any(a[0] == "kill" for a, _ in docker.calls)


def test_list_prunes_old_finished_jobs(docker):
    old = cj.launch(spec("OLD"))["job"]
    docker.finish(old, 0, {"result": "no_changes"}, ago=timedelta(days=8))
    new = cj.launch(spec("NEW"))["job"]
    rows = cj.list_jobs()
    assert [r["ref"] for r in rows] == ["new"] and old not in docker.c and new in docker.c
    assert cj.list_jobs(source="glitchtip") == []


def test_k8s_stays_default(monkeypatch):
    monkeypatch.delenv("CODING_BOT_RUNNER", raising=False)
    assert cj._docker_runner() is None
