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
    assert '<span class="logo logo-sm" aria-hidden="true">E</span>' in built.pages["index.html"]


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


def hunk(removed: list[str], added: list[str]) -> dict:
    return {"id": "h1", "removed": removed, "added": added}


def cut(removed: list[str], added: list[str], *quotes: tuple[str, str]) -> tuple[str, str]:
    """The Before and the Now a reader sees."""
    view = site.passage(hunk(removed, added), quotes)
    return str(view["before"] or ""), str(view["now"] or "")


def letters(html: str) -> str:
    """What a reader sees, letters only."""
    return plain(htmllib.unescape(re.sub(r"<[^>]+>", "", str(html or ""))))


def plain(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


BRIEF = {
    "headline": "Example may share your data for marketing",
    "overview": "It used to promise it wouldn't.",
    "important": True,
    "points": [{"line": "Your data can go to other companies", "new": True}],
    "model": "test",
    "generated_at": "2026-05-01T09:00:00Z",
}


def briefed(**brief: object) -> dict:
    record = record_from_golden("constructed-negation-sell-to-share", sha("a"), "2026-05-01T09:00:00Z")
    lines = [{"line": f"Point {n}", "new": True} for n, _ in enumerate(record["summary"]["bullets"])]
    record["summary"]["brief"] = {**BRIEF, "points": lines, **brief}
    return record


def test_a_change_page_leads_with_the_brief_and_keeps_the_wording_closed(tmp_path: Path) -> None:
    record = briefed()
    record["summary"]["bullets"] *= 2
    record["summary"]["brief"]["points"] *= 2
    html = build_one(tmp_path, record)
    assert "<h1>Example may share your data for marketing</h1>" in html
    assert '<p class="overview">It used to promise it wouldn&#39;t.</p>' in html
    assert re.findall(r'<details class="point"[^>]*>\n<summary>(.*?)</summary>', html)[:1] == ["Point 0"]
    assert " open>" not in html
    assert "<li>Summarized by AI</li>" in html
    assert '<a href="https://example.test/privacy" rel="external">Full policy</a>' in html
    assert f'{site.REPO_URL}/compare/{sha("f")}...{sha("a")}' in html
    assert '<meta property="og:title" content="Example may share your data for marketing">' in html


def test_what_the_policy_already_said_waits_with_the_smaller_edits(tmp_path: Path) -> None:
    record = briefed()
    record["summary"]["bullets"] *= 2
    record["summary"]["brief"]["points"] = [
        {"line": "Still says it may share data", "new": False},
        {"line": "May now sell your data", "new": True},
    ]
    html = build_one(tmp_path, record)
    assert html.index("May now sell your data") < html.index("other edit") < html.index("Still says it")
    # The unchecked Claim, which calls both new, isn't shown.
    assert record["summary"]["bullets"][0]["text"][:40] not in html[html.index("<article") :]


def test_a_change_that_says_nothing_new_is_only_on_the_companys_page(tmp_path: Path) -> None:
    record = briefed(headline="Example's policy says the same as before", important=False)
    for point in record["summary"]["brief"]["points"]:
        point["new"] = False
    build_one(tmp_path, record)
    pages = {name: (tmp_path / "_site" / name / "index.html").read_text(encoding="utf-8")
             for name in ("", "changes", "companies/example")}
    link = f'/changes/{record["id"]}/'
    assert [name for name, html in pages.items() if link in html] == ["companies/example"]


def test_a_lone_point_is_already_open(tmp_path: Path) -> None:
    record = record_from_golden("constructed-effective-date-only", sha("a"), "2026-05-01T09:00:00Z")
    assert len(record["summary"]["bullets"]) == 1
    assert '<details class="point" id="claim-1" open>' in build_one(tmp_path, record)


def test_lists_carry_the_headline_and_never_the_policys_words(tmp_path: Path) -> None:
    build_one(tmp_path, briefed())
    for page in ("index.html", "changes/index.html", "companies/example/index.html"):
        html = (tmp_path / "_site" / page).read_text(encoding="utf-8")
        assert ">Example may share your data for marketing</a></h3>" in html, page
        assert "<p>It used to promise it wouldn&#39;t.</p>" in html, page
        assert "We do not sell your personal information" not in html, page
        assert "<mark" not in html, page


def test_home_shows_only_what_matters_to_a_user(tmp_path: Path) -> None:
    big, small = briefed(), briefed(headline="Example moved its office", important=False)
    small.update(id=schema.record_id("example", "tos", sha("b")), doc="tos", commit=sha("b"))
    (tmp_path / "changes").mkdir()
    (tmp_path / "catalog.json").write_text(json.dumps(CATALOG), encoding="utf-8")
    for record in (big, small):
        schema.dump_record(record, tmp_path / "changes" / f"{record['id']}.json")
    build_site(catalog_path=tmp_path / "catalog.json", changes_dir=tmp_path / "changes",
               out_dir=tmp_path / "_site")
    home, everything = ((tmp_path / "_site" / p).read_text(encoding="utf-8")
                        for p in ("index.html", "changes/index.html"))
    assert "Example may share" in home and "moved its office" not in home
    assert "Example may share" in everything and "moved its office" in everything


def test_home_tells_each_story_once() -> None:
    def row(headline: str, company: str = "example", important: bool = True) -> dict:
        return {"company": company, "headline": headline, "important": important, "minor": False}

    terms = row("Example may train AI on your calls if you opt in")
    policy = row("Example may train AI on your calls with opt-in")
    ads = row("Example may use your mail for ads")
    other = row("Example may train AI on your calls if you opt in", company="other")
    office = row("Example moved its office", important=False)
    assert site._worth_surfacing([terms, policy, ads, other, office]) == [terms, ads, other]


def test_a_change_that_was_put_back_is_not_news() -> None:
    def made(record_id: str, removed: str, added: str, doc: str = "privacy") -> dict:
        return {"id": record_id, "company": "example", "doc": doc, "hunks": [hunk([removed], [added])]}

    there, back = made("a", "We share.", "We sell."), made("b", "We sell.", "We share.")
    other = made("c", "We sell.", "We share.", doc="tos")
    assert site.undone([there, back, other]) == {"a", "b"}


def test_a_page_without_a_summary_does_not_claim_one(built: SimpleNamespace) -> None:
    html = change_page(built, "injection")
    assert "Summarized by AI" not in html and "<h1>Wording changed in " in html
    assert 'class="passage"' in html


def test_every_point_opens_to_the_words_it_quotes(built: SimpleNamespace) -> None:
    """The proof is one tap away, under its point, on the right Side."""
    seen = 0
    for record in built.records.values():
        for number, bullet in enumerate((record.get("summary") or {}).get("bullets", []), start=1):
            html = built.pages[f"changes/{record['id']}/index.html"]
            start = html.index(f'id="claim-{number}"')
            end = html.find('<details class="point"', start)
            block = re.sub(r"<summary><span class=\"shut\">Show more.*?</details>", "", html[start:end], flags=re.S)
            for citation in bullet["citations"]:
                label = "before" if citation["side"] == "removed" else "now"
                shown = "".join(re.findall(rf'<div class="{label}">.*?</dd>', block, flags=re.S))
                assert letters(citation["quote"]) in letters(shown), (record["id"], number)
                seen += 1
    assert seen > 5


def test_a_point_opens_the_paragraph_it_quotes_not_the_whole_policy() -> None:
    """A Hunk can be a whole policy, and then a quote sat in a wall of text."""
    other = [f"Section {n} covers something else entirely, item {n}." for n in range(300)]
    old = "Face data is deleted after the check and in any event no later than 2 years after collection."
    new = "Face data is deleted after the check or in any event in accordance with applicable law."
    view = site.passage(
        hunk([*other, old], [new, *(line.upper() + " Rewritten." for line in other)]),
        [("removed", "no later than 2 years after collection")],
    )
    whole = view["full"] or view
    assert letters(whole["before"]) == plain(old) and letters(whole["now"]) == plain(new)


def test_a_table_row_is_matched_whole() -> None:
    """Split into cells, "Yes" or a legal basis matched another row's."""
    old = ["| To run the site | For our legitimate interests to grow our business |",
           "| To send you marketing about our products and offers | With your consent |"]
    new = ["| To run the site | For our legitimate interests to grow our business and brand |",
           "| To send you marketing about our products and offers | For our legitimate interests to grow our business |"]
    before, now = cut(old, new, ("removed", "products and offers | With your consent"),
                      ("added", "products and offers | For our legitimate interests to grow our business"))
    assert "To run the site" not in before + now and "legitimate" not in before
    assert "offers · <mark>With your consent</mark>" in before


def test_a_paragraph_as_long_as_a_page_is_cut_to_the_sentences_quoted() -> None:
    filler = [f"Rule {n} of the arbitration agreement covers matter {n} in detail." for n in range(60)]
    old = " ".join([*filler, "Arbitration is run by the AAA.", *filler])
    new = " ".join([*filler, "Arbitration is run by JAMS.", *filler])
    view = site.passage(hunk([old], [new]), [("removed", "run by the AAA"), ("added", "run by JAMS")])
    shown = str((view["full"] or view)["now"])
    assert "run by <mark>JAMS</mark>" in shown and len(shown) < 1000
    # A sentence put into it replaced nothing, so there is no Before.
    view = site.passage(hunk([" ".join(filler * 2)], [new]), [("added", "Arbitration is run by JAMS.")])
    assert view["before"] is None and "<mark>Arbitration is run by JAMS.</mark>" in view["now"]


def test_text_that_only_moved_is_not_an_edit() -> None:
    moved = "Australia has its own rules on how personal information is used here."
    hunks = [{"id": "h1", "removed": [f"8. {moved}"], "added": []},
             {"id": "h2", "removed": [], "added": [f"9. {moved}"]},
             {"id": "h3", "removed": [], "added": ["We may now sell your personal information to anyone."]}]
    assert [h["id"] for h in site._unexplained(hunks, set())] == ["h3"]


def test_a_sentence_added_after_a_full_stop_keeps_its_space() -> None:
    _, now = cut(["We keep your data."], ["We keep your data. We sell it too."], ("added", "We sell it too."))
    assert "data. <mark>We sell it too.</mark>" in now


def test_the_middle_of_a_sentence_is_never_cut_out() -> None:
    middle = "if we decide that it breaks these terms, our guidelines, any other policy or any law that applies, or that it"
    old = [f"We may delete your content {middle} harms other people."]
    new = [f"We may delete your content for any reason, {middle} harms other people or us."]
    _, now = cut(old, new, ("added", "for any reason,"), ("added", "harms other people or us"))
    assert "…" not in now and middle in now


def test_the_note_a_page_adds_to_a_link_is_left_out() -> None:
    _, now = cut([], ["See our Notice(opens in a new tab or window)."], ("added", "See our Notice(opens in a new tab or window)"))
    assert now == "See our Notice."


def test_the_point_behind_the_headline_opens_the_page() -> None:
    record = record_from_golden("constructed-negation-sell-to-share", "a" * 40, "2026-05-01")
    said = record["summary"]["bullets"][0]
    dated = {**said, "text": "New date.", "citations": [{"hunk": "h9", "side": "added", "quote": "May 2, 2026"}]}
    record["hunks"].append({**record["hunks"][0], "id": "h9", "removed": ["Opt out by May 1, 2026."],
                            "added": ["Opt out by May 2, 2026."]})
    record["summary"]["bullets"] = [said, dated, said]
    record["summary"]["brief"] = {
        "headline": "Example can now share your data", "overview": "", "important": True,
        "points": [{"line": "Example says who its partners are", "new": True},
                   {"line": "You have until May 2, 2026 to opt out", "new": True},
                   {"line": "Example can share your data with anyone", "new": True}],
    }
    view = site._change_view(record, "2026")
    assert [point["id"] for point in view["points"]] == ["claim-3", "claim-1", "claim-2"]
    assert not view["rest"]  # a deadline is only a date, and still news


def test_an_edit_is_shown_once_and_a_new_section_number_is_not_one() -> None:
    record = record_from_golden("constructed-negation-sell-to-share", "a" * 40, "2026-05-01")
    said = "The Services are owned and operated by us"
    edit = {"removed": [], "added": [f"{said}."]}
    renumbered = {"removed": ["15. Additional Terms"], "added": ["16 Additional Terms"]}
    record["hunks"] += [{**record["hunks"][0], "id": name, **change}
                        for name, change in (("h7", edit), ("h8", edit), ("h9", renumbered))]
    assert [p["title"] for p in site._change_view(record, "2026")["rest"]] == [said]


def test_a_quote_is_looked_up_on_its_own_side() -> None:
    old = ["Legitimate interests", "Consent"]
    new = ["To train our models on your mail. " + "Filler text follows here. " * 20 + "Legitimate interests",
           "To send you offers. Consent"]
    _, now = cut(old, new, ("added", "To train our models"), ("removed", "Legitimate interests"))
    assert "To train our models" in now


def test_an_edit_nothing_quotes_is_in_the_page_in_full(built: SimpleNamespace) -> None:
    for record in schema.published(schema.load_records(built.root / "changes")):
        page = built.pages[f"changes/{record['id']}/index.html"]
        bullets = (record.get("summary") or {}).get("bullets", [])
        quoted = {citation["hunk"] for bullet in bullets for citation in bullet["citations"]}
        for h in record["hunks"]:
            if h["id"] in quoted or (bullets and site._slight(h)):
                continue  # a title or a date alone says nothing beside the points
            view = site.passage(h)
            whole = view["full"] or view
            for side, label in (("removed", "before"), ("added", "now")):
                if whole[label] is not None:
                    assert letters(whole[label]) == plain("".join(h[side])), (record["id"], h["id"])
                    assert str(whole[label]) in page, (record["id"], h["id"])


def test_a_date_bump_never_leads(tmp_path: Path) -> None:
    record = record_from_golden("constructed-negation-sell-to-share", sha("a"), "2026-05-01T09:00:00Z")
    date = {**record["hunks"][0], "id": "h2", "context_before": [], "context_after": [],
            "removed": ["Last updated: May 1, 2025"], "added": ["Last updated: June 2, 2026"]}
    record["hunks"].append(date)
    cite = {"hunk": "h2", "side": "added", "quote": "Last updated: June 2, 2026"}
    record["summary"]["bullets"].insert(0, {"text": "The date moved.", "citations": [cite]})
    html = build_one(tmp_path, record)
    assert html.index('id="claim-2"') < html.index('id="claim-1"')
    assert "<h1>The date moved" not in html


def test_before_and_now_are_cut_to_the_change() -> None:
    around = "We keep records for as long as the law asks us to, and no longer than that. " * 3
    before, now = cut([around + "Kept for twelve months. " + around], [around + "Kept for two years. " + around])
    assert "<mark>twelve months</mark>" in before and "<mark>two years</mark>" in now
    assert now.startswith("… ") and now.endswith(" …") and len(now) < 200


def test_a_wholly_new_passage_has_no_before_and_nothing_to_mark() -> None:
    before, now = cut([], ["We may now read your mail."])
    assert before == "" and now == "We may now read your mail."


def test_a_long_rewrite_still_pairs_the_lines_it_kept() -> None:
    kept = "We may ask for your name, address and phone number when you visit our offices."
    old = ["Overview of an old section that is gone for good. " * 9, kept]
    new = ["A new section that has nothing to do with it. " * 9, kept.replace("phone number", "email")]
    before, now = cut(old, new)
    assert "<mark>phone number</mark>" in before and "<mark>email</mark>" in now


def test_text_that_only_moved_does_not_lead() -> None:
    moved = "If you have questions about these terms, please write to our support team. " * 2
    gone, back = hunk([moved], []), hunk([], [moved])
    news = hunk([], ["We now sell your address to our partners."])
    assert site.ranked([gone, back, news])[0] is news


def test_edits_a_few_words_apart_read_as_one_phrase() -> None:
    before, now = cut(["2.11 Proton Scribe: Proton Scribe is a feature that helps you write."],
                      ["2.11 Scribe writing assistant: Scribe writing assistant is a feature that helps you write."])
    assert "<mark>Proton Scribe: Proton Scribe</mark>" in before
    assert "<mark>Scribe writing assistant: Scribe writing assistant</mark>" in now


def test_punctuation_is_quiet_beside_a_real_edit() -> None:
    before, now = cut(["We share data. Always, with care"], ["We sell data. always with care"])
    assert re.findall(r"<mark>(.*?)</mark>", before + now) == ["share", "sell"]


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("Deletion takes longer. The rest is unchanged.", "Deletion takes longer"),
        ("The U.S. state table is filled in. More.", "The U.S. state table is filled in"),
        ("1. DATA SECURITY AND ACCESS", "1. DATA SECURITY AND ACCESS"),
        ("word " * 80, ("word " * 22).strip() + " …"),
    ],
)
def test_text_without_a_brief_gives_its_first_sentence(text: str, line: str) -> None:
    assert site._first_sentence(text) == line


@pytest.mark.parametrize(
    ("removed", "added", "minor"),
    [
        ("Effective May 1, 2025", "Effective 2 June 2026", True),
        ("Last updated 2025-05-01.", "Last updated 2026-06-02.", True),
        ("Updated July 7, 2026 Privacy Policy", "", True),
        ("We share data.", "We share data", True),
        ("We do not sell data", "We do sell data", False),
        ("Kept 12 months", "Kept 24 months", False),
        ("", "These terms change on May 1, 2027", False),
    ],
)
def test_minor_is_a_date_or_punctuation(removed: str, added: str, minor: bool) -> None:
    assert site.is_minor(hunk([s for s in [removed] if s], [s for s in [added] if s])) is minor


def test_a_passage_past_the_token_cap_is_not_compared() -> None:
    words = " ".join(["word"] * (site.WORD_MARK_MAX_TOKENS // 2 + 1))
    assert site._align(words, words + " more", site._TOKEN) is None


def test_table_pipes_and_list_marks_are_not_shown() -> None:
    assert site._clean(["| Name | | Email |", "|---|---|", "- One  item", "## Heading"]) == [
        "Name", "Email", "One item", "Heading",
    ]


# -------------------------------------------------------------------- lists


def test_changes_index_lists_every_real_change_by_month(built: SimpleNamespace) -> None:
    html = built.pages["changes/index.html"]
    for key in ("negation", "wholesale", "injection", "script"):
        assert html.count(f"/changes/{built.records[key]['id']}/") == 1
    # A date on its own is on the Company's page, not among the news.
    assert built.records["effdate"]["id"] not in html
    assert built.records["effdate"]["id"] in built.pages["companies/example/index.html"]
    assert re.findall(r"<h2>(.*?)</h2>", html) == ["August 2026", "July 2026", "May 2026"]
    assert html.count('<details class="month" open>') == 3  # few enough to read at once
    rows = [{"date": f"2026-{month:02}-0{day}"} for month in (3, 2, 1) for day in range(9, 2, -1)]
    assert [month["open"] for month in site._by_month(rows)] == [True, True, False]


def test_before_any_brief_home_shows_the_newest_real_changes(built: SimpleNamespace) -> None:
    html = built.pages["index.html"]
    ids = re.findall(r'<h3><a href="/changes/([^"]+)/">', html)
    assert ids == [built.records[k]["id"] for k in ("script", "injection", "wholesale", "negation")]
    assert '<a href="/changes/">All 4 changes</a>' in html
    assert '<time datetime="2026-08-05">Aug 5</time>' in html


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
    listed = built.pages["changes/index.html"]
    for slug, name, count in (("example", "Example", 3), ("other", "Other Co", 1)):
        row = counts[counts.index(f'href="/companies/{slug}/">{name}</a>') :]
        assert f'<td class="num">{count}</td>' in row[: row.index("</tr>")]
        assert listed.count(f'href="/changes/{slug}-') == count  # one number everywhere
    assert html.index("Smaller edits") < html.index(built.records["effdate"]["id"])  # a new date only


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
    assert "We do not sell your" in re.sub(r"</?mark>", "", change_page(built, "negation"))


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


def test_a_quote_the_policy_does_not_contain_fails_the_whole_build(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """A hand edit skips the summarizer's gate, so the build applies it too."""
    records = make_records()
    record = next(r for r in records.values() if r.get("summary"))
    record["summary"]["bullets"][0]["citations"][0]["quote"] = "words nobody published"
    write_inputs(tmp_path, records)
    assert site.main(["--root", str(tmp_path)]) == 2
    assert record["id"] in capsys.readouterr().err
    assert not (tmp_path / "_site").exists()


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


