"""T2 — git history of ``documents/`` → change records in ``changes/``.

Walks every commit that touched ``documents/<company>/<doc>.txt`` and writes
``changes/<id>.json`` (the normative shape lives in ``inplain.schema`` /
``docs/decisions/G1-word-level-highlighting.md``) for each one that does not
have a record yet. **Existence of ``changes/<id>.json`` is the ledger** — the
id is derived from the immutable document commit, so re-running is idempotent
and an interrupted run resumes where it stopped.

Decisions, each traceable to a verified v0.2.0 defect:

* **The diff is computed once.** One ``difflib.SequenceMatcher`` pass over the
  two git blobs feeds the hunks, the materiality counts, AND the similarity
  badge. difflib over blob contents beats shelling to ``git diff`` because its
  output is a data structure, not text to re-parse, and it is deterministic
  across git versions and diff-algorithm settings. v0.2.0 ran SequenceMatcher
  *and* diff_match_patch in one module, then recomputed both in another.
* **Materiality is absolute changed content, never a ratio**
  (:data:`SENTENCE_CHARS`). A 67-character "we now sell your personal
  information" insert into a 65k policy scores ~0.997 whole-document
  similarity; a ratio gate drops exactly the changes that matter most. The
  whole-document ratio is computed from the same single diff and stored ONLY
  as ``materiality.similarity_badge``.
* **Effective-date lines are signal, not noise** (AC-5). A changed one is
  material on its own and never cosmetic. ``materiality.effective_date_change``
  states the Document's own date before and after (:func:`stated_date`).
* **Known-cosmetic suppression** covers copyright lines and page numbers only.
* **A spacing-only Hunk buys nothing**: when its Sides differ only in
  whitespace or line breaks it is left out of the gate (:func:`spacing_only`,
  the same rule the site uses to say "Only spacing or line breaks changed").
* **Every suppression records its reason**: an immaterial change still gets a
  record, with ``material: false`` and a machine-readable reason. Suppressed
  means unpublished, never unrecorded.
* ``detected_at`` is the document commit's author date — deterministic and
  resume-safe — never the wall clock at detection time.
* A document's FIRST snapshot produces no change record: track-start is not a
  change. It is logged, not silently skipped.

Run it: ``python -m inplain.detect [--root PATH] [--documents PATH]
[--changes PATH] [--limit N] [-v]``
"""

from __future__ import annotations

import argparse
import difflib
import logging
import re
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import REPO_ROOT, schema, setup_cli_logging
from .git import Git, GitError, message_identity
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
REASON_MOVED = "moved_lines_only"
REASON_RETURN = "returns_to_recent_version"

# "© 2026 Example", "(c) 2025", "Copyright © 2019-2026 Acme Inc."
_COPYRIGHT_NOTICE = re.compile(
    r"^\s*(copyright\s*(©|\(c\))?|©|\(c\))([\s–-]*(19|20)\d{2})+\b", re.IGNORECASE
)

# Known-cosmetic patterns: copyright lines and page numbers, and NOTHING that
# could match an effective-date line (v0.2.0 stripped those as noise, which
# made the most legally meaningful line in a policy structurally invisible).
# Deliberately narrow: a cosmetic line the patterns miss just counts as prose,
# which errs toward material — the safe direction.
COSMETIC_PATTERNS = (
    _COPYRIGHT_NOTICE,
    re.compile(r"^\s*page\s+\d+(\s+of\s+\d+)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*-?\s*\d+\s*-?\s*$"),  # a bare page number
)

# Effective-date / last-updated lines. Broad on purpose: a false positive errs
# toward material, which is the safe direction for a trust product. A line
# counts only when a keyword AND a parseable date appear together.
_EFFECTIVE_KEYWORDS = re.compile(
    r"\b(effective(\s+date)?|last\s+(updated|modified|revised)|updated|revised"
    r"|date\s+of\s+last\s+revision)\b",
    re.IGNORECASE,
)
# The line that states the Document's OWN date opens with the keyword ("Last
# updated: …", "This Privacy Policy is effective as of …"). A banner about a
# coming change or a link to an old version carries a keyword and a date too,
# but they are not this version's date.
_OWN_DATE_LINE = re.compile(
    rf"^\W*(this\s+[\w' ]{{1,40}}?\s+(is|was)\s+)?{_EFFECTIVE_KEYWORDS.pattern}",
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

_DOCUMENT_FILE = re.compile(r"^(?P<company>[a-z0-9-]+)/(?P<doc>[a-z0-9-]+)\.txt$")


# --------------------------------------------------------------------------
# line classification


def parse_effective_date(line: str) -> str | None:
    """The first date on the line, normalized to YYYY-MM-DD, or None."""
    matches = [match for pattern in _DATE_PATTERNS for match in pattern.finditer(line)]
    for match in sorted(matches, key=re.Match.start):
        a, b, c = match.groups()
        try:
            if a.isdigit() and len(a) == 4:
                date = datetime(int(a), int(b), int(c))
            elif a.isdigit():
                date = datetime(int(c), _MONTHS[b.lower().rstrip(".")], int(a))
            else:
                date = datetime(int(c), _MONTHS[a.lower().rstrip(".")], int(b))
        except (KeyError, ValueError):
            continue
        return date.strftime("%Y-%m-%d")
    return None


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


def normalized_chars(lines: Iterable[str]) -> int:
    """Changed content measured in normalized characters: whitespace runs
    collapse to one space so formatting churn cannot buy materiality."""
    return sum(len(_normalized(line)) for line in lines)


def _comparable(line: str) -> str:
    """The normalized line, same length, with the year of a copyright notice
    masked: a yearly bump leaves it equal."""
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


def _effective_dates(lines: Sequence[str]) -> set[str | None]:
    return {parse_effective_date(line) for line in lines if is_effective_date_line(line)}


# --------------------------------------------------------------------------
# the diff — computed ONCE; everything below consumes this one result


@dataclass(frozen=True)
class Diff:
    """One SequenceMatcher pass: hunks, changed lines, and the badge."""

    hunks: list[Hunk]
    removed_lines: list[str]
    added_lines: list[str]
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
    removed_all: list[str] = []
    added_all: list[str] = []
    equal_chars = 0
    opcodes = matcher.get_opcodes()
    # Old-side bounds of the neighbouring changes, for each hunk's context.
    next_starts = [op[1] for op in opcodes if op[0] != "equal"][1:] + [len(old_lines)]
    prev_end = 0
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            equal_chars += sum(len(line) + 1 for line in old_lines[i1:i2])
            continue
        removed = list(old_lines[i1:i2])
        added = list(new_lines[j1:j2])
        removed_all.extend(removed)
        added_all.extend(added)
        context = schema.MAX_CONTEXT_LINES
        next_start = next_starts[len(hunks)]
        hunks.append(
            Hunk(
                id=f"h{len(hunks) + 1}",
                old_start=i1 + 1,
                new_start=j1 + 1,
                context_before=list(old_lines[max(prev_end, i1 - context) : i1]),
                removed=removed,
                added=added,
                context_after=list(old_lines[i2 : min(next_start, i2 + context)]),
            )
        )
        prev_end = i2
    total_chars = sum(len(line) + 1 for line in old_lines) + sum(
        len(line) + 1 for line in new_lines
    )
    similarity = 1.0 if total_chars == 0 else (2.0 * equal_chars) / total_chars
    before, after = stated_date(old_lines), stated_date(new_lines)
    date_change = {"from": before, "to": after} if before != after else None
    return Diff(hunks, removed_all, added_all, round(similarity, 4), date_change)


def assess_materiality(diff: Diff, *, returned: bool = False) -> Materiality:
    """The gate, in absolute normalized characters of changed prose.

    Known-cosmetic lines are excluded from the gated counts (they are what the
    suppression exists for); effective-date lines are always included and are
    material on their own (AC-5). ``added_chars``/``removed_chars`` record
    exactly what was gated. The document-similarity ratio takes no part in the
    decision — it is stored as a display badge and nothing more.
    Spacing-only Hunks are left out entirely: their Sides carry the same
    words, so they add and remove nothing. So is a line both Sides carry,
    whichever Hunks it is in: it moved. difflib picks which of two swapped
    lines "moved", so counting it would make the verdict depend on direction.
    A return to a recent version (``returned``) is immaterial whatever it
    changes; the counts still say what.
    """
    changed = [h for h in diff.hunks if not spacing_only(h.removed, h.added)]
    removed_lines = [line for hunk in changed for line in hunk.removed]
    added_lines = [line for hunk in changed for line in hunk.added]
    removed, added = (
        Counter(_comparable(line) for line in lines if not is_cosmetic_line(line))
        for lines in (removed_lines, added_lines)
    )
    added_chars = normalized_chars((added - removed).elements())
    removed_chars = normalized_chars((removed - added).elements())

    # Any effective date counts here, a banner's included. Rewording a dated
    # line without changing its date does not.
    effective_touched = _effective_dates(removed_lines) != _effective_dates(added_lines)

    if returned:
        material, reason = False, REASON_RETURN
    elif diff.hunks and not changed:
        material, reason = False, REASON_SPACING
    elif added_chars >= SENTENCE_CHARS:
        material, reason = True, REASON_ADDED
    elif removed_chars >= SENTENCE_CHARS:
        material, reason = True, REASON_REMOVED
    elif effective_touched:
        # An effective-date-only change IS material (AC-5), and the reason
        # records exactly that.
        material, reason = True, REASON_EFFECTIVE_DATE
    elif sorted(map(_normalized, removed_lines)) == sorted(map(_normalized, added_lines)):
        material, reason = False, REASON_MOVED
    elif added == removed:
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
    def __init__(
        self,
        root: Path,
        *,
        documents_dir: Path | None = None,
        changes_dir: Path | None = None,
    ) -> None:
        self.root = Path(root)
        self.documents_dir = Path(documents_dir or self.root / "documents")
        self.changes_dir = Path(changes_dir or self.root / "changes")
        self.git = Git(self.root)
        self._catalog: dict[str, dict[str, object]] | None = None

    def _docs_relpath(self) -> str:
        try:
            return (
                self.documents_dir.resolve()
                .relative_to(self.root.resolve())
                .as_posix()
            )
        except ValueError as exc:
            raise GitError(
                f"documents dir {self.documents_dir} is not inside the repository "
                f"root {self.root}"
            ) from exc

    # -- identity fallbacks -------------------------------------------------

    def _catalog_entry(self, company: str) -> dict[str, object]:
        if self._catalog is None:
            self._catalog = {}
            path = self.root / "catalog.json"
            if path.exists():
                try:
                    self._catalog = {e["slug"]: e for e in schema.load_catalog(path)}
                except ValueError as exc:
                    log.warning("could not read catalog.json for names: %s", exc)
        return self._catalog.get(company, {})

    def _identity(self, company: str, doc: str, message: str) -> tuple[str, str]:
        """(company_name, source_url): the T1 commit message is authoritative
        (it is immutable alongside the snapshot); catalog.json is the fallback."""
        name, url = message_identity(message)
        if name is None or url is None:
            entry = self._catalog_entry(company)
            if name is None:
                name = str(entry.get("name") or company)
            if url is None:
                urls = entry.get("policy_urls")
                url = str(urls.get(doc, "")) if isinstance(urls, dict) else ""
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
        old_text = self.git.blob_text(parent_sha, relpath)
        new_text = self.git.blob_text(sha, relpath)
        if old_text == new_text:
            log.info("no content change for %s/%s at %s", company, doc, sha[:7])
            return None
        diff = diff_lines(old_text.splitlines(), new_text.splitlines())
        if not diff.hunks:
            log.info("empty diff for %s/%s at %s", company, doc, sha[:7])
            return None
        company_name, source_url = self._identity(company, doc, message)
        return ChangeRecord(
            company=company,
            company_name=company_name,
            doc=doc,
            source_url=source_url,
            commit=sha,
            parent_commit=parent_sha,
            detected_at=self._detected_at(author_date_iso),
            materiality=assess_materiality(diff, returned=returned),
            hunks=diff.hunks,
        )

    # -- the run --------------------------------------------------------------

    def run(self, limit: int | None = None) -> DetectReport:
        report = DetectReport()
        docs_relpath = self._docs_relpath()
        prefix = docs_relpath + "/"
        replaced_at: dict[tuple[str, str], datetime] = {}  # by (path, blob)
        for sha, author_date, message, files in self.git.document_commits(docs_relpath):
            made_at = datetime.fromisoformat(author_date)
            for relpath, old_blob, new_blob in files:
                if not relpath.startswith(prefix):
                    continue
                match = _DOCUMENT_FILE.match(relpath[len(prefix) :])
                if not match:
                    continue
                company, doc = match.group("company"), match.group("doc")
                # Before the ledger check, so the answer comes from history
                # alone, whichever records already exist.
                last_seen = replaced_at.get((relpath, new_blob))
                returned = last_seen is not None and made_at - last_seen <= RETURN_WINDOW
                replaced_at[relpath, old_blob] = made_at
                if limit is not None and report.created + report.suppressed >= limit:
                    return report
                rid = schema.record_id(company, doc, sha)
                out_path = self.changes_dir / f"{rid}.json"
                if out_path.exists():
                    # The ledger: this commit's change is already recorded.
                    log.debug("already recorded %s", rid)
                    report.skipped += 1
                    continue
                record = self.detect_one(
                    sha, author_date, message, relpath, company, doc, returned
                )
                if record is None:
                    report.skipped += 1
                    continue
                payload = record.to_dict()
                schema.dump_record(payload, out_path)
                materiality = record.materiality
                if materiality.material:
                    report.created += 1
                    log.info(
                        "created %s (%s, +%d/-%d chars, %d hunks)",
                        record.id,
                        materiality.reason,
                        materiality.added_chars,
                        materiality.removed_chars,
                        len(record.hunks),
                    )
                else:
                    # Suppressed means unpublished, not unrecorded: the record
                    # exists, carries material:false, and names its reason.
                    report.suppressed += 1
                    log.info(
                        "suppressed %s (%s, +%d/-%d chars) — recorded, unpublished",
                        record.id,
                        materiality.reason,
                        materiality.added_chars,
                        materiality.removed_chars,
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
    parser.add_argument("--root", type=Path, default=None, help="repository root")
    parser.add_argument("--documents", type=Path, default=None, help="documents/ dir")
    parser.add_argument("--changes", type=Path, default=None, help="changes/ output dir")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="write at most N records this run (oldest commits first)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_cli_logging(log, args.verbose)
    root = args.root or REPO_ROOT
    detector = Detector(
        root, documents_dir=args.documents, changes_dir=args.changes
    )
    try:
        report = detector.run(limit=args.limit)
    except (GitError, schema.SchemaError, OSError, ValueError) as exc:
        print(f"detect aborted: {exc}", file=sys.stderr)
        return 2
    print(
        f"created={report.created} skipped={report.skipped} "
        f"suppressed={report.suppressed}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
