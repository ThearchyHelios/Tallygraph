English | [Simplified Chinese](../zh-CN/monitoring-validation.md)

# Local acceptance results for M06.3 through M10.2

This record covers the 2026-12-22 UTC development run at `ad0e830e`, starting from handoff `75a3fe81`. It used isolated synthetic data and ended with recorded decisions and approvals. No production implementation, customer updates or outbound notifications took place.

## Business checks and results

| Stage | What the run established | Reference |
| --- | --- | --- |
| M06.3 | Assigning the business day before aggregating split shifts corrected the November 29 manufacturing reading from 50% to 62.22%. Backfills, withdrawals and duplicate deliveries retained revisions while counting the current incident once. Requests consumed budget before dispatch. | `885bfd6c` through `122fe8a2` |
| M06.4 | Administrators previewed, exported and interpreted runtime status offline. The preview cleared on permission changes and matched the download byte for byte. Database recovery requires additional records. | `a4550a1f` |
| M06.5 | Linux amd64 and arm64 bundles used the same source. Each ran manufacturing and logistics on separate instances, with upgrade copies and rollback. The original bundles predate V2. | [Releases and checksums](../../deploy/trial/RELEASES.md) |
| M06.6 | Generic operations handled business dates, deductions, composite objects and grain. Two archive naming schemes kept identically named children separate. A went from 83 to 73 and B from 64 to 54. Revisions required fresh verification. | [Domain packs](domain-coupling.md) |
| M07 | Users opened evidence, checked periods and algorithms and compared reassessments. Reports, jobs, chats and artifacts rechecked current access. Missing evidence produced a historical warning or a block. | [Evidence, scoring and upgrades](monitoring-evidence.md) |
| M08 | Investigations retained support and counterevidence. Pause, resume, cancellation and lease recovery shared one budget. Each of six runs across two industries and three modes used five tools, two source requests and zero model calls. Missing snapshots or comparisons remained explicit gaps. | [Investigations](investigations.md) |
| M09 | Human confirmation, metric recovery and approval of methods were recorded separately. Withdrawal stopped recommendations. Retrieval changed the order of checks. Both settings hit the sole labeled example in the top three, which cannot establish an accuracy gain. | [Cases](monitoring-cases.md) |
| M10 | With 112 of 180, adding six yielded 65.56%. Reaching 66% needed seven, beyond the cap. A second person approved the manufacturing experiment and rejected the logistics request. New revisions recorded no action and a request for evidence. | [Scenarios](monitoring-scenarios.md) |

## Integrated retest at the same functional revision

| Check | Passed | Coverage |
| --- | ---: | --- |
| SQLite and shared backend | 647 | Of eight environment-specific skips, three ran on PostgreSQL and five in Chrome. |
| PostgreSQL 16 | 401 | Temporary isolated container. Five browser cases ran separately. |
| Production frontend and local Chrome | 5 | Type checking and build passed. Browser tests covered evidence, investigation, cases and approvals in two industries on loopback services. |
| Two PostgreSQL workers | 10 | Cross-process approval, renewal, limits, single dispatch, stale writes and takeover. |
| Offline evaluation | 10 reports | One manufacturing and one renamed logistics question in five modes. Correct bindings 30/30, supported claims 50/50 and answerable reports 10/10. Rates with no denominator were null. |

The suites overlap. An old synthetic database created with `e01852fc` upgraded from 108 application tables to 116. A fresh process checked the original and reassessed reports. Old checks retain their historical status. Early V2 development bundles missing a connection revision require a new check.

Two early worker startups timed out. Subsequent work checked subscription termination while approval was pending and resumption from the last sequence number afterward. A missing UTC import in due scheduling was also fixed. Repeated restarts passed. The original timeout cause remains unknown. Sustained operation and failover need on-site testing.

## Conditions for rollout

Investigations, cases, retrieval, model suggestions and scenarios have separate switches, all off by default. Verify and disable each within the approved scope. Revocation preserves historical records while blocking access through old links, inbox entries and background results. Approval documents one person's choice for a fixed revision.

No customer VPN, Oracle instance, live model or external notification channel was used. Model tests covered controlled substitutes, adversarial inputs and disconnection fallback. Unpriced calls have unknown cost. Preapproval checks compare two periods of aggregate inputs and cannot establish that every source row remained unchanged. Customer definitions, actual outcomes, costs and production release need separate review.
