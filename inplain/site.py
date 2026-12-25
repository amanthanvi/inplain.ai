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
  never colour-only (``+``/``−`` gutter marks plus visually-hidden
  "Added:"/"Removed:" labels).
* **A change without a Summary still says something.** :func:`excerpt` shows
  the lists a short redline of the policy's own words, so no row is only
  "Company changed its Policy".
* **Word-level marks are presentation, computed here, never stored** (#38).
  :func:`word_spans` diffs a Hunk's removed text against its added text at
  build time; ``word_spans`` in the record stays ``null``. Citations quote
  and validate against the plain lines on their Side (SPEC §3); marks and the
  cited-quote highlight exist only in the rendered markup.

Run it: ``python -m inplain.site [--root PATH] [--changes PATH]
[--catalog PATH] [--out PATH] [-v]``
"""

from __future__ import annotations

import argparse
import difflib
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
HOME_LIMIT = 12

# The home page's worked example: one published Claim beside the words it
# cites. A record id and a 1-based Claim number, chosen by hand: a small edit
# to an existing sentence, so the words shown really are what changed. A record
# that is all additions may be a page read in full for the first time. When the record is absent the home
# page renders without the example.
EXAMPLE = ("coursera-privacy-6ce2bb6", 6)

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
# word-level marks (#38) — build-time presentation, never stored
#
# A token diff (words, single punctuation marks, whitespace runs) of one
# Hunk's removed text against its added text, expressed as character offsets
# into the plain lines in exactly the shape G1 reserved for ``word_spans``:
# ``{"removed": [[line, [[start, end], …]], …], "added": […]}``.

_TOKEN = re.compile(r"\s+|\w+|[^\w\s]")

# Below this token-level similarity the passage was rewritten, not edited:
# marking "changed words" in a rewrite would mark nearly everything and
# point the eye at noise, so the sides render unmarked.
WORD_MARK_MIN_SIMILARITY = 0.5

# A passage this long renders unmarked: the token diff is superlinear, and
# the build recomputes marks for every published record on every run.
WORD_MARK_MAX_TOKENS = 1500


def _tokens(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _TOKEN.finditer(text)]


def _per_line(lines: list[str], spans: list[tuple[int, int]]) -> list[list[Any]]:
    """Map spans over ``"\n".join(lines)`` back to per-line offsets, trimmed
    of surrounding whitespace; whitespace-only pieces are dropped."""
    out: list[list[Any]] = []
    offset = 0
    for index, line in enumerate(lines):
        lo, hi = offset, offset + len(line)
        local = []
        for start, end in spans:
            s2, e2 = max(start, lo), min(end, hi)
            piece = line[s2 - lo : e2 - lo] if s2 < e2 else ""
            if piece.strip():
                lead = len(piece) - len(piece.lstrip())
                trail = len(piece) - len(piece.rstrip())
                local.append([s2 - lo + lead, e2 - lo - trail])
        if local:
            out.append([index, local])
        offset = hi + 1
    return out


def word_spans(removed: list[str], added: list[str]) -> dict[str, Any] | None:
    """G1-shaped word spans for one Hunk, or ``None`` when there is nothing to
    align: a one-sided Hunk, a spacing-only difference, a side longer than
    :data:`WORD_MARK_MAX_TOKENS` tokens, or sides whose token similarity is
    below :data:`WORD_MARK_MIN_SIMILARITY`."""
    if not removed or not added or spacing_only(removed, added):
        return None
    a, b = "\n".join(removed), "\n".join(added)
    ta, tb = _tokens(a), _tokens(b)
    if max(len(ta), len(tb)) > WORD_MARK_MAX_TOKENS:
        return None
    matcher = difflib.SequenceMatcher(
        None, [a[s:e] for s, e in ta], [b[s:e] for s, e in tb], autojunk=False
    )
    if matcher.ratio() < WORD_MARK_MIN_SIMILARITY:
        return None
    rem: list[tuple[int, int]] = []
    add: list[tuple[int, int]] = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op in ("replace", "delete") and i1 < i2:
            rem.append((ta[i1][0], ta[i2 - 1][1]))
        if op in ("replace", "insert") and j1 < j2:
            add.append((tb[j1][0], tb[j2 - 1][1]))
    spans = {
        "removed": _per_line(removed, _coalesce(a, rem)),
        "added": _per_line(added, _coalesce(b, add)),
    }
    return spans if spans["removed"] or spans["added"] else None


def _coalesce(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Join spans separated only by whitespace: "April 15" → "August 25"
    is one changed phrase, not two words either side of a matching space."""
    out: list[tuple[int, int]] = []
    for start, end in spans:
        if out and not text[out[-1][1] : start].strip():
            out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out


def _quote_spans(lines: list[str], quote: str) -> list[list[Any]]:
    """Where a Citation's quote sits on its Side, per line: its words across any
    whitespace, exact case first, then ``re.IGNORECASE`` — not the validator's casefold."""
    words = quote.split()
    if not words:
        return []
    pattern = r"\s+".join(re.escape(word) for word in words)
    text = "\n".join(lines)
    match = re.search(pattern, text) or re.search(pattern, text, re.IGNORECASE)
    return _per_line(lines, [match.span()]) if match else []


def _mark_line(text: str, spans: list[tuple[int, int, str]]) -> Markup:
    """Escape one plain line and wrap its spans: ``del``/``ins`` for word
    marks, and one ``mark.q`` around each contiguous run of cited quote,
    outermost, so the two cues nest rather than merge. The text itself is
    never altered, only wrapped."""
    cuts = sorted({0, len(text), *(s for s, _, _ in spans), *(e for _, e, _ in spans)})
    out: list[str] = []
    in_quote = False
    for start, end in zip(cuts, cuts[1:]):
        kinds = {k for s, e, k in spans if s <= start and end <= e}
        if ("q" in kinds) != in_quote:
            out.append("</mark>" if in_quote else '<mark class="q">')
            in_quote = not in_quote
        piece = str(escape(text[start:end]))
        for tag in ("del", "ins"):
            if tag in kinds:
                piece = f"<{tag}>{piece}</{tag}>"
        out.append(piece)
    if in_quote:
        out.append("</mark>")
    return Markup("".join(out))


# --------------------------------------------------------------------------
# view models — templates receive plain, pre-formatted data


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


MONTHS = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)


def long_date(iso: str) -> str:
    """``2026-12-23`` as a reader writes it: ``December 23, 2026``."""
    year, month, day = iso[:10].split("-")
    return f"{MONTHS[int(month) - 1]} {int(day)}, {year}"


def short_date(iso: str) -> str:
    """``Dec 23, 2026``, for lists."""
    year, month, day = iso[:10].split("-")
    return f"{MONTHS[int(month) - 1][:3]} {int(day)}, {year}"


def _date(value: str | None) -> Markup:
    """A date inside a sentence, kept on one line."""
    return Markup('<time datetime="{}">{}</time>').format(value, long_date(value) if value else "")


def _date_sentence(change: dict[str, str | None] | None) -> Markup | None:
    """The Effective-date change as one sentence. A policy's own date may be
    its "last updated" or its "effective" line, so this says neither."""
    if change is None:
        return None
    date_from, date_to = change.get("from"), change.get("to")
    if date_from and date_to:
        line = "The date on the policy changed from {0} to {1}."
    elif date_to:
        line = "The policy now carries the date {1}. It had none before."
    else:
        line = "The policy no longer carries a date. It was {0}."
    return Markup(line).format(_date(date_from), _date(date_to))


def _unchanged_text(similarity: float) -> str:
    """The similarity badge as prose. Rounded DOWN to one decimal so the
    record never overstates how much stayed the same."""
    pct = math.floor(round(similarity * 1000, 6)) / 10
    return f"{pct:g}% of the text unchanged"


def _kind_label(hunk: dict[str, Any]) -> str:
    if hunk["removed"] and hunk["added"]:
        return "Reworded"
    return "Added" if hunk["added"] else "Removed"


# --------------------------------------------------------------------------
# the redline excerpt: a change without a Summary still shows its own words

EXCERPT_LEAD = 80  # unchanged text kept before the first change
EXCERPT_CLIP = 260  # characters shown in all


def _plain(lines: list[str]) -> str:
    """Lines as one run of prose: table pipes, list dashes and heading marks
    are layout, not words."""
    text = " ".join(re.sub(r"^[\s#>*|-]+", "", line) for line in lines)
    return re.sub(r"\s+", " ", re.sub(r"\s*\|[\s|:-]*", " ", text)).strip()


def _segments(hunk: dict[str, Any]) -> list[tuple[str, str]]:
    """The Hunk as (kind, text) runs, kind being ``""``, ``del`` or ``ins``.
    A passage reworded past recognition is its new text alone, or old then new
    when both are short enough to read."""
    a, b = _plain(hunk["removed"]), _plain(hunk["added"])
    if not a or not b:
        return [("ins", b)] if b else [("del", a)] if a else []
    ta, tb = _tokens(a), _tokens(b)
    if max(len(ta), len(tb)) > WORD_MARK_MAX_TOKENS:
        return [("ins", b)]
    matcher = difflib.SequenceMatcher(
        None, [a[s:e] for s, e in ta], [b[s:e] for s, e in tb], autojunk=False
    )
    if matcher.ratio() < WORD_MARK_MIN_SIMILARITY:
        return [("del", a), ("ins", b)] if len(a) + len(b) <= EXCERPT_CLIP else [("ins", b)]
    out: list[tuple[str, str]] = []
    gone = new = ""

    def flush() -> None:
        nonlocal gone, new
        out.extend((kind, text) for kind, text in (("del", gone), ("ins", new)) if text.strip())
        gone = new = ""

    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        old = a[ta[i1][0] : ta[i2 - 1][1]] if i1 < i2 else ""
        now = b[tb[j1][0] : tb[j2 - 1][1]] if j1 < j2 else ""
        if op == "equal" and (now.strip() or not (gone or new)):
            flush()
            out.append(("", now))
        else:  # a change, or a space between two changes: one changed phrase
            gone, new = gone + old, new + now
    flush()
    return out


def excerpt(hunks: list[dict[str, Any]], quotes: Sequence[str] = ()) -> Markup | None:
    """A short redline of the Hunk that changed most, starting just before its
    first changed word. A quote is highlighted when it lies inside one run
    of changed or unchanged words. Labels carry the Side; colour never does
    alone."""
    candidates = [h for h in hunks if not spacing_only(h["removed"], h["added"])]
    if not candidates:
        return None
    hunk = max(
        candidates,
        key=lambda h: abs(len(_plain(h["added"])) - len(_plain(h["removed"])))
        + sum(len(text) for kind, text in _segments(h) if kind),
    )
    segments = _segments(hunk)
    if len(segments) == 1:
        # Nothing to compare word by word: name the Side once, in words,
        # instead of underlining or striking a whole paragraph.
        kind, text = segments[0]
        label = "Removed" if kind == "del" else "Now reads" if hunk["removed"] else "Added"
        if len(text) > EXCERPT_CLIP:
            text = text[: text.rfind(" ", 0, EXCERPT_CLIP)].rstrip() + " …"
        return Markup('<b class="side">{}</b> ').format(label) + Markup(_highlight(text, quotes))
    # After the last changed word, finish the sentence and stop.
    if len(segments) > 1 and not segments[-1][0]:
        tail = segments[-1][1]
        end = re.search(r"[.;:!?](?=\s|$)", tail)
        segments[-1] = ("", tail[: end.end()] if end else tail)
    out: list[str] = []
    left = EXCERPT_CLIP
    for index, (kind, text) in enumerate(segments):
        if index == 0 and not kind and len(text) > EXCERPT_LEAD:
            cut = text.find(" ", len(text) - EXCERPT_LEAD)
            text = "… " + text[cut + 1 if cut >= 0 else len(text) - EXCERPT_LEAD :]
        clipped = len(text) > left
        if clipped:
            cut = text.rfind(" ", 0, left)
            text = text[: cut if cut > 0 else left].rstrip()
        left -= len(text)
        safe = _highlight(text, quotes)
        if kind:
            core = safe.strip()
            before, after = safe[: len(safe) - len(safe.lstrip())], safe[len(safe.rstrip()) :]
            label = "Added:" if kind == "ins" else "Removed:"
            safe = f'{before}<{kind}><span class="sr">{label} </span>{core}</{kind}>{after}'
            # Old words then new words need a space the text never had.
            if kind == "del" and not after and segments[index + 1 : index + 2]:
                safe += "" if re.match(r"[\s.,;:!?)]", segments[index + 1][1]) else " "
        out.append(safe)
        if clipped or left <= 0:
            out.append(" …")
            break
    return Markup("".join(out)) if out else None


def _highlight(text: str, quotes: Sequence[str]) -> str:
    """Escaped text with each quote marked. A quote may end in the full stop
    that follows the changed words, so its last punctuation is optional; marks
    a character or two apart read as one."""
    safe = str(escape(text))
    for quote in quotes:
        cited = str(escape(quote.rstrip(" .,;:")))
        safe = safe.replace(cited, f'<mark class="q">{cited}</mark>')
    return re.sub(r'</mark>([^<>]{1,3})<mark class="q">', r"\1", safe)


def _logo(slug: str) -> str | None:
    return f"/static/logos/{slug}.webp" if (LOGOS_DIR / f"{slug}.webp").is_file() else None


# Context lines locate a passage in the document (often a heading); they are
# not evidence and not the publication, so only the line nearest the change
# is shown on each side, clipped at a word boundary (SPEC §5).
CONTEXT_CLIP = 160


def _clip_context(line: str, *, keep: str) -> str:
    if len(line) <= CONTEXT_CLIP:
        return line
    if keep == "head":
        cut = line.rfind(" ", 0, CONTEXT_CLIP)
        return line[: cut if cut > 0 else CONTEXT_CLIP].rstrip() + " …"
    start = line.find(" ", len(line) - CONTEXT_CLIP)
    return "… " + line[start if start >= 0 else len(line) - CONTEXT_CLIP :].lstrip()


def _hunk_view(
    hunk: dict[str, Any],
    number: int,
    total: int,
    quotes: dict[str, list[str]],
) -> dict[str, Any]:
    """One Hunk as the templates render it: each line pre-marked (escaped
    text, word marks, cited-quote highlights) and the neighbouring context
    clipped."""
    marks = word_spans(hunk["removed"], hunk["added"])
    sides: dict[str, list[Markup]] = {}
    for side, tag in (("removed", "del"), ("added", "ins")):
        lines = hunk[side]
        per_line: dict[int, list[tuple[int, int, str]]] = {}
        for index, ranges in (marks or {}).get(side, []):
            per_line.setdefault(index, []).extend((s, e, tag) for s, e in ranges)
        for quote in quotes.get(side, []):
            for index, ranges in _quote_spans(lines, quote):
                per_line.setdefault(index, []).extend((s, e, "q") for s, e in ranges)
        sides[side] = [
            _mark_line(line, per_line.get(index, [])) for index, line in enumerate(lines)
        ]
    return {
        "id": hunk["id"],
        "number": number,
        "total": total,
        "kind_label": _kind_label(hunk),
        "old_start": hunk["old_start"],
        "new_start": hunk["new_start"],
        "spacing_only": spacing_only(hunk["removed"], hunk["added"]),
        "marked": marks is not None,
        "context_before": [_clip_context(line, keep="tail") for line in hunk["context_before"][-1:]],
        "context_after": [_clip_context(line, keep="head") for line in hunk["context_after"][:1]],
        "removed": sides["removed"],
        "added": sides["added"],
        "cited_by": [],
    }


def _claims(
    bullets: list[dict[str, Any]], hunks: dict[str, dict[str, Any]]
) -> tuple[list[dict[str, Any]], set[str]]:
    """Direction D's reading order: each Claim, numbered, followed by the
    Hunks it cites. A Hunk cited by several Claims renders once, under the
    first; later Claims link back to it, and the Hunk names every Claim that
    cites it. Returns the Claims and the ids of the Hunks placed."""
    claims = []
    placed: dict[str, int] = {}
    for number, bullet in enumerate(bullets, start=1):
        evidence, elsewhere = [], []
        for hunk_id in dict.fromkeys(c["hunk"] for c in bullet["citations"]):
            hunk = hunks[hunk_id]
            hunk["cited_by"].append(number)
            if hunk_id in placed:
                elsewhere.append({"hunk": hunk, "claim": placed[hunk_id]})
            else:
                placed[hunk_id] = number
                evidence.append(hunk)
        claims.append(
            {
                "number": number,
                "id": f"claim-{number}",
                "text": bullet["text"],
                "evidence": evidence,
                "elsewhere": elsewhere,
            }
        )
    return claims, set(placed)


def _coverage_note(record: dict[str, Any]) -> str | None:
    summary = record.get("summary")
    if not isinstance(summary, dict):
        return None
    coverage = summary.get("coverage")
    if not isinstance(coverage, dict):
        return None
    covered, total = coverage.get("covered_hunks"), coverage.get("total_hunks")
    if isinstance(covered, int) and isinstance(total, int) and covered < total:
        return (
            f"The summary covers {covered} of {total} changed passages. "
            "These are the rest."
        )
    return None


def _change_view(record: dict[str, Any]) -> dict[str, Any]:
    materiality = record["materiality"]
    title = doc_title(record["doc"])
    date = record["detected_at"][:10]
    bullets = record.get("summary", {}).get("bullets", [])
    quotes: dict[str, dict[str, list[str]]] = {}
    for bullet in bullets:
        for citation in bullet["citations"]:
            sides = quotes.setdefault(citation["hunk"], {})
            sides.setdefault(citation["side"], []).append(citation["quote"])
    total = len(record["hunks"])
    hunks = [
        _hunk_view(hunk, number, total, quotes.get(hunk["id"], {}))
        for number, hunk in enumerate(record["hunks"], start=1)
    ]
    claims, placed = _claims(bullets, {hunk["id"]: hunk for hunk in hunks})
    return {
        "id": record["id"],
        "url": f"/changes/{record['id']}/",
        "company": record["company"],
        "company_url": f"/companies/{record['company']}/",
        "company_name": record["company_name"],
        "logo": _logo(record["company"]),
        "doc_title": title,
        "headline": f"{record['company_name']} changed its {title}",
        "date": date,
        "date_long": long_date(date),
        "detected_at": record["detected_at"],
        "commit": record["commit"][:7],
        "commit_url": f"{REPO_URL}/commit/{record['commit']}",
        "parent_commit": record["parent_commit"][:7],
        "parent_commit_url": f"{REPO_URL}/commit/{record['parent_commit']}",
        "added_chars": f"{materiality['added_chars']:,}",
        "removed_chars": f"{materiality['removed_chars']:,}",
        "hunk_count": total,
        "passages": _plural(total, "passage"),
        "unchanged": _unchanged_text(materiality["similarity_badge"]),
        "date_sentence": _date_sentence(materiality["effective_date_change"]),
        # Only the policy's date line moved: the sentence above is the whole
        # change, so the lists show nothing else.
        "only_date": materiality["reason"] == "effective_date_change" and total == 1,
        "excerpt": None if claims else excerpt(record["hunks"]),
        "claims": claims,
        "first_claim": claims[0]["text"] if claims else None,
        "coverage_note": _coverage_note(record),
        "hunks": hunks,
        "has_marks": any(hunk["marked"] for hunk in hunks),
        "rest": [hunk for hunk in hunks if hunk["id"] not in placed],
        "source_url": record["source_url"],
        "source_host": urlsplit(record["source_url"]).netloc or record["source_url"],
    }


def _company_views(
    catalog: list[dict[str, Any]], published: list[dict[str, Any]]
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
        company["latest_short"] = short_date(latest) if latest else None
        company["summary"] = (
            f"{_plural(len(company['docs']), 'document')} watched. "
            f"{_plural(company['change_count'], 'material change')} on record."
        )
    return [companies[slug] for slug in sorted(companies)]


def _by_day(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Consecutive changes found on the same day, under one date."""
    return [
        {"date": date, "date_short": short_date(date), "changes": list(group)}
        for date, group in itertools.groupby(items, key=lambda item: item["date"])
    ]


def _newest_per_document(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The home list: each Document once, at its newest change, with how many
    earlier ones its Company page holds. One policy that changes every other
    day must not push everyone else off the page."""
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for change in changes:
        key = (change["company"], change["doc_title"])
        if key in newest:
            newest[key]["earlier"] += 1
        else:
            newest[key] = {**change, "earlier": 0}
    return list(newest.values())


def _example(
    changes: list[dict[str, Any]], published: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The Claim named by :data:`EXAMPLE` beside a redline of the Hunk it
    cites, its quotes highlighted."""
    record_id, number = EXAMPLE
    for change, record in zip(changes, published):
        if change["id"] == record_id and len(change["claims"]) >= number:
            citations = record["summary"]["bullets"][number - 1]["citations"]
            cited = [h for h in record["hunks"] if h["id"] == citations[0]["hunk"]]
            words = excerpt(cited, [c["quote"] for c in citations])
            return {"change": change, "claim": change["claims"][number - 1], "words": words}
    return None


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

    changes = [_change_view(record) for record in published]
    companies = _company_views(catalog, published)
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
        days=_by_day(home[:HOME_LIMIT]),
        example=_example(changes, published),
        watched=watched,
    )
    write_page(
        "about/index.html",
        "about.html",
        title="How inplain.ai works",
        description=(
            "How inplain.ai finds policy changes, who writes the summaries, how "
            "each one is checked, and what the site doesn't do."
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
        days=_by_day(changes),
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
            f"{change['headline']}. inplain.ai found the change on "
            f"{change['date_long']}: {change['passages']} changed."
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
                "description": change["first_claim"] or description,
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
                f"How {company['name']}'s watched policy documents have "
                f"changed: {company['summary']}"
            ),
            nav="companies",
            company_feed={
                "title": feeds.company_feed_title(company["name"]),
                "href": f"/companies/{company['slug']}/feed.xml",
            },
            site=site,
            company=company,
            days=_by_day(items_by_company[company["slug"]]),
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
