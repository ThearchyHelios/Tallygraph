English | [Simplified Chinese](../zh-CN/monitoring-scenarios.md)

# Compare actions using a verified monitoring check

An administrator can set `AGENTLAB_MONITORING_SCENARIOS=1` in the application environment and restart the service. The default is off. For a new [offline trial](../../deploy/trial/README.md), set the flag before installation if the supplied template lists it.

Open **Monitoring > Attribution**, select a check and expand **Scenario comparison**. Builders and administrators need access to both the check and its source. With sign-in enabled, an administrator must confirm the inputs and another named administrator must review any proposed action. With sign-in disabled, you can calculate scenarios and record a decision to take no action or request more evidence.

## Confirm what can change

1. Check the metric version, object, periods and baseline calculation. The model supports ratios of counts backed by independent readings, reconciliation rules and itemized evidence. If you see a summary only, conflicting units, a missing denominator or a mismatch, correct the mappings and run a fresh check.
2. Confirm that both counts use the same unit. As an administrator, enter the maximum recoverable net quantity, adjustment step, responsible role, expiration time, business evidence and conditions. The recorded net quantity and total remain fixed. Changing the denominator or period requires a new check.
3. Enter conservative and ambitious increases, a target percentage, priority and assumptions. Select **Calculate and save revision**. The three options are mutually exclusive. Within an option, each resource ID counts once and each exclusive group allows one resource. Cost remains unknown unless you supply a unit price, currency, period, pricing basis and source.
4. Compare projected values, percentage-point changes, remaining gaps, costs, risks and constraint violations. The range reflects the approved quantity bounds. It gives no probability of success. A historical contribution alone cannot establish a recoverable gain. Expand the calculation details to check the inputs and constraints.

With 112 net units out of 180, the baseline is 62.22%. Adding three or six units gives 63.89% or 65.56%. A target of 66% requires at least 119 net units. A cap of six leaves a one-unit gap. The system tests the target before rounding.

## Submit and revisit a decision

Each revision accepts one decision. Record the reason and choose **No action**, **Request more evidence** or one feasible action. The first two choices immediately create a receipt.

For an action, the assigned administrator can click the pending count on **Runs** or open **Apps > Inbox**, select the request and follow **Go to scenario comparison**. The linked worksheet opens automatically. Review the revision, evidence and shortfall, enter a note and approve or reject. If a later request replaced this one, refreshing the old link shows an expiration notice. Return to the inbox and open the new request to review the changes.

Before approval, a read-only check compares the original object's main values and independent counts for both periods. It allows 30 seconds and 32 source requests. A temporary disconnection prevents approval. Retry when the source is available. Matching readings establish agreement at the time of the check only.

Changed inputs or limits, a superseded observation, a changed source snapshot, expired assumptions or loss of the submitter's eligibility invalidate a pending request. Verify the inputs again and submit a new revision. Use **Compare revision** to inspect recent worksheets. Each receipt retains the choice, people, notes and checksum. Approval records the decision. It leaves metrics and schedules unchanged and never triggers external action.

## Disable and retest

Remove the flag and restart the service. The panel and inbox items disappear, and the server rejects new configurations, worksheets, decisions and approvals. The tables `monitoring_scenario_revisions` and `monitoring_scenario_decisions` and existing task records remain. With source access, retrieve a known worksheet and receipt via `GET /api/monitoring/scenarios/{id}`. Recheck permissions and expiry after enabling the feature again.

In an isolated development environment, start at the repository root with the project dependencies installed.

```bash
export AGENTLAB_SCENARIO_DIST="$(mktemp -d)/dist"
export AGENTLAB_SCENARIO_OUT="$(mktemp -d)"
(cd backend && python -m pytest tests/test_data_safety_isolation.py)
(cd frontend && ./node_modules/.bin/tsc --noEmit && ./node_modules/.bin/vite build --outDir "$AGENTLAB_SCENARIO_DIST")
(cd backend && python -m pytest tests/test_monitoring_scenario*.py -q -o addopts=)
```

The two browser tests require local Chromium. Set `CHROME_BIN` if needed. Each industry uses its own empty database, temporary accounts, loopback server and built-in synthetic samples. Omitting the build directory skips both browser tests.
