English | [Simplified Chinese](../zh-CN/monitoring-cases.md)

# Save a verification method from a field review

## Enable or disable cases

An administrator can set `AGENTLAB_MONITORING_CASES=1` in the application environment and restart. The feature is off by default. Database upgrades add separate revision tables and preserve existing reports, observations and review events. To disable cases, remove the variable and restart. The records remain. Set `AGENTLAB_DISABLED_CASE_REASONS` to a comma-separated list of reason codes to retire specific categories. Historical entries retain their names, versions and supporting evidence.

Keep cases within the customer's own instance. With sign-in enabled, administrators and authorized watch owners or operators with at least the builder role can review incidents. Each read checks the current user, execution identity and access to the original diagnosis. Continue using the original page for older records without verifiable reports.

## Save a review

1. Open **Monitoring > Review history > New review**. Choose an active incident and verify the metric version, parent and child objects, period and report revision. If none appears, check source availability, whether the observation was replaced and access to the report evidence.
2. Record whether the cause holds, other causes also apply, the cause is disproved, the data is wrong or the answer remains unknown. Multiple explanations may coexist. An unknown answer can omit categories. Describe the evidence, next check, exclusions, differences, counterexample and expiration. Confirmation alone neither calculates a loss nor establishes recovery.
3. Optionally select a local UTF-8 plain-text specification, historical report or review of up to 64 KB. Local BM25 search suggests checks tied to individual lines. Verify each selected quotation, assign the corresponding reason and record whether the metric definition needs a revision. Only confirmed locations, excerpts and the document fingerprint are retained. Production definitions remain unchanged.
4. Select **Save review and create draft**. Refresh and expand the evidence and scope section on the case card. Follow the original report link. A rejected explanation can serve only as a counterexample. A corrected source, reopened review, new watch version or access revocation removes affected drafts from the active list and preserves the audit trail.

Both closing after resolution and closing directly prevent further reviews of that incident. Existing cases can continue through approval, and published methods remain reusable until expiry. Flagging a data or metric-definition issue at closure, or reopening the incident later, removes the old case from use and stops recommendations.

## Retest in isolation

From `backend` in the isolated project environment, run `python -m pytest tests/test_data_safety_isolation.py tests/test_monitoring_cases.py -o addopts= -q`. Build the matching frontend and set `AGENTLAB_CASES_BROWSER_DIST` to the absolute output path and `AGENTLAB_CASES_BROWSER_OUT` to a fresh temporary directory. Run `python -m pytest tests/test_monitoring_cases_browser.py -o addopts= -q`. The browser uses a temporary database, synthetic records, local accounts and a loopback service.

## Retrieve published methods

With cases enabled, set `AGENTLAB_CASE_RETRIEVAL=1`. Remove this flag to stop retrieval while retaining reviews and original checks. Enabling cases removes legacy fuzzy matching by display name from new reports. Retrieval makes no calls to customer databases, models or vector services.

Read recommendations via `GET /api/monitoring/cases/recommendations/{run_id}`. The run needs a current, verifiable report. A method must come from an earlier period with the same source, workspace, metric version, calendar, grain and complete object key. It must have been published by the investigation cutoff. Expiry, withdrawal, changed definitions, revoked evidence or a reopened review can leave zero matches. Recommendations suggest tools and explain comparability. Verify dates, factors and counterevidence again using current records. A historical loss cannot establish the current cause.

Run `python -m pytest tests/test_monitoring_case_search.py -o addopts= -q` from `backend`. The test creates a draft from a review, submits and approves under separate identities, checks recommendations for the same object in a later period and withdraws the case during a read.

## Evaluate the same question with and without retrieval

In an approved isolated environment, run two deterministic investigations on one verified report. Leave retrieval off for the first run, then enable it and supply the first investigation ID as `previous_id`. Keep identity, documents, model, cutoff, question and tool budget fixed. Save the two completed investigation details together under `off` and `on` in each element of a JSON array.

Ask an independent reviewer to prepare the labels in the scoring environment. An entry such as `{"run-id":{"confirmed":["structure"],"review_seconds":[180,145]}}` uses investigation hypothesis codes. An empty confirmed list means the reviewer verified that the question was unanswerable. Omit unlabeled questions and leave out the timing field when paired measurements are unavailable.

From `backend`, run `python app/monitoring/case_evaluation.py pairs.json labels.json`. Scoring considers up to three delivered hypotheses with current supporting evidence. Historical suggestions alone earn no credit. Review incorrect first choices, omissions, extra choices, preserved uncertainty, source requests and review times. Unknown and unlabeled items appear separately. Small samples support manual review only. Keep files containing local run IDs within the approved environment. Retest with `python -m pytest tests/test_monitoring_case_pairs.py -o addopts= -q`.

Pair outcomes first compare a hit in the top three, then first-choice correctness, recalled causes and fewer wrong candidates. A correct first choice ranks above abstention, which ranks above an incorrect first choice. Each pair retains changes by axis. `legacy_changes` keeps the previous aggregate. Unknown labels compare preservation of uncertainty. Unlabelled pairs remain unscored.

## Publish, withdraw and collect feedback

- Sign in and expand evidence and scope under **Review history**. Check the metric, document location, conditions, counterexample and expected impact. Add a rationale and submit. Unresolved reviews and drafts created with sign-in disabled cannot be published.
- A different administrator checks and publishes the method. The reviewer, editor and submitter cannot approve their own work. Rejection returns it to a new draft. Editing a published method suspends its recommendation until a fresh review. Check the audit log for each action and reason.
- Administrators can withdraw a method or restore an eligible earlier version. Restoration adds a revision and preserves history. Expired, misleading or invalidated methods become ineligible.
- On a later diagnosis, open **Field reviews and cases**, compare scope and differences, then mark a method helpful, unhelpful or misleading. A misleading report immediately withdraws the method. Other feedback leaves publishing and thresholds unchanged. An [investigation](investigations.md) can prioritize a recommended check within its budget. Each step still needs current evidence.

### Optional question ranking

Local keyword search is the default. Administrators may set `AGENTLAB_CASE_SUGGESTION_MODEL=1` only after the site's model policy permits processing document types and generic category codes. The model receives a fixed document type, candidate numbers and generic codes. It can choose a check for evidence or a counterexample. Document text and line locations stay local. The model cannot supply text, line numbers, business conclusions or tool instructions. Parsing failures, outages and timeouts restore local search so manual review can continue.
