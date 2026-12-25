# G1 — Word-level marks are computed at build time, never stored

**Decided:** 2026-09-27, by the lead under the owner's delegation
([#38](https://github.com/amanthanvi/inplain.ai/issues/38)). Reverses the
owner's decision of 2026-08-19 to leave the marks out
([#28](https://github.com/amanthanvi/inplain.ai/issues/28)).

1. `inplain/site.py` marks the changed words inside a replaced passage when it
   builds the page.
2. The marks are never stored: `word_spans` stays `null` at `schema_version` 1,
   and published records are immutable.
3. **Citations always quote the plain line text**, never marked-up text, and
   validate against whole lines on their Side.

## Normative change-record schema (v1)

This is the contract T2 produces, T3 extends, and T4/T5 consume.
`inplain/schema.py` is the executable form; this document is the rationale.

```jsonc
// changes/<id>.json
{
  "schema_version": 1,
  // Stable once published (T5 depends on this). Derived from the immutable
  // document commit: "<company>-<doc>-<shortsha7>".
  "id": "google-privacy-a1b2c3d",
  "company": "google",              // catalog slug
  "company_name": "Google",
  "doc": "privacy",                 // key within catalog policy_urls
  "source_url": "https://…",
  "commit": "<full sha of the document commit>",
  "parent_commit": "<full sha of that commit's git parent, whose tree holds the previous Snapshot>",
  "detected_at": "2026-08-19T00:00:00Z",
  "materiality": {
    "material": true,               // false ⇒ suppressed, never published
    "reason": "added_prose_exceeds_sentence_threshold",  // ALWAYS recorded
    "added_chars": 1234,            // absolute changed content — the gate
    "removed_chars": 56,
    "similarity_badge": 0.98,       // display only, never a gate
    "effective_date_change": null   // or {"from": "…", "to": "…"}; one side may be null (date added or removed outright)
  },
  "hunks": [
    {
      "id": "h1",                   // stable within the record; anchor target
      "old_start": 120,             // 1-based line numbers in each version
      "new_start": 121,
      "context_before": ["…"],      // up to 3 lines
      "removed": ["…"],             // strictly separate from added — T3's
      "added": ["…"],               //   side-aware validation depends on it
      "context_after": ["…"],
      // RESERVED for word-level marks; always null in v1. When populated:
      // {"removed": [[lineIndex, [[start, end], …]], …],
      //  "added":   [[lineIndex, [[start, end], …]], …]}
      // where [start, end) are character offsets into the plain line text.
      "word_spans": null
    }
  ],
  // Added by T3; absent until then. Every citation validates against the
  // named side of the named hunk, exact or whitespace/case-tolerant only.
  "summary": {
    "model": "…",
    "generated_at": "…",
    "coverage": {"covered_hunks": 18, "total_hunks": 18},  // partial coverage is recorded
    "bullets": [
      {
        "text": "…",
        "citations": [{"hunk": "h1", "side": "added", "quote": "…"}]
      }
    ]
  }
}
```

Compatibility rules:

- Consumers MUST treat `word_spans: null` and a missing `summary` as normal.
- `summary_attempts` (optional, a positive integer) is written by T3 on an
  unsummarised record each time the model replied but no summary was
  written, and removed when a summary is written. Consumers ignore it.
- `schema_version` bumps only on a breaking change to existing fields.
