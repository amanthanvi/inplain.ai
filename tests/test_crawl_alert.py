"""The crawl workflow's alert says what each stage did, and never guesses.

Runs the alert step's own script, lifted out of crawl.yml, against a stub gh.
"""

from __future__ import annotations

import os
import subprocess
import textwrap

import pytest

from inplain import REPO_ROOT

WORKFLOW = (REPO_ROOT / ".github/workflows/crawl.yml").read_text(encoding="utf-8")
STEP = WORKFLOW.split("- name: Create or update the pinned failure issue", 1)[1]
SCRIPT = textwrap.dedent(STEP.split("        run: |\n", 1)[1])
RUN_URL = "https://github.test/runs/1"

# The same whatever failed, so it always covers the stage that did.
CLOSING_RULE = """\
Close this issue once one run after the latest alert here has done all of this:
- pushed the archive
- run summarize, with `failed=0` and no `aborted`, `capped` or `withdrawn` in its report, \
and `written` above 0 if any alert on this issue says summaries failed
- deployed the site

A green run alone is not proof, because it stays green when summaries fail or \
are skipped. See docs/operations.md."""

STUB_GH = """#!/usr/bin/env bash
if [ "$1 $2" = "issue list" ]; then echo "$OPEN_ISSUE"; exit; fi
if [ "$1" = "issue" ]; then
  echo "$2" >> "$LOG/calls"
  while [ $# -gt 0 ]; do [ "$1" = "--body" ] && printf %s "$2" > "$LOG/body"; shift; done
  echo "https://github.test/issues/7"
fi
"""


def alert(tmp_path, archive_push, summarize_failed, summaries_push, deploy, open_issue):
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
            "SUMMARIES_PUSH": summaries_push,
            "DEPLOY": deploy,
        },
    )
    return (tmp_path / "calls").read_text().split(), (tmp_path / "body").read_text()


FAILED = "failed, so some records have no summary or the primary model was withdrawn"
NONE_FAILED = "none failed, and any new ones were pushed"
NOT_RUN = "none pushed, summarize did not run or did not finish"
UNKNOWN = "unknown, check the run"


@pytest.mark.parametrize(
    ("outcomes", "archive", "summaries", "site"),
    [
        # summarize failed, and the site did or did not make it out
        (("success", "true", "success", "success"), "pushed", FAILED, "deployed"),
        (("success", "true", "success", "failure"), "pushed", FAILED, "deploy failed"),
        (("success", "true", "success", "skipped"), "pushed", FAILED, "not deployed"),
        (("success", "true", "success", "cancelled"), "pushed", FAILED, UNKNOWN),
        # some summaries failed, and pushing the rest did too
        (
            ("success", "true", "failure", "skipped"),
            "pushed",
            "failed, and any that were written were not pushed",
            "not deployed",
        ),
        (
            ("success", "true", "cancelled", "skipped"),
            "pushed",
            "failed, check the run for any that were written",
            "not deployed",
        ),
        # crawl, detect or the archive push failed, so nothing after it ran
        (("skipped", "", "skipped", "skipped"), "not pushed", NOT_RUN, "not deployed"),
        (("failure", "", "skipped", "skipped"), "not pushed", NOT_RUN, "not deployed"),
        # killed by the timeout: mid-push, mid-summarize, or before any output
        (("cancelled", "", "skipped", "skipped"), UNKNOWN, NOT_RUN, "not deployed"),
        (("success", "", "skipped", "skipped"), "pushed", NOT_RUN, "not deployed"),
        (("", "", "", "cancelled"), UNKNOWN, UNKNOWN, UNKNOWN),
        # summarize was fine, and a later stage was not
        (
            ("success", "false", "failure", "skipped"),
            "pushed",
            "none failed, but any new ones were not pushed",
            "not deployed",
        ),
        (("success", "false", "success", "skipped"), "pushed", NONE_FAILED, "not deployed"),
        (("success", "false", "success", "failure"), "pushed", NONE_FAILED, "deploy failed"),
        # no key: not a failure, and not a success either
        (
            ("success", "skipped", "success", "failure"),
            "pushed",
            "skipped, the MODEL_API_KEY secret is not set",
            "deploy failed",
        ),
    ],
)
def test_the_alert_reports_each_stage(tmp_path, outcomes, archive, summaries, site):
    calls, body = alert(tmp_path, *outcomes, open_issue="101")
    assert calls == ["comment"]  # one incident: never a second open issue
    assert body == (
        f"Still failing: {RUN_URL}\n\n"
        f"- Archive: {archive}\n- Summaries: {summaries}\n- Site: {site}\n\n"
        f"{CLOSING_RULE}"
    )


def test_a_first_alert_opens_the_issue_with_the_same_report(tmp_path):
    calls, body = alert(tmp_path, "success", "true", "success", "success", open_issue="")
    assert calls == ["create"]
    assert body.startswith(f"The scheduled crawl needs attention: {RUN_URL}\n\n- Archive: ")
    assert body.endswith(CLOSING_RULE)


def test_the_alert_is_wired_to_the_stages_it_reports():
    def step(name):
        return WORKFLOW.split(f"- name: {name}", 1)[1].split("- name: ", 1)[0]

    assert "id: push_archive\n" in step("Push the archive")
    assert "id: push_summaries\n" in step("Commit and push summaries")
    summarize = step("Summarize new change records")
    assert "id: summarize\n" in summarize
    no_key, _, ran = summarize.partition("exit 0")
    assert 'echo "summarize_failed=skipped" >> "$GITHUB_OUTPUT"' in no_key
    assert 'echo "summarize_failed=true" >> "$GITHUB_OUTPUT"' in ran
    assert 'echo "summarize_failed=false" >> "$GITHUB_OUTPUT"' in ran
    for line in (
        "archive_push: ${{ steps.push_archive.outcome }}",
        "summarize_failed: ${{ steps.summarize.outputs.summarize_failed }}",
        "summaries_push: ${{ steps.push_summaries.outcome }}",
    ):
        assert line in WORKFLOW
    for line in (
        "ARCHIVE_PUSH: ${{ needs.crawl.outputs.archive_push }}",
        "SUMMARIZE_FAILED: ${{ needs.crawl.outputs.summarize_failed }}",
        "SUMMARIES_PUSH: ${{ needs.crawl.outputs.summaries_push }}",
        "DEPLOY: ${{ needs.deploy.result }}",
    ):
        assert line in STEP
    # Only a real failure raises an alert by itself, not a missing key.
    assert "needs.crawl.outputs.summarize_failed == 'true')" in WORKFLOW
