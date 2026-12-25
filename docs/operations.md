# Operations

There is no server. The daily `crawl` workflow is the runtime
(`.github/workflows/README.md`; `ci.yml` also deploys on a push to `main`),
so there are exactly two signals a human ever has to act on.

## 1. The pinned issue "Scheduled crawl failing" opens

The `alert-on-failure` job creates or updates it whenever a `crawl` run goes
red, or when the summarize step reports `summarize_failed=true`. A partial
crawl (some Documents unreachable) is a success by design and does not open
it, so a red run means something systemic.

1. Open the run link in the issue. The issue says how far the run got: whether
   the archive was pushed, what happened to the summaries, and whether the
   site deployed.
   `gh run view <id> --log-failed` shows a failing step, but not a summarize
   failure, which leaves the run green: read the summarize report instead.
2. Read the step:
   - **Install, crawl or detect failed:** the archive was not pushed. Nothing
     was lost; the next run diffs across both days. Fix the cause on a
     `ticket/*` branch through a pull request, then re-run with
     `gh workflow run crawl --ref main`.
   - **Push failed:** for example a concurrent push to `main` that the
     run's rebases (before detect, and before the summaries push) did not
     absorb, or a rebase conflict with a hand edit. Start a new
     run with `gh workflow run crawl --ref main`; GitHub's "Re-run jobs"
     replays the same stale commit and fails the same way.
   - **Build failed on a record:** `python -m inplain.site` refuses a whole
     build over one invalid Change record (all-or-nothing). Fix or remove
     the record through a pull request; the archive is already safe.
   - **Summarize warning only:** the archive and site are fine, and the
     records are published honestly summary-less and retried next run.
     Check the `MODEL_API_KEY` secret (an OpenCode Go key) and the plan's
     status and allowance. `withdrawn=<model>` in the summarize report means
     the plan dropped the primary model and the fallback is doing its work:
     measure a replacement (`docs/model-eval.md`).
     Exit code 124 in the warning means summarize ran out of time: what it
     finished is published, and the next run does the rest.
     A record whose paid reply produced no summary (an unusable reply, no
     Valid citation) counts it in its `summary_attempts`; after three it
     is no longer sent and stays summary-less, and every run alerts and
     names it (`capped=<id>` in the summarize report). Fix the cause, then
     delete that key from `changes/<id>.json` through a pull request to
     retry it.
3. The issue is not closed automatically. Close it once one run after the
   latest alert has pushed the archive, run summarize and deployed the site,
   whichever of them failed. The summarize report must show `failed=0` and no
   `aborted`, `capped` or `withdrawn`. If any alert on the issue says
   summaries failed, it must also show `written` above 0: a run with nothing
   eligible proves nothing. Do not go by a green run, which stays green when
   summaries fail or are skipped for want of a key.

## 2. GitHub says the schedule was disabled

In a public repository GitHub disables scheduled workflows after 60 days
without repository activity, and emails the owner. Bot commits do not
reliably count as activity.

1. Actions tab → `crawl` → **Enable workflow**.
2. Run it once by hand (`gh workflow run crawl --ref main`) to catch up.
3. Human activity (commits, issues) keeps the clock from running out.

## Things that never need a human

- Two runs cannot overlap: the `crawl` concurrency group queues a delayed
  scheduled run behind a manual one.
- The crawl's push uses `GITHUB_TOKEN`, so it starts no workflow run and can
  never loop. Do not replace it with a personal access token.
- A run that hangs is killed after 30 minutes. GitHub records that as
  cancelled, not failed, and the alert job reacts to both, so it opens the
  same issue.
