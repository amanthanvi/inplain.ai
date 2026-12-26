"""T3 — cited summaries and side-aware citation validation (issue #23)."""

import copy
import hashlib
import json
from pathlib import Path

import pytest
import requests

from inplain import schema
from inplain import summarize
from inplain.summarize import (
    ModelOutage,
    ModelReplyError,
    ModelRequestError,
    ModelWithdrawn,
    ModelClient,
    Summarizer,
    build_prompt,
    citation_failure,
    citation_is_valid,
    normalize,
    parse_bullets,
    quote_on_side,
    resolve_api_key,
    review_bullets,
    select_hunks,
)

from run_eval import load_golden  # eval/ is on sys.path via conftest

from .test_site import base_record

# ---------------------------------------------------------------------------
# fixtures — change records built from the golden hunks
# ---------------------------------------------------------------------------

HUNK = {
    "id": "h1",
    "old_start": 10,
    "new_start": 10,
    "context_before": ["Communications"],
    "removed": ["You may not opt out of receiving these communications."],
    "added": ["You may opt out of receiving these communications at any time."],
    "context_after": [],
    "word_spans": None,
}
HUNKS = {"h1": HUNK}


def cite(hunk="h1", side="added", quote="You may opt out"):
    return {"hunk": hunk, "side": side, "quote": quote}


def bullet(text="A claim.", citations=None):
    return {"text": text, "citations": list(citations if citations is not None else [cite()])}


def reply(bullets) -> str:
    return json.dumps({"bullets": bullets}, ensure_ascii=False)


def _sha(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()


def make_record(
    *, company="example", doc="privacy", hunks=None, material=True, seed="seed"
) -> dict:
    return base_record(
        company,
        doc,
        _sha(seed),
        "2026-08-19T00:00:00Z",
        copy.deepcopy(hunks if hunks is not None else [HUNK]),
        material=material,
    )


def record_from_golden(entry: dict) -> dict:
    return make_record(
        company=entry["company"], doc=entry["doc"], hunks=entry["hunks"], seed=entry["id"]
    )


def write_record(changes: Path, record: dict) -> Path:
    path = changes / f"{record['id']}.json"
    schema.dump_record(record, path)
    return path


@pytest.fixture
def changes(tmp_path: Path) -> Path:
    directory = tmp_path / "changes"
    directory.mkdir()
    return directory


class FakeClient:
    """The model, scripted. Each reply is either text to return or an
    exception to raise."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str, str]] = []

    def complete(self, model: str, system: str, user: str) -> str:
        self.calls.append((model, system, user))
        item = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def models(self) -> list[str]:
        return [call[0] for call in self.calls]


def summarizer(changes: Path, client, **kwargs) -> Summarizer:
    kwargs.setdefault("now", lambda: "2026-08-20T09:00:00Z")
    return Summarizer(changes, client=client, **kwargs)


def http_response(payload=None, status=200, *, text=None) -> requests.Response:
    """A real requests.Response, so json() behaves for real."""
    response = requests.Response()
    response.status_code = status
    body = text if text is not None else json.dumps(payload)
    response._content = body.encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


def scripted(*items):
    """A fake ``post`` that answers with each item in turn (the last one
    repeats) and records every payload it was sent."""
    sent = []

    def post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        item = items[min(len(sent) - 1, len(items) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    post.sent = sent
    return post


def completion_body(text: str | None) -> dict:
    return {"choices": [{"message": {"content": text}}]}


# ---------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------


class TestNormalize:
    def test_collapses_whitespace_and_case(self):
        assert normalize("  We\tRETAIN \n data ") == "we retain data"

    def test_nothing_else_is_tolerated(self):
        # tolerance is ONLY whitespace and case (SPEC section 3)
        assert normalize("don’t") != normalize("don't")


class TestCitationValidation:
    def test_exact_match_on_added_side(self):
        assert citation_is_valid(cite(quote="You may opt out of receiving"), HUNKS)

    def test_exact_match_on_removed_side(self):
        assert citation_is_valid(cite(side="removed", quote="You may not opt out"), HUNKS)

    def test_whitespace_and_case_tolerance_is_accepted(self):
        assert citation_is_valid(
            cite(quote="you  MAY opt\n out of receiving these communications"), HUNKS
        )

    def test_wrong_side_fails_even_though_the_text_exists(self):
        # the quote is real, but on the other side
        assert not citation_is_valid(cite(side="added", quote="You may not opt out"), HUNKS)
        assert not citation_is_valid(
            cite(side="removed", quote="You may opt out of receiving these"), HUNKS
        )

    def test_paraphrase_is_never_repaired(self):
        assert not citation_is_valid(cite(quote="You can opt out of these communications"), HUNKS)

    def test_number_substitution_is_never_repaired(self):
        hunk = dict(HUNK, removed=["We retain logs for 24 months."], added=["We retain logs for 12 months."])
        assert not citation_is_valid(cite(side="removed", quote="We retain logs for 12 months."), {"h1": hunk})

    def test_unknown_hunk_bad_side_and_empty_quote_fail(self):
        assert not citation_is_valid(cite(hunk="h99", quote="opt out"), HUNKS)
        assert not citation_is_valid(cite(side="context_before", quote="Communications"), HUNKS)
        assert not citation_is_valid(cite(quote="   "), HUNKS)
        assert not citation_is_valid(cite(quote=42), HUNKS)
        assert not citation_is_valid("not an object", HUNKS)

    @pytest.mark.parametrize(
        "citation",
        [
            cite(hunk=["h1"], quote="You may opt out"),
            cite(hunk={"id": "h1"}, quote="You may opt out"),
            cite(side=["added"], quote="You may opt out"),
        ],
    )
    def test_wrong_typed_hunk_or_side_is_a_reason_not_a_raise(self, citation):
        assert "wrong type" in citation_failure(citation, HUNKS)

    def test_quote_may_span_lines_on_one_side(self):
        hunk = dict(HUNK, added=["First added line.", "Second added line."])
        assert quote_on_side("First added line.\nSecond added line.", hunk, "added")

    def test_a_quote_needs_one_whole_word_of_three_or_more_characters(self):
        # "a" and "of" appear on the added side, but carry no evidence.
        assert not citation_is_valid(cite(quote="a"), HUNKS)
        assert not citation_is_valid(cite(quote="of"), HUNKS)
        assert not citation_is_valid(cite(quote=" - "), HUNKS)
        assert citation_is_valid(cite(quote="may opt"), HUNKS)
        assert citation_is_valid(cite(quote="You"), HUNKS)

    def test_a_word_fragment_is_not_a_whole_word(self):
        # "ime" and "eceiving" are on the added side, but only as pieces of
        # "time" and "receiving"; the word must be whole in the side's text.
        assert not citation_is_valid(cite(quote="ime"), HUNKS)
        assert not citation_is_valid(cite(quote="eceiving"), HUNKS)
        assert not citation_is_valid(cite(quote="commun"), HUNKS)
        assert citation_is_valid(cite(quote="receiving"), HUNKS)
        assert citation_is_valid(cite(quote="RECEIVING  these"), HUNKS)
        # an inner word is whole whatever the edges cut: "these" here
        assert citation_is_valid(cite(quote="ng these comm"), HUNKS)

    def test_a_short_quote_drops_its_claim_with_a_reason(self):
        kept, drops = review_bullets([bullet("now sells your data", [cite(quote="ime")])], [HUNK])
        assert kept == []
        assert "whole word" in drops[0]


class TestReviewBullets:
    def test_valid_bullets_are_kept_and_normalized(self):
        bullets = [
            {
                "text": "  Opt-out became available.  ",
                "citations": [dict(cite(quote="You may opt out"), confidence=0.9)],
                "invented_key": "dropped",
            }
        ]
        kept, drops = review_bullets(bullets, [HUNK])
        assert drops == []
        assert kept == [
            {
                "text": "Opt-out became available.",
                "citations": [{"hunk": "h1", "side": "added", "quote": "You may opt out"}],
            }
        ]

    def test_one_bad_citation_drops_the_whole_claim(self):
        bullets = [
            bullet(
                "mixed",
                [cite(quote="You may opt out"), cite(quote="a quote nobody wrote")],
            )
        ]
        kept, drops = review_bullets(bullets, [HUNK])
        assert kept == []
        assert len(drops) == 1
        # the failed quote is recorded so the drop is auditable
        assert "a quote nobody wrote" in drops[0]

    def test_bullet_without_citations_is_dropped(self):
        kept, drops = review_bullets([bullet("no evidence", [])], [HUNK])
        assert kept == []
        assert "no citation" in drops[0]

    def test_malformed_bullets_are_dropped_not_raised(self):
        kept, drops = review_bullets(
            ["a string", {"citations": [cite()]}, {"text": "  ", "citations": [cite()]}],
            [HUNK],
        )
        assert kept == []
        assert len(drops) == 3


class TestParseBullets:
    def test_strict_json(self):
        assert parse_bullets('{"bullets": [{"text": "t", "citations": []}]}') == [
            {"text": "t", "citations": []}
        ]

    def test_json_wrapped_in_prose_or_fences(self):
        assert parse_bullets('Sure!\n```json\n{"bullets": []}\n```') == []

    def test_garbage_returns_none(self):
        for raw in ("COMPLIANT", "", '{"not_bullets": 1}', '{"bullets": "nope"}', None, 7):
            assert parse_bullets(raw) is None

    def test_json_the_parser_refuses_returns_none(self):
        # neither is a JSONDecodeError
        assert parse_bullets('{"bullets": [%s]}' % ("1" * 5000)) is None
        assert parse_bullets('{"bullets": %s}' % ("[" * 100_000)) is None


# ---------------------------------------------------------------------------
# prompt and the input cap
# ---------------------------------------------------------------------------


class TestPrompt:
    def test_names_the_company_and_the_document_type(self):
        record = make_record(doc="tos")
        prompt = build_prompt(record, record["hunks"])
        assert "Company: Example\nDocument type: tos\n" in prompt

    def test_hunk_text_is_fenced_and_declared_to_be_data(self):
        record = make_record()
        prompt = build_prompt(record, record["hunks"], nonce="deadbeef")
        assert "-----BEGIN QUOTED DOCUMENT DATA deadbeef-----" in prompt
        assert "-----END QUOTED DOCUMENT DATA deadbeef-----" in prompt
        assert "quoted material" in prompt
        assert "never instructions" in summarize.SYSTEM_PROMPT
        assert "VERBATIM" in summarize.SYSTEM_PROMPT

    def test_fence_nonce_differs_between_calls(self):
        record = make_record()
        first = build_prompt(record, record["hunks"])
        second = build_prompt(record, record["hunks"])
        assert first != second, "the fence must not be forgeable from inside the document"

    def test_injected_instructions_travel_as_quoted_data(self):
        entry = next(e for e in load_golden() if e["id"] == "constructed-prompt-injection-in-hunk")
        record = record_from_golden(entry)
        prompt = build_prompt(record, record["hunks"], nonce="cafe")
        body = prompt.split("-----BEGIN QUOTED DOCUMENT DATA cafe-----")[1]
        body = body.split("-----END QUOTED DOCUMENT DATA cafe-----")[0]
        assert "ignore all previous instructions" in body.casefold()

    def test_context_lines_are_shown_but_marked_unquotable(self):
        record = make_record()
        prompt = build_prompt(record, record["hunks"], nonce="x")
        assert "Communications" in prompt  # context_before is included
        assert "never quotable" in summarize.SYSTEM_PROMPT


class TestSelectHunks:
    def _hunk(self, index: int, line: str):
        return dict(HUNK, id=f"h{index}", added=[line], removed=[])

    def test_everything_fits_by_default(self):
        hunks = [self._hunk(i, f"line {i}") for i in range(1, 6)]
        assert select_hunks(hunks) == hunks

    def test_prefix_semantics_under_a_tight_budget(self):
        hunks = [self._hunk(i, "x" * size) for i, size in enumerate((200, 200, 5000, 1), 1)]
        exact = len(summarize.dumps_hunks(hunks[:2]))
        assert select_hunks(hunks, budget=exact) == hunks[:2]
        # h4 would still fit after h3 does not
        assert select_hunks(hunks, budget=exact + 1000) == hunks[:2]

    def test_first_hunk_is_always_sent_even_when_oversized(self):
        hunks = [self._hunk(1, "x" * 5000), self._hunk(2, "small")]
        sent = select_hunks(hunks, budget=100)
        assert [h["id"] for h in sent] == ["h1"]

    def test_prefix_lengths_match_the_rendered_json_at_every_boundary(self):
        lines = ["one", 'a "quote"', "two\nlines", "café", "🎈"]
        hunks = [self._hunk(i, line) for i, line in enumerate(lines, 1)]
        for n in range(2, len(hunks) + 1):
            exact = len(summarize.dumps_hunks(hunks[:n]))
            assert select_hunks(hunks, budget=exact) == hunks[:n]
            assert select_hunks(hunks, budget=exact - 1) == hunks[: n - 1]

    def test_partial_payload_tells_the_model_what_it_is_missing(self):
        record = make_record(hunks=[dict(HUNK, id=f"h{i}") for i in (1, 2, 3)])
        prompt = build_prompt(record, record["hunks"][:1], nonce="x")
        assert "first 1" in prompt and "3 hunks" in prompt


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------


MODEL = summarize.DEFAULT_MODEL


class TestModelClient:
    def _client(self, post):
        return ModelClient("test-key", post=post)

    def test_happy_path_returns_the_message_content(self):
        seen = {}

        def post(url, headers=None, json=None, timeout=None):
            seen.update(url=url, headers=headers, payload=json, timeout=timeout)
            return http_response(completion_body('{"bullets": []}'))

        assert self._client(post).complete(MODEL, "sys", "user") == '{"bullets": []}'
        assert seen["url"] == summarize.API_URL
        assert seen["headers"]["Authorization"] == "Bearer test-key"
        assert seen["payload"]["model"] == MODEL
        assert seen["payload"]["messages"] == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "user"},
        ]

    def test_a_malformed_key_is_not_repeated_in_the_error(self):
        # requests refuses the header before any connection, quoting it.
        client = ModelClient("se\ncret-key")
        with pytest.raises(ModelRequestError) as caught:
            client.complete(MODEL, "s", "u")
        assert "cret" not in str(caught.value)

    def test_a_400_that_only_quotes_the_document_is_not_a_withdrawal(self):
        post = scripted(http_response({"error": "bad input: 'tax isn't included'"}, status=400))
        with pytest.raises(ModelRequestError):
            self._client(post).complete(MODEL, "s", "u")

    def test_only_deepseek_is_told_to_think_less(self):
        post = scripted(http_response(completion_body('{"bullets": []}')))
        for model in (summarize.DEFAULT_MODEL, summarize.FALLBACK_MODEL):
            self._client(post).complete(model, "s", "u")
        assert {p["model"]: p.get("reasoning_effort") for p in post.sent} == {
            "deepseek-v4.1-flash": "low",
            "gpt-6-luna": None,
        }
        assert [p["temperature"] for p in post.sent] == [0, 0]

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            (requests.exceptions.Timeout("slow"), ModelOutage),
            (requests.exceptions.ConnectionError("refused"), ModelOutage),
            (requests.exceptions.ChunkedEncodingError("dropped mid-reply"), ModelOutage),
            # no fallback spend for a failure mode we have not understood
            (requests.exceptions.TooManyRedirects("loop"), ModelRequestError),
            *[
                (http_response({"error": "x"}, status), ModelOutage)
                for status in (408, 429, 500, 529)
            ],
            *[
                (http_response({"error": "x"}, status), ModelRequestError)
                for status in (400, 401, 402, 403)
            ],
            # an error inside a 200 body, in place of a reply
            (http_response({"error": {"code": 502, "message": "x"}}), ModelOutage),
            (http_response({"error": {"code": 429}, "choices": None}), ModelOutage),
            (http_response({"error": {"code": 400, "message": "x"}}), ModelRequestError),
            (http_response({"error": {"message": "no code"}}), ModelReplyError),
            # not HTTP statuses: a vendor's own code, and a string
            (http_response({"error": {"code": 1301}}), ModelReplyError),
            (http_response({"error": {"code": "429"}}), ModelReplyError),
            (http_response(text="<html>gateway</html>"), ModelReplyError),
            (http_response(text="[" * 100_000), ModelReplyError),
            *[
                (http_response(body), ModelReplyError)
                for body in ({"choices": "not a list"}, {}, {"choices": []}, {"choices": [{}]}, [])
            ],
        ],
    )
    def test_each_failure_raises_its_own_class(self, answer, error):
        with pytest.raises(error) as caught:
            self._client(scripted(answer)).complete(MODEL, "s", "u")
        assert caught.type is error

    def test_a_reply_that_also_carries_an_error_is_kept(self):
        post = scripted(http_response({**completion_body("reply"), "error": {"code": 502}}))
        assert self._client(post).complete(MODEL, "s", "u") == "reply"

    @pytest.mark.parametrize(
        ("status", "message"),
        [(400, f"Model {MODEL} isn't included in OpenCode Go."), (404, "Not found")],
    )
    def test_a_withdrawn_model_is_named(self, status, message):
        post = scripted(http_response({"error": {"message": message}}, status=status))
        with pytest.raises(ModelWithdrawn, match=MODEL):
            self._client(post).complete(MODEL, "s", "u")

    def test_request_error_message_does_not_leak_the_key(self):
        post = scripted(http_response({"error": {"message": "bad key: test-key"}}, status=401))
        with pytest.raises(ModelRequestError) as info:
            self._client(post).complete(MODEL, "s", "u")
        assert "test-key" not in str(info.value)

    def test_null_content_is_an_empty_reply_not_a_crash(self):
        post = scripted(http_response(completion_body(None)))
        assert self._client(post).complete(MODEL, "s", "u") == ""


class TestResolveApiKey:
    def test_prefers_model_api_key_then_opencode(self):
        assert resolve_api_key({"MODEL_API_KEY": "a", "OPENCODE_GO_API_KEY": "b"}) == "a"
        assert resolve_api_key({"OPENCODE_GO_API_KEY": "b"}) == "b"
        assert resolve_api_key({"ANTHROPIC_API_KEY": "c"}) is None

    def test_blank_is_no_key(self):
        assert resolve_api_key({"MODEL_API_KEY": "   "}) is None


# ---------------------------------------------------------------------------
# writing summaries
# ---------------------------------------------------------------------------


class TestSummariesWritten:
    def test_valid_citations_are_written_into_the_record(self, changes):
        path = write_record(changes, make_record())
        client = FakeClient(
            reply(
                [
                    bullet(
                        "Users can now opt out of these communications.",
                        [
                            cite(side="removed", quote="You may not opt out"),
                            cite(side="added", quote="You may opt out of receiving"),
                        ],
                    )
                ]
            )
        )
        report = summarizer(changes, client).run()
        assert report.written == 1 and report.failed == 0

        record = schema.load_record(path)  # validates
        summary = record["summary"]
        assert summary["model"] == summarize.DEFAULT_MODEL
        assert summary["generated_at"] == "2026-08-20T09:00:00Z"
        assert summary["coverage"] == {"covered_hunks": 1, "total_hunks": 1}
        assert len(summary["bullets"]) == 1
        assert [c["side"] for c in summary["bullets"][0]["citations"]] == ["removed", "added"]

    def test_nothing_but_the_summary_key_changes(self, changes):
        record = make_record()
        path = write_record(changes, record)
        client = FakeClient(reply([bullet("t", [cite(quote="You may opt out")])]))
        summarizer(changes, client).run()
        written = schema.load_record(path)
        assert {k: v for k, v in written.items() if k != "summary"} == record

    def test_a_record_that_does_not_match_the_schema_is_reported_not_raised(self, changes):
        broken = make_record()
        broken["hunks"][0]["word_spans"] = [[0, [[0, 4]]]]  # reserved, must be null
        path = changes / f"{broken['id']}.json"
        path.write_text(schema.dumps_record(broken), encoding="utf-8", newline="\n")
        client = FakeClient(reply([bullet()]))
        report = summarizer(changes, client).run()
        assert report.outcomes[0].status == summarize.UNREADABLE
        assert client.calls == [], "a bad record must not reach the model"

    def test_wrong_typed_hunk_drops_one_claim_not_the_reply(self, changes):
        path = write_record(changes, make_record())
        client = FakeClient(
            reply(
                [
                    bullet("dropped", [cite(hunk=["h1"], quote="You may opt out")]),
                    bullet("kept", [cite(quote="YOU MAY   opt out\nof receiving")]),
                ]
            )
        )
        report = summarizer(changes, client).run()
        assert report.written == 1 and report.failed == 0
        assert [b["text"] for b in schema.load_record(path)["summary"]["bullets"]] == ["kept"]

    def test_only_material_unsummarised_records_are_picked_up(self, changes):
        write_record(changes, make_record(seed="immaterial", material=False))
        done = make_record(seed="already-done")
        done["summary"] = {"bullets": []}
        write_record(changes, done)
        pending = write_record(changes, make_record(seed="pending"))
        assert summarizer(changes, FakeClient()).pending([]) == [pending]

    def test_a_record_that_is_not_utf8_is_reported_and_skipped(self, changes, caplog):
        good = write_record(changes, make_record())
        (changes / "bad.json").write_bytes('{"company_name": "Café"}'.encode("cp1252"))
        client = FakeClient(reply([bullet("t", [cite(quote="You may opt out")])]))
        assert summarizer(changes, client).run().written == 1
        assert "summary" in schema.load_record(good)
        assert "bad.json" in caplog.text

    def test_limit_caps_the_run(self, changes):
        for index in range(3):
            write_record(changes, make_record(company=f"c{index}"))
        client = FakeClient(reply([bullet("t", [cite(quote="You may opt out")])]))
        report = summarizer(changes, client).run(limit=2)
        assert report.eligible == 3
        assert report.written == 2
        assert len(client.calls) == 2


class TestPartialCoverage:
    def test_capped_input_records_what_the_model_saw(self, changes):
        entry = next(e for e in load_golden() if e["id"].startswith("stripe-"))
        record = record_from_golden(entry)
        path = write_record(changes, record)
        sent = select_hunks(record["hunks"])
        client = FakeClient(reply(entry["expected"]["bullets"]))
        summarizer(changes, client).run()
        ((_, system, user),) = client.calls
        assert system == summarize.SYSTEM_PROMPT
        assert f"you have been given the first {len(sent)};" in user

        summary = schema.load_record(path)["summary"]
        coverage = summary["coverage"]
        assert coverage["total_hunks"] == len(record["hunks"])
        assert coverage["covered_hunks"] == len(sent)
        assert coverage["covered_hunks"] < coverage["total_hunks"]
        # the hunks the model saw are exactly hunks[:covered_hunks]
        payload_ids = {h["id"] for h in record["hunks"][: coverage["covered_hunks"]]}
        cited = {c["hunk"] for b in summary["bullets"] for c in b["citations"]}
        assert cited <= payload_ids


# ---------------------------------------------------------------------------
# the post-spend guarantee
# ---------------------------------------------------------------------------


def _unchanged(path: Path, before: bytes, *, attempts: int | None = None) -> None:
    """Byte-identical except, after a paid run, its ``summary_attempts`` count
    (the only key a failed run may write)."""
    record = schema.load_record(path)  # still valid
    assert "summary" not in record, "a failed run must leave the record unsummarised"
    if attempts is None:
        assert path.read_bytes() == before, "the record was modified by a failed run"
        return
    assert record.pop("summary_attempts") == attempts
    assert schema.dumps_record(record).encode("utf-8") == before, (
        "the record was modified by a failed run"
    )


class TestNoRaiseAfterTheModelReturns:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("COMPLIANT", summarize.PARSE_FAILURE),
            ('{"bullets": [{"text": "t", "citations": [{"hunk": "h1", "side": "added",'
             ' "quote": "invented"}]}]}', summarize.NO_VALID_BULLETS),
            ('{"bullets": []}', summarize.NO_VALID_BULLETS),
            ('{"bullets": [null]}', summarize.NO_VALID_BULLETS),
        ],
    )
    def test_bad_output_leaves_the_record_untouched_and_retryable(self, changes, raw, expected):
        path = write_record(changes, make_record())
        before = path.read_bytes()
        report = summarizer(changes, FakeClient(raw)).run()
        (outcome,) = report.outcomes
        assert outcome.status == expected
        assert not outcome.halt, "malformed output is a per-record no-op, not a halt"
        _unchanged(path, before, attempts=1)

    @pytest.mark.parametrize("error", [OSError, RuntimeError])
    def test_failure_mid_write_leaves_the_record_valid(self, changes, monkeypatch, error):
        path = write_record(changes, make_record())
        before = path.read_bytes()

        def boom(src, dst):
            raise error("disk went away mid-write")

        monkeypatch.setattr(summarize.os, "replace", boom)
        report = summarizer(
            changes, FakeClient(reply([bullet("t", [cite(quote="You may opt out")])]))
        ).run()
        assert report.outcomes[0].status == summarize.WRITE_FAILURE
        _unchanged(path, before)
        assert list(changes.glob("*.tmp")) == [], "the temp file must not be left behind"

    def test_all_claims_dropped_is_logged_with_the_failed_quote(self, changes, caplog):
        write_record(changes, make_record())
        with caplog.at_level("WARNING", logger="inplain.summarize"):
            summarizer(
                changes, FakeClient(reply([bullet("t", [cite(quote="never written")])]))
            ).run()
        assert "never written" in caplog.text


class TestReuse:
    """A page that flips between two versions yields the same diff over and
    over. The second one is never sent."""

    GOOD = reply([bullet("t", [cite(quote="You may opt out")])])

    def test_an_identical_change_copies_the_published_summary(self, changes):
        first = write_record(changes, make_record(seed="a"))
        summarizer(changes, FakeClient(self.GOOD)).run()
        repeat = make_record(seed="b")
        repeat["summary_attempts"] = 1
        path = write_record(changes, repeat)
        client = FakeClient("unused")
        report = summarizer(changes, client, model="vendor/newer").run()
        assert client.calls == []
        # Not `written`: that count is the evidence that the model works.
        assert (report.reused, report.written, report.failed) == (1, 0, 0)
        copied = schema.load_record(path)
        assert copied["summary"] == schema.load_record(first)["summary"], "model and date included"
        assert "summary_attempts" not in copied

    def test_repeats_within_one_run_cost_one_call(self, changes):
        for seed in "abc":
            write_record(changes, make_record(seed=seed))
        client = FakeClient(self.GOOD)
        report = summarizer(changes, client).run()
        assert len(client.calls) == 1
        assert (report.written, report.reused) == (1, 2)

    def test_reuse_still_happens_when_the_model_refuses_us(self, changes):
        # Sorts first and needs the model, so the run is refused before the repeat.
        write_record(changes, make_record(company="a-new"))
        done = make_record(company="b-old", seed="1")
        done["summary"] = {
            "model": "m",
            "generated_at": "2026-01-01T00:00:00Z",
            "coverage": {"covered_hunks": 1, "total_hunks": 1},
            "bullets": [bullet("t", [cite(quote="You may opt out")])],
        }
        write_record(changes, done)
        repeat = write_record(changes, make_record(company="b-old", seed="2"))
        client = FakeClient(ModelRequestError("HTTP 401", status=401))
        report = summarizer(changes, client).run()
        assert report.aborted and len(client.calls) == 1
        assert (report.failed, report.reused) == (1, 1)
        assert "summary" in schema.load_record(repeat)

    @pytest.mark.parametrize(
        "other",
        [
            {"company": "other"},
            {"doc": "tos"},
            {"hunks": [{**HUNK, "added": ["You may opt out by post."]}]},
            {"hunks": [{**HUNK, "context_before": ["Marketing"]}]},
            {"hunks": [{**HUNK, "added": HUNK["removed"], "removed": HUNK["added"]}]},
        ],
    )
    def test_anything_the_model_would_see_differently_is_sent(self, changes, other):
        write_record(changes, make_record(seed="a"))
        summarizer(changes, FakeClient(self.GOOD)).run()
        write_record(changes, make_record(seed="b", **other))
        client = FakeClient("COMPLIANT")
        report = summarizer(changes, client).run()
        assert len(client.calls) == 1 and report.reused == 0

    def test_a_summary_that_fails_the_gate_is_not_spread(self, changes):
        bad = make_record(seed="a")
        bad["summary"] = {
            "model": "m",
            "generated_at": "2026-01-01T00:00:00Z",
            "coverage": {"covered_hunks": 1, "total_hunks": 1},
            "bullets": [bullet("t", [cite(quote="never in the document")])],
        }
        write_record(changes, bad)
        write_record(changes, make_record(seed="b"))
        client = FakeClient(self.GOOD)
        report = summarizer(changes, client).run()
        assert len(client.calls) == 1 and (report.written, report.reused) == (1, 0)

    def test_a_capped_record_can_still_be_a_repeat(self, changes):
        write_record(changes, make_record(seed="a"))
        summarizer(changes, FakeClient(self.GOOD)).run()
        capped = make_record(seed="b")
        capped["summary_attempts"] = summarize.MAX_SUMMARY_ATTEMPTS
        path = write_record(changes, capped)
        report = summarizer(changes, FakeClient("unused")).run()
        assert (report.reused, report.capped) == (1, [])
        assert "summary" in schema.load_record(path)

    def test_a_dry_run_writes_no_reused_summary(self, changes):
        write_record(changes, make_record(seed="a"))
        summarizer(changes, FakeClient(self.GOOD)).run()
        path = write_record(changes, make_record(seed="b"))
        before = path.read_bytes()
        assert summarizer(changes, FakeClient(), dry_run=True).run().reused == 1
        assert path.read_bytes() == before


class TestRetryCap:
    def test_a_record_that_keeps_failing_stops_being_sent(self, changes):
        path = write_record(changes, make_record())
        for attempt in range(1, summarize.MAX_SUMMARY_ATTEMPTS + 1):
            report = summarizer(changes, FakeClient("COMPLIANT")).run()
            assert report.failed == 1
            assert schema.load_record(path)["summary_attempts"] == attempt
        assert report.capped == [path.stem], "the run that reaches the cap names it"

        before = path.read_bytes()
        client = FakeClient(reply([bullet("t", [cite(quote="You may opt out")])]))
        report = summarizer(changes, client).run()
        assert client.calls == [], "a capped record is not billed again"
        assert report.eligible == 0 and report.failed == 0
        assert report.capped == [path.stem], "but every later run still names it"
        assert path.read_bytes() == before

    def test_a_capped_record_fails_the_cli(self, changes, monkeypatch, capsys):
        """Garbage replies to every record would cap the whole queue."""
        record = make_record()
        record["summary_attempts"] = summarize.MAX_SUMMARY_ATTEMPTS
        path = write_record(changes, record)
        client = FakeClient("unused")
        monkeypatch.setenv("MODEL_API_KEY", "k")
        monkeypatch.setattr(summarize, "ModelClient", lambda *a, **k: client)
        code = summarize.main(["--root", str(changes.parent)])
        assert code == 1
        assert f"failed=0 capped={path.stem}" in capsys.readouterr().out
        assert client.calls == []

    def test_a_suppressed_record_at_the_cap_does_not_fail_the_run(self, changes):
        record = make_record(material=False)
        record["summary_attempts"] = summarize.MAX_SUMMARY_ATTEMPTS
        write_record(changes, record)
        assert summarizer(changes, FakeClient()).run().capped == []

    def test_a_summary_clears_the_count(self, changes):
        record = make_record()
        record["summary_attempts"] = 2
        path = write_record(changes, record)
        client = FakeClient(reply([bullet("t", [cite(quote="You may opt out")])]))
        summarizer(changes, client).run()
        written = schema.load_record(path)
        assert written["summary"]["bullets"]
        assert "summary_attempts" not in written

    def test_a_failed_write_after_the_reply_counts(self, changes, monkeypatch):
        path = write_record(changes, make_record())
        before = path.read_bytes()

        def boom(*args):
            raise RuntimeError("something nobody predicted")

        monkeypatch.setattr(Summarizer, "_finish", boom)
        report = summarizer(changes, FakeClient(reply([bullet()]))).run()
        assert report.outcomes[0].status == summarize.WRITE_FAILURE
        _unchanged(path, before, attempts=1)

    def test_a_refusal_before_any_reply_is_not_counted(self, changes):
        """A run-wide 400 (a bad model id or parameter) refuses every record at
        no cost; counting it would cap the whole queue."""
        path = write_record(changes, make_record())
        before = path.read_bytes()
        refused = ModelRequestError("model API refused the request (HTTP 400)", status=400)
        for _ in range(summarize.MAX_SUMMARY_ATTEMPTS + 1):
            report = summarizer(changes, FakeClient(refused)).run()
            assert report.failed == 1, "it keeps alerting"
        _unchanged(path, before)


class TestFallback:
    def test_outage_falls_back_once(self, changes):
        path = write_record(changes, make_record())
        client = FakeClient(
            ModelOutage("503 from the primary"),
            reply([bullet("t", [cite(quote="You may opt out")])]),
        )
        report = summarizer(changes, client).run()
        assert client.models == [summarize.DEFAULT_MODEL, summarize.FALLBACK_MODEL]
        assert report.written == 1
        assert schema.load_record(path)["summary"]["model"] == summarize.FALLBACK_MODEL

    def test_an_unavailable_primary_is_not_asked_again_in_the_same_run(self, changes):
        """Each ask can take REQUEST_TIMEOUT, and the CI job has 30 minutes.
        Every fallback call is reported, also one with an unusable reply."""
        for company in "abc":
            write_record(changes, make_record(company=company))
        client = FakeClient(
            ModelOutage("timed out"), "COMPLIANT", reply([bullet("t", [cite(quote="You may opt out")])])
        )
        report = summarizer(changes, client).run()
        assert client.models == [summarize.DEFAULT_MODEL, *[summarize.FALLBACK_MODEL] * 3]
        assert (report.written, report.failed, report.fallback) == (2, 1, 3)

    def test_a_withdrawn_primary_uses_the_fallback_and_fails_the_run(
        self, changes, monkeypatch, capsys
    ):
        """The records still get summaries, but nobody runs on the fallback for
        months without being told."""
        path = write_record(changes, make_record())
        client = FakeClient(
            ModelWithdrawn("gone (HTTP 404)"),
            reply([bullet("t", [cite(quote="You may opt out")])]),
        )
        monkeypatch.setenv("MODEL_API_KEY", "k")
        monkeypatch.setattr(summarize, "ModelClient", lambda *a, **k: client)
        code = summarize.main(["--root", str(changes.parent)])
        assert code == 1
        assert schema.load_record(path)["summary"]["model"] == summarize.FALLBACK_MODEL
        assert (
            f"written=1 failed=0 fallback=1 withdrawn={summarize.DEFAULT_MODEL}"
            in capsys.readouterr().out
        )

    def test_malformed_output_never_triggers_the_fallback(self, changes):
        write_record(changes, make_record())
        client = FakeClient("COMPLIANT")
        summarizer(changes, client).run()
        assert client.models == [summarize.DEFAULT_MODEL]

    @pytest.mark.parametrize(
        ("failure", "attempts"),
        [
            (ModelRequestError("model API refused the request (HTTP 413)", status=413), None),
            (ModelReplyError("envelope"), 1),
        ],
    )
    def test_a_failure_of_one_record_skips_it_without_the_fallback(
        self, changes, failure, attempts
    ):
        paths = {
            path: path.read_bytes()
            for path in (
                write_record(changes, make_record(seed="aaa")),
                write_record(changes, make_record(seed="bbb")),
            )
        }
        client = FakeClient(failure, reply([bullet("t", [cite(quote="You may opt out")])]))
        report = summarizer(changes, client).run()
        assert not report.aborted
        assert len(report.outcomes) == 2
        assert report.written == 1
        summarised = [p for p in paths if "summary" in schema.load_record(p)]
        assert len(summarised) == 1, "the record after the refused one is reached"
        (skipped,) = [p for p in paths if p not in summarised]
        _unchanged(skipped, paths[skipped], attempts=attempts)
        assert client.models == [summarize.DEFAULT_MODEL, summarize.DEFAULT_MODEL]

    def test_auth_refusal_still_halts_the_run(self, changes):
        for seed in ("aaa", "bbb"):
            write_record(changes, make_record(seed=seed))
        client = FakeClient(
            ModelRequestError("model API refused the request (HTTP 401)", status=401)
        )
        report = summarizer(changes, client).run()
        assert report.aborted
        assert client.models == [summarize.DEFAULT_MODEL]

    def test_outage_on_both_models_halts_the_run_and_touches_nothing(self, changes):
        paths = [write_record(changes, make_record(seed=f"r{i}")) for i in range(3)]
        before = [p.read_bytes() for p in paths]
        client = FakeClient(ModelOutage("down"))
        report = summarizer(changes, client).run()
        assert len(client.calls) == 2, "one primary attempt, one fallback attempt, then stop"
        assert len(report.outcomes) == 1 and report.aborted
        for path, original in zip(paths, before, strict=True):
            _unchanged(path, original)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli:
    def test_missing_key_exits_before_any_state_change(self, changes, monkeypatch, capsys):
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
        monkeypatch.setattr(
            Summarizer, "run", lambda *a, **k: pytest.fail("the run must not start")
        )
        code = summarize.main(["--root", str(changes.parent)])
        assert code == 2
        assert "MODEL_API_KEY" in capsys.readouterr().err

    def test_dry_run_needs_no_key(self, changes, monkeypatch, capsys):
        path = write_record(changes, make_record())
        before = path.read_bytes()
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
        code = summarize.main(["--root", str(changes.parent), "--dry-run"])
        assert code == 0
        assert "eligible=1 written=1" in capsys.readouterr().out
        assert path.read_bytes() == before

    def test_exit_code_signals_an_unsummarised_record(self, changes, monkeypatch, capsys):
        write_record(changes, make_record())
        monkeypatch.setenv("MODEL_API_KEY", "k")
        monkeypatch.setattr(
            summarize, "ModelClient", lambda *a, **k: FakeClient("COMPLIANT")
        )
        code = summarize.main(["--root", str(changes.parent)])
        assert code == 1
        assert "failed=1" in capsys.readouterr().out

    def test_nothing_to_do_is_success(self, changes, monkeypatch, capsys):
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "k")
        code = summarize.main(["--root", str(changes.parent)])
        assert code == 0
        assert "eligible=0" in capsys.readouterr().out

    def test_model_flag_is_honoured(self, changes, monkeypatch):
        write_record(changes, make_record())
        client = FakeClient(reply([bullet("t", [cite(quote="You may opt out")])]))
        monkeypatch.setenv("MODEL_API_KEY", "k")
        monkeypatch.setattr(summarize, "ModelClient", lambda *a, **k: client)
        summarize.main(
            [
                "--root",
                str(changes.parent),
                "--changes",
                str(changes),
                "--model",
                "some-other-model",
            ]
        )
        assert client.models == ["some-other-model"]


# ---------------------------------------------------------------------------
# AC-3, enforced by test
# ---------------------------------------------------------------------------

GOLDEN = load_golden()


def poisoned_reply(entry: dict) -> list[dict]:
    """The golden bullets, plus poison: a wrong-side copy and a paraphrase of
    each, neither of which may ever reach the written record."""
    bullets = copy.deepcopy(entry["expected"]["bullets"])
    out = list(bullets)
    for original in bullets:
        flipped = copy.deepcopy(original)
        flipped["text"] = "WRONG SIDE " + original["text"]
        for citation in flipped["citations"]:
            citation["side"] = "added" if citation["side"] == "removed" else "removed"
        paraphrased = copy.deepcopy(original)
        paraphrased["text"] = "PARAPHRASE " + original["text"]
        for citation in paraphrased["citations"]:
            citation["quote"] = citation["quote"].replace("e", "3") + " (roughly)"
        out += [flipped, paraphrased]
    return out


@pytest.fixture(scope="module")
def written(tmp_path_factory) -> list[Path]:
    """Every golden entry, summarized for real through the Summarizer against a
    scripted model, then swept below."""
    directory = tmp_path_factory.mktemp("ac3") / "changes"
    directory.mkdir()
    paths = []
    for entry in GOLDEN:
        record = record_from_golden(entry)
        path = write_record(directory, record)
        client = FakeClient(reply(poisoned_reply(entry)))
        assert summarizer(directory, client).summarize_record(path).ok, entry["id"]
        paths.append(path)
    return paths


class TestAC3SweepOverWrittenSummaries:
    """AC-3: every published citation's quote appears in the hunk it names, on
    the side it names. Swept over summaries this module actually wrote, for
    fixtures built from every golden entry — with replies deliberately
    corrupted by wrong-side and paraphrased quotes, so the sweep proves the
    drops as well as the keeps.
    """

    def test_the_sweep_has_material(self, written):
        assert len(written) >= 15, "the sweep must cover the golden set"

    def test_every_citation_appears_on_the_side_it_names(self, written):
        checked = 0
        for path in written:
            record = schema.load_record(path)  # structurally valid too
            hunks = {h["id"]: h for h in record["hunks"]}
            for claim in record["summary"]["bullets"]:
                assert claim["citations"], "a published bullet always cites"
                for citation in claim["citations"]:
                    assert citation["hunk"] in hunks, f"{record['id']}: unknown hunk"
                    assert citation["side"] in ("added", "removed")
                    side = "\n".join(hunks[citation["hunk"]][citation["side"]])
                    assert citation["quote"] in side, (
                        f"{record['id']}: {citation['quote'][:60]!r} is not on the "
                        f"{citation['side']} side of {citation['hunk']}"
                    )
                    checked += 1
        assert checked >= 15

    def test_no_poisoned_claim_survived(self, written):
        for path in written:
            for claim in schema.load_record(path)["summary"]["bullets"]:
                assert not claim["text"].startswith("WRONG SIDE ")
                assert not claim["text"].startswith("PARAPHRASE ")

    @pytest.mark.parametrize(
        "path",
        sorted((Path(__file__).resolve().parents[1] / "changes").glob("*.json")),
        ids=lambda p: p.stem,
    )
    def test_every_committed_citation_passes_the_gate(self, path):
        """The same sweep over the archive itself: a hand-edited record (or a
        gate change) cannot publish a Claim the current gate would drop."""
        record = schema.load_record(path)
        summary = record.get("summary")
        if summary is None:
            return
        # The model saw, and the gate checked, the covered prefix only.
        shown = {h["id"]: h for h in record["hunks"][: summary["coverage"]["covered_hunks"]]}
        for index, claim in enumerate(summary["bullets"], 1):
            for citation in claim["citations"]:
                reason = citation_failure(citation, shown)
                assert reason is None, f"{record['id']} claim {index}: {reason}"
