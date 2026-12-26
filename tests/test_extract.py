"""The copy of a policy changes when the policy does, not when its markup does."""

from __future__ import annotations

import pytest

from inplain.crawl import extract_text

URL = "https://example.com/privacy"
FILLER = "".join(
    f"<p>Rule {n}: we keep your account data for as long as you use the service.</p>"
    for n in range(30)
)
SHARING = (
    "We share your personal information with payment processors, advertisers and"
    " analytics companies, and we may sell it if you do not opt out."
)
MENU = "".join(f'<li><a href="/{n}">Product number {n}</a></li>' for n in range(8))


def text(body: str) -> str:
    return extract_text(f"<html><body>{body}</body></html>".encode(), URL) or ""


def lines(body: str) -> list[str]:
    return [line.strip() for line in text(body).splitlines() if line.strip()]


@pytest.mark.parametrize(
    "section",
    [
        f'<section id="how-we-share-personal-information"><p>{SHARING}</p></section>',
        f'<div class="copy-block--icon-small"><p>{SHARING}</p></div>',
        f'<div style="overflow:hidden"><p>{SHARING}</p></div>',
        f'<div class="expand" aria-hidden="true"><p>{SHARING}</p></div>',
        f"<div>{SHARING}</div>",
        f"<div><span>{SHARING}</span></div>",
    ],
)
def test_new_markup_around_the_same_words_changes_nothing(section: str):
    plain = f"<main>{FILLER}<p>{SHARING}</p>{FILLER}</main>"
    assert SHARING in text(plain)
    assert lines(f"<main>{FILLER}{section}{FILLER}</main>") == lines(plain)


def test_a_label_on_one_part_does_not_hide_the_rest():
    part = f'<div itemprop="articleBody">{FILLER}</div>'
    assert lines(f"<main><p>{SHARING}</p>{part}</main>") == lines(f"<main><p>{SHARING}</p>{FILLER}</main>")


def test_a_policy_inside_a_template_is_read():
    page = f"<div><template><main><p>{SHARING}</p>{FILLER}</main></template></div>"
    assert lines(page) == lines(f"<main><p>{SHARING}</p>{FILLER}</main>")


def test_menus_and_share_bars_stay_out():
    furniture = f'<ul class="menu">{MENU}</ul><div class="share-bar"><a href="/x">Post</a> it</div>'
    assert lines(f"{furniture}<main>{furniture}{FILLER}</main>") == lines(f"<main>{FILLER}</main>")


@pytest.mark.parametrize(
    "dated",
    [
        '<div class="hero-banner"><h2>Updated July 7, 2026</h2></div>',
        "<p>Last updated: <time>July 7, 2026</time></p>",
        '<div>Effective July 7, 2026 | <a href="/old">Archived versions</a></div>',
    ],
)
def test_the_line_that_dates_the_policy_is_kept(dated: str):
    assert "July 7, 2026" in text(f"<main>{dated}{FILLER}</main>")


def test_a_list_in_a_table_cell_keeps_every_item_apart():
    table = (
        "<table><tr><th>Data</th><th>Why</th></tr><tr><td>Address</td>"
        "<td>We use it:<ul><li>to bill you</li><li>to prevent fraud</li></ul></td></tr></table>"
    )
    assert "We use it: to bill you; to prevent fraud" in text(f"<main>{FILLER}{table}</main>")


def test_a_sentence_that_is_mostly_a_link_is_kept_and_headings_survive_without_main():
    pointer = '<p>See <a href="#x">examples of information we collect</a>.</p>'
    body = f"<div><div><h2>Your choices</h2>{pointer}{FILLER}</div></div>"
    assert "Your choices" in lines(body)
    assert "See examples of information we collect." in lines(body)
