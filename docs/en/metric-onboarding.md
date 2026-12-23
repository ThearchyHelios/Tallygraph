English | [Simplified Chinese](../zh-CN/metric-onboarding.md)

# Create a metric from a business report, check attribution and maintain the definition

Consider monthly active users for a subscription product. The business owner confirms the rule and supplies independent counts for two months. Within the selected scope, count each member who appears during a month once. A builder connects the data, confirms the columns, tests the calculation and publishes the metric. A business user with monitoring access can then check the change and review the evidence.

## A small example you can verify

Create a worksheet with these six detail rows. The browser tests use the same records.

| biz_date | branch | member_id |
| --- | --- | --- |
| 2026-04-08 | S1 | a |
| 2026-04-10 | S1 | a |
| 2026-04-15 | S1 | b |
| 2026-05-08 | S1 | b |
| 2026-05-10 | S1 | b |
| 2026-05-15 | S1 | b |

Save a separate historical report with columns named `period` and `expected_value`. Enter `2026-04` and `2` for April, then `2026-05` and `1` for May. For actual reconciliation, use a separate ledger or numbers you can trace to their source. Copying the results of the new formula would defeat the independent check.

1. In **Modeling**, create a blank workspace and upload the detail sheet or connect an existing source. Add the counting rule as a business specification and the historical report as independent reference answers.
2. Under **Awaiting confirmation**, choose the general business option. Confirm the calendar and dates for your definition. In field mapping, choose **Distinct count**, a monthly period and people as the unit. Map the date to `biz_date`, the business object to `branch` and the unique identifier to `member_id`. Save and review any questions.
3. Under **Trial and publication**, run the full calculation and reconciliation. Expect two people in April and one in May. If both months show three, check whether you selected a row count. Preview the impact of publication, confirm the scope and results, then publish.
4. Start a metric check with attribution. Select S1, enter `2026-04` as the baseline and `2026-05` as the target. The count should fall by one person. With two periods you can compare the readings directly. Identifying an anomaly, explaining churn or establishing a quarterly trend requires additional evidence.
5. Create a draft watch in silent mode. In historical replay, try a threshold of a drop of one person. Check which periods trigger, which are missing, which objects are included and whether the calculation agrees with the source. Then decide whether to enable the watch. Drafting and replay leave live notifications off.

If one member appears in two branches, deduplicate again across branches for the overall count. Adding branch counts may overstate the total. You cannot assign the overlap directly to either branch as a contribution.

## Check the published metric with a business question

In **Ask Data**, select **Look up definitions** beside the question box and search for the monthly active users metric. People with access to the **Definitions** page can also read and compare definitions there. If names repeat, compare two entries and check the source, version and calculation. This example needs distinct members. A row count would treat the three May records for one member as three people. If the counted object is marked **Unspecified**, ask the maintainer to confirm it.

In **Ask Data**, choose the version under **Look up definitions** and ask for monthly active users in April 2026, then again for May 2026. The sample covers only S1. Check your selection and scope before each send. Compare the answers with the independent report. Expect two members in April and one in May. Reading the definition checks the rule. Reconciliation checks the actual numbers. See [Ask Data and Copilot](ask-data.md) and the [Chinese sample questions](../zh-CN/metric-onboarding.md).

## Choose a different metric definition

| Business question | What the builder should confirm | What to check |
| --- | --- | --- |
| How much of the sales target did we achieve? | Use a ratio. Sum actual sales and targets independently and allow the result to exceed the target. | Actual sales of 120 against a target of 100 should give 120%. If the columns represent successful and total requests, choose a bounded proportion. That definition must reject 120%. |
| What was the weekly customer service rating? | Use a weighted average with the rating as the value, respondent count as the weight and points as the unit. | Three ratings of 5 and one of 1 give 4 points for the week. Averaging the two rows equally gives the wrong result. Correct negative weights before proceeding. |
| How many records did we process? | Use a count and select the column that must have a value for the record to count. | Nulls are excluded. To count individual customers, use a distinct count. |
| How much inventory remained at month-end? | Use an end-of-period snapshot and map all dimensions needed to identify each inventory item uniquely. | Take the value for each item's last recorded day in the period, then sum across items. Resolve multiple values on the same day for one item first. A missing period does not automatically inherit last month's balance. |
| How much did revenue grow this period? | Use a growth rate and provide aligned current and comparison values. | Sum each column separately before computing growth. The comparison total must be positive. You must supply the comparison values yourself, including any prior-year figures. |

A week runs Monday through Sunday and uses the Monday date as its key. A month uses the year and month. Calendar mapping must produce a unique match for the source date and object scope. Ratios can assign an interval that spans midnight to the start or end date of the full interval. Other measures use an established business date or a mapped calendar date.

## Update and review a definition

Check the owner and dependencies on the metric card. Edit a modeled metric in its original workspace, verify it again and check which watches and attribution plans a publication or rollback would affect. For a shared independent metric, choose the review and edit action. Supply the ledger value for the same scope and the start and end dates when applicable. Compare the previous and proposed results before confirming. If the definition or its dependencies change, refresh and repeat the check.

When promoting a metric, compare its preview with the generated form using the same dates and region. The form includes both dates. Check a record late on the last day and one at midnight the next day. The new definition records the source revision at promotion. Recheck published versions when the source changes.

Preview external imports and inspect the reasons for skipped items. Check the effective date column, filters, numerator and denominator. Resolve cross-table inputs, conflicting dates and unknown aggregations at the source. Verify each imported metric separately.

- **A rule has changed.** Identify whether the change affects which objects count, how dates fall into periods, deduplication, adjustments or ratio bounds. Compare versions, reanalyze the data, recalculate and preview the impact. Check the version linked to each existing watch. Publishing a new definition does not automatically move every watch to it.
- **The source data may be wrong.** Open the check and compare the original query, independent reference and recalculation from detail rows. After correcting the source, run a reassessment and retain the link between the two runs.
- **You need to explain a change.** First verify that the components reproduce the total in both periods. Then examine objects, events and comparison periods. Timing alone can suggest a line of inquiry. The business owner still needs to verify cause and scope. Leave the question open if event records or historical data are missing.
- **You want to reuse industry knowledge.** Start by confirming tables and fields in the general business workflow. Choose a domain pack if you need shared vocabulary. Workspace-specific vocabulary is currently configured through the API. See [industry-specific assumptions](domain-coupling.md) and the [cross-industry validation results](domain-acceptance.md).
