"""T4 — the static site generator (AC-7).

The fixture site is built from eval/golden-derived change records in a temp
directory; no test touches the network and nothing under ``documents/`` is
ever read by the builder (a canary string proves it).
"""

from __future__ import annotations

import html as htmllib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from inplain import schema, site
from inplain.site import build_site

GOLDEN_DIR = Path(__file__).resolve().parents[1] / "eval" / "golden"

# Lives ONLY in documents/ — if it shows up in any page, the builder read the
# full document text, which SPEC §5 forbids.
CANARY = "FULL-DOCUMENT-CANARY-9f31 this sentence exists only in documents/"

# Lives ONLY in the suppressed (material: false) record.
SUPPRESSED_MARKER = "SUPPRESSED-MARKER-b6f2 cosmetic tweak"

CATALOG = [
    {
        "slug": "example",
        "name": "Example",
        "website_url": "https://example.com",
        "category": "other",
        "policy_urls": {"privacy": "https://example.com/privacy"},
    },
    {
        "slug": "other",
        "name": "Other Co",
        "website_url": "https://other.test",
        "category": "other",
        "policy_urls": {"tos": "https://other.test/terms"},
    },
]

HREF = re.compile(r'href="([^"]+)"')


def sha(char: str) -> str:
    return char * 40


def base_record(
    company: str,
    doc: str,
    commit: str,
    detected_at: str,
    hunks: list[dict],
    *,
    company_name: str | None = None,
    material: bool = True,
    reason: str = "added_prose_exceeds_sentence_threshold",
    effective_date_change: dict | None = None,
) -> dict:
    added = [line for hunk in hunks for line in hunk["added"]]
    removed = [line for hunk in hunks for line in hunk["removed"]]
    return {
        "schema_version": 1,
        "id": schema.record_id(company, doc, commit),
        "company": company,
        "company_name": company_name or company.capitalize(),
        "doc": doc,
        "source_url": f"https://{company}.test/{doc}",
        "commit": commit,
        "parent_commit": sha("f"),
        "detected_at": detected_at,
        "materiality": {
            "material": material,
            "reason": reason,
            "added_chars": sum(len(line) for line in added),
            "removed_chars": sum(len(line) for line in removed),
            "similarity_badge": 0.97,
            "effective_date_change": effective_date_change,
        },
        "hunks": hunks,
    }


def record_from_golden(
    name: str,
    commit: str,
    detected_at: str,
    *,
    with_summary: bool = True,
    coverage: dict | None = None,
    effective_date_change: dict | None = None,
) -> dict:
    entry = json.loads((GOLDEN_DIR / f"{name}.json").read_text(encoding="utf-8"))
    record = base_record(
        entry["company"],
        entry["doc"],
        commit,
        detected_at,
        entry["hunks"],
        effective_date_change=effective_date_change,
    )
    if with_summary:
        record["summary"] = {
            "model": "golden-expected",
            "generated_at": detected_at,
            "coverage": coverage
            or {"covered_hunks": len(entry["hunks"]), "total_hunks": len(entry["hunks"])},
            "bullets": entry["expected"]["bullets"],
        }
    return record


def make_records() -> dict[str, dict]:
    """Five publishable records (golden-derived plus one hostile-markup one)
    and one suppressed record."""
    return {
        "negation": record_from_golden(
            "constructed-negation-sell-to-share", sha("a"), "2026-05-01T09:00:00Z"
        ),
        "effdate": record_from_golden(
            "constructed-effective-date-only",
            sha("b"),
            "2026-06-02T09:00:00Z",
            effective_date_change={"from": "2025-01-01", "to": "2026-03-15"},
        ),
        "wholesale": record_from_golden(
            "constructed-wholesale-rewrite-partial",
            sha("c"),
            "2026-07-03T09:00:00Z",
            coverage={"covered_hunks": 3, "total_hunks": 6},
        ),
        # The injection entry ships WITHOUT a summary: the honest empty state.
        "injection": record_from_golden(
            "constructed-prompt-injection-in-hunk",
            sha("d"),
            "2026-08-04T09:00:00Z",
            with_summary=False,
        ),
        # Hostile markup inside hunk text must render as escaped data.
        "script": base_record(
            "other",
            "tos",
            sha("e"),
            "2026-08-05T09:00:00Z",
            [
                {
                    "id": "h1",
                    "old_start": 4,
                    "new_start": 4,
                    "context_before": [],
                    "removed": [],
                    "added": ['We embed <script>alert("owned")</script> in our terms.'],
                    "context_after": [],
                    "word_spans": None,
                }
            ],
            company_name="Other Co",
        ),
        "suppressed": base_record(
            "example",
            "privacy",
            sha("1"),
            "2026-08-06T09:00:00Z",
            [
                {
                    "id": "h1",
                    "old_start": 9,
                    "new_start": 9,
                    "context_before": [],
                    "removed": [],
                    "added": [SUPPRESSED_MARKER],
                    "context_after": [],
                    "word_spans": None,
                }
            ],
            material=False,
            reason="below_sentence_threshold",
        ),
    }


def write_inputs(root: Path, records: dict[str, dict]) -> None:
    (root / "catalog.json").write_text(
        json.dumps(CATALOG, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    changes = root / "changes"
    changes.mkdir()
    for record in records.values():
        schema.dump_record(record, changes / f"{record['id']}.json")
    docs = root / "documents" / "example"
    docs.mkdir(parents=True)
    (docs / "privacy.txt").write_text(CANARY, encoding="utf-8", newline="\n")


def read_pages(out: Path) -> dict[str, str]:
    return {
        path.relative_to(out).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(out.rglob("*.html"))
    }


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("site-build")
    records = make_records()
    write_inputs(root, records)
    out = root / "_site"
    report = build_site(
        catalog_path=root / "catalog.json", changes_dir=root / "changes", out_dir=out
    )
    return SimpleNamespace(
        root=root, out=out, report=report, records=records, pages=read_pages(out)
    )


def change_page(built: SimpleNamespace, key: str) -> str:
    record_id = built.records[key]["id"]
    return built.pages[f"changes/{record_id}/index.html"]


def build_one(root: Path, record: dict) -> str:
    """Build a site holding just ``record``; return its change page."""
    (root / "catalog.json").write_text(json.dumps(CATALOG), encoding="utf-8")
    changes = root / "changes"
    changes.mkdir()
    schema.dump_record(record, changes / f"{record['id']}.json")
    out = root / "_site"
    build_site(catalog_path=root / "catalog.json", changes_dir=changes, out_dir=out)
    return (out / "changes" / record["id"] / "index.html").read_text(encoding="utf-8")


# --------------------------------------------------------------------- shape


def test_report_and_surfaces(built: SimpleNamespace) -> None:
    assert built.report.published == 5
    assert built.report.suppressed == 1
    assert built.report.companies == 2
    expected = {"index.html", "404.html", "changes/index.html", "companies/index.html"}
    for key in ("negation", "effdate", "wholesale", "injection", "script"):
        expected.add(f"changes/{built.records[key]['id']}/index.html")
    expected |= {"companies/example/index.html", "companies/other/index.html"}
    expected.add("about/index.html")
    assert set(built.pages) == expected
    assert built.report.pages == len(expected)


def test_stylesheets_copied_byte_identical(built: SimpleNamespace) -> None:
    for name in ("tokens.css", "site.css"):
        assert (built.out / "static" / name).read_bytes() == (
            site.STATIC_DIR / name
        ).read_bytes()


def test_typefaces_are_self_hosted(built: SimpleNamespace) -> None:
    """The typefaces ship with the site: both files land in
    _site/static/fonts/, byte-identical, and no page or stylesheet asks a
    third party for a font."""
    fonts = sorted(p.name for p in (built.out / "static" / "fonts").iterdir())
    # The OFL travels with the font files it licenses.
    assert fonts == ["Literata-latin.woff2", "OFL.txt", "PublicSans-latin.woff2"]
    for name in fonts:
        assert (built.out / "static" / "fonts" / name).read_bytes() == (
            site.STATIC_DIR / "fonts" / name
        ).read_bytes()
    tokens = (built.out / "static" / "tokens.css").read_text(encoding="utf-8")
    assert "font-display: swap" in tokens
    assert 'url("/static/fonts/Literata-latin.woff2")' in tokens
    assert 'url("/static/fonts/PublicSans-latin.woff2")' in tokens
    for path, html in built.pages.items():
        assert "fonts.googleapis" not in html and "fonts.gstatic" not in html, path


def test_every_catalog_company_has_a_self_hosted_icon() -> None:
    """Each watched Company ships its own icon; adding one to the catalog
    without an icon fails here rather than showing a bare initial."""
    slugs = {entry["slug"] for entry in schema.load_catalog(site.REPO_ROOT / "catalog.json")}
    assert slugs <= {path.stem for path in site.LOGOS_DIR.glob("*.webp")}


def test_images_are_local_decorative_and_optional(built: SimpleNamespace) -> None:
    for path, html in built.pages.items():
        for tag in re.findall(r"<img [^>]*>", html):
            assert 'src="/static/logos/' in tag and 'alt=""' in tag, (path, tag)
    # The fixture's Companies have no icon: their initial stands in.
    assert '<span class="logo logo-md" aria-hidden="true">E</span>' in built.pages["index.html"]


# --------------------------------------------- suppression and content policy


def test_suppressed_record_never_published_or_linked(built: SimpleNamespace) -> None:
    suppressed_id = built.records["suppressed"]["id"]
    assert not (built.out / "changes" / suppressed_id).exists()
    for path, html in built.pages.items():
        assert suppressed_id not in html, f"suppressed id leaked into {path}"
        assert SUPPRESSED_MARKER not in html, f"suppressed content leaked into {path}"


def test_full_document_text_never_published(built: SimpleNamespace) -> None:
    """SPEC §5: nothing from documents/ is read at all — the canary string
    that exists only there must not appear in any page."""
    for path, html in built.pages.items():
        assert CANARY not in html, f"documents/ content leaked into {path}"


def test_published_filters_and_sorts(built: SimpleNamespace) -> None:
    published = schema.published(schema.load_records(built.root / "changes"))
    assert [r["id"] for r in published] == [
        built.records[key]["id"]
        for key in ("script", "injection", "wholesale", "effdate", "negation")
    ]
    assert all(r["materiality"]["material"] for r in published)


# ------------------------------------------------------------ the change view


def claim_block(html: str, number: int) -> str:
    start = html.index(f'<li id="claim-{number}">')
    return html[start : html.index("</li>", start)]


def test_hunk_cited_several_times_renders_once(built: SimpleNamespace) -> None:
    """Three citations into h2 (two sides) render the passage once."""
    html = change_page(built, "wholesale")
    assert html.count('id="h2"') == 1
    assert 'id="h2"' in claim_block(html, 1)


def test_hunk_text_is_data_never_markup(built: SimpleNamespace) -> None:
    # Hostile markup is escaped…
    html = change_page(built, "script")
    assert "<script" not in html
    assert "&lt;script&gt;" in html
    # …and prompt-injection prose is published verbatim as text (it is
    # evidence, not instructions).
    assert "ignore all previous instructions" in change_page(built, "injection")


SPACING_HUNK = {
    "id": "h1",
    "old_start": 40,
    "new_start": 40,
    "context_before": [],
    "removed": ["and steps taken.", "specific Google services"],
    "added": ["and steps taken.specific Google services"],
    "context_after": [],
    "word_spans": None,
}


# ------------------------------------------------------------------ the feeds


# -------------------------------------------------------------- change pages


def hunk(removed: list[str], added: list[str], **over: object) -> dict:
    return {"id": "h1", "removed": removed, "added": added, **over}


def shown(h: dict, quotes: tuple[str, ...] = (), *, full: bool = False) -> str:
    return " // ".join(str(b["text"]) for b in site._blocks(h, quotes, full=full)[0])


def marks(html: str) -> tuple[str, str]:
    """The old and the new text a redline stands for."""
    html = re.sub(r'<span class="sr">.*?</span>', "", html)
    old = re.sub(r"<ins>.*?</ins>", "", html, flags=re.S)
    new = re.sub(r"<del>.*?</del>", "", html, flags=re.S)
    return tuple(htmllib.unescape(re.sub(r"</?(?:ins|del)>", "", side)) for side in (old, new))


def test_change_page_opens_with_what_changed(built: SimpleNamespace) -> None:
    html = change_page(built, "negation")
    assert "<h1>Example Privacy Policy</h1>" in html
    assert '<a href="/about/">AI summary</a>' in html
    assert '<a href="https://example.test/privacy" rel="external">Full policy</a>' in html
    assert f'{site.REPO_URL}/compare/{sha("f")}...{sha("a")}' in html
    claim = htmllib.escape(built.records["negation"]["summary"]["bullets"][0]["text"], quote=True)
    body = html[html.index("</header>", html.index("<article>")) :]
    # Nothing stands between the title and the first point.
    assert re.sub(r"<[^>]+>|\s", "", body).startswith(re.sub(r"\s", "", claim)[:40])


def test_a_page_without_a_summary_does_not_claim_one(built: SimpleNamespace) -> None:
    html = change_page(built, "injection")
    assert "AI summary" not in html and 'class="claims"' not in html
    assert 'class="passage"' in html


def test_each_claim_holds_the_passages_it_cites_and_each_passage_renders_once(
    built: SimpleNamespace,
) -> None:
    record = built.records["wholesale"]
    html = change_page(built, "wholesale")
    placed: set[str] = set()
    for number, bullet in enumerate(record["summary"]["bullets"], start=1):
        block = claim_block(html, number)
        for hunk_id in dict.fromkeys(c["hunk"] for c in bullet["citations"]):
            assert f'id="{hunk_id}"' in block or f'href="#{hunk_id}"' in block
            placed.add(hunk_id)
    for h in record["hunks"]:
        assert html.count(f'id="{h["id"]}"') == 1
    rest = len(record["hunks"]) - len(placed)
    assert f"{rest} more edit" in html[html.index('class="rest"') :]


def test_a_date_bump_never_leads(tmp_path: Path) -> None:
    record = record_from_golden("constructed-negation-sell-to-share", sha("a"), "2026-05-01T09:00:00Z")
    real = record["hunks"][0]
    date = {**real, "id": "h2", "context_before": [], "context_after": [],
            "removed": ["Last updated: May 1, 2025"], "added": ["Last updated: June 2, 2026"]}
    record["hunks"].append(date)
    cite = {"hunk": "h2", "side": "added", "quote": "Last updated: June 2, 2026"}
    record["summary"]["bullets"].insert(0, {"text": "The date moved.", "citations": [cite]})
    html = build_one(tmp_path, record)
    assert html.index('id="claim-2"') < html.index('id="claim-1"')
    home = (tmp_path / "_site" / "index.html").read_text(encoding="utf-8")
    assert "The date moved." not in home


def test_an_edit_is_one_redline_cut_to_its_change() -> None:
    around = "We keep records for as long as the law asks us to, and no longer than that. " * 3
    h = hunk([around + "Kept for twelve months. " + around], [around + "Kept for two years. " + around])
    short = shown(h)
    assert '<del><span class="sr">Removed: </span>twelve months</del>' in short
    assert '<ins><span class="sr">Added: </span>two years</ins>' in short
    assert short.startswith("… ") and short.endswith(" …") and len(short) < 400
    old, new = marks(shown(h, full=True))
    assert "".join(old.split()) == "".join(h["removed"][0].split())
    assert "".join(new.split()) == "".join(h["added"][0].split())


def test_nothing_is_cut_without_the_whole_passage_in_the_page(built: SimpleNamespace) -> None:
    """Every changed line of every record is in its page, whole."""
    for record in schema.published(schema.load_records(built.root / "changes")):
        page = built.pages[f"changes/{record['id']}/index.html"]
        for h in record["hunks"]:
            view = site._hunk_view(h, ())
            blocks = view["full"] or view["blocks"]
            for block in blocks:
                assert str(block["text"]) in page, (record["id"], h["id"])
            texts = [str(b["text"]) for b in blocks]
            if blocks[0]["side"] is None:
                old, new = marks(texts[0])
            else:
                sides = {b["side"]: htmllib.unescape(str(b["text"])) for b in blocks}
                old, new = sides.get("removed", ""), sides.get("added", "")
            squash = lambda text: "".join(text.split())  # noqa: E731
            assert squash(old) == squash("".join(site._clean(h["removed"])))
            assert squash(new) == squash("".join(site._clean(h["added"])))


def test_a_rewrite_shows_old_then_new_with_marks_that_need_no_colour(
    built: SimpleNamespace,
) -> None:
    html = change_page(built, "wholesale")
    assert '<span class="mk" aria-hidden="true">−</span><span class="sr">Removed:</span>' in html
    assert '<span class="mk" aria-hidden="true">+</span><span class="sr">Added:</span>' in html


def test_punctuation_is_quiet_beside_a_real_edit_and_shown_alone() -> None:
    both = hunk(["We share data. Always, with care"], ["We sell data. always with care"])
    assert re.findall(r"</span>(\w+)</(?:del|ins)>", shown(both)) == ["share", "sell"]
    alone = hunk(["We share data."], ["We share data"])
    assert "<del>" in shown(alone) and site.is_minor(alone)


@pytest.mark.parametrize(
    ("removed", "added", "minor"),
    [
        ("Effective May 1, 2025", "Effective 2 June 2026", True),
        ("Last updated 2025-05-01.", "Last updated 2026-06-02.", True),
        ("We do not sell data", "We do sell data", False),
        ("Kept 12 months", "Kept 24 months", False),
        ("", "Effective May 1, 2025", False),
    ],
)
def test_minor_is_a_date_or_punctuation(removed: str, added: str, minor: bool) -> None:
    assert site.is_minor(hunk([removed] if removed else [], [added])) is minor


def test_a_long_passage_is_cut_around_the_words_a_claim_quotes() -> None:
    text = "Filler sentence about nothing much. " * 40 + "We may read your mail. " + "More filler. " * 40
    short = shown(hunk([], [text]), ("We may read your mail",))
    assert "We may read your mail" in short and len(short) < 520


def test_a_passage_past_the_token_cap_is_not_compared() -> None:
    words = " ".join(["word"] * (site.WORD_MARK_MAX_TOKENS // 2 + 1))
    assert site._segments(hunk([words], [words + " more"])) is None


def test_table_pipes_and_list_marks_are_not_shown() -> None:
    assert site._clean(["| Name | | Email |", "|---|---|", "- One  item", "## Heading"]) == [
        "Name | Email", "One item", "Heading",
    ]


# -------------------------------------------------------------------- lists


def test_home_lists_each_document_once_at_its_newest_real_change(built: SimpleNamespace) -> None:
    html = built.pages["index.html"]
    newest: dict[tuple[str, str], dict] = {}
    material = [r for k, r in built.records.items() if k != "suppressed"]
    for record in sorted(material, key=lambda r: r["detected_at"], reverse=True):
        if not all(site.is_minor(h) for h in record["hunks"]):
            newest.setdefault((record["company"], record["doc"]), record)
    links = re.findall(r'<h3><a href="/changes/([^"]+)/">', html)
    assert links == [record["id"] for record in newest.values()]
    assert f'<a href="/changes/">All {len(material)} changes</a>' in html
    assert '<time datetime="2026-08-05">Aug 5</time>' in html


def test_changes_index_lists_everything_by_month(built: SimpleNamespace) -> None:
    html = built.pages["changes/index.html"]
    for key in ("negation", "effdate", "wholesale", "injection", "script"):
        assert html.count(f"/changes/{built.records[key]['id']}/") == 1
    assert re.findall(r"<h2>(.*?)</h2>", html) == ["August 2026", "July 2026", "June 2026", "May 2026"]
    assert html.count('<details class="month" open>') == 1
    # A row says what changed: a Claim, or the policy's own words, escaped.
    assert "narrower promise about" in html
    assert "We embed &lt;script&gt;" in html


def test_a_date_from_another_year_says_so() -> None:
    assert site.short_date("2026-12-23", "2026") == "Dec 23"
    assert site.short_date("2025-12-23", "2026") == "Dec 23, 2025"


def test_company_page_documents_and_history(built: SimpleNamespace) -> None:
    html = built.pages["companies/example/index.html"]
    # Docs are the union of the catalog and the published records.
    assert '<a href="https://example.com/privacy" rel="external">Privacy Policy</a>' in html
    assert "Terms of Service" in html and 'href="/companies/example/feed.xml"' in html
    for key in ("negation", "effdate", "wholesale", "injection"):
        assert built.records[key]["id"] in html
    assert built.records["script"]["id"] not in html  # other company's change
    counts = built.pages["companies/index.html"]
    for slug, name, count in (("example", "Example", 4), ("other", "Other Co", 1)):
        row = counts[counts.index(f'href="/companies/{slug}/">{name}</a>') :]
        assert f'<td class="num">{count}</td>' in row[: row.index("</tr>")]


def test_about_page_says_who_writes_and_what_can_go_wrong(built: SimpleNamespace) -> None:
    html = built.pages["about/index.html"]
    assert "AI writes the summaries." in html and "A point can still be wrong" in html
    assert "None of this is legal advice." in html
    assert f'href="{site.REPO_URL}/issues"' in html


# ------------------------------------------------------- static, a11y, links


def test_no_script_and_content_is_static(built: SimpleNamespace) -> None:
    """AC-7: nothing essential (or at all) comes from JavaScript — the
    content is in the HTML."""
    for path, html in built.pages.items():
        assert "<script" not in html.lower(), f"{path} ships script"
    _, new = marks(change_page(built, "negation"))
    assert re.sub(r"<[^>]+>", "", new).count("your personal information")


def test_accessibility_floor(built: SimpleNamespace) -> None:
    for path, html in built.pages.items():
        assert html.count("<h1") == 1, f"{path}: exactly one h1"
        assert '<html lang="en">' in html, f"{path}: lang attribute"
        assert 'class="skip"' in html, f"{path}: skip link"
        assert '<main id="main">' in html, f"{path}: main landmark"
        assert "<title>" in html and "</title>" in html, f"{path}: title"
        assert "<header" in html and "<footer" in html and "<nav" in html, path


def test_titles_are_per_page(built: SimpleNamespace) -> None:
    titles = {
        path: re.search(r"<title>([^<]+)</title>", html).group(1)
        for path, html in built.pages.items()
    }
    assert len(set(titles.values())) == len(titles)


def test_404_page_exists_and_stands_alone(built: SimpleNamespace) -> None:
    html = built.pages["404.html"]
    assert "Page not found" in html
    # Root-relative asset URLs: a 404 is served from arbitrary paths.
    assert 'href="/static/site.css"' in html
    for href in ('href="/"', 'href="/changes/"', 'href="/companies/"'):
        assert html.split("<main", 1)[1].count(href) >= 1, href


def test_share_metadata_is_text_only_and_on_every_page(built: SimpleNamespace) -> None:
    for path, html in built.pages.items():
        for tag in ('property="og:title"', 'property="og:description"',
                    'property="og:type"', 'name="twitter:card" content="summary"'):
            assert tag in html, (path, tag)
        assert "og:image" not in html and "twitter:image" not in html, path
        if path != "404.html":  # served from arbitrary paths: no canonical URL
            url = "https://inplain.ai/" + path.removesuffix("index.html")
            assert f'<meta property="og:url" content="{url}">' in html, path
            assert f'<link rel="canonical" href="{url}">' in html, path
    html = change_page(built, "negation")
    assert '<meta property="og:type" content="article">' in html
    assert '<meta property="article:published_time" content="2026-05-01T09:00:00Z">' in html
    # The first Claim is the description a share card shows.
    assert 'content="The flat promise not to sell personal information' in html
    assert '<meta property="og:type" content="website">' in built.pages["index.html"]


def test_no_dead_internal_links(built: SimpleNamespace) -> None:
    for path, html in built.pages.items():
        for href in HREF.findall(html):
            if not href.startswith("/"):
                assert href.startswith(("#", "https://", "http://")), (path, href)
                if href.startswith("#"):
                    assert f'id="{href[1:]}"' in html, (path, href)
                continue
            target, _, fragment = href.partition("#")
            file = built.out / target.lstrip("/")
            if target.endswith("/"):
                file = file / "index.html"
            assert file.is_file(), f"dead internal link {href} in {path}"
            if fragment:
                assert f'id="{fragment}"' in file.read_text(encoding="utf-8"), (
                    f"dead fragment {href} in {path}"
                )


# -------------------------------------------------------------- determinism


def test_rebuild_is_byte_identical(built: SimpleNamespace) -> None:
    out2 = built.root / "_site-second"
    build_site(
        catalog_path=built.root / "catalog.json",
        changes_dir=built.root / "changes",
        out_dir=out2,
    )
    first = {p.relative_to(built.out).as_posix(): p for p in built.out.rglob("*") if p.is_file()}
    second = {p.relative_to(out2).as_posix(): p for p in out2.rglob("*") if p.is_file()}
    assert set(first) == set(second)
    for rel in first:
        assert first[rel].read_bytes() == second[rel].read_bytes(), rel


# ---------------------------------------------------------------------- CLI


def test_cli_builds_and_reports(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    write_inputs(tmp_path, make_records())
    code = site.main(
        [
            "--root",
            str(tmp_path),
            "--changes",
            str(tmp_path / "changes"),
            "--catalog",
            str(tmp_path / "catalog.json"),
            "--out",
            str(tmp_path / "_site"),
        ]
    )
    assert code == 0
    assert "published=5 suppressed=1" in capsys.readouterr().out
    assert (tmp_path / "_site" / "index.html").is_file()


def test_invalid_record_fails_the_whole_build(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """All-or-nothing: one bad record → exit 2 and NO output at all."""
    records = make_records()
    write_inputs(tmp_path, records)
    bad = dict(records["negation"])
    bad["id"] = "example-privacy-zzzzzzz"  # id does not match its commit
    path = tmp_path / "changes" / f"{bad['id']}.json"
    path.write_text(
        json.dumps(bad, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    out = tmp_path / "_site"
    code = site.main(
        [
            "--changes",
            str(tmp_path / "changes"),
            "--catalog",
            str(tmp_path / "catalog.json"),
            "--out",
            str(out),
        ]
    )
    assert code == 2
    assert "aborted" in capsys.readouterr().err
    assert not out.exists(), "a failed build must not publish a partial site"


@pytest.mark.parametrize(
    "entry",
    [
        dict(CATALOG[0], slug="../x"),
        dict(CATALOG[0], policy_urls={"privacy": "javascript:alert(1)"}),
    ],
)
def test_a_catalog_that_could_escape_fails_the_build(
    tmp_path: Path, capsys: pytest.CaptureFixture, entry: dict
) -> None:
    """A slug is a path component and a URL an href: refused, nothing written."""
    (tmp_path / "catalog.json").write_text(json.dumps([entry]), encoding="utf-8")
    out = tmp_path / "_site"
    code = site.main(["--root", str(tmp_path), "--out", str(out)])
    assert code == 2
    assert "site build aborted: catalog[0]" in capsys.readouterr().err
    assert not out.exists()


def test_filename_id_mismatch_fails_the_build(tmp_path: Path) -> None:
    records = make_records()
    write_inputs(tmp_path, records)
    renamed = tmp_path / "changes" / "not-the-record-id.json"
    (tmp_path / "changes" / f"{records['negation']['id']}.json").rename(renamed)
    with pytest.raises(schema.SchemaError, match="filename"):
        build_site(
            catalog_path=tmp_path / "catalog.json",
            changes_dir=tmp_path / "changes",
            out_dir=tmp_path / "_site",
        )


def test_a_rendering_failure_leaves_the_previous_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All-or-nothing covers rendering too: the build happens in a sibling
    temp dir and only a finished build replaces the old site."""
    write_inputs(tmp_path, make_records())
    out = tmp_path / "_site"
    inputs = {"catalog_path": tmp_path / "catalog.json", "changes_dir": tmp_path / "changes"}
    build_site(**inputs, out_dir=out)
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

    def boom(*args: object):
        raise RuntimeError("a template bug")

    monkeypatch.setattr(site, "_change_view", boom)
    with pytest.raises(RuntimeError):
        build_site(**inputs, out_dir=out)
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
    assert not (tmp_path / "._site.tmp").exists(), "no half-built tree is left behind"


def test_an_output_dir_holding_the_inputs_is_refused(tmp_path: Path) -> None:
    """`--out .` would delete the working tree on the swap."""
    write_inputs(tmp_path, make_records())
    code = site.main(["--root", str(tmp_path), "--out", str(tmp_path)])
    assert code == 2
    assert (tmp_path / "catalog.json").is_file() and (tmp_path / "changes").is_dir()


def test_missing_changes_dir_builds_an_empty_site(tmp_path: Path) -> None:
    (tmp_path / "catalog.json").write_text(
        json.dumps(CATALOG), encoding="utf-8", newline="\n"
    )
    report = build_site(
        catalog_path=tmp_path / "catalog.json",
        changes_dir=tmp_path / "changes",
        out_dir=tmp_path / "_site",
    )
    assert report.published == 0
    html = (tmp_path / "_site" / "index.html").read_text(encoding="utf-8")
    assert "Nothing has changed since" in html


