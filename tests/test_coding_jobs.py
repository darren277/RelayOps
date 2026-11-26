"""Unit tests for coding_jobs.py's pure parts: no cluster, no settings, no network.

    python -m pytest tests/test_coding_jobs.py
"""
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coding_jobs as cj  # noqa: E402

ALLOW = {"ArsMedicaTech/testing", "darren277/sandbox"}
RFC1123 = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


@pytest.mark.parametrize("raw", ["test-001", "ABC_123", "8f3e…9", "  x  ", "a" * 200, 12345])
def test_sanitize_ref_is_a_valid_label(raw):
    s = cj.sanitize_ref(raw)
    assert RFC1123.match(s) and len(s) <= 40


def test_sanitize_ref_rejects_empty():
    with pytest.raises(ValueError):
        cj.sanitize_ref("___")


def test_job_name_prefix_fits_generate_name():
    p = cj.job_name_prefix("coding-bot-job", "glitchtip", "x" * 40)
    assert p.endswith("-") and len(p) + 5 <= 63 and RFC1123.match(p[:-1])
    assert not p.startswith("$")          # the old f"${...}" bug


def test_repo_allowlist():
    assert cj.check_repo("ArsMedicaTech/testing", ALLOW) == "ArsMedicaTech/testing"
    with pytest.raises(PermissionError):
        cj.check_repo("someone/else", ALLOW)
    with pytest.raises(ValueError):
        cj.check_repo("not a repo", ALLOW)
    with pytest.raises(PermissionError):
        cj.check_repo("ArsMedicaTech/testing", set())     # empty allowlist: nothing runs


def test_scrub_removes_phi_shapes():
    s = cj.scrub("patient=JohnDoe email john@x.com ssn 123-45-6789 tel 604-555-1234 "
                 "dob 1980-02-03 mrn 12345678 ok line 42")
    for leaked in ("JohnDoe", "john@x.com", "123-45-6789", "604-555-1234", "1980-02-03", "12345678"):
        assert leaked not in s
    assert "line 42" in s


def test_make_spec_builds_real_newlines_and_bot_branch():
    spec = cj.make_spec(source="org", ref="AbC123", repo="ArsMedicaTech/testing", title="Fix it",
                        instructions="Step one.\nStep two.", allow=ALLOW)
    assert spec["branch"] == "bot/org/abc123"
    assert "\\n" not in spec["prompt"] and "Step one.\nStep two." in spec["prompt"]
    assert "\\n" not in spec["pr_body"]
    assert spec["base"] is None


@pytest.mark.parametrize("base", ["bot/org/x", "main; rm -rf /", "../x y"])
def test_make_spec_refuses_bad_base(base):
    with pytest.raises(ValueError):
        cj.make_spec(source="org", ref="r", repo="ArsMedicaTech/testing", title="t", instructions="i",
                     allow=ALLOW, base=base)


def test_make_spec_refuses_unknown_source_and_empty_instructions():
    with pytest.raises(ValueError):
        cj.make_spec(source="slack", ref="r", repo="ArsMedicaTech/testing", title="t", instructions="i", allow=ALLOW)
    with pytest.raises(ValueError):
        cj.make_spec(source="org", ref="r", repo="ArsMedicaTech/testing", title="t", instructions="  ", allow=ALLOW)


def test_make_spec_clips_long_prompts():
    spec = cj.make_spec(source="org", ref="r", repo="ArsMedicaTech/testing", title="t",
                        instructions="x " * 50_000, allow=ALLOW)
    assert len(spec["prompt"]) <= cj.MAX_PROMPT


def test_glitchtip_instructions_include_scrubbed_trace():
    issue = {"title": "ValueError: bad", "culprit": "app/views.py in view", "level": "error", "count": 3}
    event = {"entries": [{"type": "exception", "data": {"values": [{
        "type": "ValueError", "value": "no patient=Jane in 98765432",
        "stacktrace": {"frames": [{"filename": "app/views.py", "lineno": 10, "function": "view",
                                   "context_line": "  raise ValueError(x)"}]}}]}}]}
    title, text = cj.glitchtip_instructions(issue, event)
    spec = cj.make_spec(source="glitchtip", ref="42", repo="ArsMedicaTech/testing", title=title,
                        instructions=text, allow=ALLOW)
    assert "app/views.py:10 in view" in spec["prompt"]
    assert "Jane" not in spec["prompt"] and "98765432" not in spec["prompt"]


def test_openproject_rules():
    wp = {"id": 7, "subject": "Login fails", "description": {"raw": "Steps..."},
          "_links": {"type": {"title": "Bug"}, "status": {"title": "Ready for bot"}},
          "customField3": {"title": "darren277/sandbox"}}
    rules = [{"match": {}, "repo": "ArsMedicaTech/testing"},                       # ignored: no conditions
             {"match": {"_links.type.title": "Task"}, "repo": "ArsMedicaTech/testing"},
             {"match": {"_links.type.title": "Bug", "_links.status.title": "Ready for bot"},
              "repo_from": "customField3"}]
    assert cj.match_openproject(wp, rules) == {"repo": "darren277/sandbox", "base": None}
    assert cj.match_openproject({**wp, "_links": {"type": {"title": "Epic"}}}, rules) is None
    title, text = cj.openproject_instructions(wp)
    assert title == "Login fails" and "Bug #7" in text and "Steps..." in text


def _job(active=0, succeeded=0, failed=0):
    md = NS(name="coding-bot-job-org-abc-x1", labels={"coding-source": "org", "coding-ref": "abc"},
            annotations={"coding/repo": "ArsMedicaTech/testing", "coding/base": "", "coding/branch": "bot/org/abc",
                         "coding/title": "Fix"}, creation_timestamp=None)
    return NS(metadata=md, status=NS(active=active, succeeded=succeeded, failed=failed))


def _pod(message):
    term = NS(message=message)
    return NS(status=NS(container_statuses=[NS(state=NS(terminated=term))]))


def test_job_summary_reads_termination_message():
    msg = json.dumps({"result": "pr", "pr_url": "https://github.com/x/y/pull/3", "head_sha": "abc"})
    s = cj.job_summary(_job(succeeded=1), [_pod(msg)])
    assert s["phase"] == "succeeded" and s["result"]["pr_url"].endswith("/pull/3")
    assert s["ref"] == "abc" and s["branch"] == "bot/org/abc" and s["base"] is None
    assert cj.job_summary(_job(active=1), [])["phase"] == "running"
    assert cj.job_summary(_job(failed=1), [_pod("not json")])["result"]["result"] == "unreadable"
