"""R2 eval harness — score a candidate model on the cited-summary golden set.

Usage:
    python eval/run_eval.py --self-test        # score the golden expectations themselves
    python eval/run_eval.py --pass N --model <id> [<id> ...] [--out DIR] [--limit N]

The bake-off: pass 1 runs every candidate on the whole golden set; passes 2
and 3 repeat the finalists, because one pass cannot tell a real ceiling from
one flaky generation (docs/model-eval.md, "Method"). Give every pass the same
--out, a new directory for each bake-off.

The model id picks the provider. A vendor/model id is called on OpenRouter and
needs an entry in PROVIDER_PINS. A bare id is called on OpenCode Go, on the
plan's allowance. One run, and one DIR, is one provider.

Each run writes DIR/pass<N>.json, the raw result of every call (served
provider, usage including reasoning tokens and cost, latency, attempts, finish
reason, the reply and its score), after each model finishes, then rebuilds
DIR/aggregate.json from every pass file in DIR. A model already recorded in a
pass is refused before any call is made, so a pass is never overwritten. A
model whose every call failed is not recorded, so it can be re-run; nor is a
--limit run, which is a smoke test, not a pass. Run one process per DIR at a
time.

What is measured is what production sends and publishes: the prompt, the Hunk
budget, the output cap and the gate are imported from inplain/summarize.py,
never copied. METHODS states the rest per provider and is stored with the
results. Default service tier only: no service_tier, no :floor or :flex suffix.

API keys come ONLY from the environment, never from files: OPENROUTER_API_KEY,
or MODEL_API_KEY or OPENCODE_GO_API_KEY for OpenCode Go.

Metrics:
  * citation validity rate — citations summarize.citation_is_valid accepts:
    the quote appears on the NAMED side of the NAMED hunk, exact or
    whitespace/case-tolerant. No fuzzy matching, ever (SPEC §3).
  * claim-drop rate — bullets summarize.review_bullets refuses to publish
    (AC-3/AC-4: a published bullet publishes all its citations, so one bad
    citation drops the claim).
  * coverage — distinct hunks cited by surviving bullets / all the entry's
    hunks, so a Hunk the budget kept from the model counts as uncovered.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# `python eval/run_eval.py` puts eval/ on sys.path, not the repository root.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from inplain import summarize  # noqa: E402 - needs the path above

GOLDEN_DIR = REPO_ROOT / "eval" / "golden"
RESULTS_DIR = REPO_ROOT / "eval" / "results"
CATALOG = REPO_ROOT / "catalog.json"
RETRY_BACKOFF = (2, 4, 8)  # seconds before each of the 3 retries
PARALLEL = 4  # entries in flight per model

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# The one OpenRouter provider each candidate is served by
# (docs/research/2026-09-model-candidates.md §4). Unpinned, OpenRouter
# load-balances by price, so a run can hit a different backend or
# quantization call to call, so a model not listed here is refused.
PROVIDER_PINS = {
    "google/gemini-3.7-flash": "google-ai-studio",
    "openai/gpt-6-luna": "openai",
    "qwen/qwen3.8-flash": "alibaba",
    "qwen/qwen3.7-flash": "alibaba",
    "deepseek/deepseek-v4.1-flash": "fireworks",  # not "deepseek": the no-training guardrail removes DeepSeek's own endpoint
    "xiaomi/mimo-v2.6-flash": "xiaomi",
    "anthropic/claude-sonnet-5": "anthropic",
    "minimax/minimax-m3": "minimax",
    "x-ai/grok-4.7": "xai",
    "google/gemini-3.8-flash": "google-ai-studio",
}

# Models that get no `temperature`: they return 400 for non-default sampling.
NO_TEMPERATURE = frozenset({"openai/gpt-6-luna", "anthropic/claude-sonnet-5"})

_METHOD = (
    "inplain/summarize.py SYSTEM_PROMPT + build_prompt over select_hunks "
    f"(HUNK_CHAR_BUDGET {summarize.HUNK_CHAR_BUDGET}), scored by parse_bullets + "
    "review_bullets against the Hunks shown; temperature 0%s, "
    f"max_tokens {summarize.MAX_OUTPUT_TOKENS}, "
    f"{len(RETRY_BACKOFF)} retries on 408/429/5xx/timeout/connection error, "
    f"{PARALLEL}-way parallel per model, %s"
)
METHODS = {
    "openrouter": _METHOD % (
        f" (omitted for {', '.join(sorted(NO_TEMPERATURE))})",
        "provider pinned with fallbacks off and data collection denied",
    ),
    "opencode": _METHOD % (
        "",
        "production's own request to OpenCode Go, reasoning_effort "
        + ", ".join(f"{e} for {m}" for m, e in summarize.REASONING_EFFORT.items()),
    ),
}


# ---------------------------------------------------------------------------
# Scoring — production's gate, counted. Pure, unit-tested in tests/, no network
# ---------------------------------------------------------------------------

@dataclass
class EntryScore:
    entry_id: str
    total_bullets: int = 0
    kept_bullets: int = 0
    total_citations: int = 0
    valid_citations: int = 0
    total_hunks: int = 0
    covered_hunks: int = 0
    parse_failure: bool = False

    @property
    def dropped_bullets(self) -> int:
        return self.total_bullets - self.kept_bullets


@dataclass
class Aggregate:
    entries: list[EntryScore] = field(default_factory=list)

    def add(self, score: EntryScore) -> None:
        self.entries.append(score)

    @property
    def citation_validity_rate(self) -> float:
        total = sum(e.total_citations for e in self.entries)
        valid = sum(e.valid_citations for e in self.entries)
        return valid / total if total else 0.0

    @property
    def claim_drop_rate(self) -> float:
        total = sum(e.total_bullets for e in self.entries)
        dropped = sum(e.dropped_bullets for e in self.entries)
        return dropped / total if total else 1.0

    @property
    def mean_coverage(self) -> float:
        ratios = [
            e.covered_hunks / e.total_hunks for e in self.entries if e.total_hunks
        ]
        return sum(ratios) / len(ratios) if ratios else 0.0

    @property
    def parse_failures(self) -> int:
        # A parse-failed entry contributes zero bullets and zero citations, so
        # it would silently inflate the validity rate unless surfaced here.
        return sum(1 for e in self.entries if e.parse_failure)


def score_bullets(bullets: list[Any], hunks: list[dict[str, Any]], entry_id: str,
                  total_hunks: int | None = None) -> EntryScore:
    """Score one entry's bullets with production's gate.

    ``hunks`` are the Hunks the model was shown; ``total_hunks`` is the
    entry's full count (default: ``len(hunks)``). The kept bullets are exactly
    those summarize.review_bullets would publish; every citation of a bullet
    object is counted for validity, valid or not.
    """
    kept, _ = summarize.review_bullets(bullets, hunks)
    hunks_by_id = {h["id"]: h for h in hunks}
    citations = [
        citation
        for bullet in bullets
        if isinstance(bullet, dict) and isinstance(bullet.get("citations"), list)
        for citation in bullet["citations"]
    ]
    return EntryScore(
        entry_id=entry_id,
        total_bullets=len(bullets),
        kept_bullets=len(kept),
        total_citations=len(citations),
        valid_citations=sum(summarize.citation_is_valid(c, hunks_by_id) for c in citations),
        total_hunks=len(hunks) if total_hunks is None else total_hunks,
        covered_hunks=len({c["hunk"] for bullet in kept for c in bullet["citations"]}),
    )


# ---------------------------------------------------------------------------
# Golden set loading
# ---------------------------------------------------------------------------

def load_golden(golden_dir: Path = GOLDEN_DIR, limit: int | None = None) -> list[dict]:
    paths = sorted(golden_dir.glob("*.json"))
    if not paths:
        raise SystemExit(f"No golden entries found in {golden_dir}")
    entries = []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            entries.append(json.load(fh))
    entries.sort(key=lambda e: e["id"])
    return entries[:limit] if limit else entries


def company_names(catalog: Path = CATALOG) -> dict[str, str]:
    """Slug -> display name. Production records carry ``company_name``; golden
    entries carry only the slug, which build_prompt falls back to."""
    with open(catalog, encoding="utf-8") as fh:
        return {company["slug"]: company["name"] for company in json.load(fh)}


def production_prompt(entry: dict[str, Any],
                      names: dict[str, str]) -> tuple[str, list[dict[str, Any]]]:
    """(user turn, Hunks shown): what summarize.Summarizer sends for a record
    with this entry's Company, document and Hunks."""
    shown = summarize.select_hunks(entry["hunks"])
    record = {**entry, "company_name": names.get(entry["company"], entry["company"])}
    return summarize.build_prompt(record, shown, total_hunks=len(entry["hunks"])), shown


# ---------------------------------------------------------------------------
# Model transport — specific errors only, never bare except
# ---------------------------------------------------------------------------

def resolve_provider(models: list[str]) -> tuple[str, str]:
    """(provider, api_key) for these model ids. Exits if they do not share a
    provider, one has no pin, or the key is not in the environment."""
    providers = {"openrouter" if "/" in model else "opencode" for model in models}
    if len(providers) > 1:
        raise SystemExit("One run is one provider: vendor/model ids are OpenRouter's, "
                         "bare ids are OpenCode Go's.")
    (provider,) = providers
    if provider == "opencode":
        names, key = "MODEL_API_KEY or OPENCODE_GO_API_KEY", summarize.resolve_api_key()
    else:
        unpinned = [model for model in models if model not in PROVIDER_PINS]
        if unpinned:
            raise SystemExit(f"No provider pin for {', '.join(unpinned)}: add it to PROVIDER_PINS.")
        names, key = "OPENROUTER_API_KEY", (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if not key:
        raise SystemExit(f"{names} is not set in the environment; keys are never read "
                         "from files. --self-test needs no key.")
    return provider, key


def build_request(provider: str, api_key: str, model: str,
                  prompt: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    """(url, headers, payload) for one completion call: production's system
    prompt and ``prompt`` as the user turn."""
    if provider == "opencode":
        return summarize.API_URL, *summarize.build_request(
            api_key, model, summarize.SYSTEM_PROMPT, prompt
        )
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": summarize.MAX_OUTPUT_TOKENS,
        "messages": [
            {"role": "system", "content": summarize.SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "provider": {
            "order": [PROVIDER_PINS[model]],
            "allow_fallbacks": False,
            "data_collection": "deny",
        },
    }
    if model not in NO_TEMPERATURE:
        payload["temperature"] = 0
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    return OPENROUTER_URL, headers, payload


class CallFailed(Exception):
    """No usable reply: a non-retryable HTTP error, retries exhausted, or an
    unexpected body. The entry scores as a parse failure (every claim
    dropped), as August scored its all-404 model."""


def call_model(provider: str, api_key: str, model: str, prompt: str,
               post: Any = None) -> dict[str, Any]:
    """One completion call, retried on 408, 429, 5xx, timeouts and dropped
    connections (requests reports a timeout while reading the body as a
    ConnectionError). Returns the reply plus what the response says about how
    it was served. ``post`` is the transport seam; tests inject it, production
    uses requests.post."""
    import requests

    def redact(text: str) -> str:
        # requests repeats a rejected header value, key included, in its
        # error, as a repr: control characters inside the key are escaped, so
        # the escaped forms are replaced as well as the key as written.
        secret = api_key.strip()
        if not secret:
            return text
        forms = {secret, repr(secret)[1:-1], secret.encode("unicode_escape").decode()}
        for form in sorted(forms, key=len, reverse=True):
            text = text.replace(form, "[key]")
        return text

    post = requests.post if post is None else post
    url, headers, payload = build_request(provider, api_key, model, prompt)
    for attempt, backoff in enumerate((*RETRY_BACKOFF, None), start=1):
        started = time.monotonic()
        try:
            resp = post(url, headers=headers, json=payload, timeout=summarize.REQUEST_TIMEOUT)
        except requests.exceptions.Timeout:
            error = f"timed out after {summarize.REQUEST_TIMEOUT}s"
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,  # dropped while the reply was read
        ) as exc:
            error = redact(f"connection failed: {exc}")
        except requests.exceptions.RequestException as exc:
            raise CallFailed(redact(f"request failed: {exc}")) from exc
        else:
            latency = time.monotonic() - started
            status = summarize.answer_status(resp)
            if status < 400:
                return {**read_response(provider, resp, latency), "attempts": attempt}
            if status in (401, 402):
                # Bad key or no credit: every later call fails the same way.
                # Stop before this model's pass is recorded as all failures.
                raise SystemExit(f"{provider} returned HTTP {status} for {model}; "
                                 "check the key and credit, nothing was recorded "
                                 "for this model")
            if status not in (408, 429) and status < 500:
                raise CallFailed(redact(f"HTTP {status}: {resp.text[:300]}"))
            error = f"HTTP {status}"
        if backoff is None:
            break
        print(f"  {model}: {error}, retrying in {backoff}s")
        time.sleep(backoff)
    raise CallFailed(f"{error}; gave up after {len(RETRY_BACKOFF)} retries")


def read_response(provider: str, resp: Any, latency: float) -> dict[str, Any]:
    try:
        body = resp.json()
    except (ValueError, RecursionError) as exc:
        raise CallFailed(f"non-JSON response body: {exc}") from exc
    if isinstance(body, dict) and isinstance(body.get("usage"), dict):
        body["usage"].pop("opencode", None)  # the account's plan and allowance; results are public
    try:
        choice = body["choices"][0]
        reply = choice["message"]["content"] or ""
        served, finish = body.get("provider", provider), choice.get("finish_reason")
        usage = body.get("usage")
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise CallFailed(f"unexpected response shape: {exc}: {str(body)[:300]}") from exc
    return {
        "served_provider": served,
        "usage": usage,
        "finish_reason": finish,
        "latency_s": round(latency, 2),
        "reply": reply,
    }


def usage_figures(usage: Any) -> tuple[Any, Any, Any]:
    """(input, output, reasoning) tokens from the usage block; None where the
    provider did not report the figure."""
    if not isinstance(usage, dict):
        return None, None, None
    details = usage.get("completion_tokens_details") or {}
    return (
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
        details.get("reasoning_tokens") if isinstance(details, dict) else None,
    )


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def run_self_test(entries: list[dict]) -> Aggregate:
    """Score the hand-written expected bullets as if a model had produced them.
    They must score 100% citation validity, 0% claim drop."""
    agg = Aggregate()
    for entry in entries:
        score = score_bullets(entry["expected"]["bullets"], entry["hunks"], entry["id"])
        agg.add(score)
        report_entry(score)
    return agg


def run_model(entries: list[dict], provider: str, api_key: str, model: str,
              post: Any = None) -> list[dict[str, Any]]:
    """Every entry through one model, PARALLEL at a time. Returns one record
    per call, in golden-set order: how it was served, the reply, its score."""
    names = company_names()

    def one(entry: dict) -> dict[str, Any]:
        prompt, shown = production_prompt(entry, names)
        record: dict[str, Any] = {"entry": entry["id"], "shown_hunks": len(shown)}
        try:
            record.update(call_model(provider, api_key, model, prompt, post))
        except CallFailed as exc:
            record["error"] = str(exc)
        score = None
        if "reply" in record:
            try:
                bullets = summarize.parse_bullets(record["reply"])
                if bullets is not None:
                    score = score_bullets(bullets, shown, entry["id"], len(entry["hunks"]))
            except (AttributeError, KeyError, TypeError) as exc:
                # A reply production's gate raises on: production loses the
                # whole reply as a write failure, so no claim survives here
                # either.
                record["malformed"] = str(exc)
        if score is None:
            score = EntryScore(
                entry_id=entry["id"], total_hunks=len(entry["hunks"]), parse_failure=True
            )
        record["score"] = asdict(score)
        print(call_line(record, score), flush=True)
        return record

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        return list(pool.map(one, entries))


def call_line(record: dict[str, Any], score: EntryScore) -> str:
    if "error" in record:
        return f"  {score.entry_id}: CALL FAILED ({record['error']})"
    tokens_in, tokens_out, reasoning = usage_figures(record["usage"])
    served = (
        f"[{record['served_provider']}, {tokens_in} in / {tokens_out} out"
        f" (reasoning {reasoning}), {record['latency_s']}s, {record['finish_reason']}]"
    )
    if score.parse_failure:
        return f"  {score.entry_id}: PARSE FAILURE (reply was not the required JSON shape) {served}"
    return f"{entry_line(score)} {served}"


def entry_line(score: EntryScore) -> str:
    return (
        f"  {score.entry_id}: citations {score.valid_citations}/{score.total_citations} valid, "
        f"bullets kept {score.kept_bullets}/{score.total_bullets}, "
        f"coverage {score.covered_hunks}/{score.total_hunks} hunks"
    )


def report_entry(score: EntryScore) -> None:
    print(entry_line(score))


def report_aggregate(agg: Aggregate, label: str) -> None:
    print()
    print(f"== {label} ==")
    print(f"entries scored:          {len(agg.entries)}")
    print(f"parse failures:          {agg.parse_failures}")
    print(f"citation validity rate:  {agg.citation_validity_rate:.1%}")
    print(f"claim-drop rate:         {agg.claim_drop_rate:.1%}")
    print(f"mean hunk coverage:      {agg.mean_coverage:.1%}")


# ---------------------------------------------------------------------------
# Results — one file per pass, plus the aggregate over every pass
# ---------------------------------------------------------------------------

def aggregate_calls(calls: list[dict[str, Any]]) -> Aggregate:
    return Aggregate(entries=[EntryScore(**call["score"]) for call in calls])


def summarize_calls(calls: list[dict[str, Any]]) -> dict[str, Any]:
    agg = aggregate_calls(calls)
    served = [call for call in calls if "reply" in call]
    figures = [usage_figures(call["usage"]) for call in served]

    def mean(values: list[Any]) -> float | None:
        values = [v for v in values if isinstance(v, (int, float))]
        return round(sum(values) / len(values), 1) if values else None

    return {
        "entries": len(calls),
        "citations": sum(e.total_citations for e in agg.entries),
        "valid": sum(e.valid_citations for e in agg.entries),
        "validity": round(agg.citation_validity_rate, 4),
        "claim_drop": round(agg.claim_drop_rate, 4),
        "parse_failures": agg.parse_failures,
        "call_failures": len(calls) - len(served),
        "coverage": round(agg.mean_coverage, 4),
        "mean_latency": mean([call["latency_s"] for call in served]),
        "served_providers": dict(Counter(str(call["served_provider"]) for call in served)),
        "mean_input_tokens": mean([f[0] for f in figures]),
        "mean_output_tokens": mean([f[1] for f in figures]),
        "mean_reasoning_tokens": mean([f[2] for f in figures]),
        "cost_usd": total_cost(served),
    }


def total_cost(calls: list[dict[str, Any]]) -> float | None:
    """OpenRouter's own per-call cost, summed; None if no call reported one."""
    costs = [
        call["usage"]["cost"] for call in calls
        if isinstance(call["usage"], dict) and isinstance(call["usage"].get("cost"), (int, float))
    ]
    return round(sum(costs), 6) if costs else None


def pass_path(out: Path, number: int) -> Path:
    return out / f"pass{number}.json"


def read_pass(out: Path, number: int, provider: str) -> dict[str, Any]:
    path = pass_path(out, number)
    if not path.exists():
        return {"pass": number, "method": METHODS[provider], "models": {}}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp.replace(path)


def record_pass(out: Path, number: int, provider: str, model: str,
                calls: list[dict[str, Any]]) -> None:
    """Add one model's calls to pass<N>.json, then rebuild aggregate.json from
    every pass file in ``out``."""
    recorded = read_pass(out, number, provider)
    _, _, request = build_request(provider, "", model, "")
    del request["messages"]
    recorded["models"][model] = {
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "transport": provider,
        "request": request,
        "summary": summarize_calls(calls),
        "calls": calls,
    }
    write_json(pass_path(out, number), recorded)

    passes: dict[str, list[str]] = {}
    by_model: dict[str, list[dict[str, Any]]] = {}
    runs: Counter[str] = Counter()
    for path in sorted(out.glob("pass*.json")):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        passes[str(data["pass"])] = sorted(data["models"])
        for name, result in data["models"].items():
            by_model.setdefault(name, []).extend(result["calls"])
            runs[name] += 1
    rows = [
        {"model": name, "runs": runs[name], **summarize_calls(calls)}
        for name, calls in by_model.items()
    ]
    rows.sort(key=lambda r: (-r["validity"], r["parse_failures"], -r["coverage"], r["model"]))
    write_json(
        out / "aggregate.json",
        {"method": METHODS[provider], "passes": passes, "aggregate": rows},
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--model", nargs="+", default=None, help="model id(s) to evaluate")
    parser.add_argument("--limit", type=int, default=None, help="max golden entries")
    parser.add_argument(
        "--pass", dest="pass_number", type=int, default=1, metavar="N",
        help="bake-off pass number; results go to OUT/passN.json (default 1)",
    )
    parser.add_argument(
        "--out", type=Path, default=None,
        help="results directory for the whole bake-off "
             "(default eval/results/<provider>-bakeoff-<today>)",
    )
    parser.add_argument(
        "--self-test", action="store_true",
        help="score the golden expected bullets themselves (must be 100%%); no key needed",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    entries = load_golden(limit=args.limit)

    if args.self_test:
        agg = run_self_test(entries)
        report_aggregate(agg, "self-test (golden expectations scored as output)")
        ok = agg.citation_validity_rate == 1.0 and agg.claim_drop_rate == 0.0
        print("self-test:", "PASS" if ok else "FAIL")
        return 0 if ok else 1

    if not args.model:
        parser.error("--model is required unless --self-test is given")
    models = list(dict.fromkeys(args.model))
    provider, api_key = resolve_provider(models)
    out = args.out or RESULTS_DIR / f"{provider}-bakeoff-{datetime.now(UTC).date()}"
    other_method = [
        path.name for path in sorted(out.glob("pass*.json"))
        if json.loads(path.read_text(encoding="utf-8")).get("method") != METHODS[provider]
    ]
    if other_method and not args.limit:
        raise SystemExit(
            f"{out} holds {', '.join(other_method)} measured by another method. "
            "One results directory is one method: use another --out."
        )
    already = [m for m in models if m in read_pass(out, args.pass_number, provider)["models"]]
    if already and not args.limit:
        raise SystemExit(
            f"{pass_path(out, args.pass_number)} already records {', '.join(already)}. "
            "A pass is never overwritten: use another --pass or --out."
        )
    unrecorded, recorded = [], []
    for model in models:
        print(f"evaluating {model} via {provider} on {len(entries)} entries, "
              f"pass {args.pass_number}")
        calls = run_model(entries, provider, api_key, model)
        report_aggregate(aggregate_calls(calls), f"{model} via {provider}")
        if args.limit:
            print("--limit run: a smoke test, not recorded")
        elif all("error" in call for call in calls):
            print(f"every call to {model} failed: not recorded, so it can be re-run")
            unrecorded.append(model)
        else:
            record_pass(out, args.pass_number, provider, model, calls)
            recorded.append(model)
    if recorded:
        print(f"\nresults: {pass_path(out, args.pass_number)} and {out / 'aggregate.json'}")
    return 1 if unrecorded else 0


if __name__ == "__main__":
    sys.exit(main())
