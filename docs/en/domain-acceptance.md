English | [Simplified Chinese](../zh-CN/domain-acceptance.md)

# Cross-industry validation of metrics and monitoring

Business users can start with the [six-row example for monthly active users](metric-onboarding.md). This report groups the checks and results by business task. The suites overlap, so their counts cannot be added together. The last section covers reproduction commands and application database compatibility.

## Scope and control data

At `dc1a7d93`, a tester uploaded store sales, a specification and a daily report to an isolated application database. They chose the general business workflow, confirmed the mappings, ran a trial, published and requested a diagnosis. The change from 77% to 84% passed. With a target reading of 120%, the trial and publication still passed, but diagnosis rejected the value for exceeding 100%. A separate test kept 84% and labeled only the baseline. The system accepted "normal production" but rejected "normal operations" and "normal shipping". Controls covered a calendar for composite objects in a library collection, nursery data spanning leap day and invalid dates.

Run the following command from `backend`. Two tests were expected to fail at the older revision. All controls must now pass.

    python -m pytest tests/test_domain_journeys.py tests/test_domain_pack_archive.py tests/test_domain_pack_nursery_api.py -o addopts= -q --runxfail

Assess each path by its effect on business decisions. Run `python scripts/audit-domain-coupling.py` at the repository root to locate possible assumptions. A keyword count alone cannot determine whether a workflow passes.

| Area | Decision at risk | Control to retain |
| --- | --- | --- |
| Compiler, definition verification and runtime checks | Can achievement exceed a target? Should multiple detail values be added? | Block proportions outside their bounds and conflicting repeated limits. |
| Period assignment and revisions | Could customer registration or member deduplication be interpreted as a deduction or a denominator? | Block genuinely missing calendar rows, incorrect joins and period mismatches. |
| Metric structure | Can the system calculate amounts, headcounts, durations, weighted measures, balances and growth? | Recompute aggregates. Leave missing or ambiguous results unresolved. |
| Modeling and monitoring | Are shifts, day boundaries, checks and investigation suggestions appropriate? | Keep old rules readable and make industry templates optional. |
| Explanations and scenarios | Can names change conclusions or cause a fixed-total model to be applied incorrectly? | Enforce evidence requirements and model applicability. |

Compatibility aliases, explicitly selected specialist features, demos and test data remain available. There is no bulk rewrite of customer bindings or past conclusions. The checks used synthetic material throughout. Customer acceptance requires separate testing on site.

## Define and publish business metrics

### Select industry guidance and business fields

A new workspace starts with general guidance, a general calendar and no specified shifts. Selecting a pack adds vocabulary for objects and detail rows, example definitions, questions about events and prompts for verification and investigation. Automatic matching only proposes candidates. Business users name unknown event codes. Packs can declare local terms and prompts but cannot inject execution rules. The starter materials for blank workspaces have been updated.

Tests switched between custom customer support terms, store daily totals, anonymized logistics codes and manufacturing denominators spread across several rows. They also checked workspace isolation. Remapping used to let an old event-column suggestion override a manual choice. Delay in minutes no longer replaces event category. All 200 SQLite regression checks passed.

### Select the calculation method

In field mapping, builders select the metric type (`metric_kind`), unit (`metric_unit`) and reporting period (`metric_grain`). Sum, count, distinct count, average, weighted average, end-of-period snapshot and growth rate use values from detail rows. Weighted averages also need a weight column. Growth rates require a corresponding comparison column and use the two column totals. The system does not infer the comparison year.

For a snapshot, take the unique value on each object's last recorded day within the period, then sum across objects. Automatic selection among multiple intraday snapshots is unsupported. Contributions for overlapping users, averages and growth rates cannot simply be added across objects.

In `test_measure_journeys.py`, seven independent monthly reports covered spreadsheet import through reopening a report. Checks also covered negative weights, multiple snapshots on the same day, a zero baseline and invalidation after remapping. Including retail, existing formulas and aggregation controls, 26 SQLite tests passed. Another 11 measure tests passed with PostgreSQL 18 as the application database.

### Check proportions, achievement rates and contributions

Both periods of the store example now reconcile, publish and reach a full diagnosis with an uncapped achievement rate of 120%. Mapping the same consistent daily report as a bounded proportion blocks publication. Normal operations, shipping and production are treated alike as regular periods. Holiday differences still receive separate checks.

Rent across multiple units totaled 550 and 575. Both summing rows and multiplying by one day passed. The previous error involving a period denominator repeated across rows still blocks processing. Existing saved bounds are preserved. Changing the metric type requires fresh verification and publication.

All 26 SQLite checks passed across industries, watches, recalculation, check details and onboarding. Five cross-industry tests also passed on a temporary PostgreSQL 18 application database. The business sources were synthetic spreadsheets and local SQLite.

### Recheck definitions by reporting period

Store settlements use complete detail rows for Monday through Sunday or for a calendar month. Creating a watch preserves the gap between the two comparison periods. Weekly and monthly checks default to the first day of the next period. Replay shows missing periods in sequence. If both overall and per-object monitoring are enabled, counts include both. Monthly year-over-year comparisons use the same month of the prior year. A missing preceding month cannot be replaced by an earlier available one.

Checks covered settlement sheets, stores with identical names, replay, silent monitoring and reopened reports. The API retains its daily date, Monday date and year-month keys.

Member deduplication and customer registration no longer change deduction dates or denominators inadvertently. A new specification must name the adjustment or denominator in the same applicable sentence. Contradictory rules require a decision. Existing scrap registration rules and explicitly shared totals are retained. All 71 SQLite tests passed. Four period-window tests also passed on PostgreSQL 18.

### Explain formulas and draft business specifications

For a nursery counting by emergence date, the business description and calculation both assign the full interval to its end date. An intermediate column establishes only the multiplicative relationship between two ratios. It cannot establish that the factors mean plan attainment and execution efficiency. Fourteen SQLite checks passed across nursery, library, retail, logistics and manufacturing formulas.

The example fixed condition in the definition editor now uses a region. The import and AI drafting options each explain their source requirements. A Chrome test opened the actual retail drafting page in a production build and entered a fixed condition. Another check used synthetic documents and intercepted submissions to verify identical request conditions across both entry points. The UI copy check passed.

### Reconcile, publish and independently recalculate

Even when an independent reference sheet agrees with a trial, the system checks source rows by period and scope. Conflicting appointment totals, negative weights, invalid dates, duplicate snapshots and formulas inconsistent with detail rows all block publication. Each object is checked within its authorized scope. Old drafts require fresh verification before republication. Published definitions and past diagnoses remain available.

All 187 SQLite regression tests passed. Another 13 verification checks passed on PostgreSQL 18. An upgrade test exposed a lost upper bound when reanalyzing a workspace. Bounds now carry over for the original source, table and calculation columns. All 33 retests passed, including a check of reanalysis using a synthetic database from `dc1a7d93`.

## Investigate anomalies from the business interface

### Upload, map, monitor and replay

Builders can select the calculation method, unit, date column, period and relevant auxiliary fields in the UI. Ratios support weeks and months. The numerator and denominator are summed separately over complete periods, with an independent check for denominators spanning days. Switching methods clears irrelevant mappings. Batch checks, manually created watches, threshold comparisons and replay use the metric's unit and period. Fixes addressed an unsavable per-object draft with no default dimension and reference values leaking between metrics.

Using a production build in Chrome, testers uploaded, mapped, verified, published and checked three metrics, then created watch drafts and ran replays. Retail rose from 77% to 120%, subscription monthly active users fell from 2 to 1, and the weighted customer service rating fell from 4 to 3 points. Editing a data source brought the total to four successful journeys. Six period and ratio tests, TypeScript checks and UI copy checks passed. All spreadsheets were local and synthetic.

### Use existing workspaces and Ask Data

Chat suggestions use visible table names. The legacy metric editor generates examples from the user's chosen primary table. Model prompts now state business keys and units explicitly. The drafting prompt is at version 3. Follow-up questions about older definitions use terms specific to the metric. Migration suggestions no longer infer that an expense is a ratio from its name. Legacy natural-language terms for counting objects remain in the compatibility vocabulary.

The metric ledger, Ask Data and related SQLite suites passed 1,381 tests. Running the example SQL by group aggregated multiple actual and target values independently and returned 120% and 50%. Another 17 retests and the UI copy check passed. Mock or offline models were used to check prompts, structure and behavior for known inputs.

### Monitor, attribute changes, ask follow-ups and run scenarios

Customer follow-ups retain their unit of occurrences and retail sales retain yuan. Users can describe a drop threshold directly in currency. A name containing SLA or equipment does not switch investigation templates. Declared dimension roles determine the parent object. When there is no linked event, the report identifies the dimensions selected and leaves the explanation open.

The existing scenario model requires a bounded proportion with complete evidence, integer counts and a fixed total. Historical reports retain their original declarations.

An appointment-rate test reproduced a correct overall reading with incorrect branch totals. Preserving the daily denominator key gave X a change from 70% to 40%, Y from 50% to 10% and the two branches together from 60% to 25%. Contributions summed to -35 percentage points. Weekly and monthly rereads and follow-ups about peers cover the full period. Further investigation rereads the entire week or month and uses complete historical periods for exploratory comparisons. It retains access restrictions, time cutoffs and explicit warnings about insufficient data.

All 184 SQLite regression checks passed across monitoring, attribution, follow-ups, investigations and scenarios.

### Choose comparison periods and historical samples

For the May store report, only April and May were available. After rows for June through October were added, the original historical sample check incorrectly marked the May report as evaluated. Historical samples are now limited to the end of the target period. Attribution evidence can extend to the later of the two selected periods so reverse comparisons still work.

Guidance on filling gaps now asks users to check at least seven valid periods at the metric's own frequency. Warnings about missing recalculation settings apply across measures. Forty focused SQLite tests passed, including forward and reverse comparisons in retail, subscriptions, delivery, appointments and manufacturing.

### Keep trial results and investigation status in sync

Both SQLite and PostgreSQL tests covered delayed evidence sealing. A trial success event may arrive before the evidence manifest is committed. The ledger waits for local work to finish. If the wait times out during sealing, the run stays in progress and the background job can finish it. Retail order trials and document drafting passed 39 SQLite checks. Nine trial checks also passed on PostgreSQL. The order total was 170.5 yuan. In masked trials both the detail rows and the metric remained masked.

The manufacturing investigation test waits for the relevant step and the next-step button before interacting with the page. It covers the conflict warning and recovery when two tabs make changes concurrently. Chrome journeys for an anonymous user and a signed-in builder both passed.

## Upgrade an older database and reproduce the checks

The [upgrade test](../../backend/tests/test_domain_upgrade.py) extracts `dc1a7d93` from local Git history. In a separate process the older software creates a logistics workspace, publishes, produces a diagnosis and sets up a watch. The current software opens the database and then starts a second time. The published snapshot, rules, queries, report body, verification claims and sealed fingerprints remain identical. Reassessment creates a separate run linked to the original. In read-only replay of the old watch, on-time delivery fell from 95% to 75%. An invalid 125% was still blocked and no notifications were sent. Reanalysis kept the original upper bound.

Run these commands from the repository root with the locked backend dependencies, both local Python packages and frontend dependencies installed. The upgrade test requires the older commit locally. The browser script checks types and builds production assets, and requires local Chrome. For PostgreSQL, set `AGENTLAB_TEST_DATABASE_URL` to an administrative connection on a dedicated test instance that allows temporary database creation. Fixtures clean up their own databases.

```bash
AGENTLAB_TEST_DATABASE_URL='' python scripts/test-domain-acceptance.py --workers 6
AGENTLAB_TEST_DATABASE_URL="${TEST_PG_ADMIN_URL:?}" python scripts/test-domain-acceptance.py --workers 6
PYTHON=python bash scripts/test-monitoring-journeys.sh
node scripts/check-copy.mjs
git diff --check dc1a7d93..HEAD
```

The acceptance script prints the JUnit path. Only the PostgreSQL run may skip SQLite lock-contention tests. Browser outputs include screenshots and result files. Missing history, omitted critical modules and unexpected skips fail the combined run. When the upgrade test runs alone, missing history marks that test as skipped.

### Application database and browser results

The checks used application code from `576f50d1`. Both database runs exercised the upgrade. The results cover the modules described here and represent a subset of the repository's tests.

| Check | Result |
| --- | --- |
| SQLite application database, 107 files | 1,853 passed, no skips |
| PostgreSQL 18 application database, same files | 1,848 passed, 5 SQLite-only lock-contention tests skipped |
| Chrome with production assets | 12 passed, no skips. The script checked 16 artifacts. The retail specification drafting screenshot was inspected separately. |
| Additional checks of metric definitions, query execution, permissions and specialist decision inputs | 219 passed. A temporary dependency directory supplied the locked version of OR-Tools. |
| TypeScript, frontend production build, UI copy and Git whitespace checks | Passed |

These tests used local synthetic spreadsheets and test business sources. The two database results establish application database compatibility. The Oracle connection UI used a test double. Model suggestions used controlled inputs. Customer networks, live model quality, production volumes and external message delivery remain unverified. Workspaces can select a domain pack and extend its vocabulary. A visual editor and approval center for domain packs are unavailable. Legacy fields, sealed history, explicit demos and separate specialist decision models remain available.

### Check additions to industry vocabulary or calculation methods

For new vocabulary, test unfamiliar field names and two objects with the same name. For a new calculation method, compare the raw records, independent reference, cross-object aggregate, formal check and historical replay at least once. Include incomplete data or a consistent but incorrect input and confirm that verification rejects it. Repeat the upgrade and reassessment with an older definition.
