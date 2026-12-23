English | [Simplified Chinese](../zh-CN/ask-data.md)

# Ask Data and Copilot

## Ask a question

Open **Ask Data**, select the data sources and specify a metric, period and business scope. For example, ask for last week’s total receipts in East China. You can send the question directly or check the definition first. Conversations are saved and can be shared by link.

The interface is in Simplified Chinese. The calendar and reply rules recognize Chinese expressions. See the [Chinese guide](../zh-CN/ask-data.md) for phrases you can use directly.

## Check definitions before asking

1. Select **Look up definitions** beside the question box. Search by name, alias or source. The directory shows definitions available to you within the current scope. Pick one and select **View details** to read it, or pick two and select **Compare two** to compare. Reading the descriptions runs no business data query.
2. Check the source, version, included records, what gets counted and how. For example, “ticket volume” could count all support tickets or only resolved tickets. Select **Show only differences and missing details** to show differences and missing details. **Unspecified** means information is missing. Ask the maintainer about rows marked **Needs review**. Matching descriptions alone cannot establish that two definitions give the same results.
3. Select **Ask using this definition** or choose the left or right definition in the comparison. Look for **Selected for this question** beside the question box. An empty box fills with the name. An existing draft stays intact. Include the name or alias, add the dates and scope, then send. Before sending, select **Clear selection** to remove the selection and keep the text. The selection applies to this question only and leaves team defaults unchanged.

If a definition has no business date, ask for the value without a period. For example, a member register may only support counting members across the registered records. The answer states that no date filter was applied. To ask about yesterday or a monthly trend, select a definition with a business date.

## Maintain an existing definition

Choose one item in **Look up definitions** or the definition catalog. Open **View details**, then **Maintain definition**. Check the name, source, version and included records. Quick lookup and deep analysis share the catalog.

- **Explain how to use the number.** For example, a support team might count closed tickets and exclude reopened tickets. Verify the rule first. Editing the purpose, use cases, owner or examples changes the guidance people read and compare. Naming an owner grants no permissions.
- **Ask AI for suggestions.** Describe your changes and generate suggestions. The configured model receives existing business information, permitted choices and your wording. Omit sensitive information. Check the quoted evidence and accept individual suggestions. Revise your request if asked for clarification. The system retains suggestions and supporting quotes and marks edits made after acceptance. Manual editing remains available without a model.
- **Submit or review.** Explain the reason and check the preview. Readers can submit and withdraw proposals. Members of the `domain_owner` or `caliber_owner` groups and builders can review, return or publish guidance within their scope. Look for pending reviews in the catalog. Return or withdraw stale proposals before submitting against the current version.
- **Change a calculation.** Builders can select a verified population or another aggregation on the same field of an eligible independent metric. Enter the expected result from an independent ledger and the period if applicable. Compare the old and new results, difference and dependencies. The preview shows which earlier examples and guidance will be archived with the old calculation. Check that any original description still applies. The owner is retained. A match verifies only the sample tested. Use the original publishing tools for workflows, managed models and complex formulas.
- **Trace and undo.** Expand the history to inspect the author, timestamp, reason, changes and evidence. Enter a reason, preview the reversal and confirm. Check the ledger again for calculation changes. Undo creates a new revision and preserves historical answers. For successive calculation changes, undo the most recent one, then expand the previous revision and check it again. Reopen the definition if the same field, data rules or permissions have changed.

## Confirm the reporting criteria

If several definitions match after you send a question, the assistant may ask you to choose before it queries the data. Select **View full details** to review options A and B. With more than two matches, use the menus to change the pair. **Choose A** or **Choose B** sends your choice immediately and continues the original question. If the buttons are disabled, check for an unsent draft or another selection in the question box. You may still need to specify dates or grouping.

Suppose your team defines active members as distinct members. Ask for recent active members by day or by week. Give the last two complete calendar weeks as the date range, then select weekly grouping. Request a total for the whole range to count distinct members again. Adding weekly counts would count anyone active in both weeks twice.

- **Dates** depend on the question calendar shown under **Question date and day cutoff**. With a 6 am cutoff, a request at 5 am for today uses the preceding calendar date. Check **Date basis** to see how records are assigned to dates. Independent metrics default to midnight in Shanghai when no question calendar is set. Both endpoints are included. Weeks start on Monday. The last seven days include today, while the last seven complete days end yesterday. The current month ends on the day of the question.
- **Definitions** may include both a published definition and an independent metric. Check the report name and source. A published definition uses the selected version with its declared time zone, entities and supported periods. An independent metric uses its metric card. Check the notes to see whether the grouping is fixed or a default.
- **Filters** work best with registered business names. If an exclusion is unclear, specify which members to include. A directory listing two regions may be incomplete.
- **Follow-ups and retries** can use the preceding question in the same conversation. You can refresh before replying. Retrying under the same account and scope checks the selected definition and your access again. If the version changed, was disabled or is no longer available to you, refresh the directory and select an available definition. After changing accounts or data sources, ask a new question. If a definition is missing, clear the search and ask the maintainer to verify access.

These rules cover single-window questions. For fiscal calendars, cross-period comparisons, multiple dimensions and attribution, supply the business dates and comparison basis explicitly. See [Configuration](configuration.md#model-access) for model setup.

## Check numbers in an answer

Start with the dates, grouping and metric version. Missing periods remain gaps. Values from other dates cannot fill an empty interval.

- **Number sources** explain how a value was calculated. Select a cited number in the report to inspect the calculation and available sources. See [Evidence and Issuance](evidence.md).
- **Comparison with published definitions** shows how this calculation relates to a team definition. For eligible exploratory answers, results appear after the run finishes. Open **Definition** in the evidence panel. Check whether the system proved equivalent data retrieval, the assistant used a specific version, or a definition was merely related. A cited number can have no match or no comparison. Even with proven equivalence, check that the definition answers your question.

## What happens in a turn

A turn covers: Copilot builds the graph, the run starts, the result is reviewed, the run is redone if the review asks for it, and the result is saved. All of this runs in a background job on the server; the page only watches.

- After a disconnect, a refresh, or closing and reopening the page, it picks up where it left off by sequence number. Stopping goes through the `/api/chat/turns` API.
- On a service restart, a turn that is still building its graph is marked interrupted and can be retried with Retry This Turn. A turn that has already started its run keeps waiting for the run, then reviews and wraps up as usual.
- When a turn is taken over after a service restart, it is checked again against the account's current role. If the account was disabled or lost permission, the turn is marked interrupted.
- A conversation runs only one turn at a time. A turn waiting for a person at an approval doesn't count.
- When Copilot returns only thinking and no operations, the turn is retried once automatically.
- The cost of each turn includes the model calls for Copilot's graph building, table selection, and review.

## Analytical questions

When the question asks why, how something changed, what dragged it down, what contributed most, whether something is unusual, how much it fluctuates, whether it keeps rising, or whether one is really higher than the other, the agent that queries data in the graph Copilot builds is also given the five analysis tools (see [Analysis](analysis.md)):

- The agent first settles which two periods to compare from the question (the previous whole period when the question doesn't say), then follows the platform's built-in analysis method: comparability check, putting the period back into its history, breaking down by dimension, and drilling down one level once the main source is found. The platform computes the verdicts with fixed methods and thresholds; the agent decides only what to compute.
- The report is written from the analysis conclusions, citing the system-written verdict phrases directly for its judgments. When the writer writes judgment words such as "mainly from" or "unusual" itself, the system checks each sentence: sentences that don't cite a matching analysis conclusion go back for one rewrite, and what remains is marked in the answer without affecting the issuance tier (see [Analysis claim check](analysis.md#analysis-claim-check)).
- At the end of an answer that uses analysis conclusions, the system appends an Analysis Scope section: what was broken down, what was ruled out, which candidate dimensions weren't broken down, and what couldn't be done (see [Analysis scope](analysis.md#analysis-scope)).
- A breakdown shows only where a change came from, not why: causes in an answer need a verbatim knowledge-base quote as their basis, or else they are written as conjectures to be verified.
- During its self-check, Copilot recognizes analytical questions with a fixed lexicon that collects only explicit phrasings. When the question is analytical but the agent that queries data has no analysis tools, the problem goes back to Copilot for one round of fixes; if the tools are still missing after that round, the graph runs as usual with a warning.
- When an analysis couldn't be done (not enough history, the current period isn't over, and so on), or judgment words still don't cite a matching conclusion after the rewrite, the review only writes a note and doesn't start over automatically (see [Output review](#output-review)).

### Cross-source ontology penetration and anomaly escalation

When a metric hits a contract violation, empty query or metric data, cross-source reconciliation divergence, or an anomalous related data source, Ask Data can investigate across data sources along confirmed business ontology links:

- **Three-stage diagnostic discipline**: the agent first calls `ontology_neighbors` to inspect confirmed one-hop metric links and canonical entity bridges, and calls `source_health` to check external tables for stalled dates, date gaps, volume drops, or unrecognized new codes. When source health or cross-source reconciliation (`analysis_reconcile`) already explains the anomaly, the report cites `[[h:H1]]` or `[[a:A1]]` and stops early instead of breaking down business dimensions on faulty data. Only when source health passes does the agent localize the driving slice in the primary source and query neighbor calibers through `caliber_query` (with deterministic entity-code translation in `inputs`) for co-movement checks (`analysis_cochange`).
- **Anomaly escalation (prompt by default)**: when a simple lookup turn triggers a hard anomaly signal, it adds zero extra overhead by default and surfaces a one-click escalation button in the turn review actions (`mode: "escalate"`). Under Settings -> Preferences, cross-source anomaly investigation can also be switched to automatic escalation (at most 1 automatic retry).
- **Status and role gates**: runtime penetration traverses only `confirmed` / `verified` ontology links and canonical entity bindings (`proposed` candidates never fire at runtime). Restricted users see and invoke only neighbor calibers pinned by apps they are authorized to use, with zero exposure of unauthorized workflow IDs or physical table and column names.

## Output review

After a run ends, rules scan the event stream first, and a model review runs only when they find an anomaly. The review may restructure the answer, but it **must not introduce numbers that aren't in the original answer**.

- Ask Data for users (the user role) is reviewed too.
- When a step fails inside a subworkflow, automatic review reports it only once.
- Continue Run in Ask Data is limited to builders and above.
- The gaps from analysis (some analyses couldn't be done, an analysis call was wrong and never fixed, judgment words still failed the check after the rewrite, the two periods of a caliber card metric couldn't be checked for comparability) only get a note and never trigger an automatic redo. When a run has only these, the review calls no model and writes the note from their wording as is.

## Calibers in an answer

A caliber is the agreed definition of how a metric is fetched and computed. It lives in a caliber card, with a name and a version. After an answer is sealed, the system compares every number in it with the published calibers in the background and labels each number with a caliber; each turn gets a one-line summary. When the whole answer is equivalent to a governed caliber, the system automatically starts a formal run by that caliber. Numbers in analysis conclusions (shares, changes, fluctuation ranges) are derived from query results, so they aren't compared with calibers, get no caliber label, and aren't counted in the summary line. See [Evaluation and the Caliber Ledger](evaluation-and-ledger.md#caliber-ledger).

To report a wrong answer, submit a correction under the answer. Include the records to count, the reporting period and a reference value. For example, “Count only settled payments for the East region in September. The ledger total is 35.” A pending review means the question and note were saved. A builder can review the correction and add it to an evaluation suite. The original answer shows the receipt. Deleting the case reopens review. Reporting a problem leaves the live definition unchanged and never makes the rejected answer the reference value.

## From an answer to a workflow or an app

- Open in Canvas puts this turn's graph on the canvas. The new workflow records which turn it came from.
- Make App first extracts the run into a workflow (keeping only the steps that actually ran). Publish it on the canvas, then continue from the publish-success notice (see [Apps](apps.md#create-an-app)).
- Runs started from Ask Data carry their conversation and turn (`origin_ref`).

## Who can use it

Ask Data is available to builders and admins by default. An admin can enable it for users under Settings → Identity. Users can only start exploratory runs, and the nodes and tools they can use are allowlisted; see [Identity, Permissions, and Security](identity-and-security.md#ask-data-for-users). Conversations are isolated by the person who created them.

## How long records are kept

- The event log of each turn (the `chat_turn_events` table in `agentlab.db`: Copilot's operations, phases, runs, reviews, final outcome) only serves turns in progress, so the page can replay it before switching to live.
- Turns that ended (succeeded, failed, cancelled, interrupted) more than 14 days ago are deleted as whole turns by the scheduler loop, which cleans up every hour.
- Reopening an ended turn reads the row saved in the conversation (answer, graph, review, usage, number of attempts), which the cleanup doesn't touch.
- Copilot's heartbeats while it waits for the model are sent only on the live stream and never stored.

## Copilot

Copilot generates or rewrites a whole graph from one sentence and lays it out automatically. The canvas, Ask Data, the `/generate` API, pre-publish fixes, the evidence upgrade, and app polishing all use the same generation process: draft → look → keep writing → self-check fixes.

- When it edits a graph, it outputs only the change operations instead of rewriting the whole graph.
- Before delivering, it checks its work with the same rules the runtime uses. Problems that would make the run fail go back to it to fix first; if they can't be fixed, nothing runs automatically.
- In Ask Data, the self-check also looks at the question itself: when the question is analytical but the agent that queries data has no analysis tools, it gets one round of reminders (see [Analytical questions](#analytical-questions)).
- While building graphs, it records facts worth remembering in long-term memory.

### Looking on demand

Copilot's system prompt has only a one-line overview per data source (number of tables, how many have catalog entries, whether there is masking). The canvas and Ask Data also list capabilities from the capability registry; Ask Data lists only read-only ones. When Copilot needs a table schema, capability parameters, or a workflow version, it "looks" for itself, and the server returns fields, catalog entries, and join conditions in one go. Small talk or a prompt edit calls the model only once.

- To look, Copilot outputs one line: `{"op":"look","need":…,"targets":[{"kind":"table","source":…,"name":…}]}`. As soon as the server reads it, it stops that output, performs the look, and returns the result as the next message. Copilot then carries on writing without repeating operations it already applied.
- Three kinds of objects can be looked at: tables; capabilities (name, parameters, returned fields, read/write, whether confirmation is required; no addresses or credentials); and workflow versions (only published, non-retired ones are listed).
- Named targets are fetched directly. When only a need is given: if there are no more than 12 candidate tables, all of them are returned; otherwise tables are selected by the need (thinking off, 20-second limit), intermediate tables within two hops along relationships are added, and one look returns at most 16 tables and 12,000 characters.
- When nothing can be selected, or the selection comes out empty, the server says so plainly and hands back the list of tables for Copilot to name.
- Each turn allows at most 3 looks, plus 1 more for self-check fixes.
- Looks done by the system: pre-publish fixes and the evidence upgrade look up, by name, the tables used by the SQL being fixed; app polishing first looks at the workflow version the app pins.
- Every look emits a look event (what was looked at, how it was found, what wasn't found, catalog version, elapsed time), stored in the turn's `meta.looks`. The next turn says "Looked at in the previous turn: …", and follow-up questions look things up by name directly.

### Ask before acting

When Copilot must clarify something before it can act, it outputs `{"op":"ask","question":…}` and the turn ends there. Changes already applied are delivered as usual but not run automatically.
