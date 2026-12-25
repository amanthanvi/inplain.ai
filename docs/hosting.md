# Hosting

GitHub Actions runs the daily crawl and the build, and GitHub Pages serves the
site at <https://inplain.ai>. Chosen on 2026-08-19
([#29](https://github.com/amanthanvi/inplain.ai/issues/29)); the quotas and
limits below were checked against the linked sources that day.

It depends on these settings:

- **Public repository:** makes runners and Pages free (§3).
- **Pages:** source "GitHub Actions", custom domain `inplain.ai`, Enforce HTTPS
  on (§6).
- **Secret `MODEL_API_KEY`:** the model provider's key (§5).
- **Variable `DEPLOY_PAGES`:** `true`. Any other value stops both workflows
  from deploying.
- **Actions permissions:** only GitHub-owned actions are allowed, so a workflow
  that uses any other action cannot run.

---

## 1. The commit→deploy loop (the one fiddly part)

The crawl workflow commits changed `documents/` files and `changes/` records,
then must produce a deploy — without re-triggering the on-push CI workflow or
itself.

**Primary answer — this is a non-problem by design.** GitHub documents that
pushes made with the workflow's default `GITHUB_TOKEN` do not start new
workflow runs:

> "When you use the repository's `GITHUB_TOKEN` to perform tasks, events
> triggered by the `GITHUB_TOKEN` … will not create a new workflow run. …
> if a workflow run pushes code using the repository's `GITHUB_TOKEN`, a new
> workflow will not run even when the repository contains a workflow
> configured to run when `push` events occur."
> — [Triggering a workflow](https://docs.github.com/en/actions/using-workflows/triggering-a-workflow)
> (accessed 2026-08-19)

So: `crawl.yml` checks out, crawls, commits with `GITHUB_TOKEN`, then **builds
and deploys the site in the same run** (via `actions/upload-pages-artifact` +
`actions/deploy-pages`). No second workflow needs to fire, and `ci.yml`'s
`push` trigger stays silent. The documented exceptions to the rule are
`workflow_dispatch`, `repository_dispatch`, and `pull_request` events on a
`GITHUB_TOKEN`-created branch (opened/synchronize/reopened) — none of which
the crawl uses (it pushes to the default branch and opens no PRs). Corollary for T6: **never** swap the crawl's push credential for a PAT
or GitHub App token, or the loop protection disappears (same doc).

**Belt and braces**, both documented in
[Workflow syntax](https://docs.github.com/en/actions/writing-workflows/workflow-syntax-for-github-actions)
(accessed 2026-08-19):

1. `ci.yml` uses `on.push.paths-ignore: ["documents/**", "changes/**"]` so
   that even a credentialed push of crawler output could not trigger CI.
2. Both workflows set `concurrency` (e.g.
   `group: crawl, cancel-in-progress: false`) so a delayed scheduled run can
   never overlap a manual `workflow_dispatch` run and race on the push.

## 2. Schedule reliability vs a daily crawl

GitHub's own docs on the `schedule` event
([Events that trigger workflows](https://docs.github.com/en/actions/writing-workflows/choosing-when-your-workflow-runs/events-that-trigger-workflows),
accessed 2026-08-19):

> "The `schedule` event can be delayed during periods of high loads of GitHub
> Actions workflow runs. High load times include the start of every hour. If
> the load is sufficiently high enough, some queued jobs may be dropped."
> Shortest interval: every 5 minutes. And: "In a public repository, scheduled
> workflows are automatically disabled when no repository activity has
> occurred in 60 days."

Assessment against this product: delays of minutes-to-hours and the occasional
dropped day are **acceptable** — SPEC §8 already concludes "Daily is
sufficient. Policies change a few times a year." A missed crawl is caught by
the next day's run because change detection diffs against the last committed
snapshot, not against "yesterday". `docs/operations.md` §2 covers the 60-day
disable.

## 3. Cost and limits

Everything is free because the repository is public. "The use of standard
GitHub-hosted runners is free: In public repositories."
([About billing for GitHub Actions](https://docs.github.com/en/billing/managing-billing-for-your-products/managing-billing-for-github-actions/about-billing-for-github-actions),
accessed 2026-08-19). GitHub Free serves Pages from public repositories only
([GitHub's plans](https://docs.github.com/en/get-started/learning-about-github/githubs-plans),
accessed 2026-08-19), so on that plan going private takes the site down.

### Pages limits vs this site's scale

From [GitHub Pages limits](https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits)
(accessed 2026-08-19):

| Limit | Value | This site |
|---|---|---|
| Published site size | ≤ 1 GB | tens of text pages; well under 10 MB |
| Bandwidth | *soft* 100 GB/month | text/HTML at this readership: orders of magnitude of headroom |
| Builds | *soft* 10/hour | ≤ ~2/day (daily crawl + occasional CI deploy) |
| Deployment timeout | 10 minutes | static copy of a small tree; seconds |

Also relevant from the same page: Pages may not be used as free hosting for a
primarily commercial/SaaS site — inplain.ai has no billing and no accounts
(SPEC §2), so this is a public-interest content site and compliant.

## 4. Fallback: Cloudflare Pages

Free-plan limits
([Cloudflare Pages limits](https://developers.cloudflare.com/pages/platform/limits/),
accessed 2026-08-19): 500 builds/month, 1 concurrent build, 100 custom domains
per project, 20,000 files/site, 25 MiB/file. Static asset requests are "free
and unlimited" on both free and paid plans
([Pages Functions pricing](https://developers.cloudflare.com/pages/functions/pricing/),
accessed 2026-08-19).

**Not chosen:** its one advantage here is unlimited bandwidth, which tens of
text pages do not need, and it costs a second deploy target and credential. It
is the fallback if Pages bandwidth ever becomes a constraint. Switching is a
re-point, because the artifact is a static `_site/` directory either way.

## 5. The single secret

The model provider's API key is the **GitHub Actions repository secret**
`MODEL_API_KEY`, injected only into the summarize step's environment.
Repository secrets are redacted from logs
([Using secrets in GitHub Actions](https://docs.github.com/en/actions/security-for-github-actions/security-guides/using-secrets-in-github-actions),
accessed 2026-08-19); limits are 100 secrets/repository, 48 KB each
([Understanding GitHub secret types](https://docs.github.com/en/code-security/getting-started/understanding-github-secret-types),
accessed 2026-08-19) — we need one. It is never written to `documents/`,
`changes/`, or `_site/`. No other secret exists: the site is static and the
crawler authenticates to nothing.

Fork safety: "With the exception of `GITHUB_TOKEN`, secrets are not passed to
the runner when a workflow is triggered from a forked repository"
([using secrets in GitHub Actions](https://docs.github.com/en/actions/security-for-github-actions/security-guides/using-secrets-in-github-actions),
accessed 2026-08-19) — so a fork PR can never see `MODEL_API_KEY`; keep the
summarize step out of any `pull_request`-triggered workflow regardless, so it
never even attempts to run without it.

## 6. Custom domain

The DNS zone is on Cloudflare. The records, from
[Managing a custom domain for your GitHub Pages site](https://docs.github.com/en/pages/configuring-a-custom-domain-for-your-github-pages-site/managing-a-custom-domain-for-your-github-pages-site)
(accessed 2026-08-19):

- Apex A: `185.199.108.153`, `185.199.109.153`, `185.199.110.153`,
  `185.199.111.153`
- Apex AAAA: `2606:50c0:8000::153`, `2606:50c0:8001::153`,
  `2606:50c0:8002::153`, `2606:50c0:8003::153`
- `www` CNAME: `amanthanvi.github.io`

Keep them **DNS-only (grey cloud)**: Cloudflare's proxy answers with its own
certificate, which can stall GitHub's. The domain is verified on the GitHub
account, which prevents a takeover.

The site's URLs are root-absolute (`/changes/…`), so it only works at the root
of a domain, not under `amanthanvi.github.io/inplain.ai/`.

---

## 7. Recommendation and runbook

Completed: this is the plan the site went live by, not work to do.

**Recommendation:** GitHub Actions (scheduled crawl + build, one repo secret)
+ GitHub Pages (site + Atom feeds) on the custom domain, deployed from the crawl
workflow via `actions/deploy-pages`. Cloudflare Pages held as fallback only.
No new accounts, no new platforms, $0/month in the public endgame.

### Agent can do now (repo private)

1. T6 writes `.github/workflows/ci.yml` (on `push`, with
   `paths-ignore: ["documents/**", "changes/**"]` and a `concurrency` group)
   and `crawl.yml` (`schedule: "17 4 * * *"` + `workflow_dispatch`, its own
   `concurrency` group; permissions `contents: write`, `pages: write`,
   `id-token: write`).
2. `crawl.yml` sequence: checkout → crawl → commit with `GITHUB_TOKEN` →
   detect → summarize (`MODEL_API_KEY` env) → build `_site/` → **while
   private:** `actions/upload-pages-artifact` only (deploy step gated on
   repo visibility or a `DEPLOY_PAGES` repo variable, so the same workflow
   works in both states).
3. Verify in a run's logs that the crawl's push starts no new workflow run
   (the §1 guarantee, observed rather than trusted).
4. Keep `_site/` gitignored (already in CONVENTIONS).

### Owner must do

5. Create the `MODEL_API_KEY` repository secret (Settings → Secrets and
   variables → Actions) once R2 picks the provider.
6. Complete #8: rotate/revoke the live Clerk `sk_live` key (and any other
   credential in history). The git-history rewrite was already executed on
   2026-08-03; rotation also makes harmless the six pre-rewrite
   `refs/pull/1..6/head` refs GitHub keeps. **Hard gate for step 8.**
7. Verify `inplain.ai` as a custom domain on the GitHub account
   (Settings → Pages → verified domains) *before* any DNS change, per §6.
8. Flip the repository to **public** (Settings → General → Change visibility)
   — only after step 6.

### After going public

9. (owner — repo admin) Enable Pages: Settings → Pages → Source: **GitHub Actions**; set the
   `DEPLOY_PAGES` variable (or equivalent gate) so `crawl.yml`'s deploy step
   runs; trigger `workflow_dispatch` and confirm the site serves at
   `amanthanvi.github.io/…`.
10. Set the custom domain `inplain.ai` in Pages settings (writes the CNAME
    association), then in Cloudflare DNS (owner): replace the Vercel A records
    with the four Pages A + four AAAA records, repoint `www` to
    `amanthanvi.github.io`, DNS-only. (Owner access required.)
11. (owner — repo admin) Once the cert is issued, tick **Enforce HTTPS** (may take up to 24 h to
    be offered).
12. Confirm the site, Atom feeds, and old deep links; then (owner) remove the
    domains from the Vercel project and delete the project.
13. Watch the next two scheduled runs end-to-end: crawl → commit → deploy,
    no CI re-trigger, no overlap.
