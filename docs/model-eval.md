# R2 — Model and provider for cited summaries (measured)

Production runs `deepseek-v4.1-flash`, with `gpt-6-luna` as its outage
fallback, on OpenCode Go. Four measurements on the golden set (`eval/golden/`,
17 entries) follow, newest first.

August's replies were not kept. Its aggregate file
(`git show d849c45:eval/results/openrouter-bakeoff-2026-08-21.json`) lacks pass 3
for `google/gemini-3.7-flash` and `deepseek/deepseek-v4-flash-0731`, 34 of the
444 calls, so their three-run figures below cannot be recomputed.

## 2026-12-25: `deepseek-v4.1-flash`, fallback `gpt-6-luna`, on OpenCode Go

The brief was free or nearly free models without losing quality. Both run on a
flat-rate OpenCode Go plan, so a summary has no marginal cost. At list price
they cost about $0.23 and $0.10 a year at the current rate (about 235 distinct
changes), against about $5.40 for `x-ai/grok-4.7`, whose price rose to
$2/$6 per million tokens.

**A valid Citation does not make a claim true.** The rubric below ranks by
Citation validity, which cannot see an invented consequence or a moved sentence
reported as new. `qwen/qwen3.7-flash` scores 99.4% on it, and blind readers
would have published only 17 of its 34 summaries. So this pick adds a blind
read: the source diff and unlabelled summaries, shuffled per entry, scored for
accuracy, completeness, clarity and "would you publish this unedited".

| Model | Gate: valid, lost replies | Would publish: pass 1 | Pass 2 | Pass 2, second judge | List $/yr |
|---|---|---|---|---|---|
| **`deepseek-v4.1-flash`, effort low** | 271/271, 0/51 | 15/17 | 14/17 | 16/17 | $0.23 |
| **`gpt-6-luna`** | 228/228, 0/51 | 16/17 | 15/17 | 17/17 | $0.10 |
| `x-ai/grok-4.7` (was primary) | 502/502, 0/51 | 27/34 (read twice) | 17/17 | 17/17 | $5.40 |
| `google/gemini-3.8-flash` (was fallback) | 187/187, 0/51 | 16/17 | 15/17 | 14/17 | $0.93, double from 2027 |
| `kimi-k3.1-pro` | 101/101, 0/17 | 16/17 | | | $6.40 |
| `glm-5.3-flash`, effort low | 103/103, 0/17 | 13/17 | | | $0.11 |
| `qwen3.8-flash` | 128/128, 0/17 | 13/17 | | | $0.38 |
| `kimi-k3.2-flash`, effort low | 157/157, 0/34 | 13/17 | | | $0.22 |
| `claude-haiku-5-5` | 168/168, 0/34 | 12/17 | | | $0.17 |

- **DeepSeek or Luna:** the golden set could not separate them, so both wrote
  the 30 real Change records that were waiting. On the 29 both completed, two
  judges found them equally publishable, and DeepSeek more complete:

  | Judge | Would publish: DeepSeek, Luna | Accuracy | Completeness | Preferred: DeepSeek, Luna, tie |
  |---|---|---|---|---|
  | `claude-opus-5-6` | 25/29, 25/29 | 4.31, 4.62 | 4.76, 4.24 | 15, 14, 0 |
  | `qwen4-max` | 27/29, 27/29 | 4.76, 4.79 | 4.86, 4.38 | 15, 7, 7 |

- **What is given up:** Grok is more complete and more often publishable on the
  golden set. It was not run on the real records.
- **Lost replies happen on the largest diffs.** DeepSeek lost 1 of the 30 real
  records. Asked three more times each for the three largest, each model lost
  1 of 9: DeepSeek by thinking to the output cap, Luna by malformed JSON. The
  next daily run retries such a record.
- **Lost before the read:** `hy4-flash` and `glm-5.3` ran out of output tokens
  while thinking (5/17 and 4/17 replies), `muse-ember-1.1` lost 1/17,
  `mimo-v2.6-flash` had 3 invalid Citations in 280, and `minimax-m3.1-flash`
  timed out. DeepSeek and Kimi Flash each lost 1/17 at default effort and none
  at `low`, so production sends DeepSeek `reasoning_effort: low`.
- **Limits:** the golden set has 17 entries, 12 of them constructed. The judges
  are models, not people: `claude-opus-5-6` throughout, and `qwen4-max` as a
  second vendor on pass 2 and the real records. Verdicts vary between passes
  (Grok: 27/34, then 17/17), so a difference of one or two summaries means
  nothing.

**Headlines: `deepseek-v4.1-flash` alone, no fallback.** `inplain.brief` marks
each point as news or not. It was measured on 35 published changes whose points
had been checked by hand against both full versions.

| Who decides | Real news kept | Old points called new |
|---|---|---|
| DeepSeek, first instructions | 42/55 | 7/60 |
| DeepSeek, and a new "last updated" date never counts | 42/55 | 1/60 |
| Luna, with the same rule | 46/55 | 9/60 |
| News only if both say so, same rule | 40/55 | 1/60 |
| **DeepSeek, current instructions and rule** | **50/59** | **1/60** |

The last row ran after two of the changes gained points the first summaries had
missed. Its one mistake is a table our copy of the page had garbled. It agreed
with the checked answer on whether a change is important in 31 of 35.

A second look didn't help: asked to disprove DeepSeek's points by quoting the
policy, Luna missed the one real mistake and rejected two true points. The
instructions were written with some of these changes in view, so expect new ones
to score a little lower.

**The whole change is read.** The Hunk budget was 45,000 characters and cut 10 of
110 changes short. At 200,000 every change so far fits. DeepSeek read the four
longest it was tried on (50,000 to 168,000 characters) in 32 to 96 seconds with
no invalid citation, and found most of what the short read had missed.

**Free endpoints considered and not used** (providers' own pages, 2026-12-25):
OpenCode's free chat models may only be called from OpenCode itself. NVIDIA's
free endpoints forbid production use. `z-ai/glm-5.3:free` on OpenRouter is
withdrawn on 2026-12-31. GitHub Models closed in July. Google's free tier and
OpenRouter's other free models (Gemma 4, Flint 1.1) were not measured, for want
of a key.

**If Go stops being an option** (its docs ask for "typical coding agent
traffic", and this is about one small request a day): the same two models are
sold per token at `https://opencode.ai/inference/openai/v1` and on OpenRouter,
at about the list prices above.

Raw results: `eval/results/opencode-go-2026-12/` (`pass1`-`3` for the shipped
pair, `blind-judging.json` for every verdict). Passes 1 and 2 were sent by a
screening script with the same request body, pass 3 by this harness.

## 2026-10-24 re-measure on the production prompt: the pick stands

Audit #40 item 4, accepted by the owner. The harness no longer has its own
prompt or gate: `eval/run_eval.py` imports `SYSTEM_PROMPT`, `build_prompt`,
`select_hunks` (the Hunk budget, 45,000 characters then), `parse_bullets`,
`review_bullets` and `MAX_OUTPUT_TOKENS` from `inplain/summarize.py`. Each
golden entry is sent as production would send that record: the system prompt, the
Company's display name, the nonce fence, and the budgeted Hunk prefix with its
partial-coverage note. Citations are scored against the Hunks the model was
shown. Everything else is September's method (temperature 0, 3 retries, 4-way
parallel, provider pinned with fallbacks off, plus `data_collection: deny` as
production sends it). The four clean finalists from September were measured:
passes 1 and 2 on all four, and pass 3 on the three still clean after two
passes. 187 calls, no call failures, every call served by the pinned
provider. Raw results: `eval/results/openrouter-production-prompt-2026-10/`.
The calls ran before #84 added the whole-word quote rule to the gate. All 187
stored replies were then re-scored with the stricter gate, and every score
is identical.

| Model | Runs | Validity (valid/total citations) | Parse fails | Coverage (of all / of shown Hunks) | Mean latency (median, max) | Cost measured | $/yr at 300 summaries |
|---|---|---|---|---|---|---|---|
| `x-ai/grok-4.7` | 3 | **100.0%** (502/502) | 0/51 | 92.1% / 96.9% | 21.5s (6.7s, 157s) | $0.942 | $5.54 |
| `google/gemini-3.8-flash` | 3 | **100.0%** (187/187) | 0/51 | 87.5% / 92.3% | 5.7s (4.0s, 16s) | $0.203 | $1.19 |
| `google/gemini-3.7-flash` | 3 | **100.0%** (180/180) | 0/51 | 87.0% / 91.8% | 6.6s (4.4s, 21s) | $0.231 | $1.36 |
| `qwen/qwen3.7-flash` | 2 | **99.4%** (164/165) | 0/34 | 87.4% / 92.2% | 24.4s (18.8s, 72s) | $0.015 | $0.13 |

- **Coverage is lower than September for everyone, mostly because of the
  budget.** The Stripe golden entry (110k characters) now sends 2 of its 11
  Hunks, as production would, so no model can cover more than 2/11 of it.
  Coverage of the Hunks shown is in the second figure. The ranking is
  unchanged: Grok is about five points ahead of the field.
- In the Stripe and Google entries, 22 context arrays repeat a line that a
  neighbouring Hunk removes, which `inplain/detect.py` no longer produces. They
  stay, because every result here was measured on them.
- `qwen/qwen3.7-flash` produced one invalid citation (pass 2,
  `constructed-negation-sell-to-share`: one of a claim's two quotes failed, so
  that claim was dropped). It therefore missed pass 3, as in September's method.
- Grok's slowest call took 157 s (September: 136 s). That is still inside
  `summarize.py`'s 300 s request timeout.
- Grok's metered cost rose from $3.34 to $5.54 a year, about half of it from
  longer output (1,600 to 2,440 tokens a call, 1,870 of them reasoning) and
  half from its price, which went from $1.60/$4.80 to $2/$6 per million tokens.
  September's table says $4.18 because it uses list prices, without the cache
  discount.
- This time Gemini ran on OpenRouter's own credits (`is_byok: false` on every
  call), not on an attached Google key, so its cost is on OpenRouter's meter.

**By the rubric (validity, then parse reliability, then coverage, then
latency), the winner and the fallback do not change: primary `x-ai/grok-4.7`,
outage fallback `google/gemini-3.8-flash`.** On the production prompt the
fallback no longer needs September's judgement call: Gemini 3.8 Flash ranks
above 3.7 on both coverage and latency, and Qwen drops out on validity. No
model id in `summarize.py` was changed.

Spend: OpenRouter key usage went from $1.6425 to $3.7864 ($2.14), against a
$3 cap. That includes a 2-entry smoke test of each model. The per-call costs
recorded in the pass files add up to $1.39. The rest of the meter movement is
not explained by these calls: none was retried, and every reported cost equals
its upstream cost.

## 2026-09-27 re-run: the measured pick is `x-ai/grok-4.7`, fallback `google/gemini-3.8-flash`

Resolves issue #36 and closes the "provisional" status SPEC §11 carried since
August. Seven candidates released or repriced since the August bake-off
(issue #35) and the three August controls were measured on the same harness,
brought up to the August method first (PR #47): temperature 0 (omitted for `openai/gpt-6-luna` and
`anthropic/claude-sonnet-5`, which reject non-default sampling), 12,000 max
tokens, 3 retries, 4-way parallel, and **the provider pinned per model with
fallbacks off**, with the served provider recorded on every call. Raw results
per pass: `eval/results/openrouter-bakeoff-2026-09/pass{1,2,3}.json`, plus
`aggregate.json`. Total spend: **$1.33 on OpenRouter's meter plus about
$1.13 billed by Google directly**, because the two Gemini models ran on the
Google API key attached to the owner's OpenRouter account (`is_byok: true`
in the results); about $2.46 in all, against the $10 ceiling. The same
applies in production: the Gemini fallback works only while that Google key
stays attached to the OpenRouter account whose key is `MODEL_API_KEY`.

Passes: pass 1 on all ten; pass 2 on the eight with no parse failure and at
least 99% validity; pass 3 on the four with a clean sheet after two passes.

| Model | Runs | Validity (valid/total citations) | Parse fails | Coverage | Mean latency | $/yr at 300 summaries |
|---|---|---|---|---|---|---|
| `x-ai/grok-4.7` | 3 | **100.0%** (528/528) | 0/51 | 99.6% | 18.2s | $4.18 |
| `qwen/qwen3.7-flash` | 3 | **100.0%** (209/209) | 0/51 | 94.3% | 30.7s | $0.14 |
| `google/gemini-3.7-flash` | 3 | **100.0%** (197/197) | 0/51 | 92.2% | 3.7s | $1.51 |
| `google/gemini-3.8-flash` | 3 | **100.0%** (198/198) | 0/51 | 92.1% | 4.7s | $1.82 |
| `qwen/qwen3.8-flash` | 1 | **100.0%** (93/93) | 2/17 | 88.2% | 41.1s | $0.56 |
| `deepseek/deepseek-v4.1-flash` | 2 | **99.6%** (262/263) | 0/34 | 99.4% | 29.5s | $0.64 |
| `anthropic/claude-sonnet-5` | 2 | **99.6%** (228/229) | 0/34 | 97.5% | 8.0s | $4.98 |
| `openai/gpt-6-luna` | 2 | **99.5%** (219/220) | 0/34 | 96.6% | 5.7s | $0.17 |
| `xiaomi/mimo-v2.6-flash` | 2 | **98.7%** (374/379) | 0/34 | 99.2% | 19.2s | $0.19 |
| `minimax/minimax-m3` | 1 | **95.2%** (120/126) | 1/17 | 90.5% | 11.3s | $0.81 |

Notes on the field:

- `x-ai/grok-4.7` was the only model with **zero defects of either kind over
  three passes and 528 citations** while also citing 99.6% of Hunks. Its mean
  latency hides a long tail: median 4.5 s, slowest call 136 s. That is inside
  the crawl's 30-minute budget for a day's records, and `summarize.py`'s
  request timeout is 300 s so one slow call is not misread as an outage.
- `google/gemini-3.8-flash` and `google/gemini-3.7-flash` were equally clean
  and are the fastest in the field (medians around 3 s), but cover about 92%
  of Hunks: the summaries are thinner. 3.8 is preferred over 3.7 as the newer
  snapshot at the same price. Google's promo price doubles on 2027-01-01.
- `qwen/qwen3.7-flash` was clean again (as in August, near enough) at 14
  cents a year, but takes 30 s a call with 2,500 reasoning tokens and offers
  no structured outputs.
- `anthropic/claude-sonnet-5`, the provisional production default since
  August, measured 228/229 with no parse failures: good, but not better than
  the winners, and the most expensive. This settles the transport question:
  Anthropic-direct had no measured justification, and production now runs
  through OpenRouter.
- `deepseek/deepseek-v4.1-flash` could not be served by DeepSeek's own
  endpoint: the account's no-training guardrail removes it, and with
  fallbacks off there is no endpoint. Re-measured pinned to Fireworks:
  262/263, slow (29.5 s mean). `xiaomi/mimo-v2.6-flash` cites 99.2% of Hunks
  but has five invalid citations. `minimax/minimax-m3`, the August fallback,
  dropped to 95.2% on its now-pinned first-party endpoint.

Decision, by the August rubric (validity, then parse reliability, then
coverage, then latency; cost only breaks near-ties): **primary
`x-ai/grok-4.7` pinned to `xai`; outage-only fallback
`google/gemini-3.8-flash` pinned to `google-ai-studio`.** Cost did not enter:
the whole field costs $0.14 to $4.98 a year.

Decided by the lead under the owner's delegation (2026-09-27).

## Method

- **Prompt and scoring were `eval/run_eval.py`'s own** for the August and
  September runs: a single-turn prompt, every Hunk sent, and a copy of the
  citation gate that a test pinned to the one T3 publishes through. The
  harness now imports the prompt, the Hunk budget and the gate from
  `inplain/summarize.py` (see the production-prompt re-measure), so those
  earlier figures were measured on a prompt production never sent.
- Driven through OpenRouter chat completions at `temperature 0`,
  `max_tokens 12000`, 3 retries on 429/5xx/timeout, 4 entries in parallel.
- **Pass 1**: all 18 candidates × 17 entries. **Pass 2**: 7 finalists, repeated.
  **Pass 3**: the 3 clean-sheet finalists, repeated again. Repeats exist because
  a single pass cannot distinguish a real ceiling from one flaky generation —
  and it mattered: two models that looked imperfect in pass 1 scored 100% in
  pass 2.
- **Total spend: $1.46** (OpenRouter's own meter), against a $10 ceiling.

The metric that decides is **citation validity**: the share of citations whose
quote appears verbatim (whitespace/case-tolerant) on the *side* of the *hunk*
the claim names. T3 drops any claim that fails it, so a model that paraphrases
when quoting does not produce something worse — it produces *nothing*.

## August results (2026-08-21), aggregated across every pass

Ranked by validity, then parse reliability, then coverage.

| Model | Runs | Validity (valid/total citations) | Parse fails | Coverage | Latency |
|---|---|---|---|---|---|
| **google/gemini-3.7-flash** | 3 | **100%** (188/188) | **0/51** | 92% | **3.4s** |
| minimax/minimax-m3 | 2 | 100% (235/235) | 2/34 | 93% | 7.5s |
| deepseek/deepseek-v4-flash-0731 | 3 | 100% (208/208) | 2/51 | 92% | 60s (see below) |
| x-ai/grok-4.6 | 1 | 100% (181/181) | 0/17 | 100% | 17.8s |
| openai/gpt-5.6-terra | 1 | 100% (123/123) | 0/17 | 94% | 4.5s |
| google/gemini-3.1-pro-preview | 1 | 100% (77/77) | 0/17 | 92% | 16.1s |
| meta/muse-glimmer-30b | 1 | 100% (90/90) | 0/17 | 95% | 24.0s |
| moonshotai/kimi-k2.6 | 1 | 100% (87/87) | 1/17 | 91% | 33.7s |
| meta-llama/llama-4-maverick | 1 | 100% (82/82) | 1/17 | 89% | 10.3s |
| z-ai/glm-5.3 | 1 | 100% (59/59) | 4/17 | 76% | 44.8s |
| deepseek/deepseek-v4-pro-0813 | 1 | 100% (18/18) | 7/17 | 59% | 25.0s |
| **qwen/qwen3.7-flash** | 3 | 99.4% (160/161) | **0/36** | 94% | 15.2s |
| openai/gpt-5.6-luna | 2 | 99.0% (207/209) | 1/34 | 96% | 5.5s |
| openai/gpt-5.4-nano | 1 | 98.8% (164/166) | 0/17 | 99% | 6.0s |
| z-ai/glm-4.7-flash | 2 | 98.3% (114/116) | 2/34 | 92% | 35.1s |
| google/gemini-3.5-flash-lite | 1 | 98.2% (54/55) | 0/17 | 93% | 1.4s |
| mistralai/mistral-small-2603 | 1 | 91.4% (149/163) | 0/17 | 96% | 4.4s |
| meta/muse-spark-1.2-contributor | 1 | — | 17/17 | — | — |

Two defect classes, and they are not equally bad:

- **An invalid citation** is the failure this product exists to prevent. It
  never publishes (T3 drops the claim), but a model that produces them wastes
  the spend and thins the summary.
- **A parse failure** (reply was not the required JSON) is recoverable noise:
  the record stays unsummarised and retryable, and the site publishes it
  honestly summary-less. Annoying, not dangerous.

`meta/muse-spark-1.2-contributor` returned HTTP 404 on every call — it requires
an account-level data-sharing opt-in we have not enabled. Not a quality result;
excluded, with `meta/muse-glimmer-30b` substituted.

## August's pick (superseded)

**`google/gemini-3.7-flash` on OpenRouter, outage fallback
`minimax/minimax-m3`.** Gemini was the only model with no defect of either kind
over three passes, at 3.4 s a call.

- **The frontier tier bought nothing.** `grok-4.6`, `gpt-5.6-terra` and
  `gemini-3.1-pro-preview` scored perfectly, and so did a model at a fraction
  of their price. Quoting verbatim inside strict JSON is solved well below the
  frontier.
- **Cost eliminated nothing.** A call averaged 2,671 input and 1,636 output
  tokens (median 432 and 804, largest input 21.9k), so 300 summaries a year
  cost between $0.09 and $7.49. Gemini was on a promotion: at the price Google
  lists from 2027-01-01, $1.50/$7.50 ([Gemini pricing][c]), it costs $4.88.
- **Avoid**, on measured evidence: `mistralai/mistral-small-2603` (91.4%
  validity: it paraphrases when quoting), `deepseek/deepseek-v4-pro-0813` (7/17
  parse failures), `z-ai/glm-5.3` (4/17, and 45 s a call) and
  `deepseek/deepseek-v4-flash-0731` (one call took 124 s).

## OpenRouter operational notes

Verified against OpenRouter's docs, accessed 2026-08-21:

- **Pin the provider.** OpenRouter load-balances across providers serving the
  same model by default, weighted by price — so an unpinned request can hit a
  different backend (and a different quantization) run to run. For a
  reproducible eval and a stable production path, send
  `"provider": {"order": ["<provider>"], "allow_fallbacks": false}`, or use
  `"sort": "price"` / the `:floor` suffix for deterministic cheapest-provider
  routing ([provider routing][e]).
- **Exclude providers that train on prompts.** Policy is per-provider;
  `"provider": {"data_collection": "deny"}` per request, or the account-wide
  privacy setting, keeps prompts away from training-enabled backends.
  `"zdr": true` restricts to zero-data-retention endpoints
  ([privacy and logging][f]). Our hunks are public policy text, so this is
  hygiene rather than a confidentiality requirement — but it costs nothing.
- **Fees**: OpenRouter passes provider token pricing through with no inference
  markup; it charges about 5.5% (min $0.80) on credit purchases, 5% for USDC
  ([FAQ][d]). On a $5/year workload the purchase fee dominates the inference
  cost, which is another way of saying the cost question is closed.
- **`require_parameters` is not sent.** Paired with `temperature`, it leaves
  the models that reject sampling parameters no endpoint. For those,
  `temperature` is left out instead.

Going direct to Google instead of through OpenRouter is equally defensible for
a single-model deployment — one fewer hop, no purchase fee. OpenRouter earns
its place here by making the *fallback* free: one key and one API shape reach
both the primary and a different-vendor backup, where going direct would need a
second vendor account and a second code path.

[c]: https://ai.google.dev/gemini-api/docs/pricing "Google Gemini API pricing, accessed 2026-08-21"
[d]: https://openrouter.ai/docs/faq "OpenRouter FAQ — fees, accessed 2026-08-21"
[e]: https://openrouter.ai/docs/features/provider-routing "OpenRouter provider routing, accessed 2026-08-21"
[f]: https://openrouter.ai/docs/features/privacy-and-logging "OpenRouter privacy and logging, accessed 2026-08-21"
