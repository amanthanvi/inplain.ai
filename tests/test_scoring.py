"""Unit tests for the eval harness scoring logic (eval/run_eval.py).

No network. The harness counts with production's gate
(inplain.summarize.review_bullets and citation_is_valid, tested in
tests/test_summarize.py); these tests pin how it counts.
"""

import pytest

from run_eval import Aggregate, load_golden, run_self_test, score_bullets

from .test_summarize import HUNK, cite


class TestScoreBullets:
    def test_all_valid_bullets_kept(self):
        bullets = [
            {"text": "a", "citations": [cite(quote="opt out of receiving")]},
            {"text": "b", "citations": [cite(side="removed", quote="may not opt out")]},
        ]
        score = score_bullets(bullets, [HUNK], "e1")
        assert score.kept_bullets == 2
        assert score.valid_citations == 2
        assert score.covered_hunks == 1

    def test_bullet_with_any_invalid_citation_is_dropped(self):
        bullets = [{
            "text": "a",
            "citations": [
                cite(quote="opt out of receiving"),
                cite(quote="totally invented quote"),
            ],
        }]
        score = score_bullets(bullets, [HUNK], "e1")
        assert score.kept_bullets == 0
        assert score.dropped_bullets == 1
        assert score.valid_citations == 1
        assert score.total_citations == 2
        assert score.covered_hunks == 0

    def test_a_non_object_bullet_drops_alone_as_production_drops_it(self):
        bullets = ["not an object", {"text": "a", "citations": [cite(quote="opt out")]}]
        score = score_bullets(bullets, [HUNK], "e1")
        assert (score.total_bullets, score.kept_bullets) == (2, 1)
        assert (score.total_citations, score.valid_citations) == (1, 1)

    def test_a_bullet_without_text_is_dropped_but_its_quote_still_counts(self):
        bullets = [{"text": " ", "citations": [cite(quote="opt out")]}]
        score = score_bullets(bullets, [HUNK], "e1")
        assert score.kept_bullets == 0
        assert (score.total_citations, score.valid_citations) == (1, 1)

    def test_a_hunk_the_model_was_not_shown_is_not_evidence_but_counts_as_uncovered(self):
        h2 = dict(HUNK, id="h2")
        bullets = [{"text": "a", "citations": [cite(hunk="h2", quote="opt out")]}]
        score = score_bullets(bullets, [HUNK], "e1", total_hunks=2)
        assert score.valid_citations == 0
        assert score.kept_bullets == 0
        assert (score.covered_hunks, score.total_hunks) == (0, 2)
        score = score_bullets(bullets, [HUNK, h2], "e1")
        assert (score.kept_bullets, score.covered_hunks, score.total_hunks) == (1, 1, 2)


class TestAggregate:
    def test_rates(self):
        s1 = score_bullets(
            [{"text": "a", "citations": [cite(quote="opt out of receiving")]}],
            [HUNK], "e1",
        )
        s2 = score_bullets(
            [{"text": "b", "citations": [cite(quote="invented")]}], [HUNK], "e2",
        )
        agg = Aggregate([s1, s2])
        assert agg.citation_validity_rate == pytest.approx(0.5)
        assert agg.claim_drop_rate == pytest.approx(0.5)
        assert agg.mean_coverage == pytest.approx(0.5)

    def test_empty_aggregate_is_worst_case_not_crash(self):
        agg = Aggregate()
        assert agg.citation_validity_rate == 0.0
        assert agg.claim_drop_rate == 1.0
        assert agg.mean_coverage == 0.0


class TestSelfTestAgainstGolden:
    """The harness self-test: golden expected bullets, scored as if a model
    produced them, must be perfect. This is the same check as
    `python eval/run_eval.py --self-test`."""

    def test_expected_bullets_score_perfectly(self):
        agg = run_self_test(load_golden())
        assert agg.citation_validity_rate == 1.0
        assert agg.claim_drop_rate == 0.0
        assert agg.mean_coverage > 0.5
