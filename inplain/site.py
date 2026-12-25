"""T4 — change records + catalog → the static site in ``_site/`` (AC-7).

Input is ``catalog.json`` and ``changes/*.json`` (validated through
``inplain.schema``); output is a directory of complete static HTML documents
plus ``static/`` (stylesheets, fonts, Company icons). Nothing under ``documents/`` is ever read: the site
publishes the changed passages, the cited summary, and a link to the source —
never the full document text (SPEC §5).

Load-bearing decisions:

* **All-or-nothing.** Every record in ``changes/`` is validated before a
  single output byte is written; one invalid record aborts the whole build
  (CLI exit 2). A partial site that silently dropped a record would be a
  trust failure, so there is no "skip the bad one" mode.
* **Suppressed records are never published.** ``materiality.material: false``
  means no page, no link, no mention of the id anywhere in the output.
  :func:`inplain.schema.published` is the single filter; T5 (``inplain.feeds``)
  reuses it so the site and the feeds can never disagree about what is
  public.
* **Deterministic output.** Identical inputs rebuild byte-identically: no
  wall clock anywhere (the footer's "latest" date comes from the newest
  change record), records are sorted by (detected_at desc, id asc), and
  companies by slug.
* **Readable with JS disabled — by construction.** No template emits a
  ``<script>``; citation jump-to-hunk is an anchor link (``#h1``) resolved by
  the browser.
* **No dead internal links.** Company pages are generated for the union of
  catalog companies and companies appearing in published records, so every
  internal link the templates can produce has a target; anything else is the
  real ``404.html``.
* The accessibility floor (SPEC §9) lives in the templates: one ``h1`` per
  page, a skip link, landmarks, ``lang``, per-page titles, and a diff that is
  never colour-only (strike, bold and ``+``/``−`` marks, plus
  visually-hidden "Added:"/"Removed:" labels).
* **Show the words that changed, once.** A Hunk holds whole paragraphs, old
  and new. :func:`redline` shows an edited paragraph once, cut to the edit or,
  under a Claim, to the words that Claim quotes; whenever anything is cut, the
  whole passage is in the page behind a ``<details>``. None of this is stored: Citations validate
  against the plain lines on their Side (SPEC §3) and ``word_spans`` in the
  record stays ``null``.

Run it: ``python -m inplain.site [--root PATH] [--changes PATH]
[--catalog PATH] [--out PATH] [-v]``
"""

from __future__ import annotations

import argparse
import difflib
import functools
import itertools
import logging
import math
import re
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup, escape

from . import REPO_ROOT, schema, setup_cli_logging
from .detect import spacing_only
from .schema import SchemaError, load_catalog

log = logging.getLogger("inplain.site")

# Templates and stylesheets ship with the package's source tree; they are not
# part of the data root, so --root never relocates them.
TEMPLATES_DIR = REPO_ROOT / "templates"
STATIC_DIR = REPO_ROOT / "static"

# The public repository: every Change record links the two commits it
# compares, so a reader can audit the diff with git itself (SPEC §4). Kept
# here, not in feeds.py, because only the pages link commits.
REPO_URL = "https://github.com/amanthanvi/inplain.ai"

# The canonical origin (hosting decision: docs/hosting.md): page share
# metadata and the feeds (which import it from here) need absolute URLs;
# the pages themselves keep root-relative links.
SITE_URL = "https://inplain.ai"

# The date of the catalog's first baseline Snapshots (the first ``crawl:``
# commits under documents/). Every Change record compares against a Snapshot
# from this date or later; nothing earlier is on record. A constant, not a
# clock read or a git call, so rebuilds stay byte-identical.
WATCH_SINCE = "2026-08-20"

# The home page shows this many Documents, newest change first; the full list
# lives at /changes/.
HOME_LIMIT = 15

# Each Company's own site icon, self-hosted as static/logos/<slug>.webp so no
# page asks a third party for an image. A Company without one shows its initial.
LOGOS_DIR = STATIC_DIR / "logos"

DOC_TITLES = {
    "privacy": "Privacy Policy",
    "tos": "Terms of Service",
    "terms": "Terms of Service",
    "cookies": "Cookie Policy",
}


def doc_title(doc: str) -> str:
    return DOC_TITLES.get(doc, doc.replace("-", " ").title())


# --------------------------------------------------------------------------
# comparing two texts word by word

_TOKEN = re.compile(r"\s+|\w+|[^\w\s]")
_WORD = re.compile(r"\s+|\S+")

Quote = tuple[str, str]  # a Citation: its Side and the words it quotes

# Below this token-level similarity the passage was rewritten, not edited:
# marking words would mark nearly everything, so old and new are shown whole.
WORD_MARK_MIN_SIMILARITY = 0.5

# Past this length a passage is shown as old and new: the diff is superlinear,
# and the build recomputes it for every published record on every run.
WORD_MARK_MAX_TOKENS = 1500


# --------------------------------------------------------------------------
# view models — templates receive plain, pre-formatted data


MONTHS = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)


def long_date(iso: str) -> str:
    """``2026-12-23`` as a reader writes it: ``December 23, 2026``."""
    year, month, day = iso[:10].split("-")
    return f"{MONTHS[int(month) - 1]} {int(day)}, {year}"


def short_date(iso: str, this_year: str = "") -> str:
    """``Dec 23, 2026``, for lists; ``Dec 23`` in ``this_year``."""
    year, month, day = iso[:10].split("-")
    text = f"{MONTHS[int(month) - 1][:3]} {int(day)}"
    return text if year == this_year else f"{text}, {year}"


# --------------------------------------------------------------------------
# passages as a reader sees them
#
# A Hunk holds whole paragraphs, old and new. A reader wants the few words
# that differ, once. So an edited paragraph renders as one redline with the
# untouched stretches cut to an ellipsis, and the uncut passage sits behind a
# <details> whenever anything was cut.

REPEAT_MAX = 8000  # a longer whole passage is in the page once
PASSAGES_SHOWN = 8  # on a page without a Summary, before "more edits"
BETWEEN = 40  # the most untouched text that two edits read across as one
LONG_RUN = 160  # new or removed text longer than this is a passage, not a phrase

Segment = tuple[str, str]  # (kind, text); kind is "", "del" or "ins"


@dataclass(frozen=True)
class Cut:
    """How much of a Hunk to show."""

    context: int  # untouched characters on each side of a change
    run: int  # of one changed run
    old: int  # of old text that new text replaces
    other: int  # of the other half of a replaced phrase
    total: int  # of all changed runs, when no quote says where to look


PAGE = Cut(context=60, run=280, old=280, other=120, total=700)
ROW = Cut(context=24, run=90, old=40, other=40, total=60)
ROW_MAX = 240  # characters of a point in a list row, when its first sentence is longer


def _clean(lines: list[str]) -> list[str]:
    """Extraction leaves list dashes, heading marks and table pipes in the
    text. They are layout, not the policy's words: a table cell is a line."""
    out = []
    for line in lines:
        for cell in line.split("|"):
            text = re.sub(r"^\s*(?:[-*]|#+)\s+", "", cell)
            if text.strip("-: "):
                out.append(re.sub(r"\s+", " ", text).strip())
    return out


def _align(old: str, new: str, token: re.Pattern[str]) -> list[Segment] | None:
    """Two texts as one run of segments, or ``None`` when they are too long to
    compare or too different for word marks to help."""
    ta, tb = ([(m.start(), m.end()) for m in token.finditer(t)] for t in (old, new))
    if max(len(ta), len(tb)) > WORD_MARK_MAX_TOKENS:
        return None
    matcher = difflib.SequenceMatcher(
        None, [old[s:e] for s, e in ta], [new[s:e] for s, e in tb], autojunk=False
    )
    if matcher.ratio() < WORD_MARK_MIN_SIMILARITY:
        # A short text kept whole inside a longer one is still an edit.
        kept = sum(b.size for b in matcher.get_matching_blocks() if b.size >= 5)
        if kept < 0.7 * min(len(ta), len(tb)):
            return None
    out: list[Segment] = []
    gone = fresh = ""

    def flush() -> None:
        nonlocal gone, fresh
        if gone.strip() or fresh.strip():
            out.extend((kind, text) for kind, text in (("del", gone), ("ins", fresh)) if text)
        elif fresh:
            out.append(("", fresh))
        gone = fresh = ""

    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        was = old[ta[i1][0] : ta[i2 - 1][1]] if i1 < i2 else ""
        now = new[tb[j1][0] : tb[j2 - 1][1]] if j1 < j2 else ""
        if op == "equal" and (now.strip() or not (gone or fresh)):
            flush()
            out.append(("", now))
        else:  # a change, or a space between two changes: one changed phrase
            gone, fresh = gone + was, fresh + now
    flush()
    return _phrases(out)


def _phrases(parts: list[Segment]) -> list[Segment]:
    """Edits only a few words apart as one: the old phrase, then the new. Word
    by word they interleave into a line nobody can read. The rule is the usual
    one for diffs: the words between must be shorter than the edits around."""
    groups: list[list[str]] = []  # [plain, old, new], changes and plain text in turn
    for kind, text in parts:
        if not kind:
            groups.append([text, "", ""])
        elif groups and not groups[-1][0]:
            groups[-1][1 if kind == "del" else 2] += text
        else:
            groups.append(["", text if kind == "del" else "", text if kind == "ins" else ""])
    size = lambda group: max(len(group[1]), len(group[2]))  # noqa: E731
    index = 1
    while index < len(groups) - 1:
        plain = groups[index][0]
        near = plain and "\n" not in plain and len(plain) <= BETWEEN
        if near and len(plain) <= min(size(groups[index - 1]), size(groups[index + 1])):
            before, after = groups[index - 1], groups[index + 1]
            merged = ["", before[1] + plain + after[1], before[2] + plain + after[2]]
            groups[index - 1 : index + 2] = [merged]
            index = max(1, index - 1)
        else:
            index += 1
    out: list[Segment] = []
    for plain, old, new in groups:
        out += [(kind, text) for kind, text in (("", plain), ("del", old), ("ins", new)) if text]
    return out


def segments(hunk: dict[str, Any]) -> list[Segment]:
    """A Hunk as one redline, whole. A rewrite is its old text, then its new."""
    return _compare(tuple(hunk["removed"]), tuple(hunk["added"]))


@functools.cache  # the comparison is the build's slow step, and is asked for often
def _compare(removed: tuple[str, ...], added: tuple[str, ...]) -> list[Segment]:
    hunk = {"removed": list(removed), "added": list(added)}
    old, new = ("\n".join(_clean(hunk[side])) for side in ("removed", "added"))
    if not old or not new:
        return [("ins", new)] if new else [("del", old)] if old else []
    token = _WORD if is_minor(hunk) else _TOKEN  # "public." for a lone full stop
    aligned = _align(old, new, token)
    if aligned is None:
        aligned = _align_lines(_clean(hunk["removed"]), _clean(hunk["added"]), token)
    return [s for s in aligned if s[1]] if aligned else _middle(old, new)


def _middle(old: str, new: str) -> list[Segment]:
    """Old then new, without the words both start or end with."""
    a, b = old.split(" "), new.split(" ")
    start = end = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
        end += 1
    parts = [("", a[:start]), ("del", a[start : len(a) - end]), ("ins", b[start : len(b) - end]), ("", a[len(a) - end :])]
    out = [(kind, " ".join(words)) for kind, words in parts if words]
    return [(kind, text if i == len(out) - 1 or kind == "del" else text + " ") for i, (kind, text) in enumerate(out)]


def _align_lines(old: list[str], new: list[str], token: re.Pattern[str]) -> list[Segment] | None:
    """For a passage too long or too changed to compare as a whole: pair up
    the lines that are nearly the same, compare those word by word, and show
    the rest as old or new. ``None`` when under a third of the shorter text
    pairs up."""
    words = [[set(re.findall(r"\w+", line.casefold())) for line in lines] for lines in (old, new)]
    pairs: list[tuple[int, int]] = []
    at = 0
    for i, mine in enumerate(words[0]):
        for j in range(at, len(new)):
            shared = len(mine & words[1][j])
            alike = len(mine) >= 4 and shared >= 0.7 * max(len(mine), len(words[1][j]))
            if alike or _letters(old[i]) == _letters(new[j]):
                pairs.append((i, j))
                at = j + 1
                break
    paired = sum(len(old[i]) for i, _ in pairs)
    if paired < min(sum(map(len, old)), sum(map(len, new))) / 3:
        return None
    out: list[Segment] = []
    i = j = 0
    for to_i, to_j in [*pairs, (len(old), len(new))]:
        for kind, lines in (("del", old[i:to_i]), ("ins", new[j:to_j])):
            if lines:
                out += [(kind, "\n".join(lines)), ("", "\n")]
        if to_i < len(old):
            was, now = old[to_i], new[to_j]
            out += _align(was, now, token) or [("del", was), ("ins", now)]
            out.append(("", "\n"))
        i, j = to_i + 1, to_j + 1
    return out


def _undated(parts: list[Segment]) -> list[Segment]:
    """Without the new date, when something else changed too. The date may be
    a part of one: "May 1" when the year stayed."""
    dates = [bool(kind and _PART_OF_DATE.fullmatch(text.strip(" ,.()"))) for kind, text in parts]
    if not any(kind and not date for (kind, _), date in zip(parts, dates)):
        return parts
    out: list[Segment] = []
    for (kind, text), date in zip(parts, dates):
        if date and kind == "del":
            continue
        kind = "" if date else kind
        if out and not kind and not out[-1][0]:
            out[-1] = ("", out[-1][1] + text)
        else:
            out.append((kind, text))
    return out


def _letters(text: str) -> str:
    return "".join(re.findall(r"\w", text)).casefold()


def _settle(parts: list[Segment]) -> list[Segment]:
    """The redline without its small change: where old and new differ only in
    punctuation, capitals or spacing, the new text stands unmarked."""
    out: list[Segment] = []
    index = 0
    while index < len(parts):
        kind, text = parts[index]
        pair = parts[index : index + 2] if [k for k, _ in parts[index : index + 2]] == ["del", "ins"] else [parts[index]]
        old = "".join(t for k, t in pair if k == "del")
        new = "".join(t for k, t in pair if k != "del")
        if kind and _letters(old) != _letters(new):
            out.extend(pair)
        elif out and not out[-1][0]:
            out[-1] = ("", out[-1][1] + new)
        elif new:
            out.append(("", new))
        index += len(pair)
    return out


def _find(text: str, quote: str) -> tuple[int, int] | None:
    """Where a Citation's quote sits: its words, whatever punctuation the
    cleaning moved between them, with the punctuation that closes it."""
    words = re.findall(r"\w+", quote)
    if not words:
        return None
    match = re.search(r"\W+".join(map(re.escape, words)) + r"[.,;:)]*", text, re.IGNORECASE)
    return match.span() if match else None


def _choose(parts: list[Segment], quotes: Sequence[Quote], cut: Cut) -> list[list[tuple[int, int]]]:
    """Which stretches of each segment to show: the quotes, each looked up on
    its own Side; or, with none to look for, the changes themselves."""
    chosen: list[list[tuple[int, int]]] = [[] for _ in parts]
    changed = [i for i, (kind, _) in enumerate(parts) if kind]
    for side, quote in quotes:
        mine = "del" if side == "removed" else "ins"
        where = [
            (i, offset)
            for i, (kind, text) in enumerate(parts)
            if kind in ("", mine)
            for offset in range(len(text))
        ]
        span = _find("".join(parts[i][1][offset] for i, offset in where), quote)
        if span is None:
            continue
        first, last = where[span[0]], where[span[1] - 1]
        for i in range(first[0], last[0] + 1):
            size = len(parts[i][1])
            if parts[i][0] in ("", mine):
                start = first[1] if i == first[0] else 0
                chosen[i].append((start, last[1] + 1 if i == last[0] else size))
            else:
                chosen[i].append((0, min(size, cut.other)))
        if changed and not any(first[0] <= i <= last[0] for i in changed):
            near = min(changed, key=lambda i: min(abs(i - first[0]), abs(i - last[0])))
            chosen[near].append((0, min(len(parts[near][1]), cut.other)))
    if not any(chosen):
        shown = 0
        for i in changed:
            if shown < cut.total:
                replaced = parts[i][0] == "del" and i + 1 in changed
                limit = cut.old if replaced else cut.run
                chosen[i].append((0, min(len(parts[i][1]), limit)))
                shown += chosen[i][0][1]
    for i in changed:  # never one half of a replaced phrase alone
        other = i - 1 if parts[i][0] == "ins" else i + 1
        if chosen[i] and 0 <= other < len(parts) and parts[other][0] and not chosen[other]:
            chosen[other].append((0, min(len(parts[other][1]), cut.other)))
    for i, (kind, text) in enumerate(parts):
        if kind:
            continue
        if chosen[i]:
            chosen[i] = [(max(0, a - cut.context), min(len(text), b + cut.context)) for a, b in chosen[i]]
        if i and any(a == 0 for a, _ in chosen[i - 1]) and any(b == len(parts[i - 1][1]) for _, b in chosen[i - 1]):
            chosen[i].append((0, min(len(text), cut.context)))
        if i + 1 < len(parts) and any(a == 0 for a, _ in chosen[i + 1]):
            chosen[i].append((max(0, len(text) - cut.context), len(text)))
    return chosen


def _show(
    parts: list[Segment], chosen: list[list[tuple[int, int]]], *, row: bool = False
) -> tuple[Markup, bool]:
    """The chosen stretches as markup, an ellipsis for each gap, and whether
    any words were left out."""
    out: list[str] = []
    gap = left_out = False
    previous: Segment = ("", "")
    for (kind, text), spans in zip(parts, chosen):
        at = 0
        for start, end in _whole_words(text, spans):
            gap = gap or bool(text[at:start].strip())
            piece = text[start:end]
            passage = kind and (len(parts) == 1 or (len(text) > LONG_RUN and not row))
            left_out = left_out or gap
            if passage and at == 0:  # its + or − belongs at the start of a line
                out.append(" …\n" if gap and out else "\n" if out else "")
                piece = piece.lstrip()
            elif gap:
                out.append("… " if not out else " … ")
                piece = piece.lstrip()
            elif previous[0] == "del" and kind == "ins":
                # Old words then new words need a space the text never had.
                out.append("\n" if len(previous[1]) > LONG_RUN and not row else " ")
            out.append(_run(kind, piece, long=bool(passage), first=at == 0))
            gap, at = False, end
            previous = (kind, text)
        gap = gap or bool(text[at:].strip())
    if gap:
        out.append(" …")
        left_out = True
    text = re.sub(r"\s*\n\s*", "\n", "".join(out))
    return Markup(re.sub(r"\s*…", " …", text).strip()), left_out


def _whole_words(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Spans in order, widened or trimmed to whole words, near ones joined."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if 0 < start < len(text) and not text[start - 1].isspace() and (
            text[start - 1].isalnum() or not text[start].isalnum()
        ):
            space = text.find(" ", start, end)
            start = space + 1 if space >= 0 else start
        if end < len(text) and text[end - 1].isalnum():
            end += re.match(r"\w*", text[end:]).end()
        if out and start - out[-1][1] < 24:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


def _run(kind: str, text: str, *, long: bool, first: bool) -> str:
    """One run as markup. A changed phrase is marked in place; a changed
    passage carries a + or −. Both say their Side to assistive tech."""
    safe = str(escape(text))
    if not kind or not text.strip():
        return safe
    core = safe.strip()
    before, after = safe[: len(safe) - len(safe.lstrip())], safe[len(safe.rstrip()) :]
    label = "Added:" if kind == "ins" else "Removed:"
    sign = "+" if kind == "ins" else "−"
    mark = f'<span class="mk" aria-hidden="true">{sign}</span>' if long and first else ""
    css = ' class="long"' if long else ""
    return f'{before}<{kind}{css}>{mark}<span class="sr">{label} </span>{core}</{kind}>{after}'


def redline(hunk: dict[str, Any], quotes: Sequence[Quote] = (), cut: Cut = PAGE) -> tuple[Markup, bool]:
    """The part of a Hunk worth reading, and whether anything was left out."""
    whole = segments(hunk)
    parts = whole if is_minor(hunk) else _settle(whole)
    if cut is ROW:
        parts = _undated([(kind, text.replace("\n", " ")) for kind, text in parts])
    text, left_out = _show(parts, _choose(parts, quotes, cut), row=cut is ROW)
    return text, left_out or parts != whole


def full_redline(hunk: dict[str, Any]) -> Markup:
    parts = segments(hunk)
    return _show(parts, [[(0, len(text))] for _, text in parts])[0]


def _first_sentence(text: str) -> str:
    """For a list row. Cut at a word only when the sentence is very long."""
    end = re.search(r"(?<=[a-z0-9)”\"])[.!?](?=\s+[A-Z“])", text)
    if end and end.end() <= ROW_MAX:
        return text[: end.end()]
    if len(text) <= ROW_MAX:
        return text
    return text[: text.rfind(" ", 0, ROW_MAX)].rstrip(" ,;:") + " …"


def row_words(hunks: list[dict[str, Any]]) -> Markup:
    """For a list row without a Summary: the policy's own changed words, from
    the Hunk that changed most, as one short redline."""

    hunk = ranked(hunks)[0]
    if all(kind for kind, _ in segments(hunk)):
        # Nothing old and new share: start each at its first sentence, not at
        # the section heading above it.
        trimmed = {**hunk, **{side: _from_sentence(hunk[side]) for side in ("removed", "added")}}
        if all(kind for kind, _ in segments(trimmed)):
            hunk = trimmed
    return redline(hunk, cut=ROW)[0]


def _slight(hunk: dict[str, Any]) -> bool:
    """A minor edit, or a section title on its own."""
    changed = "\n".join(text for kind, text in segments(hunk) if kind)
    return is_minor(hunk) or not any(map(_is_sentence, changed.split("\n")))


def _is_sentence(text: str) -> bool:
    return len(text) > 60 or bool(re.search(r"[.!?;:]$", text))


def ranked(hunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The biggest edit first, slight ones last; in the lists and on the page
    alike, so a page opens on the words its row showed. New text outweighs
    old; a title, or a line that only moved to another passage, has no weight."""
    everywhere = {
        side: {_letters(line) for hunk in hunks for line in _clean(hunk[side])}
        for side in ("removed", "added")
    }

    def size(hunk: dict[str, Any]) -> float:
        total = sum(len(text) / (2 if kind == "del" else 1) for kind, text in segments(hunk) if kind)
        for side, other, worth in (("removed", "added", 0.5), ("added", "removed", 1)):
            for line in _clean(hunk[side]):
                if _letters(line) in everywhere[other] or not _is_sentence(line):
                    total -= len(line) * worth
        return total

    return sorted(hunks, key=lambda hunk: (_slight(hunk), -size(hunk)))


def _from_sentence(lines: list[str]) -> list[str]:
    texts = _clean(lines)
    for index, text in enumerate(texts):
        if _is_sentence(text):
            return texts[index:]
    return texts


_DATE = re.compile(
    r"\b(?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
    r"(?:\s+\d{1,2}(?:st|nd|rd|th)?)?,?\s+\d{4}\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b",
    re.IGNORECASE,
)


_PART_OF_DATE = re.compile(
    r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?|\d{1,4}|[\s,/-])+", re.IGNORECASE
)


def is_date_only(hunk: dict[str, Any]) -> bool:
    """Whether a date line is all that changed, came or went."""
    old, new = (_letters(_DATE.sub("", " ".join(hunk[side]))) for side in ("removed", "added"))
    if hunk["removed"] and hunk["added"]:
        return old == new and bool(old)
    titles = "|".join(_letters(title) for title in set(DOC_TITLES.values()))
    words = rf"(?:last|updated?|modified|revised|effective|date|asof|on|{titles})+"
    return bool(re.fullmatch(words, old + new))


def is_minor(hunk: dict[str, Any]) -> bool:
    """A new date, or nothing but punctuation, capitals and spacing."""
    old, new = (_letters(" ".join(hunk[side])) for side in ("removed", "added"))
    return old == new or is_date_only(hunk)


def _logo(slug: str) -> str | None:
    return f"/static/logos/{slug}.webp" if (LOGOS_DIR / f"{slug}.webp").is_file() else None


def _claims(record: dict[str, Any]) -> tuple[list[dict[str, Any]], set[str]]:
    """The Summary as groups: Claims, then the passages that prove them, each
    cut around the words its Claims quote. Neighbours proved by the same cut
    share it. A Claim about a minor Hunk goes last. Returns the groups and the
    ids of the Hunks they cite."""
    hunks = {hunk["id"]: hunk for hunk in record["hunks"]}
    bullets = list(enumerate((record.get("summary") or {}).get("bullets", []), start=1))
    minor = {n: all(is_minor(hunks[c["hunk"]]) for c in b["citations"]) for n, b in bullets}
    groups: list[dict[str, Any]] = []
    cited: set[str] = set()
    for number, bullet in sorted(bullets, key=lambda item: minor[item[0]]):
        quotes: dict[str, list[Quote]] = {}
        for citation in bullet["citations"]:
            quotes.setdefault(citation["hunk"], []).append((citation["side"], citation["quote"]))
        cuts = {hunk_id: redline(hunks[hunk_id], said) for hunk_id, said in quotes.items()}
        proof = [text for text, _ in cuts.values()]
        point = {"id": f"claim-{number}", "text": bullet["text"], "minor": minor[number]}
        if groups and all(text in groups[-1]["proof"] for text in proof):
            groups[-1]["points"].append(point)
            continue
        passages = []
        for hunk_id, (text, left_out) in cuts.items():
            fresh = hunk_id not in cited  # the whole passage is in the page once
            cited.add(hunk_id)
            passages.append(
                {
                    "id": hunk_id if fresh else None,
                    "text": text,
                    **_whole(hunks[hunk_id], left_out, fresh=fresh),
                }
            )
        groups.append({"points": [point], "passages": passages, "proof": proof})
    return groups, cited


def _whole(hunk: dict[str, Any], left_out: bool, *, fresh: bool = True) -> dict[str, Any]:
    """How a cut passage offers the whole one: behind its own toggle, or, when
    it is very long and already in the page, by a link to it."""
    whole = full_redline(hunk) if left_out else None
    if whole and not fresh and len(whole) > REPEAT_MAX:
        return {"full": None, "see": hunk["id"], "again": True}
    return {"full": whole, "see": None, "again": not fresh}


def _passages(hunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for hunk in hunks:
        text, left_out = redline(hunk)
        out.append({"id": hunk["id"], "text": text, **_whole(hunk, left_out)})
    return out


def _change_view(record: dict[str, Any], this_year: str) -> dict[str, Any]:
    title = doc_title(record["doc"])
    date = record["detected_at"][:10]
    groups, cited = _claims(record)
    # Spacing is not an edit. Without a Summary the biggest few are the page.
    worded = [h for h in record["hunks"] if not spacing_only(h["removed"], h["added"])]
    others = [h for h in worded or record["hunks"] if h["id"] not in cited and any(kind for kind, _ in segments(h))]
    others = ranked(others)
    solid = sum(not _slight(h) for h in others) or len(others)
    shown = 0 if groups else min(PASSAGES_SHOWN, solid)
    lead = groups[0]["points"][0] if groups else None
    lead = _first_sentence(lead["text"]) if lead and not lead["minor"] else None
    return {
        "id": record["id"],
        "url": f"/changes/{record['id']}/",
        "company": record["company"],
        "company_url": f"/companies/{record['company']}/",
        "company_name": record["company_name"],
        "logo": _logo(record["company"]),
        "doc_title": title,
        "headline": f"{record['company_name']} {title}",
        "date": date,
        "date_long": long_date(date),
        "date_short": short_date(date),
        "day": short_date(date, this_year),
        "detected_at": record["detected_at"],
        "commit": record["commit"][:7],
        "compare_url": f"{REPO_URL}/compare/{record['parent_commit']}...{record['commit']}",
        "minor": all(map(is_minor, record["hunks"])),
        "claims": groups,
        "description": groups[0]["points"][0]["text"] if lead else None,
        "lead": lead,
        "words": None if lead else row_words(record["hunks"]),
        "first": _passages(others[:shown]),
        "rest": _passages(others[shown:]),
        "source_url": record["source_url"],
    }


def _company_views(
    catalog: list[dict[str, Any]], published: list[dict[str, Any]], this_year: str
) -> list[dict[str, Any]]:
    """One view per company: the union of catalog entries and companies that
    appear in published records (a company dropped from the catalog keeps its
    published history — links must not die). Sorted by slug."""
    companies: dict[str, dict[str, Any]] = {}
    for entry in catalog:
        companies[entry["slug"]] = {
            "slug": entry["slug"],
            "name": entry["name"],
            "url": f"/companies/{entry['slug']}/",
            "logo": _logo(entry["slug"]),
            "doc_urls": dict(entry["policy_urls"]),
            "records": [],
        }
    for record in published:
        company = companies.setdefault(
            record["company"],
            {
                "slug": record["company"],
                "name": record["company_name"],
                "url": f"/companies/{record['company']}/",
                "logo": _logo(record["company"]),
                "doc_urls": {},
                "records": [],
            },
        )
        company["doc_urls"].setdefault(record["doc"], record["source_url"])
        company["records"].append(record)
    for company in companies.values():
        last_changed = {
            record["doc"]: record["detected_at"][:10]
            for record in reversed(company["records"])  # oldest last wins → newest
        }
        company["docs"] = [
            {
                "doc": doc,
                "title": doc_title(doc),
                "source_url": url,
                "source_host": urlsplit(url).netloc or url,
                "last_changed": last_changed.get(doc),
                "last_changed_long": long_date(last_changed[doc]) if doc in last_changed else None,
            }
            for doc, url in sorted(company["doc_urls"].items())
        ]
        company["doc_list"] = ", ".join(doc["title"] for doc in company["docs"])
        company["change_count"] = len(company["records"])
        latest = max(last_changed.values(), default=None)
        company["latest"] = latest
        company["latest_short"] = short_date(latest, this_year) if latest else "—"
    return [companies[slug] for slug in sorted(companies)]


def _by_month(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"name": f"{MONTHS[int(month[5:]) - 1]} {month[:4]}", "changes": list(group)}
        for month, group in itertools.groupby(items, key=lambda item: item["date"][:7])
    ]


def _newest_per_document(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The home list: each Document once, at its newest change of substance.
    One policy that changes every other day must not push everyone else off
    the page, and a moved comma is not news."""
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for change in changes:
        if not change["minor"]:
            newest.setdefault((change["company"], change["doc_title"]), change)
    return list(newest.values())


# --------------------------------------------------------------------------
# the builder


@dataclass
class BuildReport:
    pages: int = 0
    published: int = 0
    suppressed: int = 0
    companies: int = 0
    feeds: int = 0


def build_site(*, catalog_path: Path, changes_dir: Path, out_dir: Path) -> BuildReport:
    """Render into a sibling temp dir, then swap it in for ``out_dir``: a
    failure at any point, rendering included, leaves the previous site as it
    was. An ``out_dir`` holding the inputs (``--out .``) is refused, because
    the swap would delete them."""
    out_dir = Path(out_dir).resolve()
    for source in (catalog_path, changes_dir):
        if Path(source).resolve().is_relative_to(out_dir):
            raise ValueError(f"output {out_dir} contains the input {source}; refusing")
    tmp = out_dir.with_name(f".{out_dir.name}.tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        report = _render(catalog_path=catalog_path, changes_dir=changes_dir, out_dir=tmp)
        if out_dir.exists():
            shutil.rmtree(out_dir)
        tmp.rename(out_dir)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return report


def _render(*, catalog_path: Path, changes_dir: Path, out_dir: Path) -> BuildReport:
    # Imported here, not at module top: feeds.py imports SITE_URL and
    # doc_title from this module, so it must be fully initialised first.
    from . import feeds

    out_dir = Path(out_dir)
    # Validate EVERYTHING before writing anything: all-or-nothing.
    catalog = load_catalog(catalog_path)
    records = schema.load_records(changes_dir)
    published = schema.published(records)

    report = BuildReport(
        published=len(published),
        suppressed=len(records) - len(published),
    )

    # The year of the newest record, never the clock's: rows in it omit it.
    this_year = published[0]["detected_at"][:4] if published else ""
    changes = [_change_view(record, this_year) for record in published]
    companies = _company_views(catalog, published, this_year)
    # Listings read alphabetically by name ("Amazon Web Services" files
    # under A, not under its slug "aws"); the slug breaks ties.
    by_name = sorted(companies, key=lambda c: (c["name"].casefold(), c["slug"]))
    catalog_slugs = {entry["slug"] for entry in catalog}
    report.companies = len(companies)
    items_by_company = {company["slug"]: [] for company in companies}
    for change in changes:
        items_by_company[change["company"]].append(change)

    site = {
        "published": len(published),
        "listed": sum(not change["minor"] for change in changes),
        # The footer's "generated" moment is the newest record's date —
        # never the wall clock (deterministic rebuilds).
        "latest": published[0]["detected_at"][:10] if published else None,
        "latest_long": long_date(published[0]["detected_at"]) if published else None,
        # What is watched, counted from the catalog; since a fixed date.
        "documents": sum(len(entry["policy_urls"]) for entry in catalog),
        "catalog_companies": len(catalog),
        "watch_since": WATCH_SINCE,
        "watch_since_long": long_date(WATCH_SINCE),
        "repo_url": REPO_URL,
    }

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,  # hunk text is untrusted document content
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )

    def write_page(
        relpath: str,
        template: str,
        *,
        title: str,
        description: str,
        nav: str | None = None,
        company_feed: dict[str, str] | None = None,
        share: dict[str, str] | None = None,
        **context: Any,
    ) -> None:
        # Share metadata is text only (no image, no generator): the canonical
        # URL of every page except the 404, which is served from arbitrary
        # paths and so has none.
        url = None
        if relpath != "404.html":
            url = f"{SITE_URL}/{relpath.removesuffix('index.html')}"
        html = env.get_template(template).render(
            page={
                "title": title,
                "nav": nav,
                "description": description,
                "url": url,
                "share": {"type": "website", "title": title, **(share or {})},
                # Company pages additionally autodiscover their own feed; the
                # global feed link is on every page (base template).
                "company_feed": company_feed,
                # aria-current="page" belongs only on the nav link that IS the
                # current page; descendants mark section membership instead.
                "is_changes_index": relpath == "changes/index.html",
                "is_companies_index": relpath == "companies/index.html",
                "is_about": relpath == "about/index.html",
            },
            **context,
        )
        path = out_dir / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8", newline="\n")
        report.pages += 1
        log.debug("wrote %s", relpath)

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    # static/ ships whole: the two stylesheets, the self-hosted fonts (SIL OFL
    # 1.1) and the Company icons. Nothing is requested from a third party.
    shutil.copytree(STATIC_DIR, out_dir / "static")

    home = _newest_per_document(changes)
    watched = [c for c in by_name if c["slug"] in catalog_slugs]
    write_page(
        "index.html",
        "home.html",
        title="inplain.ai: policy changes in plain English",
        description=(
            f"inplain.ai checks the privacy policies and terms of {len(catalog)} "
            "companies every day and explains each change in plain English, next "
            "to the exact words."
        ),
        site=site,
        items=home[:HOME_LIMIT],
        watched=watched,
    )
    write_page(
        "about/index.html",
        "about.html",
        title="About | inplain.ai",
        description=(
            "inplain.ai checks privacy policies and terms once a day and shows "
            "what changed."
        ),
        nav="about",
        site=site,
    )
    write_page(
        "404.html",
        "404.html",
        title="Page not found | inplain.ai",
        description="This page does not exist on inplain.ai.",
        site=site,
    )
    write_page(
        "changes/index.html",
        "changes_index.html",
        title="All changes | inplain.ai",
        description=(
            "Every change inplain.ai has found in the privacy policies and "
            "terms it checks, newest first."
        ),
        nav="changes",
        site=site,
        months=_by_month([c for c in changes if not c["minor"]]),
        companies_with_changes=[c for c in by_name if c["change_count"]],
    )
    write_page(
        "companies/index.html",
        "companies_index.html",
        title="Companies | inplain.ai",
        description=(
            f"The {len(companies)} companies whose privacy policies and "
            "terms inplain.ai checks every day."
        ),
        nav="companies",
        site=site,
        companies=by_name,
    )
    for change in changes:
        description = (
            f"What changed in the {change['headline']} on {change['date_long']}."
        )
        write_page(
            f"changes/{change['id']}/index.html",
            "change.html",
            title=(
                f"{change['headline']}, {change['date_long']} ({change['commit']}) | inplain.ai"
            ),
            nav="changes",
            description=description,
            share={
                "type": "article",
                "title": f"{change['headline']} ({change['date_long']})",
                # The first Claim is what a share card should say; a
                # summary-less record falls back to the plain facts.
                "description": change["description"] or description,
                "published_time": change["detected_at"],
            },
            site=site,
            change=change,
        )
    for company in companies:
        write_page(
            f"companies/{company['slug']}/index.html",
            "company.html",
            title=f"{company['name']} policy changes | inplain.ai",
            description=(
                f"What changed in {company['name']}'s privacy policy and terms."
            ),
            nav="companies",
            company_feed={
                "title": feeds.company_feed_title(company["name"]),
                "href": f"/companies/{company['slug']}/feed.xml",
            },
            site=site,
            company=company,
            items=items_by_company[company["slug"]],
        )

    # The feeds are part of the site build (AC-8): same publish filter,
    # same output tree, so pages and feeds can never disagree.
    report.feeds = len(feeds.write_feeds(records=published, companies=companies, out_dir=out_dir))
    return report


# --------------------------------------------------------------------------
# CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m inplain.site",
        description=(
            "Build the static site from catalog.json and changes/*.json. "
            "All-or-nothing: one invalid change record fails the whole build "
            "(exit 2) rather than publishing a partial site."
        ),
    )
    parser.add_argument("--root", type=Path, default=None, help="repository root")
    parser.add_argument("--changes", type=Path, default=None, help="changes/ dir")
    parser.add_argument("--catalog", type=Path, default=None, help="catalog.json path")
    parser.add_argument("--out", type=Path, default=None, help="output dir (_site/)")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_cli_logging(log, args.verbose)
    root = args.root or REPO_ROOT
    try:
        report = build_site(
            catalog_path=args.catalog or root / "catalog.json",
            changes_dir=args.changes or root / "changes",
            out_dir=args.out or root / "_site",
        )
    except (SchemaError, OSError, ValueError) as exc:
        print(f"site build aborted: {exc}", file=sys.stderr)
        return 2
    print(
        f"pages={report.pages} published={report.published} "
        f"suppressed={report.suppressed} companies={report.companies} "
        f"feeds={report.feeds}"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
