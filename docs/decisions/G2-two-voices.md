# G2: two voices

**Date:** 2026-12-24. Replaces direction D, "register" (#37). The owner asked
for a clean, crisp, professional interface in the company of T3 Code, Vercel
and Shopify, with company logos and a different information hierarchy, for
people who will never read a policy themselves.

## The idea

Every page holds two kinds of text, and a reader should never confuse them.

| | Ours | Theirs |
|---|---|---|
| What | the plain-English explanation, and the interface | the policy's exact words |
| Typeface | Public Sans | Literata |
| Place on a change page | left | right |

One colour joins them: highlighter yellow marks the exact words a point quotes.
It is also the mark in the wordmark. Everything else is neutral, apart from the
red and green of the diff.

Public Sans was drawn for the US government's web design system, which exists to
make public information readable. Literata was already here, and a serif is how
a contract looks.

## What follows from it

- **Say what changed, not that something changed.** A list row leads with the
  first point of the summary. Without a summary it shows a short redline of the
  policy's own words. "PayPal changed its Privacy Policy" was the headline of
  37 rows and told nobody anything.
- **Find your company first.** Icons sit beside every name, and the full list of
  companies is on the home page. Icons are each company's own, stored here, so
  no page asks another site for an image.
- **The home page shows each document once,** at its newest change. One policy
  that changes every other day no longer pushes the rest off the page.
- **Show the product with a real change.** The home page's example is a real
  record (`EXAMPLE` in `inplain/site.py`), chosen by hand.
- **Commits, sizes and percentages go last,** under "About this record". They
  prove the record. They aren't what a reader came for.
- **Motion happens once.** The highlighter sweeps across the example when the
  home page opens. Everything else is a 120ms response to a hover or a press,
  and reduced motion turns it all off.

## What didn't change

The floor in SPEC §9: no script, colour never the only cue, visible focus,
AA contrast measured in both themes, values only in `tokens.css`, a print
stylesheet, reduced motion.

## Words

Write for someone who has never seen the site. Use "point" for a Claim,
"passage" for a Hunk, and "RSS feed" for the Atom feeds. Write dates as December
23, 2026, or Dec 23, 2026 in lists. No slogans, no em dashes, no labels that
repeat what is already visible.
