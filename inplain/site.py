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
  never colour-only (strike, underline and ``+``/``−`` marks, plus
  visually-hidden "Added:"/"Removed:" labels).
* **Show the words that changed, once.** A Hunk holds whole paragraphs, old
  and new. :func:`_blocks` renders an edited paragraph as one redline with the
  untouched stretches cut; whenever anything is cut, the whole passage is in
  the page behind a ``<details>``. None of this is stored: Citations validate
  against the plain lines on their Side (SPEC §3) and ``word_spans`` in the
  record stays ``null``.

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

# Below this token-level similarity the passage was rewritten, not edited:
# marking words would mark nearly everything, so old and new are shown whole.
WORD_MARK_MIN_SIMILARITY = 0.5

# Past this length a passage is shown as old and new: the diff is superlinear,
# and the build recomputes it for every published record on every run.
WORD_MARK_MAX_TOKENS = 1500


def _tokens(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _TOKEN.finditer(text)]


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

CONTEXT = 60  # untouched characters kept on each side of a change
LONG_RUN = 280  # a changed run longer than this is cut
PASSAGE_MAX = 900  # characters of redline before the rest is cut
PASSAGES_SHOWN = 8  # on a page without a Summary, before "more edits"
ROW_CONTEXT = 32  # the same three, for a row in a list
ROW_MAX = 200


def _clean(lines: list[str]) -> list[str]:
    """Extraction leaves list dashes, heading marks and table pipes in the
    text. They are layout, not the policy's words."""
    out = []
    for line in lines:
        cells = [c.strip() for c in line.split("|")] if "|" in line else [line.strip()]
        cells = [c for c in cells if c.strip("-: ")]
        text = re.sub(r"^(?:[-*]|#+)\s+", "", " | ".join(cells))
        if text:
            out.append(re.sub(r"\s+", " ", text))
    return out


def _segments(hunk: dict[str, Any]) -> list[tuple[str, str]] | None:
    """An edited Hunk as (kind, text) runs, kind being ``""``, ``del`` or
    ``ins``. ``None`` when there is nothing to align word by word: a
    one-sided Hunk, a rewrite, or a Hunk past the token cap."""
    a, b = "\n".join(_clean(hunk["removed"])), "\n".join(_clean(hunk["added"]))
    if not a or not b:
        return None
    ta, tb = _tokens(a), _tokens(b)
    if max(len(ta), len(tb)) > WORD_MARK_MAX_TOKENS:
        return None
    matcher = difflib.SequenceMatcher(
        None, [a[s:e] for s, e in ta], [b[s:e] for s, e in tb], autojunk=False
    )
    if matcher.ratio() < WORD_MARK_MIN_SIMILARITY:
        return None
    out: list[tuple[str, str]] = []
    gone = new = ""

    def flush() -> None:
        nonlocal gone, new
        if gone.strip() or new.strip():
            out.extend((kind, text) for kind, text in (("del", gone), ("ins", new)) if text)
        elif new:
            out.append(("", new))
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


def _head(text: str, limit: int) -> str:
    """The start of ``text``, ending at a word."""
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    return text[: cut if cut > 0 else limit].rstrip() + " …"


def _tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text.find(" ", len(text) - limit)
    return "… " + text[cut + 1 if cut >= 0 else len(text) - limit :]


def _around(text: str, quotes: Sequence[str], limit: int) -> str:
    """At most about ``limit`` characters of ``text``, holding the first quote
    found in it, or its start."""
    if len(text) <= limit:
        return text
    for quote in quotes:
        match = _find(text, quote)
        if match:
            start, end = match.start(), max(match.end(), match.start() + limit)
            before = re.search(r"(?:^|[.;\n]\s)[^.;\n]{0,120}$", text[:start])
            start = before.start() if before else start
            piece = text[start:].lstrip(".;| \n") if start else text
            return ("… " if start else "") + _head(piece, end - start)
    return _head(text, limit)


def _find(text: str, quote: str) -> re.Match[str] | None:
    """A Citation's quote in cleaned text: its words, whatever punctuation the
    cleaning moved between them."""
    words = re.findall(r"\w+", quote)
    if not words:
        return None
    return re.search(r"\W+".join(map(re.escape, words)), text, re.IGNORECASE)


def _run(kind: str, text: str) -> str:
    """One run as markup. The Side is in the mark and in a hidden label."""
    safe = str(escape(text))
    if not kind or not text.strip():
        return safe
    core = safe.strip()
    before, after = safe[: len(safe) - len(safe.lstrip())], safe[len(safe.rstrip()) :]
    label = "Added:" if kind == "ins" else "Removed:"
    return f'{before}<{kind}><span class="sr">{label} </span>{core}</{kind}>{after}'


def _join(segments: list[tuple[str, str]]) -> Markup:
    out = []
    for index, (kind, text) in enumerate(segments):
        out.append(_run(kind, text))
        following = segments[index + 1][1] if index + 1 < len(segments) else ""
        # Old words then new words need a space the text never had.
        if kind == "del" and not text[-1:].isspace() and re.match(r"\w", following):
            out.append(" ")
    return Markup("".join(out))


def _letters(text: str) -> str:
    return "".join(re.findall(r"\w", text)).casefold()


def _settle(segments: list[tuple[str, str]]) -> tuple[list[tuple[str, str]], bool]:
    """The redline without its small change: where old and new differ only in
    punctuation, capitals or spacing, the new text stands unmarked. Returns it
    and whether anything was settled."""
    out: list[tuple[str, str]] = []
    index, settled = 0, False
    while index < len(segments):
        kind, text = segments[index]
        gone = text if kind == "del" else ""
        paired = kind == "del" and index + 1 < len(segments) and segments[index + 1][0] == "ins"
        new = segments[index + 1][1] if paired else text if kind == "ins" else ""
        width = 2 if paired else 1
        if kind and _letters(gone) == _letters(new):
            settled = True
            plain = new
        elif kind:
            out.extend(segments[index : index + width])
            index += width
            continue
        else:
            plain = text
        if out and not out[-1][0]:
            out[-1] = ("", out[-1][1] + plain)
        elif plain:
            out.append(("", plain))
        index += width
    return out, settled


def _cut(
    segments: list[tuple[str, str]], quotes: Sequence[str], context: int, longest: int, most: int
) -> tuple[list[tuple[str, str]], bool]:
    """The redline with untouched stretches, long runs and the tail cut.
    Returns the shorter redline and whether anything was cut."""
    out: list[tuple[str, str]] = []
    shown, cut, last = 0, False, len(segments) - 1
    for index, (kind, text) in enumerate(segments):
        if shown >= most and any(k for k, _ in segments[index:]):
            out.append(("", " …"))
            return out, True
        short = text
        if kind:
            short = _around(text, quotes, longest)
        elif index == 0 and index == last:
            short = _head(text, context)
        elif index == 0:
            short = _tail(text, context)
        elif index == last:
            short = _head(text, context)
        elif len(text) > 2 * context + 20:
            short = _head(text, context) + " " + _tail(text, context).removeprefix("… ")
        cut = cut or short != text
        shown += len(short)
        out.append((kind, short))
    return out, cut


def _blocks(hunk: dict[str, Any], quotes: Sequence[str], *, full: bool) -> tuple[list[dict], bool]:
    """The Hunk as blocks to stack: one redline, or the old text and the new.
    Returns the blocks and whether anything was cut."""
    segments = _segments(hunk)
    if segments:
        cut = False
        if not full:
            if not is_minor(hunk):
                segments, cut = _settle(segments)
            segments, shorter = _cut(segments, quotes, CONTEXT, LONG_RUN, PASSAGE_MAX)
            cut = cut or shorter
        return [{"side": None, "text": _join(segments)}], cut
    blocks, cut = [], False
    for side in ("removed", "added"):
        text = "\n".join(_clean(hunk[side]))
        if text:
            short = text if full else _around(text, quotes, LONG_RUN)
            cut = cut or short != text
            blocks.append({"side": side, "text": escape(short)})
    return blocks, cut


def row_words(hunks: list[dict[str, Any]]) -> Markup:
    """For a list row without a Summary: the policy's own changed words, from
    the Hunk that changed most, as one short redline."""

    def weight(hunk: dict[str, Any]) -> tuple[bool, int]:
        runs = _segments(hunk)
        if runs is None:
            return not is_minor(hunk), sum(map(len, hunk["removed"] + hunk["added"]))
        return not is_minor(hunk), sum(len(text) for kind, text in runs if kind)

    hunk = max(hunks, key=weight)
    segments = _segments(hunk)
    if segments:
        if not is_minor(hunk):
            segments, _ = _settle(segments)
        short, _ = _cut(segments, (), ROW_CONTEXT, ROW_MAX // 2, ROW_MAX)
        return _join(short)
    side, mark = ("added", "+") if hunk["added"] else ("removed", "−")
    return Markup(
        '<span class="mk" aria-hidden="true">{}</span> <span class="sr">{}:</span> {}'
    ).format(mark, side.capitalize(), _head(" ".join(_clean(hunk[side])), ROW_MAX))


_DATE = re.compile(
    r"\b(?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
    r"(?:\s+\d{1,2}(?:st|nd|rd|th)?)?,?\s+\d{4}\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b",
    re.IGNORECASE,
)


def is_date_only(hunk: dict[str, Any]) -> bool:
    """Whether a date is all that differs between the Sides."""
    old, new = (_DATE.sub("", " ".join(hunk[side])) for side in ("removed", "added"))
    return bool(old.strip()) and re.sub(r"\s+", " ", old) == re.sub(r"\s+", " ", new)


def is_minor(hunk: dict[str, Any]) -> bool:
    """A new date, or nothing but punctuation, capitals and spacing."""
    old, new = (_letters(" ".join(hunk[side])) for side in ("removed", "added"))
    return old == new or is_date_only(hunk)


def _logo(slug: str) -> str | None:
    return f"/static/logos/{slug}.webp" if (LOGOS_DIR / f"{slug}.webp").is_file() else None


def _hunk_view(hunk: dict[str, Any], quotes: Sequence[str]) -> dict[str, Any]:
    """One Hunk as the change page shows it; ``full`` only when something was
    cut from ``blocks``."""
    blocks, cut = _blocks(hunk, quotes, full=False)
    return {
        "id": hunk["id"],
        "blocks": blocks,
        "full": _blocks(hunk, (), full=True)[0] if cut else None,
        "minor": is_minor(hunk),
        "spacing_only": spacing_only(hunk["removed"], hunk["added"]),
    }


def _claims(
    bullets: list[dict[str, Any]], hunks: dict[str, dict[str, Any]]
) -> tuple[list[dict[str, Any]], set[str]]:
    """Each Claim with the Hunks it cites. A Claim that only cites minor Hunks
    (a new date, a moved comma) goes last. A Hunk cited twice renders once,
    under the first. Returns the Claims and the ids of the Hunks placed."""
    claims = []
    placed: set[str] = set()
    minor = [all(hunks[c["hunk"]]["minor"] for c in b["citations"]) for b in bullets]
    order = sorted(range(len(bullets)), key=lambda i: minor[i])  # stable
    for index in order:
        bullet = bullets[index]
        evidence, elsewhere = [], []
        for hunk_id in dict.fromkeys(c["hunk"] for c in bullet["citations"]):
            if hunk_id in placed:
                elsewhere.append({"hunk": hunks[hunk_id]})
            else:
                placed.add(hunk_id)
                evidence.append(hunks[hunk_id])
        claims.append(
            {
                "id": f"claim-{index + 1}",
                "text": bullet["text"],
                "minor": minor[index],
                "evidence": evidence,
                "elsewhere": elsewhere,
            }
        )
    return claims, placed


def _change_view(record: dict[str, Any], this_year: str) -> dict[str, Any]:
    title = doc_title(record["doc"])
    date = record["detected_at"][:10]
    bullets = record.get("summary", {}).get("bullets", [])
    quotes: dict[str, list[str]] = {}
    for bullet in bullets:
        for citation in bullet["citations"]:
            quotes.setdefault(citation["hunk"], []).append(citation["quote"])
    hunks = {h["id"]: _hunk_view(h, quotes.get(h["id"], ())) for h in record["hunks"]}
    claims, placed = _claims(bullets, hunks)
    # Minor edits go last; without a Summary the first few are the page.
    others = sorted(
        # Nothing but table rules or blank lines leaves nothing to show.
        (h for h in hunks.values() if h["id"] not in placed and h["blocks"]),
        key=lambda h: (h["spacing_only"], h["minor"]),
    )
    visible = sum(not h["spacing_only"] for h in others) or len(others)
    first = [] if claims else others[: min(PASSAGES_SHOWN, visible)]
    lead = claims[0]["text"] if claims and not claims[0]["minor"] else None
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
        "minor": all(h["minor"] for h in hunks.values()),
        "claims": claims,
        "lead": lead,
        "words": None if lead else row_words(record["hunks"]),
        "first": first,
        "rest": others[len(first) :],
        "source_url": record["source_url"],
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
        months=_by_month(changes),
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
                "description": change["lead"] or description,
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
