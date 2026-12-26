"""T2 — git history of ``documents/`` → change records in ``changes/``.

Walks every commit that touched ``documents/<company>/<doc>.txt`` and writes
``changes/<id>.json`` (the normative shape lives in ``inplain.schema`` /
``docs/decisions/G1-word-level-highlighting.md``) for each one that does not
have a record yet. **Existence of ``changes/<id>.json`` is the ledger** — the
id is derived from the immutable document commit, so re-running is idempotent
and an interrupted run resumes where it stopped.

One ``difflib.SequenceMatcher`` pass over the two git blobs feeds the Hunks, the
Materiality counts and the similarity badge. difflib rather than ``git diff``:
its output is a data structure, not text to re-parse, and it does not change
with the git version or its diff settings. A Document's first Snapshot is where
tracking starts, not a change, so it gets no record.

Run it: ``python -m inplain.detect [--root PATH] [--changes PATH]``
"""

import argparse
import difflib
import logging
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import REPO_ROOT, schema, setup_cli_logging
from .git import Git, GitError, is_crawl_commit, message_identity
from .schema import ChangeRecord, Hunk, Materiality

log = logging.getLogger("inplain.detect")

# Materiality threshold: roughly ONE FULL SENTENCE of added or removed prose,
# measured in normalized characters (whitespace runs collapsed to one space).
# 60 is deliberately under the canonical 67-character "we now sell your
# personal information…" insert (SPEC §7) and around the length of a short but
# complete English sentence; a document-relative ratio is banned as a gate
# because it cannot express "one clause got materially worse".
SENTENCE_CHARS = 60

# Some pages flip between two versions. A text that comes back this soon after
# it was replaced is the page flipping, not the policy changing.
RETURN_WINDOW = timedelta(days=14)

# Reasons are machine-readable constants; one is ALWAYS recorded (SPEC §7).
REASON_ADDED = "added_prose_exceeds_sentence_threshold"
REASON_REMOVED = "removed_prose_exceeds_sentence_threshold"
REASON_EFFECTIVE_DATE = "effective_date_change"
REASON_BELOW_THRESHOLD = "below_sentence_threshold"
REASON_COSMETIC = "known_cosmetic_only"
REASON_SPACING = "whitespace_only"
REASON_RETURN = "returns_to_recent_version"
REASON_RECAPTURE = "recaptured_not_changed"

# "© 2026 Example", "(c) 2025", "Copyright © 2019-2026 Acme Inc."
_COPYRIGHT_NOTICE = re.compile(
    r"^\s*(copyright\s*(©|\(c\))?|©|\(c\))([\s–-]*(19|20)\d{2})+\b", re.IGNORECASE
)

# Known-cosmetic patterns: copyright lines and page numbers. Deliberately
# narrow: a cosmetic line the patterns miss just counts as prose, which errs
# toward material — the safe direction.
COSMETIC_PATTERNS = (
    _COPYRIGHT_NOTICE,
    re.compile(r"^\s*page\s+\d+(\s+of\s+\d+)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*-?\s*\d+\s*-?\s*$"),  # a bare page number
)

# Effective-date / last-updated lines. Broad on purpose: a false positive errs
# toward material, which is the safe direction for a trust product. A line
# counts only when a keyword AND a parseable date appear together.
_EFFECTIVE_KEYWORDS = re.compile(
    r"\b(effective|last\s+(updated|modified|revised)|updated|revised"
    r"|date\s+of\s+last\s+revision)\b",
    re.IGNORECASE,
)
# The line that states the Document's OWN date opens with the keyword ("Last
# updated: …", "This Privacy Policy is effective as of …"). A banner about a
# coming change or a link to an old version carries a keyword and a date too,
# but they are not this version's date.
_OWN_DATE_LINE = re.compile(
    rf"^\W*((this|these|our)\s+[\w' ]{{1,40}}?\s+(is|was|are|were)\s+)?{_EFFECTIVE_KEYWORDS.pattern}",
    re.IGNORECASE,
)
_MONTHS = {
    name: index
    for index, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_PATTERNS = (
    # April 2, 2026 / Apr 2 2026
    re.compile(
        rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b",
        re.IGNORECASE,
    ),
    # 2 April 2026
    re.compile(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_ALT})\.?,?\s+(\d{{4}})\b",
        re.IGNORECASE,
    ),
    # 2026-04-02
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"),
)

_DOCUMENT_FILE = re.compile(r"^documents/(?P<company>[a-z0-9-]+)/(?P<doc>[a-z0-9-]+)\.txt$")


# --------------------------------------------------------------------------
# line classification


def _dates(line: str) -> list[str]:
    """Every date on the line, in order, normalized to YYYY-MM-DD."""
    matches = [match for pattern in _DATE_PATTERNS for match in pattern.finditer(line)]
    dates = []
    for match in sorted(matches, key=re.Match.start):
        a, b, c = match.groups()
        try:
            if a.isdigit() and len(a) == 4:
                date = datetime(int(a), int(b), int(c))
            elif a.isdigit():
                date = datetime(int(c), _MONTHS[b.lower()], int(a))
            else:
                date = datetime(int(c), _MONTHS[a.lower()], int(b))
        except ValueError:  # February 31
            continue
        dates.append(date.strftime("%Y-%m-%d"))
    return dates


def parse_effective_date(line: str) -> str | None:
    """The first date on the line, normalized to YYYY-MM-DD, or None."""
    return next(iter(_dates(line)), None)


def is_effective_date_line(line: str) -> bool:
    """Keyword plus a parseable date. Checked BEFORE cosmetic patterns; an
    effective-date line is never cosmetic, whatever else it contains."""
    return bool(_EFFECTIVE_KEYWORDS.search(line)) and parse_effective_date(line) is not None


def is_cosmetic_line(line: str) -> bool:
    """Shorter than a sentence and matching a cosmetic pattern: real terms can
    follow a copyright notice on the same line."""
    if is_effective_date_line(line) or normalized_chars([line]) >= SENTENCE_CHARS:
        return False
    return any(pattern.search(line) for pattern in COSMETIC_PATTERNS)


def _normalized(line: str) -> str:
    return " ".join(line.split())


def normalized_chars(lines: Sequence[str]) -> int:
    """Changed content measured in normalized characters: whitespace runs
    collapse to one space so formatting churn cannot buy materiality."""
    return sum(len(_normalized(line)) for line in lines)


def _mask_year(line: str) -> str:
    return _COPYRIGHT_NOTICE.sub(
        lambda notice: re.sub(r"\d", "0", notice[0]), _normalized(line)
    )


def spacing_only(removed: Sequence[str], added: Sequence[str]) -> bool:
    """Both Sides exist and differ only in whitespace or line breaks. One rule
    for the Materiality gate and the site's "Only spacing" label."""
    return bool(removed and added) and (
        "".join("".join(removed).split()) == "".join("".join(added).split())
    )


def stated_date(lines: Sequence[str]) -> str | None:
    """The date a whole Snapshot gives for itself, or None."""
    for line in lines:
        if _OWN_DATE_LINE.search(line) and (date := parse_effective_date(line)):
            return date
    return None


def _effective_dates(lines: Sequence[str]) -> set[str]:
    return {date for line in lines if is_effective_date_line(line) for date in _dates(line)}


# --------------------------------------------------------------------------
# the diff — computed ONCE; everything below consumes this one result


@dataclass(frozen=True)
class Diff:
    """One SequenceMatcher pass: the hunks and the badge."""

    hunks: list[Hunk]
    similarity_badge: float
    effective_date_change: dict[str, str | None] | None


def diff_lines(old_lines: Sequence[str], new_lines: Sequence[str]) -> Diff:
    """difflib.SequenceMatcher over the two snapshots, one pass.

    Each non-equal opcode becomes one hunk with up to MAX_CONTEXT_LINES of
    surrounding context, stopping at the neighbouring hunk: a line another
    hunk removes is never shown as unchanged context. The similarity badge is
    character-weighted (matched line characters over total characters) so it
    reflects "how much of the document is unchanged" — computed from these
    same opcodes, and stored for display only.
    """
    matcher = difflib.SequenceMatcher(None, list(old_lines), list(new_lines), autojunk=False)
    hunks: list[Hunk] = []
    equal_chars = 0
    opcodes = matcher.get_opcodes()
    # Old-side bounds of the neighbouring changes, for each hunk's context.
    next_starts = [op[1] for op in opcodes if op[0] != "equal"][1:] + [len(old_lines)]
    prev_end = 0
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            equal_chars += sum(len(line) + 1 for line in old_lines[i1:i2])
            continue
        context = schema.MAX_CONTEXT_LINES
        next_start = next_starts[len(hunks)]
        hunks.append(
            Hunk(
                id=f"h{len(hunks) + 1}",
                old_start=i1 + 1,
                new_start=j1 + 1,
                context_before=list(old_lines[max(prev_end, i1 - context) : i1]),
                removed=list(old_lines[i1:i2]),
                added=list(new_lines[j1:j2]),
                context_after=list(old_lines[i2 : min(next_start, i2 + context)]),
            )
        )
        prev_end = i2
    total_chars = sum(len(line) + 1 for line in [*old_lines, *new_lines])
    similarity = 2.0 * equal_chars / total_chars
    before, after = stated_date(old_lines), stated_date(new_lines)
    date_change = {"from": before, "to": after} if before != after else None
    return Diff(hunks, round(similarity, 4), date_change)


def assess_materiality(
    diff: Diff, *, returned: bool = False, recaptured: bool = False
) -> Materiality:
    """The gate, in absolute normalized characters of changed prose.

    Cosmetic lines, spacing-only Hunks and a yearly bump of a copyright notice
    add and remove nothing. A changed effective date is material on its own
    (AC-5). A return to a recent version (``returned``) never is, nor is a
    Snapshot committed by hand (``recaptured``): the way we copy the page
    changed, not the page.
    ``added_chars`` and ``removed_chars`` record what was measured, whatever
    the verdict.
    """
    changed = [h for h in diff.hunks if not spacing_only(h.removed, h.added)]
    removed_lines = [line for hunk in changed for line in hunk.removed]
    added_lines = [line for hunk in changed for line in hunk.added]
    # Real terms can follow the notice on its line, so only the year is ignored.
    bumped = set.intersection(
        *(
            {_mask_year(line) for line in lines if _COPYRIGHT_NOTICE.search(line)}
            for lines in (removed_lines, added_lines)
        )
    )
    removed_prose, added_prose = (
        [ln for ln in lines if not is_cosmetic_line(ln) and _mask_year(ln) not in bumped]
        for lines in (removed_lines, added_lines)
    )
    added_chars = normalized_chars(added_prose)
    removed_chars = normalized_chars(removed_prose)

    # Any effective date counts here, a banner's included. Rewording a dated
    # line without changing its date does not.
    effective_touched = _effective_dates(removed_lines) != _effective_dates(added_lines)

    if recaptured:
        material, reason = False, REASON_RECAPTURE
    elif returned:
        material, reason = False, REASON_RETURN
    elif not changed:
        material, reason = False, REASON_SPACING
    elif added_chars >= SENTENCE_CHARS:
        material, reason = True, REASON_ADDED
    elif removed_chars >= SENTENCE_CHARS:
        material, reason = True, REASON_REMOVED
    elif effective_touched:
        material, reason = True, REASON_EFFECTIVE_DATE
    elif not added_prose and not removed_prose:
        material, reason = False, REASON_COSMETIC
    else:
        material, reason = False, REASON_BELOW_THRESHOLD

    return Materiality(
        material=material,
        reason=reason,
        added_chars=added_chars,
        removed_chars=removed_chars,
        similarity_badge=diff.similarity_badge,
        effective_date_change=diff.effective_date_change,
    )


# --------------------------------------------------------------------------
# the detector


@dataclass
class DetectReport:
    created: int = 0  # material records written this run
    suppressed: int = 0  # immaterial records written this run (still recorded)
    skipped: int = 0  # ledger hits, first snapshots, no-op commits


class Detector:
    def __init__(self, root: Path, *, changes_dir: Path | None = None) -> None:
        self.root = Path(root)
        self.changes_dir = Path(changes_dir or self.root / "changes")
        self.git = Git(self.root)

    def _identity(self, company: str, doc: str, message: str) -> tuple[str, str]:
        """(company_name, source_url): the T1 commit message is authoritative
        (it is immutable alongside the snapshot); catalog.json is the fallback."""
        name, url = message_identity(message)
        if name is None or url is None:
            catalog = {e["slug"]: e for e in schema.load_catalog(self.root / "catalog.json")}
            entry = catalog.get(company, {"name": company, "policy_urls": {}})
            name = name or entry["name"]
            url = url or entry["policy_urls"].get(doc, "")
        return name, url

    # -- one commit ---------------------------------------------------------

    @staticmethod
    def _detected_at(author_date_iso: str) -> str:
        """The commit's author date, in UTC. Deterministic and resume-safe:
        re-running detect later yields byte-identical records."""
        moment = datetime.fromisoformat(author_date_iso).astimezone(UTC)
        return moment.isoformat().replace("+00:00", "Z")

    def detect_one(
        self,
        sha: str,
        author_date_iso: str,
        message: str,
        relpath: str,
        company: str,
        doc: str,
        returned: bool,
    ) -> ChangeRecord | None:
        """The change record for one (commit, document), or None for a first
        snapshot / no-op. Raises GitError when git itself fails."""
        parent_sha = self.git.parent_sha(sha)
        if parent_sha is None or not self.git.path_exists_at(parent_sha, relpath):
            log.info(
                "track-start %s/%s at %s — first snapshot, not a change; "
                "no record is produced",
                company,
                doc,
                sha[:7],
            )
            return None
        old_lines = self.git.blob_text(parent_sha, relpath).splitlines()
        new_lines = self.git.blob_text(sha, relpath).splitlines()
        if old_lines == new_lines:
            log.info("no content change for %s/%s at %s", company, doc, sha[:7])
            return None
        diff = diff_lines(old_lines, new_lines)
        company_name, source_url = self._identity(company, doc, message)
        return ChangeRecord(
            company=company,
            company_name=company_name,
            doc=doc,
            source_url=source_url,
            commit=sha,
            parent_commit=parent_sha,
            detected_at=self._detected_at(author_date_iso),
            materiality=assess_materiality(
                diff, returned=returned, recaptured=not is_crawl_commit(message)
            ),
            hunks=diff.hunks,
        )

    # -- the run --------------------------------------------------------------

    def run(self) -> DetectReport:
        report = DetectReport()
        replaced_at: dict[tuple[str, str], datetime] = {}  # by (path, blob)
        for sha, author_date, message, files in self.git.document_commits("documents"):
            made_at = datetime.fromisoformat(author_date)
            for relpath, old_blob, new_blob in files:
                match = _DOCUMENT_FILE.match(relpath)
                if not match:
                    continue
                company, doc = match.group("company"), match.group("doc")
                # Before the ledger check, so the answer comes from history
                # alone, whichever records already exist.
                last_seen = replaced_at.get((relpath, new_blob))
                returned = last_seen is not None and made_at - last_seen <= RETURN_WINDOW
                replaced_at[relpath, old_blob] = made_at
                rid = schema.record_id(company, doc, sha)
                out_path = self.changes_dir / f"{rid}.json"
                if out_path.exists():
                    # The ledger: this commit's change is already recorded.
                    report.skipped += 1
                    continue
                record = self.detect_one(
                    sha, author_date, message, relpath, company, doc, returned
                )
                if record is None:
                    report.skipped += 1
                    continue
                schema.dump_record(record.to_dict(), out_path)
                materiality = record.materiality
                if materiality.material:
                    report.created += 1
                else:
                    report.suppressed += 1
                log.info(
                    "%s %s (%s, +%d/-%d chars, %d hunks)",
                    "created" if materiality.material else "suppressed",
                    rid,
                    materiality.reason,
                    materiality.added_chars,
                    materiality.removed_chars,
                    len(record.hunks),
                )
        return report


# --------------------------------------------------------------------------
# CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m inplain.detect",
        description=(
            "Walk the git history of documents/ and write a change record to "
            "changes/<id>.json for every document commit that lacks one. "
            "Idempotent: existing records are the ledger."
        ),
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root")
    parser.add_argument("--changes", type=Path, default=None, help="changes/ output dir")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_cli_logging(log, verbose=False)
    detector = Detector(args.root, changes_dir=args.changes)
    try:
        report = detector.run()
    except (GitError, OSError, ValueError) as exc:
        print(f"detect aborted: {exc}", file=sys.stderr)
        return 2
    print(
        f"created={report.created} skipped={report.skipped} "
        f"suppressed={report.suppressed}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
