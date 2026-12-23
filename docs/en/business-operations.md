# Maintaining metrics, questions and monitoring

This guide tracks changes to business tasks, verification and recovery. Before confirming a change, check the object, period, rules, affected items and permissions.

## Editing selected watch settings

A partial update to minimum history preserves the comparison window. Changing the check time preserves the trigger on data updates. Changing the investigation timeout preserves query and model limits. A different comparison method starts without the old window. Scope and recipient lists replace the previous selection in full to avoid restoring removed entries.

For example, six previous readings on the same weekday of 89%, 90%, 90%, 92%, 98% and 99% give a median of 91%. Adding two earlier readings of 99% and 100% raises the median to 95%. At an actual value of 87% the drop is 4 or 8 percentage points. A threshold edit alone must preserve the six-week window.

Inspect both the saved draft and the newly created version. Saving a draft does not activate monitoring. Reload before editing after a version conflict. To restore an earlier configuration, roll back to a historical version, review plan bindings and notifications and then activate it.

## Identifying the source of a metric

The directory and new question records distinguish independently maintained metrics, modeling publications and workflow measures. A release can be published or governed. Legacy releases may have an unknown level. Equal names do not imply equivalent rules. A workflow card can supply several measures to the authorized directory.

Readers see authorized descriptions. Recheck scope before sharing. Maintainers can inspect authorized destinations and usage. Select a report and an independent metric with the same name in turn. Retry each question and verify its source, edition and number evidence.

## Checking multiple periods before changing a calculation

When editing an independent metric, add another period after the first ledger sample. A dated metric accepts up to twelve distinct date ranges. An undated metric uses one overall value. Dates can be reused, but enter fresh expectations from an independent source. Guidance-only changes require no calculation.

Enter an incorrect second expectation and check that publication is blocked with the failing sample identified. Correct it and compare old, new and expected values for every range. Confirmation reruns all samples. Changed periods, dependencies or source data may require another review. Reversals also require values for the restored rule. Existing single-period records remain readable.

## Reviewing guidance without chat access

A signed-in, verified business owner can review guidance for authorized metrics when chat is disabled. This does not enable AI suggestions, chat, formula edits or any additional data grants. Personal access keys and ordinary users do not inherit review rights.

Check with a designated owner, an ordinary user and a user whose access has been revoked. The server rechecks the role and data access on submission, including from an open page.

## Opening the original model and tracking a metric

Builders can follow a published metric to the owning workspace and a single matching candidate. Missing, ambiguous or stale targets require a fresh selection. Start in the workspace for multi-metric edits. Verify the selection and inspect its impact before publishing.

Check direction, unit, magnitude, consecutive observations and recovery before saving a watch. Test a three percentage point fall in retail, four extra support cases and an eight percent change in either direction for subscriptions. Invalid numbers must stay in the form. Review the draft in monitoring before activation.

## Preserving watch settings and comparing versions

Start with a metric and explicitly confirm the scope. Both the form and the save operation check the version selected from the directory. Changing the schedule preserves the historical window, asymmetric thresholds, fixed bounds, notifications and diagnosis limits. Check the unit when changing rules. Empty required numbers and invalid schedules block saving.

Replay the active and proposed versions over the same dates and objects in full mode. Drafts and saved versions are separate. If differences are unexpected, keep the active version and correct the draft.

## Metric directory and task links

Search by business name or alias in Metrics. Compare uses, exceptions, source, version and owner. Copy the current link to return to a selection or comparison. Bringing a metric to chat requires sending the question. Tracking requires setting a scope and rule. Submit feedback, review guidance or open the authorized source editor.

Compare two namesakes, propose a change and switch to a reviewer. Opening a stale link should request a fresh selection. The previous definitions route is still available.

## Reviewing everyday settings

Watch details explain the scope, baseline, trigger, recovery, schedule and notifications. Active checks and external delivery are shown separately. Choose a daily, weekly or monthly schedule. Expand advanced controls for custom expressions and diagnosis limits.

Change just the time, save a new version and compare the summaries before replay. With scheduled checks off, data updates may still trigger checks. Disabling both leaves only manual checks.

## Asking for several measures together

Ask for two to six enabled, dated metrics with a common source and business calendar. For example, ask for total settled receipts and unique paying customers on December 20. Each retains its calculation, unit and version. Follow up with a specific date such as December 21. Both quick and deep modes require the same evidence.

Check two payments from one person and an excluded transaction. Add valid payments and count one customer. Conflicting workflow names, incompatible calendars, uncertain filters, changed revisions or missing evidence require separate checks or renewed selection. Side-by-side values alone cannot establish causality.

## Following up on incidents

Start with pending incidents, adjust tracking in My watches or review business results in Overview. Diagnosis, plans, weekly reports and review history appear within those tasks. Recovered incidents can still need review. Completed items remain available in history.

Verify that incidents with identical timestamps remain reachable across pages using the follow-up filter. Pagination follows the displayed time order. Completing follow-up preserves the original record and evidence.

## Finding work by responsibility

Daily navigation presents My work, Ask, Metrics, Monitoring and Apps according to permissions. Builders and administrators can also reach specialist tools in Management. Existing links, shortcuts and commands remain valid. Switching to professional navigation expands the tools for this account in the current session.

Review assignments, incidents, modeling confirmations and definition reviews in My work. Retry an unavailable section independently. Open the original page for the full queue beyond the recent items.

## Investigating an answer

Select a target when a turn includes several metrics. The server checks the sealed queries, current authorization and metric versions. The menu shows both comparison dates. Daily results compare the final day with the preceding day. Complete weeks or months compare the last period with its predecessor. Ask again for a complete period if the end is partial. Check the object filter as well.

Unknown targets, changed periods and stale definitions stop the operation. Observation-only cards retain dates without unverified contribution claims. Ask for two measures, follow up for the next day and investigate the second measure. Check the target and dates against the selection.

## Organization settings, health and batch edits

Builders can review authorized watches and health in Management. Administrators preview and save recommended check times, time zone, query count, timeout and model call limits. Opt in to those settings and override individual values. Unselected settings remain intact. Filters apply to the loaded pages of twenty watches each.

Select up to fifty drafts. Review previous and proposed values, scope and checks per run. The batch commits together without creating versions, starting schedules or sending notifications. A stale revision requires a fresh preview. Review the last ten batches and undo drafts without later changes. Create a version, replay and activate each watch separately.

Start with two timeouts of 45 seconds, recommend 70 seconds and override to 55. Preview, save, reopen and undo. Both should return to 45 seconds. An intervening edit to one draft must block the entire batch.

## Adopting individual watch suggestions

Describe the intended time, threshold or duration in the existing watch editor. The service extracts literal values and asks the model to disambiguate. Select individual changes, review the units and values and save a new version. Opening the editor and requesting suggestions do not activate a watch or send notifications.

Propose three changes and accept two. Reopen to confirm the third field, budget, recipients and scope remain intact. Truncation, ambiguity or stale revisions require manual review or a fresh attempt. Basic parsing for new watches is distinguished from model suggestions.

## Starting a model and revising existing guidance

Describe the need and choose available sources. Only an explicit selection saves the description as a specification. Start analysis when ready and review each proposal. Incomplete model responses or missing evidence require manual review. For existing metrics, compare the original, current and proposed values. Refreshing retains the pending comparison. Check the actual impact and verify again after edits.

Creation defaults to `save_description_as_spec=false`. After `reimport-v2`, supply the current `diff_items[].review_ref` or `candidates[].pending_revision.review_ref` to `v2-diff/apply`. Missing references, replaced documents and stale revisions return 409. Reopen the comparison. Older previews cannot publish new edits and a revision cannot be accepted twice.

## Following up on a single watch

Use the follow-up count in batch maintenance to open the queue for one watch. Filters and pagination retain the selection. Clear it to return to all authorized records. Check available watches again if a link expires or permissions change.

## Adopting recommended settings for a new watch

Preview the organization defaults in a new watch and explicitly accept the changes. If the administrator updates them in the meantime, review again. Local edits remain possible. A higher call limit cannot enable AI when deterministic checks are selected. Existing watches keep their own settings.

## Automatic analysis mode

The composer starts in automatic mode. Choose quick or deep analysis explicitly to override routing. Deep analysis can use additional time and model calls. Permissions and evidence checks apply in every mode.

Ask why membership changed on December 21. Verify the distinct count and the proposed comparison with the preceding day. Start diagnosis with the investigation action. Clarify missing dates or ambiguous scope first. Compare the actual execution mode and statistics under each selection.

## Requesting deactivation, deletion or restoration

Review and execution have separate audit records. Recheck roles, grants, version, consumers and the preceding decision on each action. Preview submission, review and execution. Changed inputs require a fresh preview. Applicants may withdraw before execution. Business owners can review. Only builders and administrators can execute in management.

Resolve live dependencies on independent metrics first. Manage modeled and workflow metrics through their owning assets. Prefer deactivation. Restore from the executed deactivation request after checking the version. Deletion cannot be undone from a request. Accounts with overlapping roles must still confirm each operation separately.

## Following requests in My work

From a metric, request deactivation or deletion. Explain why, review impact and track progress. Reviewers open requests from My work and may reject or approve. A builder follows an approved independent metric request to management for a final check and execution. Restoration requires a new review from the original request. Modeled and workflow changes must be verified at the source. External changes are not automatically marked executed.

Test withdrawal, resubmission, rejection, approval and execution using three accounts. Verify deactivation removes the directory entry and restoration exposes a new version. Separately test irreversible removal in an isolated environment.

## Drafting a watch for a selected definition

Start with a dated metric in the directory. Describe the rule or fill it in directly. Authorization and the selected revision are checked before and after generation and again when saving. A namesake cannot replace the chosen metric. Resolve missing time, object or threshold information. Review the name, unit and scope before saving.

## Preserve rules-only monitoring when changing budgets

Bulk previews flag watches that retain their model call limits. A positive recommendation cannot opt in a rules-only watch or one configured with a zero limit. Other selected fields can still change. Undo restores the original settings, including an absent schedule. Retail, subscriptions and support checks cover preview, save, undo and separation from the live version.

## Choose an attribution plan for a selected metric

Builders can inspect their matching plans, select one or start a separate draft. The directory reference pins identity and edition across navigation, suggestions, impact review and draft saves. Stale references require a fresh choice. The original request pre-fills the assistant and stays out of the URL. Saving does not execute, publish or bind a plan. Retail sales, active subscribers and support ratings cover multiple plans, no matching plans, stale or mismatched links and live-model regional breakdowns.

## Keep a new watch at zero model calls

If a user sets the model limit to zero before applying an updated organization recommendation, the preview and the saved watch both retain zero. Retail, subscriptions and support checks inspect the persisted limit and schedule.

## Load monitoring health for a page at a time

The overview and individual details share health calculations. Each authorized page loads effective versions, incidents, definition changes and schedule coverage. Missing records come first, with up to thirty schedule details per watch. Replays and superseded observations are excluded from current counts. Isolated SQLite samples used thirteen reads for both one and fifty watches. This does not imply constant latency or authorization cost in production.

## Business names for current and older spreadsheets

New ratios use business labels instead of exposing physical table names. An older generated table label hidden by the directory can use a safe workspace name only with matching publication, workspace, source, table and target evidence. This display change leaves the stored metric, version and monitoring snapshots intact. Ambiguous evidence is rejected and identical labels still require source selection.

## Open an existing watch from a question

The selected definition, metric edition and watch revision are checked at handoff. After a concurrent edit, select the watch again. The assistant rechecks access and versions before returning a suggestion. Three industries exercised the live model along with checks for mismatched selection, revoked access and a definition update during inference.

## Start a business task in Ask

Describe a change such as assigning a metric owner or checking a metric every morning, or use the business actions menu. Common phrases can suggest editing a definition, creating a metric, creating or changing a watch, designing an attribution plan or filing one of three requests. Switch actions, return to the input or send only a question when the suggestion is wrong. Plan design requires builder access. Choose among similarly named definitions and select the specific watch to change.

The original wording travels in navigation state, outside the URL. Disable and delete requests prefill the reason. Restore first lists eligible records and carries the reason into the chosen record. Reasons over five hundred characters must be shortened. Navigation does not send a question, apply model changes, submit a request or activate monitoring. Checks across three industries cover eight actions, narrow screens, live suggestions and role-based restoration.

## Preserve published rules while revising a model

Confirming or verifying a draft keeps the previous publication available when checking a new watch. Pending rules do not take effect early. Missing publication evidence or a source or table mismatch prevents draft reuse. Checks reproduced the missing rules across three industries and verified confirmed, verified and replaced drafts separately.

## Find older watches and retain the selected record

Load older items in My watches. Switching filters clears stale details, and late responses cannot replace a more recent selection. Retail, subscriptions and support each exercise fifty-three accessible watches created at the same instant and an inaccessible one. Checks cover empty results, editing across pages and the selected row after a save.

## Separate checked numbers from unverified explanations

After a multi-metric answer, choose the metric below the answer and confirm the two comparison dates. An observation-only result reports the two readings without claiming an anomaly verdict or verified causes. Readers can open the corresponding check within their permissions.

The live-provider test `backend/tests/live_business_questions.py` uses isolated data and a real browser. It verifies a deep question, a fast follow-up, query evidence, selection of the second metric, refresh and access to the check. It requires a frontend build, browser and configured local model relay. The ordinary suite alone does not exercise this test.

## Temporary identity service outages

Until the account is known, the app offers waiting and retry while preserving the destination. Once the identity is confirmed, a catalog outage still permits retrying or continuing. The existing compatibility path remains for older servers explicitly lacking the identity endpoint. Reader and admin checks simulate identity errors, slow responses, recovery and sign-out from a second tab without speculative management requests.

## When no eligible metric is available

My watches distinguishes an empty catalog from an unconfirmed scope and a failed request. Check grants, open the directory or propose a modeling requirement. Watch, metric and business object requests can be retried separately. The scope estimate appears only after choosing the metric and confirming all or selected objects. Three industries cover accounts without access and recovery after temporary failures.

## Use the same historical metric name in attribution

Plan lists, details and assistant inputs share the directory's display name for authorized metrics with matching publication evidence. Identity and edition still govern selection and execution. A live check on an older spreadsheet proposed a store breakdown without saving a draft.

## Read changes on the check sheet

Equal readings show no change. Nonzero changes below the display precision show direction and an upper bound. Direction alone no longer implies a favorable or unfavorable result. The sheet shows scope, readings and limitations first. Expand the details for the full run identifier, manifest fingerprint and analysis mode. Retail and support checks exercise equal readings, while subscription revenue increases by eighteen.
