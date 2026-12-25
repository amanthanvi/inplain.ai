"""The crawl workflow's alert says what each stage did, and never guesses.

Runs the alert step's own script, lifted out of crawl.yml, against a stub gh.
"""

from __future__ import annotations

import os
import re
import subprocess
import textwrap

import pytest

from inplain import REPO_ROOT

WORKFLOW = (REPO_ROOT / ".github/workflows/crawl.yml").read_text(encoding="utf-8")
STEP = WORKFLOW.split("- name: Create or update the pinned failure issue", 1)[1]
SCRIPT = textwrap.dedent(STEP.split("        run: |\n", 1)[1])
RUN_URL = "https://github.test/runs/1"

STUB_GH = """#!/usr/bin/env bash
if [ "$1 $2" = "issue list" ]; then echo "$OPEN_ISSUE"; exit; fi
if [ "$1" = "issue" ]; then
  echo "$2" >> "$LOG/calls"
  while [ $# -gt 0 ]; do [ "$1" = "--body" ] && printf %s "$2" > "$LOG/body"; shift; done
  echo "https://github.test/issues/7"
fi
"""


def alert(tmp_path, archive_push, summarize_failed, deploy, open_issue=""):
    """Run the step; return (issue commands made, the body posted)."""
    gh = tmp_path / "gh"
    gh.write_text(STUB_GH)
    gh.chmod(0o755)
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", SCRIPT],
        check=True,
        capture_output=True,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "LOG": str(tmp_path),
            "OPEN_ISSUE": open_issue,
            "GITHUB_REPOSITORY": "o/r",
            "TITLE": "Scheduled crawl failing",
            "RUN_URL": RUN_URL,
            "ARCHIVE_PUSH": archive_push,
            "SUMMARIZE_FAILED": summarize_failed,
            "DEPLOY": deploy,
        },
    )
    return (tmp_path / "calls").read_text().split(), (tmp_path / "body").read_text()


@pytest.mark.parametrize("open_issue", ["", "101"])
@pytest.mark.parametrize(
    ("outcomes", "archive", "summaries", "site"),
    [
        # summarize alone failed: the archive and the site are fine
        (("success", "true", "success"), "pushed", "failed", "deployed"),
        # crawl or detect failed, so nothing after it ran
        (("skipped", "", "skipped"), "not pushed", "unknown", "not deployed"),
        (("failure", "", "skipped"), "not pushed", "unknown", "not deployed"),
        # the site build failed after the archive was safe
        (("success", "false", "skipped"), "pushed", "no failure reported", "not deployed"),
        (("success", "false", "failure"), "pushed", "no failure reported", "deploy failed"),
        # killed by the timeout: mid-push, or before any output was set
        (("cancelled", "", "skipped"), "unknown", "unknown", "not deployed"),
        (("", "", "cancelled"), "unknown", "unknown", "unknown"),
    ],
)
def test_the_alert_reports_each_stage(
    tmp_path, outcomes, archive, summaries, site, open_issue
):
    calls, body = alert(tmp_path, *outcomes, open_issue=open_issue)
    # One incident: an open issue is commented on, never duplicated.
    assert calls == (["comment"] if open_issue else ["create"])
    assert RUN_URL in body
    assert re.search(rf"^- Archive: {archive}\b", body, re.M)
    assert re.search(rf"^- Summaries: {summaries}\b", body, re.M)
    assert re.search(rf"^- Site: {site}\b", body, re.M)
    # Only a summarize failure hides behind a green run.
    assert ("A green run does not mean this is fixed" in body) == (outcomes[1] == "true")


def test_the_alert_is_wired_to_the_stages_it_reports():
    assert "id: push_archive\n        # BEFORE summarize" in WORKFLOW
    assert "archive_push: ${{ steps.push_archive.outcome }}" in WORKFLOW
    for line in (
        "ARCHIVE_PUSH: ${{ needs.crawl.outputs.archive_push }}",
        "SUMMARIZE_FAILED: ${{ needs.crawl.outputs.summarize_failed }}",
        "DEPLOY: ${{ needs.deploy.result }}",
    ):
        assert line in STEP
