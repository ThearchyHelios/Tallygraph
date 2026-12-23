English | [Simplified Chinese](../zh-CN/investigations.md)

# Controlled investigations

Start from a verified monitoring check. All steps share the resource limits and deadline set at creation. Pausing, refreshing, resubmitting or recovering a worker leaves that budget in place. Reads already recorded by the original check remain separate.

## How usage is counted

- Accounting starts with the first actual query. Each tool reserves the maximum number of requests it may send. SQL execution, pagination, schema inspection and retries consume the budget at dispatch. The tightest nested limit applies. Requests sent by a tool that subsequently fails still count.
- Both `max_queries` and `max_source_requests` constrain business data requests. The smaller allowance applies. The original check also reports independent reconciliation queries under `prerequisite_queries_used` and includes them in the source total. Query snapshots, application metadata, logical steps and model requests have separate counters.
- The first dimension drill-down has depth one. Visiting a factor or event binding consumes one relationship hop. A zero limit blocks the corresponding operation. The clock keeps running during a pause.
- Each step requires a current execution lease. A late result cannot overwrite a newer lease. When a worker stops and dispatch cannot be confirmed, its reservation still occupies budget. These reservations appear separately from confirmed requests. The accounting transaction closes before external execution.
- Progress lists dispatches chronologically in `attempts`. A result marked `late_ignored` retains only timing, tool and actual request count. It cannot supply evidence, free reserved budget or change a newer conclusion.

Existing reports require no backfill. Investigations and reservations have separate tables. Stop creating investigations before rollback and retain the records. The older version hides the new functionality and leaves the original check intact.

## Examine the evidence

Review data quality first, then business mix and on-site events. Each hypothesis lists its prediction, what would disprove it, support, counterevidence and gaps. The server permits only recognized combinations of categories and tools. A model cannot switch objects, change numbers or confirm a root cause.

The two-period calculation uses the original object, grain and approved formula. A change in readings stops the investigation. Historical comparisons look back 28 days for the same object and weekday, excluding the baseline and exception days. Fewer than two valid samples leave a gap. These comparisons are exploratory. Reconstructing all historical data requires a stable source version.

Supplementary schedules and interruptions require time zones. The recorded time determines whether the material was available at the original cutoff. The system merges overlapping intervals within each group and intersects the resulting half-open intervals. An interruption completely outside the schedule appears as counterevidence alongside positive findings. A loss bound requires an approved unit conversion. Supplementary records remain pending verification.

## Run, pause and roll back

Set `AGENTLAB_MONITORING_INVESTIGATIONS=1` at deployment. As a builder or administrator, open a verified check and select the mode, source request limit and step-by-step option in **Investigation history**. Manual mode dispatches one step per click. For interrupted automatic runs, the monitoring scheduler rechecks identity, source and lease before taking over. There is no automatic takeover with scheduling disabled.

- **Pause investigation** prevents workers from claiming new steps. Refresh to resume or stop. Outstanding queries may return, but an old lease cannot commit their results. Uncertain dispatches retain the reservation and stop automatic retries. Review them before starting a revision.
- After **Run next step**, wait for the result. If another window changed the investigation, review the updated progress before retrying. A pause that exceeds the deadline shows a timeout. Even with scheduling off, you can create a new revision and retain the timeout reason.
- Start a revision of a finished investigation to add schedules and interruptions. The previous investigation remains readable by ID. The page opens the latest revision. Question text is for human handoff only. For material recorded after the original cutoff, run a new check first.
- Compare the business window and cutoff in the local time zone shown on the form. Each end must follow its start. The record time must be at or after the interruption ended. Correct invalid entries in place and resubmit.
- Model assistance is off by default. It requires an approved deployment, a configured model and `AGENTLAB_INVESTIGATION_MODEL=1`. The model receives availability flags and tool categories to suggest a checking order. Rule-based checks continue when it is off. Historical methods require both case and retrieval flags. Each read rechecks eligibility. Withdrawing a method leaves completed steps intact.
- For writes, send an `Idempotency-Key` header and an `expected_revision` matching the report at creation or the investigation for subsequent actions. Replays recheck permissions. Changing the payload under the same key fails. Only verified subsets of dimensions on the original composite object are available.

For a report at revision one, send `{"expected_revision":1,"manual":true}` to `POST /api/monitoring/checks/{run_id}/investigations`. Read progress via `GET /api/monitoring/investigations/{id}`. Post an action of `pause`, `resume`, `advance` or `cancel` with the current revision to `/api/monitoring/investigations/{id}/actions`.

During an incident, disable model assistance or historical retrieval first. Stop investigations and disable the feature if necessary. Before rolling back, check for outstanding leases and preserve the application database and evidence. The four new tables are independent. Investigations leave earlier diagnoses intact and send no notifications.

## Browser verification

Build the matching frontend in an isolated environment. Set `AGENTLAB_INVESTIGATION_DIST` to the absolute build path and optionally set `AGENTLAB_INVESTIGATION_OUT` to a fresh temporary evidence directory. From `backend`, run `python -m pytest tests/test_investigations_browser.py -q` with local Chromium. Omitting the build path skips the browser tests.

A named builder signs in, opens Attribution, selects a synthetic metric, factory and line, and enters independent readings. On the resulting check, exercise step execution, pause, reload, concurrent changes, correction of supplementary evidence, counterevidence, revision after timeout and clearing data on revocation. A second test starts with an existing check and sign-in disabled. Both use isolated temporary databases with real models and external services disabled.
