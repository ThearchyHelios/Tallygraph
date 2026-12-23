English | [Simplified Chinese](../zh-CN/monitoring-validation.md)

# Local validation of monitoring and attribution

## AI-assisted attribution plans

The [guide to attribution plans](attribution-plans.md) covers uploading specifications, answering follow-up questions, editing the same draft manually and with the assistant, testing against historical periods, publishing versions, linking watches, collecting feedback and rolling back. It also includes test results and reproduction commands. Browser tests used a live local model, synthetic workbooks and isolated application databases.

## Onboarding metrics across industries

Start with [creating and maintaining a metric](metric-onboarding.md). The [cross-industry validation report](domain-acceptance.md) covers additional aggregation methods, business calendars, attribution across periods, database upgrades and the commands used to reproduce the checks.

## Saved connections and concurrent modeling

Select a saved source when creating a workspace or attach it from an empty workspace. Step one displays the linked sources. Builders can check a connection, synchronize the schema and inspect the resulting columns. Adding another source opens a separate form. Only SQLite and Parquet require file paths.

`scripts/test-monitoring-journeys.sh` checks the saved Oracle connection and the new draft independently in Chrome. It follows the schema job to completion, reloads the workspace, checks tables and columns and moves to step two. A local test engine supplies synthetic business tables. This run does not cover networking, credentials, driver compatibility or grants on a live Oracle server. The results directory includes `modeling/onboarding.png` and `modeling/synced.png`.

All nine concurrency cases in `test_modeling_slow_io.py` passed on both SQLite and PostgreSQL 18. Edits in another workspace can complete during model calls, relationship discovery and trial calculations. Changes to the same workspace invalidate outdated results. If a recalculation conflicts after an answer is saved, the UI asks the operator to run the trial again. `test_modeling_sqlite_contention.py` also covers temporary and persistent writer contention, upload deduplication and answer revision conflicts on SQLite. See [PostgreSQL and scaling](postgresql-and-scaling.md) for deployment options.

## Watch continuity, report exports and recalculation

At archived revision `3ed89644`, four controls passed and the four counterexamples failed. The regression tests now require all paths to pass on isolated synthetic data.

| Workflow | Observed result |
|---|---|
| Resume after downtime | Default scheduling resumed at the earliest outstanding period. Consecutive counts for November 29 to December 1 were 1, 2 and 3. Retrying kept a single incident. Checks also covered a missed first period, more than 14 periods, holidays, pauses, version changes, concurrent claims, source outages and retry. |
| Reject an explanation | The supervisor opened the incident from the report, rejected the explanation and found the same incident the next day. Follow-up counted it once. Review could continue after recovery. Closure and source correction remained separate. |
| Browse and export | Boundary checks covered 199, 200 and 201 incidents and 19, 20 and 21 quality issues with distinct object labels. Page 11 retained the outstanding incident. Markdown included 201 incidents, 200 recoveries, one outstanding item and 21 quality issues with distinct object labels. |
| Recalculate the displayed metric | With scrap of four in both periods, net output was 130 and 112. Target scrap of eight gave 108 and a drop from 72.22% to 60%. Gross shift contributions totaled -10 percentage points. Unallocated daily deductions contributed -2.22 points. The check, chart, tree and follow-up kept them separate. Logistics retained its verified leader. |
| Check timing and priorities | The decline began on November 29. An event on November 30, the trigger day, could not explain the earlier decline on its own. After the mandatory measurement check, a controlled planner could change priorities within an identical tool set. No live model was used. |
| Reopen prior reports | SQLite and PostgreSQL 16 each upgraded synthetic databases created at `53c3846c` and `3ed89644` to 118 application tables. After restarting, the original and reassessment remained separately readable. |

The same browser suite signs in as a reader in retail, subscription and support workspaces. It checks the definition details, differences and missing information, a narrow screen, and selecting or clearing a definition without sending the draft. Each industry must produce all three screenshots. This check reads definitions without running a business query or calling a model.

Run `scripts/test-monitoring-journeys.sh` at the repository root after installing the locked workspace frontend dependencies, `backend/requirements.lock` and Chrome. Override `PYTHON`, `CHROME_BIN` and `AGENTLAB_JOURNEYS_OUT` as needed. The script checks types, builds the frontend and runs browser tests. Skips, missing evidence and browser errors fail the check. The printed directory contains screenshots, downloads and JUnit results.

Local results covered 571 SQLite and shared tests, 579 PostgreSQL tests, ten multi-process tests, eight Chrome tests and 16 trial script tests. Both database runs selected the same 581 cases. Each covered the other run's environment-specific skips. After correcting per-object details, the SQLite and shared suites, 69 targeted PostgreSQL cases and the browser suite were rerun. The browser used production assets on loopback, test identities and synthetic data. Fixtures seeded large histories and controlled the scheduler clock. Remote CI, repackaging and customer deployments were outside this run. See [coverage and follow-up](monitoring-evidence.md).

## Trial installation and multiple user roles

On 2026-12-23, tests used fresh local instances, named accounts and synthetic data to reproduce issues at `ff2e88f7`. The [two Linux packages](../../deploy/trial/RELEASES.md) were built and installed separately. Their original build identifier is `018a7ecc`. The corresponding source revision in the current history is `9495db6d`.

|Feature|User journey and outcome|Commits|
|---|---|---|
|Login and imports|Turning on login before modeling exposed missing request headers. Spreadsheet import returned 403. The first administrator can now import the workbook, specification and reference answers, verify the model, publish it and set up a watch. The trial installer accepts four optional switches and leaves them off by default.| `4f17eb7e`, `761e02d1` |
|Object scope and dates|Two nurseries used identical tray names across leap day. Their independent readings went from 82 to 75 and 58 to 51. February 30 now blocks publication. The revised pack passed fresh verification and published as v2.| `6e79b2f8`, `bd8c6fce` |
|Incident review and reporting|Confirmed incidents awaiting recovery used to disappear. Each industry retained one unresolved incident. A seven-period report excluded an earlier missing day. Checks covered explicit dates, delayed filter responses, Markdown downloads and consistent job and detail views.| `a5069e03`, `b08eceaa`, `0e0aec8d` |
|Investigation controls|Investigators can pause immediately, correct invalid evidence times in place and create a revision after expiry with the scheduler off. Access revocation clears the investigation.| `a90c760c`, `a19be3f9`, `b6380b3d` |
|Case review and withdrawal|Reviewers can save over intranet HTTP and retain drafts after routine closure or a tab change. A data issue stops recommendations. A second person approved a method and a later reviewer withdrew it.| `2e0bf498`, `95b1653a`, `196d0389` |
|Scenario approval|Intranet approval works. An obsolete task can no longer display the signing controls for a replacement revision. Manufacturing approved a proposal and logistics rejected one. Later decisions recorded no action and a request for evidence.| `938152ab`, `ccbf5005`, `9b430049` |
|Access and history|Returning to the report rechecks identity and access, keeps investigation and scenario inputs for the same revision, and clears content after access loss. Reassessment was launched from the evidence drawer and compared to the original.| `d4e084a2`, `b57429c4`, `a063ad18` |

SQLite and common backend tests passed 659 cases with nine environment skips. PostgreSQL 16 passed 480 with six browser skips. The production build, six Chrome tests, ten multiprocess tests and 16 packaging checks passed. Suites overlap. Ten synthetic reports yielded 30/30 correct quantitative bindings and 50/50 supported assertions. There were no applicable unknown questions.

Both installation runs started with empty volumes. Separate role tests used isolated instances. Some prepared metrics or scheduler incidents in fixtures. Focus and visibility events simulated returning to a headless tab. No customer systems were connected. Model quality, production concurrency, costs and business returns remain unverified. One manufacturing diagnosis reached its budget. The earlier worker startup timeout did not recur and its cause remains unknown.

## Measurement, investigation and approval checks

The 2026-12-22 UTC checks covered changes from `f1bde1ec` to `0d838bec`. Tests used isolated synthetic data and ended with recorded decisions and approvals. No production implementation, customer updates or outbound notifications took place.

| Feature | What the run established | Reference |
| --- | --- | --- |
| Business dates and backfills | Assigning the business day before aggregating split shifts corrected the November 29 manufacturing reading from 50% to 62.22%. Backfills, withdrawals and duplicate deliveries retained revisions while counting the current incident once. Requests consumed budget before dispatch. | `86807b4b` through `ec5aa962` |
| Runtime export | Administrators previewed, exported and interpreted runtime status offline. The preview cleared on permission changes and matched the download byte for byte. Database recovery requires additional records. | `b69e151c` |
| Offline installation and upgrades | Linux amd64 and arm64 bundles used the same source. Each ran manufacturing and logistics on separate instances, with upgrade copies and rollback. The original bundles predate V2. | [Releases and checksums](../../deploy/trial/RELEASES.md) |
| Domain packs | Generic operations handled business dates, deductions, composite objects and grain. Two archive naming schemes kept identically named children separate. A went from 83 to 73 and B from 64 to 54. Revisions required fresh verification. | [Domain packs](domain-coupling.md) |
| Evidence and reassessment | Users opened evidence, checked periods and algorithms and compared reassessments. Reports, jobs, chats and artifacts rechecked current access. Missing evidence produced a historical warning or a block. | [Evidence, scoring and upgrades](monitoring-evidence.md) |
| Investigation budget | Investigations retained support and counterevidence. Pause, resume, cancellation and lease recovery shared one budget. Each of six runs across two industries and three modes used five tools, two source requests and zero model calls. Missing snapshots or comparisons remained explicit gaps. | [Investigations](investigations.md) |
| Case recommendations | Human confirmation, metric recovery and approval of methods were recorded separately. Withdrawal stopped recommendations. Retrieval changed the order of checks. Both settings hit the sole labeled example in the top three, which cannot establish an accuracy gain. | [Cases](monitoring-cases.md) |
| Scenarios and approvals | With 112 of 180, adding six yielded 65.56%. Reaching 66% needed seven, beyond the cap. A second person approved the manufacturing experiment and rejected the logistics request. New revisions recorded no action and a request for evidence. | [Scenarios](monitoring-scenarios.md) |

### Backend, browser and offline evaluation results

| Check | Passed | Coverage |
| --- | ---: | --- |
| SQLite and shared backend | 647 | Of eight environment-specific skips, three ran on PostgreSQL and five in Chrome. |
| PostgreSQL 16 | 401 | Temporary isolated container. Five browser cases ran separately. |
| Production frontend and local Chrome | 5 | Type checking and build passed. Browser tests covered evidence, investigation, cases and approvals in two industries on loopback services. |
| Two PostgreSQL workers | 10 | Cross-process approval, renewal, limits, single dispatch, stale writes and takeover. |
| Offline evaluation | 10 reports | One manufacturing and one renamed logistics question in five modes. Correct bindings 30/30, supported claims 50/50 and answerable reports 10/10. Rates with no denominator were null. |

The suites overlap. An old synthetic database created with `53c3846c` upgraded from 108 application tables to 116. A fresh process checked the original and reassessed reports. Old checks retain their historical status. V2 evidence bundles missing a connection revision require a new check.

Two early worker startups timed out. Subsequent work checked subscription termination while approval was pending and resumption from the last sequence number afterward. A missing UTC import in due scheduling was also fixed. Repeated restarts passed. The original timeout cause remains unknown. Sustained operation and failover need on-site testing.

### Conditions for rollout

Investigations, cases, retrieval, model suggestions and scenarios have separate switches, all off by default. Verify and disable each within the approved scope. Revocation preserves historical records while blocking access through old links, inbox entries and background results. Approval documents one person's choice for a fixed revision.

The measurement, investigation and approval checks used no customer VPN, Oracle instance, live model or external notification channel. Model tests covered controlled substitutes, adversarial inputs and disconnection fallback. Unpriced calls have unknown cost. Preapproval checks compare two periods of aggregate inputs and cannot establish that every source row remained unchanged. Customer definitions, actual outcomes, costs and production release need separate review.
