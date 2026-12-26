"""The part of a page trafilatura should read, with nothing left to guess.

trafilatura is built for news. It drops elements whose id or class sounds like
page furniture, picks the main text by class name, and skips paragraphs that
aren't in a ``<p>``. Policies break all three: the AWS section on sharing is
``#how-we-share-personal-information``. When a site changed only its markup,
the text that vanished was published as "removed".

:func:`policy_page` makes those choices by looking at the text instead, then
removes every label so trafilatura has nothing left to judge by.
"""

from __future__ import annotations

import trafilatura
from lxml.etree import XPath
from lxml.html import HtmlElement
from trafilatura.xpaths import OVERALL_DISCARD_XPATH

from .detect import is_effective_date_line

# An element named like furniture is dropped only if it has fewer words than
# this outside its links. Menus are links; a section of a policy is prose.
FURNITURE_MAX_WORDS = 20
# <main> or <article> is the policy if it holds this much of the page's prose.
MAIN_SHARE = 0.8

_UNLINKED = XPath(
    "descendant-or-self::text()[not(ancestor::a or ancestor::script or ancestor::style"
    " or ancestor::noscript or ancestor::svg"
    " or ancestor::nav or ancestor::footer)]"
)
_KEPT_ATTRIBUTES = frozenset({"href", "colspan", "rowspan"})
_INLINE = frozenset(
    "a abbr b bdi bdo br cite code del dfn em font i ins kbd mark q s samp small"
    " span strong sub sup time tt u var wbr".split()
)


def _prose(element: HtmlElement) -> str:
    return " ".join(_UNLINKED(element))


def _is_furniture(element: HtmlElement) -> bool:
    words = _prose(element).split()
    return len(words) < FURNITURE_MAX_WORDS and not is_effective_date_line(" ".join(words))


def _is_inline(node: HtmlElement) -> bool:
    if not isinstance(node.tag, str):  # a comment
        return True
    return node.tag in _INLINE and all(map(_is_inline, node))


def _wrap_loose_text(box: HtmlElement) -> None:
    """Put each run of text sitting straight in ``box`` into its own <p>."""
    runs: list[tuple[HtmlElement | None, list[HtmlElement]]] = [(None, [])]
    for child in box:
        if _is_inline(child):
            runs[-1][1].append(child)
        else:
            runs.append((child, []))
    for before, inline in runs:
        if before is None and box.tag == "li":
            continue  # a list item's own text is already read
        text = (box.text if before is None else before.tail) or ""
        prose = text + "".join(_prose(node) + (node.tail or "") for node in inline)
        if not any(map(str.isalnum, prose)):
            continue  # nothing, or only links
        paragraph = box.makeelement("p", {})
        paragraph.text = text
        if before is None:
            box.text = None
            box.insert(0, paragraph)
        else:
            before.tail = None
            before.addnext(paragraph)
        paragraph.extend(inline)


def _separate_cell_lines(cell: HtmlElement) -> None:
    """End each line of a table cell with ";" unless it has its own ending.

    A cell is copied as one line of text, so without this the items of a list
    in it read as one run-on sentence.
    """
    lines = [
        line
        for line in cell.iter("li", "p")
        if not line.xpath(".//li | .//p") and line.text_content().strip()
    ]
    for line in lines[:-1]:
        last = line.xpath(".//text()[normalize-space()]")[-1]
        if last.rstrip()[-1].isalnum():
            owner = last.getparent()
            setattr(owner, "tail" if last.is_tail else "text", last.rstrip() + ";")


def policy_page(payload: bytes) -> HtmlElement | None:
    page = trafilatura.load_html(payload)
    if page is None or page.find("body") is None:
        return page
    for rule in OVERALL_DISCARD_XPATH:
        for element in rule(page.find("body")):
            if _is_furniture(element):
                element.drop_tree()

    main = page.find("body")
    enough = MAIN_SHARE * len(_prose(main).split())
    for candidate in main.xpath(".//main | .//*[@role='main'] | .//article"):
        if len(_prose(candidate).split()) >= enough:
            main = candidate
            break

    for element in page.iter("*"):
        for name in set(element.attrib) - _KEPT_ATTRIBUTES:
            del element.attrib[name]
        if element.tag == "time":  # trafilatura deletes these, dates and all
            element.tag = "span"
    main.tag = "article"  # the one tag trafilatura takes as the main text
    for cell in main.iter("td", "th"):
        _separate_cell_lines(cell)
    for box in list(main.iter("div", "li", "article")):
        _wrap_loose_text(box)
    # A block is judged by how much of it is links. A sentence is not a menu.
    for block in main.iter("p", "li", "td", "th", "dd"):
        if any(map(str.isalnum, _prose(block))):
            for link in block.iter("a"):
                link.tag = "span"
    return page
