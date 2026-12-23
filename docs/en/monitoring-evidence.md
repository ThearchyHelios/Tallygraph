English | [Simplified Chinese](../zh-CN/monitoring-evidence.md)

# Verify attribution from a monitoring check

Read the [monitoring validation record and limits](monitoring-validation.md).

In Monitoring, choose the metric, complete object scope and two reporting periods. Check the numerator, denominator, deductions, business calendar and independent calculation before inspecting the attribution. Reassessment creates a separate run under the chosen definition and preserves the original report. Without a stable source version, a reassessment reads currently available data and later backfills can change the result.

A completed run has its own report revision, fact bundle and input snapshot. Facts distinguish parent objects, dimensions, members and algorithms. A percentage-point change is the difference between two percentages. Positive contributions may offset negative ones. Each dimension or factor breakdown explains the same total change, so keep the breakdowns separate. Unallocated deductions and residuals appear separately.

In an isolated backend test environment, run `python -m pytest tests/test_monitoring_facts.py tests/test_monitoring_check_sheet.py tests/test_diagnosis_handoff.py`. The server starts with an authorized report and verifies the artifact's ownership and contents before following field names and array indexes to an item. Older reports missing this evidence are historical only. If a newer report loses an artifact, restore the matching local version or start a fresh check.

## Decide whether a claim has support

- **Observations** describe two readings and their verification status. An observation-only report identifies gaps. Its breakdown cannot establish a business cause.
- **Contributions and rankings** require a single reconciled group. Compare contributions in the direction of total change. The opposite direction offsets it. Equal leaders share first place. Truncation, an unallocated amount or a residual group prevents a full ranking.
- **Contemporaneous events** establish a record for the relevant object and window. Only complete coverage supports a zero-hit finding. Field confirmation requires a human review.

The summary model can select short, supported references. A wrong object, unit, period or broken reference triggers a deterministic fact card. If the model output looks wrong, rerun the check in deterministic mode. Retest with `python -m pytest tests/test_monitoring_claim_policy.py tests/test_monitoring_bound_summary.py`.

## Cross-check views

In attribution details, expand an evidence row with Enter or Space. Verify the object, period, time zone and definition before checking the algorithm and individual evidence items. Users with full access see snapshots and item paths for this run. Restricted users receive only permitted summaries. Distinguish an unqueried event source, incomplete coverage and a complete search with no matches. Calendar and source versions appear separately. Without a data version, source stability after backfills is unknown.

Briefings show the top three items. Weekly reports list observations and incidents by period without adding percentage points across dates. Follow-up questions use the original check by default. Allowing additional read-only exploration saves separate references. Compare a reassessment with its original run ID. Human confirmation requires evidence and a review. Recovery is recorded independently.

Refresh after any role, source grant or field policy change. Old links, chats, jobs and downloads require current authorization. If evidence is incomplete, run a fresh check. Retest direct reads, history, follow-ups, revocation and weekly reporting with `python -m pytest tests/test_monitoring_projection.py tests/test_monitoring_check_sheet_regressions.py`. For rollback, disable model presentation and retain quality gates and deterministic checks. Diagnostic exports retain protocol v1.

## Historical reports and changes in access

After reassessment, choose **Compare original check** to view both runs' scopes, periods, readings and definitions. Comparison reloads the original under the current identity and stops if source access is unavailable. Invalid reports cannot support new watches, further investigations or adoption of an action. Reload after identity, role or group changes. Returning to the window also triggers verification.

- After a database upgrade, reports that lack per-claim evidence retain their original content with a historical notice. Reassess under the original rules if the required verification inputs are complete.
- Some V2 evidence bundles lack a connection revision. Rerun the check if source ownership cannot be established. A changed upload batch leaves the older report view-only. Replacing the connection, revoking authorization, disabling the source or losing the watch execution identity prevents reuse.
- A watch version fixes its source and read scope. Changes to row rules, masking or connections block old-scope data in lists, weekly reports, reviews, jobs and observation history. Conflicting scopes across versions hide the entire watch. Create another under the new permissions.
- [Investigations](investigations.md), [cases](monitoring-cases.md) and [scenarios](monitoring-scenarios.md) have separate switches. Disabling them retains revisions and review logs.

## Repeat the public synthetic evaluation

Start at the repository root in an isolated environment with project dependencies installed. Use a fresh temporary output directory. The tests manage their own application database and data directory.

```bash
cd backend
unset AGENTLAB_TEST_DATABASE_URL AGENTLAB_DATABASE_URL AGENTLAB_DATABASE_DIRECT_URL AGENTLAB_CHECKPOINT_URL
unset OPENAI_API_KEY OPENAI_BASE_URL ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
export AGENTLAB_DISABLE_DOTENV=1 AGENTLAB_SCHEDULER=0
export PYTHONPATH="$PWD:$PWD/../packages/harness/src:$PWD/../packages/sdk-py/src"
work=$(mktemp -d)
export MONITORING_SYNTHETIC_PACKET="$work/fixtures"
export MONITORING_BENCHMARK_OUT="$work/comparison.json"
python -m pytest tests/test_monitoring_three_mode_eval.py tests/test_monitoring_projection_scoring.py tests/test_final_summary_scoring.py
python ../scripts/score-monitoring-projections.py "$work/fixtures/candidates.json" "$work/fixtures/references.json" "$work/fixtures/labels.json" > "$work/scores.json"
```

Both industries run in deterministic, assisted, autonomous, adversarial and model-unavailable conditions. After candidates are frozen, a separate session reads the official results as the same principal. A separate process scores the text and individual claims. Identity, revision, cutoff, confirmation records and costs must agree. Query snapshots, business source requests and model calls have separate counts. Incomplete or unpriced calls have unknown cost. A rate with no applicable questions is null. Missing, incorrect or extra runs produce a nonzero exit code.

For a blind evaluation, split questions by customer, object family and time. Keep all revisions of one incident together. Freeze permissions, cutoff, definition, managed model, calendar, prompts, budget and input snapshots. Give the execution environment only questions and permitted data. Reviewers keep the registry, answers, counterexamples and confirmation labels separately. Collect candidates and authorized views before scoring in isolation without business database access. Field reviewers should assess open-ended explanations and retain disagreements and gaps. Controlled substitutes cannot demonstrate real model quality, cost or field outcomes.

For browser regression, build the frontend and set `AGENTLAB_EVIDENCE_DIST` to its absolute output path. From `backend`, run `python -m pytest tests/test_monitoring_evidence_browser.py`. It checks minimal historical reports, individual rows, exact agreement between displayed and scored text, reassessment and clearing revoked data.

## Rehearse a database upgrade and report reassessment

Use test databases only. From the repository root, extract `git archive 53c3846c backend packages` into a new temporary directory and set `MONITORING_LEGACY_TREE` to its absolute path. From `backend` in the isolated environment above, run `python -m pytest tests/monitoring_upgrade_check.py -s`. With a local PostgreSQL 16 test image, also run `bash ../scripts/test-postgres.sh tests/monitoring_upgrade_check.py -s`.

The old program creates a synthetic database. The current program upgrades it and reassesses the report. A fresh process checks the ten additional tables, including schedule progress and per-object coverage, original contents, relationship between runs and report count. Before upgrading a real instance, test restoration to a separate target with database, artifact and configuration copies from the same point in time.

To include historical reports with sealed per-claim evidence, extract `git archive 3ed89644 backend packages` separately and set `MONITORING_V2_TREE` to that directory. The drills use separate temporary databases. The first keeps reports without per-claim evidence marked as historical. The second checks the original claims and report body verbatim. Both create a new run for reassessment.

## Catch-up and incident follow-up

- Open a watch overview to inspect its version, period, object, scheduled time, first observation and calendar exclusions. The preview lists gaps first and shows up to 30 records. Each tick processes up to 14 scheduled checks starting at the oldest outstanding one. Historical catch-up does not resend external alerts.
- After three interruptions, check the source and configuration and choose the retry button for the original period. The next tick resumes there. An intentional pause or version change ends the previous schedule. Upgrades resume at the stored next check. Earlier lost schedules cannot be inferred.
- The first threshold crossing can precede the trigger period. The creation time records when the system opened the incident. A later event alone cannot explain an earlier change. The original evidence window still applies. Incomplete observation chains leave the onset unknown.
- Rejecting an explanation keeps the incident under review. Review can continue after recovery. Closure and correction have separate audit events. Active incidents and pending reviews can overlap. Follow-up counts each incident once. Recurrence requires an effective recovery between triggers for the same version, object and direction.
- A daily deduction with an explicit parent-only mapping stays separate from gross shift output even if a shift column exists. Empty or omitted mappings retain the legacy same-name fallback. Incomplete, truncated or unallocated breakdowns do not support a net ranking.

## Weekly reporting window

**Last seven periods** uses the latest seven distinct recorded periods for continuous watches. Missing data remains a quality issue. Earlier readings do not fill the gaps. The comparison average uses valid readings for the same object in the preceding seven periods. One-off checks use their recorded completion time over the last seven days. The report retains unresolved incidents across periods, including confirmed incidents awaiting recovery.

For a fixed window, supply both dates, as in `GET /api/monitoring/reports/weekly?start_period=2026-11-23&end_period=2026-11-30`. The range includes both endpoints, allows up to 90 days and overrides `days`. One-off checks use their target dates. Watch incidents use their latest period and current review state. After switching watch versions, only observations from the current version count. Append `&format=markdown` to download the same window.


The page shows 20 rows at a time from the same authorized report. Totals and Markdown cover the entire window. The briefing previews ten follow-ups. Quality counts cover the last 30 periods per object in the briefing, the current version in watch health and the selected window in weekly reports. Align those windows before comparing totals.
