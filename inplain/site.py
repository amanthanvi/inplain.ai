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
  never colour-only: old and new text sit under "Before" and "Now".
* **A list says what changed; the page has the wording.** Lists show only the
  brief's headline and overview (:mod:`inplain.brief`). On a change page each
  point opens to the policy's own words, Before and Now, cut to what the point
  quotes, with the whole passage behind one more tap. None of this cutting is
  stored: Citations validate against the plain lines on their Side (SPEC §3).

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
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup, escape

from . import REPO_ROOT, schema, setup_cli_logging
from .detect import spacing_only
from .schema import SchemaError, load_catalog
from .summarize import citation_failure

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

# The home page shows this many stories, newest first; the full list
# lives at /changes/.
HOME_LIMIT = 20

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
# untouched stretches cut to an ellipsis, and the uncut paragraphs sit behind a
# <details> whenever anything was cut.

EDGE_MAX = 100  # characters to the start or end of a sentence, to show it whole
CLAUSE_MAX = 300  # characters of one sentence between two parts of it that are shown
MORE_MIN = 20  # characters that "Show more" has to add
PARAGRAPH_MAX = 1000  # characters, before "Show more" stops short of all of it
WIDER = 350  # characters it then adds on each side
FULL_MAX = 5000  # characters of an edit nothing quotes, before GitHub is the place to read it
OPEN_ROWS = 10  # in the list of all changes, before older months are closed
EDITS_SHOWN = 8  # on a page without a Summary, before "more edits"
TITLE_MAX = 110  # characters of a line that has no brief to say it better
BETWEEN = 40  # the most untouched text that two edits read across as one

Segment = tuple[str, str]  # (kind, text); kind is "", "del" or "ins"


@dataclass(frozen=True)
class Cut:
    """How much of a Hunk to show."""

    context: int  # untouched characters on each side of a change
    run: int  # of one changed run
    other: int  # of the other half of a replaced phrase
    total: int  # of all changed runs, when no quote says where to look


PAGE = Cut(context=60, run=280, other=120, total=700)


_LINK_NOTE = re.compile(r"\s*(?:\(|- )opens in (?:a )?new (?:window|tab)(?: or (?:window|tab))?\)?", re.IGNORECASE)


def _clean(lines: list[str]) -> list[str]:
    """Extraction leaves list dashes, heading marks and table pipes in the
    text. They are layout, not the policy's words: a table cell is a line."""
    out = []
    for line in lines:
        for cell in _LINK_NOTE.sub("", line).split("|"):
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
    replaced = ["del", "ins"] == [kind for kind, _ in out][-2:]  # nothing follows either
    return [
        (kind, text if i == len(out) - 1 or (replaced and kind == "del") else text + " ")
        for i, (kind, text) in enumerate(out)
    ]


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
    cleaning moved between them, with the marks that open and close it."""
    words = re.findall(r"\w+", _LINK_NOTE.sub("", quote))
    if not words:
        return None
    match = re.search(r"[\[(“‘\"]*" + r"\W+".join(map(re.escape, words)) + r"[.,;:)\]”’\"]*", text, re.IGNORECASE)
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
                chosen[i].append((0, min(len(parts[i][1]), cut.run)))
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
        if i and any(b == len(parts[i - 1][1]) for _, b in chosen[i - 1]) and any(a == 0 for a, _ in chosen[i - 1]):
            chosen[i].append((0, min(len(text), cut.context)))
        if i + 1 < len(parts) and any(not re.search(r"\w", parts[i + 1][1][:a]) for a, _ in chosen[i + 1]):
            chosen[i].append((max(0, len(text) - cut.context), len(text)))
    return chosen


def _show(parts: list[Segment], chosen: list[list[tuple[int, int]]], side: str) -> Markup | None:
    """One Side of a passage, as a reader would have found it: the chosen
    stretches, an ellipsis for each gap, and the words that differ from the
    other Side marked. ``None`` when nothing on this Side changed."""
    mine = "del" if side == "removed" else "ins"
    here = [(kind, text, spans) for (kind, text), spans in zip(parts, chosen) if kind in ("", mine)]
    if not any(kind and spans for kind, _, spans in here):
        return None
    plain = any(not kind and spans and text.strip() for kind, text, spans in here)
    whole = "".join(text for _, text, _ in here)
    picked: list[tuple[int, int]] = []
    at = 0
    for _, text, spans in here:
        picked += [(at + start, at + end) for start, end in _whole_words(text, spans)]
        at += len(text)
    shown: list[tuple[int, int]] = []
    for start, end in picked:
        gap = whole[shown[-1][1] : start] if shown else ""
        # Never cut the middle out of a sentence: it may hold the condition.
        if shown and (len(gap) < 24 or len(gap) < CLAUSE_MAX and not re.search(_SENTENCE_END, gap)):
            shown[-1] = (shown[-1][0], end)
        else:
            shown.append((start, end))
    # Nor stop a few words short of where one starts or ends.
    for number, (start, end) in enumerate(shown):
        floor = shown[number - 1][1] if number else 0
        before = [floor + m.end() for m in re.finditer(_SENTENCE_END, whole[floor:start])] or [floor]
        after = re.search(_SENTENCE_END + "|$", whole[end:])
        starts = before[-1] if start - before[-1] <= EDGE_MAX else start
        shown[number] = (starts, end + after.start() if after.start() <= EDGE_MAX else end)
    out: list[str] = []
    for number, (start, end) in enumerate(shown):
        if number or whole[:start].strip():
            out.append(" … ")
        at = 0
        for kind, text, _ in here:
            piece = text[max(start - at, 0) : max(end - at, 0)]
            at += len(text)
            core = piece.strip("… \n")
            marked = str(escape(piece))
            if kind and plain and core:  # nothing to mark when all of it is new
                marked = marked.replace(str(escape(core)), f"<mark>{escape(core)}</mark>", 1)
            out.append(marked)
    if whole[shown[-1][1] :].strip():
        out.append(" …")
    return Markup(re.sub(r"\s*…\s*", " … ", "".join(out)).strip())


def _whole_words(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Spans in order, widened or trimmed to whole words."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if 0 < start < len(text) and not text[start - 1].isspace() and (
            text[start - 1].isalnum() or not text[start].isalnum()
        ):
            space = text.find(" ", start, end)
            start = space + 1 if space >= 0 else start
        if end < len(text) and text[end - 1].isalnum():
            end += re.match(r"\w*", text[end:]).end()
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


def _alike(one: str, other: str) -> float:
    """The share of the longer line's words that both lines have."""
    mine, yours = (set(re.findall(r"\w+", line.casefold())) for line in (one, other))
    return len(mine & yours) / max(len(mine), len(yours), 1)


_SMALL_WORDS = frozenset(
    "a an and are as at be by can for from how if in is it its may more no not now of on or"
    " s say says than that the this to was were what when who will with you your".split()
)


def _headline_point(headline: str, company: str, lines: Sequence[dict[str, Any]]) -> int:
    """Which new point the headline is about: the one with most of its words."""
    skip = _SMALL_WORDS | set(re.findall(r"\w+", company.casefold()))

    def stems(text: str) -> set[str]:  # "train" and "training" are one word
        return {word[:5] for word in re.findall(r"\w+", text.casefold()) if word not in skip}

    shared = [len(stems(headline) & stems(line["line"])) if line["new"] else -1 for line in lines]
    return shared.index(max(shared))


def _paragraphs(lines: list[str]) -> list[str]:
    """Whole lines, a table row as one: its cells only make sense together."""
    return [text for line in lines if (text := " · ".join(_clean([line])))]


def _pieces(text: str, end: str) -> Iterator[tuple[int, int]]:
    """The spans of a text between matches of ``end``."""
    at = 0
    for match in re.finditer(end, text):
        yield at, match.start()
        at = match.end()
    yield at, len(text)


_SENTENCE_END = r"(?<=[.;:?!])\s+"
Spans = list[tuple[int, int]]


def _counterparts(text: str, spans: Spans, other: str) -> Spans:
    """For each paragraph of ``text`` that a quote touches, the one on the
    other Side it was or became."""
    found = []
    theirs = list(_pieces(other, "\n"))
    for a, b in _pieces(text, "\n"):
        if any(a < stop and start < b for start, stop in spans):
            alike = [_alike(text[a:b], other[c:d]) for c, d in theirs]
            if max(alike) >= WORD_MARK_MIN_SIMILARITY:
                found.append(theirs[alike.index(max(alike))])
    return found


def _wider(parts: list[Segment], chosen: list[Spans]) -> list[Spans]:
    """The chosen stretches with more of what surrounds them."""
    at, spans, starts = 0, [], []
    for (_, text), picked in zip(parts, chosen):
        spans += [(at + a - WIDER, at + b + WIDER) for a, b in picked]
        starts.append(at)
        at += len(text)
    return [
        [(max(a - start, 0), min(b - start, len(text))) for a, b in spans if a < start + len(text) and start < b]
        for start, (_, text) in zip(starts, parts)
    ]


def _quoted_lines(hunk: dict[str, Any], quotes: Sequence[Quote]) -> dict[str, Any]:
    """A Hunk without the paragraphs a Claim doesn't quote. One Hunk can be a
    whole policy, and a reader who opens a Claim wants the paragraph it is
    about: the quoted one, and the one on the other Side it was or became."""
    text = {side: "\n".join(_paragraphs(hunk[side])) for side in ("removed", "added")}
    said = {
        side: [span for of, quote in quotes if of == side and (span := _find(text[side], quote))]
        for side in text
    }
    if not any(said.values()):
        return hunk
    out = {}
    for side, other in (("removed", "added"), ("added", "removed")):
        near = said[side] + _counterparts(text[other], said[other], text[side])
        out[side] = [
            text[side][a:b] for a, b in _pieces(text[side], "\n") if any(a < stop and start < b for start, stop in near)
        ]
    return {**hunk, **out}


def passage(hunk: dict[str, Any], quotes: Sequence[Quote] = (), *, fresh: bool = True) -> dict[str, Any]:
    """A Hunk as its Before and its Now, cut to what is worth reading, with
    those paragraphs in full when anything was left out of them."""
    hunk = _quoted_lines(hunk, quotes)
    whole = segments(hunk)
    parts = _settle(whole)
    if not any(kind for kind, _ in parts):  # punctuation is all there is to show
        parts = whole
    chosen = _choose(parts, quotes, PAGE)
    before = _show(parts, chosen, "removed")
    now = _show(parts, chosen, "added")
    if before is None and now is None:  # the same words, laid out another way
        now = escape(" ".join(_clean(hunk["added"] or hunk["removed"])))
    view = {"id": hunk["id"] if fresh else None, "before": before, "now": now, "full": None}
    if not quotes and sum(len(text) for _, text in whole) > FULL_MAX:
        return {**view, "long": True}
    if quotes and any(len(line) > PARAGRAPH_MAX for side in ("removed", "added") for line in hunk[side]):
        full = [_show(parts, _wider(parts, chosen), side) for side in ("removed", "added")]
    else:
        everything = [[(0, len(text))] for _, text in whole]
        full = [_show(whole, everything, side) for side in ("removed", "added")]
    size = [sum(len(Markup(text or "").striptags()) for text in pair) for pair in (full, (before, now))]
    if size[0] > size[1] + MORE_MIN:
        view["full"] = {"before": full[0], "now": full[1]}
    return view


def _first_sentence(text: str) -> str:
    """A line from text that has no brief: its first sentence, or as much of
    it as fits."""
    end = re.compile(r"(?<=[a-z0-9)”\"])(?<!\s\d)(?<!\s\d\d)[.!?](?=\s+[A-Z“])").search(text, 20)  # not "1. Title"
    text = text[: end.start()] if end else text.rstrip(".")
    if len(text) <= TITLE_MAX:
        return text
    return text[: text.rfind(" ", 0, TITLE_MAX)].rstrip(" ,;:") + " …"


def _edit_title(hunk: dict[str, Any]) -> str:
    """The line for an edit no Claim explains: how its new text starts."""
    side = "added" if hunk["added"] else "removed"
    text = " ".join(_from_sentence(hunk[side])) or " ".join(hunk[side])
    return _first_sentence(text) if side == "added" else f"Removed: {_first_sentence(text)}"


def _slight(hunk: dict[str, Any]) -> bool:
    """A minor edit, or a section title or number on its own."""
    changed = "\n".join(text for kind, text in segments(hunk) if kind)
    return is_minor(hunk) or not any(map(_is_sentence, changed.split("\n")))


def _is_sentence(text: str) -> bool:
    return len(text) > 60 or bool(re.search(r"[^\W\d].*[.!?;:]$", text))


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


def says_nothing_new(record: dict[str, Any]) -> bool:
    """Only a date or punctuation, or nothing the policy didn't already say.
    Such a change is on its company's page, and in no list or feed."""
    brief = (record.get("summary") or {}).get("brief") or {}
    news = any(point["new"] for point in brief.get("points", [{"new": True}]))
    return not news or all(map(is_minor, record["hunks"]))


def _logo(slug: str) -> str | None:
    return f"/static/logos/{slug}.webp" if (LOGOS_DIR / f"{slug}.webp").is_file() else None


def _points(record: dict[str, Any]) -> tuple[list[dict[str, Any]], set[str]]:
    """The Summary as lines to open: each Claim with the passages that prove
    it, cut around the words it quotes. The one the headline is about comes
    first. One the brief found was not new, or with no brief one about a minor
    Hunk, goes last. Returns the points and the ids of the Hunks they cite."""
    hunks = {hunk["id"]: hunk for hunk in record["hunks"]}
    summary = record.get("summary") or {}
    brief = summary.get("brief") or {}
    lines = brief.get("points")
    points: list[dict[str, Any]] = []
    cited: set[str] = set()
    bullets = [
        (
            not lines[number]["new"]
            if lines
            else all(is_minor(hunks[c["hunk"]]) for c in bullet["citations"]),
            number,
            bullet,
        )
        for number, bullet in enumerate(summary.get("bullets", []))
    ]
    if lines:
        first = _headline_point(brief["headline"], record["company_name"], lines)
        bullets.insert(0, bullets.pop(first))
    for minor, number, bullet in sorted(bullets, key=lambda item: item[0]):
        quotes: dict[str, list[Quote]] = {}
        for citation in bullet["citations"]:
            quotes.setdefault(citation["hunk"], []).append((citation["side"], citation["quote"]))
        proof = []
        for hunk_id, said in quotes.items():
            proof.append(passage(hunks[hunk_id], said, fresh=hunk_id not in cited))
            cited.add(hunk_id)
        points.append(
            {
                "id": f"claim-{number + 1}",
                "title": lines[number]["line"] if lines else _first_sentence(bullet["text"]),
                # The brief is the checked version; the Claim itself may call
                # something new that the policy already said.
                "text": None if lines else bullet["text"],
                "minor": minor,
                "passages": proof,
            }
        )
    return points, cited


def _unexplained(hunks: list[dict[str, Any]], cited: set[str]) -> list[dict[str, Any]]:
    """The Hunks no Claim quotes, without lines that only moved to or from
    another passage and without an edit a quoted Hunk also makes."""

    def words(line: str) -> str:  # a moved section gets a new number
        return _letters(re.sub(r"\d+", "", line))

    def edits(hunk: dict[str, Any]) -> set[str]:
        return {_letters(text) for kind, text in segments(hunk) if kind and len(text) > 15}

    everywhere = {side: {words(line) for hunk in hunks for line in _clean(hunk[side])} for side in ("removed", "added")}
    known = {edit for hunk in hunks if hunk["id"] in cited for edit in edits(hunk)}
    left = []
    for hunk in hunks:
        if hunk["id"] in cited or (edits(hunk) and edits(hunk) <= known):
            continue
        kept = {
            side: [
                line for line in hunk[side]
                if not (texts := _clean([line])) or not all(words(text) in everywhere[other] for text in texts)
            ]
            for side, other in (("removed", "added"), ("added", "removed"))
        }
        if any(map(_clean, kept.values())):
            left.append({**hunk, **kept})
    return left


def _change_view(record: dict[str, Any], this_year: str) -> dict[str, Any]:
    title = doc_title(record["doc"])
    date = record["detected_at"][:10]
    points, cited = _points(record)
    brief = (record.get("summary") or {}).get("brief") or {}
    # Spacing is not an edit, nor is an address our copy once had masked.
    worded = [
        h
        for h in record["hunks"]
        if not spacing_only(h["removed"], h["added"]) and not schema.same_but_for_masking(h)
    ]
    others = [h for h in worded if h["id"] not in cited and any(kind for kind, _ in segments(h))]
    if points:  # a retitled section or a new date says nothing beside them
        others = [hunk for hunk in _unexplained(worded, cited) if not _slight(hunk)]
    edits = [
        {"id": None, "title": _edit_title(hunk), "quoted": True, "text": None, "passages": [passage(hunk)]}
        for hunk in ranked(others or ([] if points else record["hunks"]))
    ]
    edits = list({(e["title"], e["passages"][0]["before"], e["passages"][0]["now"]): e for e in edits}.values())
    news = [point for point in points if not point["minor"]]
    shown = 0 if points else EDITS_SHOWN
    lead = next((point["title"] for point in points if not point["minor"]), None)
    places = len(others) + len(cited)
    minor = says_nothing_new(record)
    return {
        "id": record["id"],
        "url": f"/changes/{record['id']}/",
        "company": record["company"],
        "company_url": f"/companies/{record['company']}/",
        "company_name": record["company_name"],
        "logo": _logo(record["company"]),
        "doc_title": title,
        "name": f"{record['company_name']} {title}",
        "headline": brief.get("headline") or lead or f"Wording changed in {places or 1} place{'s' if places > 1 else ''}",
        "overview": brief.get("overview"),
        "summarized": bool(points),
        "important": brief.get("important", False) and not minor,
        "date": date,
        "date_long": long_date(date),
        "date_short": short_date(date),
        "day": short_date(date, this_year),
        "day_of_month": short_date(date, date[:4]),  # under a month's own heading
        "detected_at": record["detected_at"],
        "commit": record["commit"][:7],
        "compare_url": f"{REPO_URL}/compare/{record['parent_commit']}...{record['commit']}",
        "minor": minor,
        "points": news or points or edits[:shown],
        "rest": [*([p for p in points if p["minor"]] if news else []), *edits[shown:]],
        "source_url": record["source_url"],
    }


def _company_views(
    catalog: list[dict[str, Any]],
    published: list[dict[str, Any]],
    changes: list[dict[str, Any]],
    this_year: str,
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
        # The same changes the lists show, so the numbers agree.
        news = [c["date"] for c in changes if c["company"] == company["slug"] and not c["minor"]]
        company["change_count"] = len(news)
        latest = max(news, default=None)
        company["latest"] = latest
        company["latest_short"] = short_date(latest, this_year) if latest else "—"
    return [companies[slug] for slug in sorted(companies)]


def _by_month(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest first, and open until there is a screenful to read."""
    months: list[dict[str, Any]] = []
    shown = 0
    for month, group in itertools.groupby(items, key=lambda item: item["date"][:7]):
        changes = list(group)
        name = f"{MONTHS[int(month[5:]) - 1]} {month[:4]}"
        months.append({"name": name, "changes": changes, "open": shown < OPEN_ROWS})
        shown += len(changes)
    return months


def undone(records: list[dict[str, Any]]) -> set[str]:
    """The ids of changes that another change of the same Document put back,
    word for word, and of the ones that did so. A page that flips between two
    versions hasn't changed its policy."""

    def edits(record: dict[str, Any], old: str, new: str) -> tuple[Any, ...]:
        pairs = {tuple(_letters(" ".join(h[side])) for side in (old, new)) for h in record["hunks"]}
        return (record["company"], record["doc"], frozenset(pairs))

    made = {edits(record, "removed", "added") for record in records}
    return {record["id"] for record in records if edits(record, "added", "removed") in made}


def _worth_surfacing(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The home page: being on it says "this matters". So only changes an
    ordinary user would care about, by the brief's judgement, and each story
    once: a Company often says the same thing in its terms and its policy."""
    shown: list[dict[str, Any]] = []
    for change in changes:
        words = set(re.findall(r"\w+", change["headline"].casefold()))
        told = any(
            change["company"] == other["company"]
            and len(words & set(re.findall(r"\w+", other["headline"].casefold()))) >= 0.7 * len(words)
            for other in shown
        )
        if change["important"] and not told:
            shown.append(change)
    # Before any brief is written, the newest real edits stand in.
    return shown or [change for change in changes if not change["minor"]]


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


def _check_citations(record: dict[str, Any]) -> None:
    """SPEC §3 where it counts, at publication: the summarizer gates what the
    model writes, but a record can also be edited by hand."""
    hunks = {hunk["id"]: hunk for hunk in record["hunks"]}
    for bullet in (record.get("summary") or {}).get("bullets", ()):
        for citation in bullet["citations"]:
            if reason := citation_failure(citation, hunks):
                raise SchemaError(f"{record['id']}: {reason}: {citation['quote'][:80]!r}")


def _render(*, catalog_path: Path, changes_dir: Path, out_dir: Path) -> BuildReport:
    # Imported here, not at module top: feeds.py imports SITE_URL and
    # doc_title from this module, so it must be fully initialised first.
    from . import feeds

    out_dir = Path(out_dir)
    # Validate EVERYTHING before writing anything: all-or-nothing.
    catalog = load_catalog(catalog_path)
    records = schema.load_records(changes_dir)
    published = schema.published(records)
    for record in published:
        _check_citations(record)

    report = BuildReport(
        published=len(published),
        suppressed=len(records) - len(published),
    )

    # The year of the newest record, never the clock's: rows in it omit it.
    this_year = published[0]["detected_at"][:4] if published else ""
    changes = [_change_view(record, this_year) for record in published]
    flips = undone(published)
    for change in changes:
        change["important"] = change["important"] and change["id"] not in flips
    companies = _company_views(catalog, published, changes, this_year)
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

    home = _worth_surfacing(changes)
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
            change["overview"] or f"What changed in the {change['name']} on {change['date_long']}."
        )
        write_page(
            f"changes/{change['id']}/index.html",
            "change.html",
            title=f"{change['headline']} ({change['date_long']}) | inplain.ai",
            nav="changes",
            description=description,
            share={
                "type": "article",
                "title": change["headline"],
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
            items=[c for c in items_by_company[company["slug"]] if not c["minor"]],
            smaller=[c for c in items_by_company[company["slug"]] if c["minor"]],
        )

    # The feeds are part of the site build (AC-8): the changes the lists show,
    # in the same output tree, so pages and feeds can never disagree.
    listed = [record for record in published if not says_nothing_new(record)]
    report.feeds = len(feeds.write_feeds(records=listed, companies=companies, out_dir=out_dir))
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
