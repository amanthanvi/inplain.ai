"""inplain.detect — git history of documents/ → change records in changes/."""

import json
import logging
from pathlib import Path

import pytest

from inplain import detect, schema
from inplain.crawl import Document
from inplain.git import commit_message
from inplain.detect import (
    REASON_ADDED,
    REASON_BELOW_THRESHOLD,
    REASON_COSMETIC,
    REASON_EFFECTIVE_DATE,
    REASON_REMOVED,
    REASON_RETURN,
    REASON_SPACING,
    Detector,
    assess_materiality,
    diff_lines,
    is_cosmetic_line,
    is_effective_date_line,
    parse_effective_date,
)

from .conftest import git

ROOT = Path(__file__).resolve().parents[1]
PROTOTYPES = ROOT / "prototypes"
GOLDEN = ROOT / "eval" / "golden" / "real-google-privacy-2026-04.json"

AUTHOR_DATE = "2026-08-19T12:00:00+00:00"

BASE_LINES = [
    "Privacy Policy",
    "Effective date: January 1, 2025",
    "We collect the information you give us when you use the service.",
    "We use that information to operate and improve the service.",
    "You can contact us with questions about this policy.",
    "© 2025 Example Corp.",
]

# SPEC §7's canonical insert: one sentence, 67 characters.
SELL_SENTENCE = "We now sell your personal information, to our advertising partners."


def text_of(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def commit_doc(
    root: Path,
    lines: list[str],
    *,
    company: str = "example",
    doc: str = "privacy",
    message: str | None = None,
    date: str = AUTHOR_DATE,
) -> str:
    """Write and commit one document the way T1 does: one path per commit,
    company/doc/url in the message, a controlled author date."""
    relpath = f"documents/{company}/{doc}.txt"
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text_of(lines), encoding="utf-8", newline="\n")
    if message is None:
        document = Document(company, company.title(), doc, f"https://{company}.com/{doc}")
        message = commit_message(document)
    git(root, "add", "--", relpath)
    git(root, "commit", "--no-verify", f"--date={date}", "-m", message, "--", relpath)
    return git(root, "rev-parse", "HEAD").strip()


def records_in(root: Path) -> list[Path]:
    return sorted((root / "changes").glob("*.json"))


# --------------------------------------------------------------------------
# line classification


def test_parse_effective_date_formats():
    assert parse_effective_date("Effective April 2, 2026 | Archived versions") == "2026-04-02"
    assert parse_effective_date("Effective date: January 1, 2025") == "2025-01-01"
    assert parse_effective_date("Last updated: 2025-06-01") == "2025-06-01"
    assert parse_effective_date("Updated 14 March 2026") == "2026-03-14"
    assert parse_effective_date("Updated 2 April 2026, replacing March 1, 2025") == "2026-04-02"
    assert parse_effective_date("no date here") is None
    assert parse_effective_date("Effective February 31, 2026") is None  # not a date
    # the first date on the line, whatever format each one is in
    assert parse_effective_date("Updated 2 April 2026. Replaces March 1, 2025.") == "2026-04-02"
    assert parse_effective_date("Updated 2026-05-01 (was January 3, 2025)") == "2026-05-01"


def test_effective_date_line_needs_keyword_and_date():
    assert is_effective_date_line("Effective date: January 1, 2025")
    assert is_effective_date_line("Last modified June 1, 2025.")
    assert not is_effective_date_line("We met on January 1, 2025.")  # no keyword
    assert not is_effective_date_line("Effective controls protect data.")  # no date


def test_cosmetic_covers_copyright_and_page_numbers_only():
    assert is_cosmetic_line("© 2025 Example Corp.")
    assert is_cosmetic_line("Copyright (c) 2024 Acme Inc. All rights reserved.")
    assert is_cosmetic_line("Page 3 of 12")
    assert is_cosmetic_line("- 7 -")
    assert not is_cosmetic_line("We collect your data.")


def test_effective_date_lines_are_never_cosmetic():
    line = "© 2026 Example — last updated January 5, 2026"
    assert is_effective_date_line(line)
    assert not is_cosmetic_line(line)


# --------------------------------------------------------------------------
# the diff and the gate


def test_diff_computed_once_feeds_hunks_counts_and_badge():
    old = ["a", "the old clause stays here", "z"]
    new = ["a", "the new clause goes here now", "z"]
    diff = diff_lines(old, new)
    assert len(diff.hunks) == 1
    assert 0.0 < diff.similarity_badge < 1.0
    materiality = assess_materiality(diff)
    # the same single diff's output is what the gate measured
    assert materiality.added_chars == len("the new clause goes here now")
    assert materiality.similarity_badge == diff.similarity_badge


def test_context_is_capped_at_three_lines():
    old = [f"line {i}" for i in range(10)]
    new = old[:5] + ["INSERTED"] + old[5:]
    (hunk,) = diff_lines(old, new).hunks
    assert len(hunk.context_before) == 3
    assert len(hunk.context_after) == 3
    assert hunk.old_start == 6
    assert hunk.new_start == 6


def test_context_stops_at_the_neighbouring_hunk():
    old = ["A", "B removed", "C", "D will change", "E"]
    new = ["A", "B2", "C", "D2", "E"]
    first, second = diff_lines(old, new).hunks
    assert first.context_before == ["A"]
    assert first.context_after == ["C"]
    assert second.context_before == ["C"]
    assert second.context_after == ["E"]


def test_removed_prose_beyond_threshold_is_material():
    old = ["keep", "You may opt out of all data sharing at any time via your settings.", "keep2"]
    diff = diff_lines(old, ["keep", "keep2"])
    materiality = assess_materiality(diff)
    assert materiality.material is True
    assert materiality.reason == REASON_REMOVED
    assert materiality.removed_chars == 66


# A spacing-only Hunk carries the same words on both Sides, so counting it would
# let whitespace publish a record and let one quote validate as either Side.

LONG_LINE = "We share device identifiers with service providers who help us run the service."


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ([LONG_LINE], [LONG_LINE.replace("device identifiers", "device  identifiers")]),
        # the shape of the two AWS records: a space after a non-breaking one
        ([LONG_LINE + "\xa0"], [LONG_LINE + "\xa0 "]),
        ([LONG_LINE], [LONG_LINE[:40], LONG_LINE[41:]]),
    ],
    ids=["inner space", "trailing space", "reflowed"],
)
def test_spacing_only_hunk_is_suppressed_with_reason(old, new):
    materiality = assess_materiality(diff_lines(["a", *old, "z"], ["a", *new, "z"]))
    assert (materiality.material, materiality.reason) == (False, REASON_SPACING)
    assert materiality.added_chars == materiality.removed_chars == 0


def test_a_term_moved_to_another_list_is_material():
    before = ["We never share:", LONG_LINE, "- your name", "We share:", "- crash reports"]
    after = ["We never share:", "- your name", "We share:", "- crash reports", LONG_LINE]
    assert assess_materiality(diff_lines(before, after)).material


COPYRIGHT_TERMS = "Copyright 2026 Example, LLC. No part of this site may be reproduced without permission."


@pytest.mark.parametrize(
    ("new", "verdict"),
    [
        (COPYRIGHT_TERMS + " You grant us a licence to sell your content.", (True, REASON_ADDED)),
        (COPYRIGHT_TERMS.replace("2026", "2027"), (False, REASON_COSMETIC)),
    ],
    ids=["terms changed", "yearly bump"],
)
def test_terms_behind_a_copyright_notice_are_measured(new, verdict):
    materiality = assess_materiality(diff_lines(["a", COPYRIGHT_TERMS], ["a", new]))
    assert (materiality.material, materiality.reason) == verdict


def test_sentence_insert_beside_a_spacing_only_hunk_stays_material():
    old = ["a", LONG_LINE, "b", "c", "d", "e"]
    new = ["a", LONG_LINE + " ", "b", "c", "d", SELL_SENTENCE, "e"]
    diff = diff_lines(old, new)
    assert len(diff.hunks) == 2
    materiality = assess_materiality(diff)
    assert materiality.material is True
    assert materiality.reason == REASON_ADDED
    assert materiality.added_chars == len(SELL_SENTENCE)  # only the real insert
    assert materiality.removed_chars == 0


def test_spacing_only_effective_date_line_is_not_a_date_change():
    old = ["a", "Effective date: January 1, 2025", "z"]
    new = ["a", "Effective date:  January 1, 2025 ", "z"]
    materiality = assess_materiality(diff_lines(old, new))
    assert materiality.effective_date_change is None
    assert materiality.material is False
    assert materiality.reason == REASON_SPACING


def test_effective_date_change_beside_a_spacing_only_hunk_is_still_material():
    old = ["Effective date: January 1, 2025", "b", "c", "d", LONG_LINE]
    new = ["Effective date: March 15, 2026", "b", "c", "d", LONG_LINE + " "]
    materiality = assess_materiality(diff_lines(old, new))
    assert materiality.material is True
    assert materiality.reason == REASON_EFFECTIVE_DATE
    assert materiality.effective_date_change == {"from": "2025-01-01", "to": "2026-03-15"}


# --------------------------------------------------------------------------
# the detector against real repositories


def test_first_snapshot_produces_no_record(repo, caplog):
    caplog.set_level(logging.INFO, logger="inplain.detect")
    commit_doc(repo, BASE_LINES)
    report = Detector(repo).run()
    assert (report.created, report.suppressed, report.skipped) == (0, 0, 1)
    assert records_in(repo) == []
    assert "track-start" in caplog.text  # logged, not silent


def test_real_change_produces_a_valid_record(repo):
    parent = commit_doc(repo, BASE_LINES)
    changed = BASE_LINES[:4] + [SELL_SENTENCE] + BASE_LINES[4:]
    # The name and URL of the day, which catalog.json no longer holds.
    document = Document("example", "Example Labs", "privacy", "https://labs.example/privacy")
    sha = commit_doc(
        repo, changed, date="2026-08-20T09:30:00+02:00", message=commit_message(document)
    )
    report = Detector(repo).run()
    assert report.created == 1 and report.suppressed == 0

    # load_record validates against the schema
    record = schema.load_record(repo / "changes" / f"example-privacy-{sha[:7]}.json")
    assert record["commit"] == sha
    assert record["parent_commit"] == parent
    assert record["company"] == "example"
    assert record["company_name"] == "Example Labs"
    assert record["doc"] == "privacy"
    assert record["source_url"] == "https://labs.example/privacy"
    # author date of the document commit, normalized to UTC — not wall clock
    assert record["detected_at"] == "2026-08-20T07:30:00Z"
    assert record["materiality"]["material"] is True
    assert record["materiality"]["reason"] == REASON_ADDED
    added = [line for hunk in record["hunks"] for line in hunk["added"]]
    assert SELL_SENTENCE in added


def test_a_failed_write_leaves_no_record_for_the_ledger_to_trust(repo, monkeypatch):
    commit_doc(repo, BASE_LINES)
    sha = commit_doc(repo, BASE_LINES[:4] + [SELL_SENTENCE] + BASE_LINES[4:])

    def boom(src, dst):
        raise OSError("disk went away mid-write")

    monkeypatch.setattr(schema.os, "replace", boom)
    with pytest.raises(OSError):
        Detector(repo).run()
    assert list((repo / "changes").iterdir()) == []
    monkeypatch.undo()

    assert Detector(repo).run().created == 1, "the next run is not wedged"
    assert (repo / "changes" / f"example-privacy-{sha[:7]}.json").exists()


def test_effective_date_only_change_is_material(repo):
    """AC-5: an effective-date-only change produces a material change record."""
    commit_doc(repo, BASE_LINES)
    changed = list(BASE_LINES)
    changed[1] = "Effective date: March 15, 2026"
    sha = commit_doc(repo, changed)
    report = Detector(repo).run()
    assert report.created == 1 and report.suppressed == 0
    record = schema.load_record(repo / "changes" / f"example-privacy-{sha[:7]}.json")
    materiality = record["materiality"]
    assert materiality["material"] is True
    assert materiality["reason"] == REASON_EFFECTIVE_DATE
    assert materiality["effective_date_change"] == {
        "from": "2025-01-01",
        "to": "2026-03-15",
    }
    (hunk,) = record["hunks"]
    assert hunk["removed"] == ["Effective date: January 1, 2025"]
    assert hunk["added"] == ["Effective date: March 15, 2026"]


def test_one_sided_effective_date_change_records_the_present_side():
    old = ["Effective date: January 5, 2024", "We collect data."]
    new = ["We collect data."]
    m = assess_materiality(diff_lines(old, new))
    assert m.material
    assert m.effective_date_change == {"from": "2024-01-05", "to": None}

    m = assess_materiality(diff_lines(new, old))
    assert m.effective_date_change == {"from": None, "to": "2024-01-05"}


OWN_DATE = "Last updated: April 28, 2026"
BANNER = "This Privacy Policy will be updated on November 20, 2026. See the changes."


@pytest.mark.parametrize(
    ("old", "new", "change"),
    [
        # The banner names the coming date; the policy still states its own.
        ([OWN_DATE], [BANNER, OWN_DATE], None),
        # The banner comes down as the new version takes effect.
        (
            [BANNER, OWN_DATE],
            ["Last updated: November 20, 2026"],
            {"from": "2026-04-28", "to": "2026-11-20"},
        ),
        # Links to superseded versions carry dates of their own.
        (
            ["Previous Notice (effective April 8, 2024 to April 20, 2025)"],
            ["Previous Notice (effective April 21, 2025 to November 25, 2026)"],
            None,
        ),
        (
            ["This Privacy Policy is effective as of November 4th, 2025."],
            ["This Privacy Policy is effective as of January 15, 2027."],
            {"from": "2025-11-04", "to": "2027-01-15"},
        ),
        (
            ["These Terms are effective as of May 1, 2025."],
            ["Our Terms were last updated on May 1, 2026."],
            {"from": "2025-05-01", "to": "2026-05-01"},
        ),
        # Too short to publish on length: only the dates make these material.
        ([OWN_DATE], ["New terms effective January 1, 2027", OWN_DATE], None),
        (
            ["Effective December 15, 2026. Last Revised May 26, 2026"],
            ["Effective December 15, 2026. Last Revised July 1, 2026"],
            None,
        ),
    ],
)
def test_the_date_change_is_the_documents_own(old, new, change):
    m = assess_materiality(diff_lines(old, new))
    assert m.material  # a dated notice is worth publishing either way
    assert m.effective_date_change == change


def test_rewording_a_dated_line_is_not_a_date_change():
    m = assess_materiality(
        diff_lines(["Last updated: July 1, 2026"], ["Last updated on July 1, 2026"])
    )
    assert (m.material, m.reason) == (False, REASON_BELOW_THRESHOLD)
    assert m.effective_date_change is None


@pytest.mark.parametrize(
    ("edited", "reason", "added_chars"),
    [
        ([*BASE_LINES[:-1], "© 2026 Example Corp."], REASON_COSMETIC, 0),
        ([line + " " for line in BASE_LINES], REASON_SPACING, 0),
        (
            [*BASE_LINES[:4], BASE_LINES[4].replace("with", "with any"), BASE_LINES[5]],
            REASON_BELOW_THRESHOLD,
            56,
        ),
    ],
)
def test_immaterial_change_is_recorded_as_suppressed(repo, edited, reason, added_chars):
    commit_doc(repo, BASE_LINES)
    sha = commit_doc(repo, edited)
    report = Detector(repo).run()
    assert (report.created, report.suppressed) == (0, 1)
    record = schema.load_record(repo / "changes" / f"example-privacy-{sha[:7]}.json")
    materiality = record["materiality"]
    assert (materiality["material"], materiality["reason"]) == (False, reason)
    assert materiality["added_chars"] == added_chars


def test_sentence_insert_into_large_document_is_material(repo):
    """SPEC §7's canonical insert; the ratio survives only as the display badge."""
    big = [
        f"Section {i}: we process the data described above for purpose {i}."
        for i in range(1000)
    ]
    commit_doc(repo, big)
    sha = commit_doc(repo, big[:500] + [SELL_SENTENCE] + big[500:])
    report = Detector(repo).run()
    assert report.created == 1
    record = schema.load_record(repo / "changes" / f"example-privacy-{sha[:7]}.json")
    materiality = record["materiality"]
    assert materiality["material"] is True
    assert materiality["reason"] == REASON_ADDED
    assert materiality["added_chars"] == 67
    assert materiality["similarity_badge"] > 0.99  # the ratio a gate would trust
    (hunk,) = record["hunks"]
    assert hunk["added"] == [SELL_SENTENCE]
    assert hunk["removed"] == []


def test_rerun_is_idempotent(repo, monkeypatch):
    commit_doc(repo, BASE_LINES)
    sha = commit_doc(repo, BASE_LINES[:4] + [SELL_SENTENCE] + BASE_LINES[4:])
    first = Detector(repo).run()
    assert first.created == 1
    path = repo / "changes" / f"example-privacy-{sha[:7]}.json"
    before = path.read_bytes()
    detector = Detector(repo)
    calls = []
    run = detector.git._run

    def counted(*args):
        calls.append(args[0])
        return run(*args)

    monkeypatch.setattr(detector.git, "_run", counted)
    second = detector.run()
    assert calls == ["log"]  # no per-document probes for first snapshots
    assert (second.created, second.suppressed) == (0, 0)
    assert second.skipped >= 2  # the first snapshot and the recorded change
    assert path.read_bytes() == before
    assert len(records_in(repo)) == 1
    # A newer change is still recorded after an already recorded one.
    commit_doc(repo, BASE_LINES[:4])
    assert Detector(repo).run().created == 1


def test_parent_is_the_immediate_commit_even_when_it_touched_no_documents(repo):
    commit_doc(repo, BASE_LINES)
    git(repo, "commit", "--allow-empty", "-m", "unrelated work")
    parent = git(repo, "rev-parse", "HEAD").strip()
    commit_doc(repo, BASE_LINES + [SELL_SENTENCE])
    assert Detector(repo).run().created == 1
    (path,) = records_in(repo)
    assert schema.load_record(path)["parent_commit"] == parent


def test_identity_falls_back_to_catalog_for_manual_commits(repo):
    commit_doc(repo, BASE_LINES)
    sha = commit_doc(
        repo,
        BASE_LINES[:4] + [SELL_SENTENCE] + BASE_LINES[4:],
        message="manual edit, no structured trailer",
    )
    Detector(repo).run()
    record = schema.load_record(repo / "changes" / f"example-privacy-{sha[:7]}.json")
    # conftest's seeded catalog.json supplies the identity instead
    assert record["company_name"] == "Example"
    assert record["source_url"] == "https://example.com/privacy"


def test_multiple_documents_get_distinct_records(repo):
    commit_doc(repo, BASE_LINES)
    commit_doc(repo, BASE_LINES, company="other", doc="tos")
    sha_a = commit_doc(repo, BASE_LINES[:4] + [SELL_SENTENCE] + BASE_LINES[4:])
    sha_b = commit_doc(
        repo,
        BASE_LINES[:2] + [SELL_SENTENCE] + BASE_LINES[2:],
        company="other",
        doc="tos",
    )
    report = Detector(repo).run()
    assert report.created == 2
    stems = {p.stem for p in records_in(repo)}
    assert stems == {f"example-privacy-{sha_a[:7]}", f"other-tos-{sha_b[:7]}"}


def test_non_document_paths_are_ignored(repo):
    commit_doc(repo, BASE_LINES)
    state = repo / "documents" / ".crawlstate.json"
    state.write_text("{}\n", encoding="utf-8", newline="\n")
    git(repo, "add", "--", "documents/.crawlstate.json")
    git(repo, "commit", "--no-verify", "-m", "crawl: update conditional-GET state")
    report = Detector(repo).run()
    assert (report.created, report.suppressed, report.skipped) == (0, 0, 1)
    assert records_in(repo) == []


def test_a_return_to_a_version_left_within_14_days_is_not_material(repo):
    old, new = BASE_LINES, BASE_LINES + [SELL_SENTENCE]
    commit_doc(repo, old, date="2026-01-01T00:00:00+00:00")
    commits = [
        (new, "2026-01-10", True),
        (old, "2026-01-24", False),  # left 14 days ago
        (new, "2026-02-03", False),
        (old, "2026-02-13", False),  # left 10 days ago, whenever it was first left
        (new, "2026-02-28", True),  # left 15 days ago: a real revert
    ]
    shas = [
        commit_doc(repo, lines, date=f"{date}T00:00:00+00:00") for lines, date, _ in commits
    ]
    Detector(repo).run()
    paths = [repo / "changes" / f"example-privacy-{sha[:7]}.json" for sha in shas]
    verdicts = [schema.load_record(path)["materiality"] for path in paths]
    assert [v["material"] for v in verdicts] == [material for *_, material in commits]
    assert {v["reason"] for v in verdicts if not v["material"]} == {REASON_RETURN}
    assert verdicts[2]["added_chars"] == len(SELL_SENTENCE)  # still says what changed

    # Decided from history, whichever records a rerun finds.
    before = [path.read_bytes() for path in paths]
    paths[2].unlink()
    Detector(repo).run()
    assert [path.read_bytes() for path in paths] == before


def test_a_deleted_document_does_not_stop_later_runs(repo):
    commit_doc(repo, BASE_LINES)
    sha = commit_doc(repo, BASE_LINES[:4] + [SELL_SENTENCE] + BASE_LINES[4:])
    git(repo, "rm", "documents/example/privacy.txt")
    git(repo, "commit", "-m", "drop example/privacy")
    commit_doc(repo, BASE_LINES)  # tracked again: a first Snapshot, not a change
    report = Detector(repo).run()
    assert (report.created, report.suppressed, report.skipped) == (1, 0, 2)
    assert [p.stem for p in records_in(repo)] == [f"example-privacy-{sha[:7]}"]


# --------------------------------------------------------------------------
# the prototype pair: a real Google privacy diff, end to end


def test_prototype_sample_pair_roundtrips_through_git(repo):
    previous = (PROTOTYPES / "sample-previous.txt").read_text(encoding="utf-8")
    current = (PROTOTYPES / "sample-current.txt").read_text(encoding="utf-8")
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    commit_doc(repo, previous.splitlines(), company="google", doc="privacy")
    sha = commit_doc(repo, current.splitlines(), company="google", doc="privacy")

    report = Detector(repo).run()
    assert report.created == 1
    record = schema.load_record(repo / "changes" / f"google-privacy-{sha[:7]}.json")
    assert record["materiality"]["material"] is True

    # Framing (context, grouping) may differ from the golden Hunks; the changed
    # lines and the Side each is on may not.
    for side in ("removed", "added"):
        ours, expected = (
            {line for hunk in hunks for line in hunk[side]}
            for hunks in (record["hunks"], golden["hunks"])
        )
        assert ours == expected
    # the page's effective-date line was removed without a replacement:
    # the removed side is recorded, the absent side is null
    assert record["materiality"]["effective_date_change"] == {
        "from": "2026-04-02",
        "to": None,
    }


# --------------------------------------------------------------------------
# CLI


def test_cli_prints_counts_and_exits_zero(repo, capsys):
    commit_doc(repo, BASE_LINES)
    commit_doc(repo, BASE_LINES[:4] + [SELL_SENTENCE] + BASE_LINES[4:])
    assert detect.main(["--root", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "created=1" in out
    assert "skipped=1" in out
    assert "suppressed=0" in out


def test_cli_aborts_with_exit_2_outside_a_repository(tmp_path, capsys):
    assert detect.main(["--root", str(tmp_path)]) == 2
    assert "detect aborted" in capsys.readouterr().err
