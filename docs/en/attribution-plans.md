English | [Simplified Chinese](../zh-CN/attribution-plans.md)

# Attribution plans and business validation

## Get started

Open **Monitoring → Attribution plans** in the left navigation. You need builder or administrator access. Start with an [enabled business metric](metric-onboarding.md), such as monthly store revenue. During initial modeling, select the data fields and aggregation method, verify the definition and publish. To break down a formula, also publish its components as metrics with the same source and reporting period. You can complete the entire workflow in the UI.

1. Choose a primary metric and enter an objective or describe the problem to the assistant. For example, "Store revenue fell. Break it down into paid order count times average transaction value, then compare regions. Treat stockouts as a hypothesis and tell me how to check it."
2. Upload a business specification if you have one. Select **Clarify requirements**, answer questions about conflicting definitions and generate a draft. Check names, units, parent relationships, trigger thresholds and source references. Accept the suggestion to edit it directly, or discard it.
3. Save the draft. Under **Trial run**, choose a scope and one to five pairs of comparison periods. Review the original readings for both periods, the changes the calculation can explain and the questions that need human review. A successful trial covers only that execution. Choose other periods to test branches that did not trigger.
4. Enter release notes and publish. Under **History and publication**, choose a watch for the same metric and pin a plan version. From the watch's original report you can return to the plan, scope and evidence used at the time.
5. Open a run result and select **Verify and give feedback**. For example, "Regions without a promotion also declined. Promotion records alone are insufficient." Reject the explanation and submit your feedback to generate a suggested counterexample check. You can also describe new rules under **Changes and impact**. Review the impact, accept, save, rerun the trial and publish. Explicitly choose which watches should move to the new version.

### Assess the reliability of an analysis

| What the page shows | What it means | What to check next |
| --- | --- | --- |
| Mathematical relationship | The system calculates contributions only after verifying the addition, subtraction, multiplication or division in both periods. | Do the transaction definition and its components reflect the actual business relationship? |
| Dimension analysis | The page compares each member's readings and change across both periods. | Members may overlap. Distinct counts and averages cannot simply be added. |
| Business hypothesis or investigation step | The page shows the direction of change in supporting evidence, counterexamples or a request for manual review. | Changes in the same period cannot establish causation on their own. |
| Skipped or blocked | A trigger condition was unmet, or data or binding checks failed. | Follow the guidance to change periods, check objects or repair a metric. |

Each plan has one primary metric and up to 32 items across five levels. One dimension analysis supports up to 200 groups. Daily, weekly and monthly periods are available. You can analyze only enabled metrics you have permission to use. All metrics in a plan must share a source and reporting period. Joint sign-off by a team is unavailable. People must confirm causal judgments and changes to published versions. Unsaved conversations and draft edits persist only on the current page.

## Create and maintain a plan

### Drafts, access and versions

An enabled business metric can have several plans. Metrics, plans and watches each have their own versions. Saving updates your personal draft and retains revision history. Editing requires builder privileges. When login is enabled, drafts are isolated by identity. If the source connection, access scope or masking changes, the new permissions do not automatically grant access to the old plan. With login off, users share one local identity.

### Describe your process over several exchanges

The assistant uses the live chat model enabled in settings. Uploading TXT, Markdown or DOCX extracts the document text first. Submit only material approved for the selected model. The assistant receives your material and conversation plus the names of metrics and dimensions from the same source and reporting period. The system checks references against numbered excerpts of the original material. The assistant cannot publish a plan during an interview. You can continue editing manually if the model is unavailable.

Describe the metric and how you usually investigate it. Answer clarifying questions, then generate a plan. Review and accept the suggestion before saving it. The application checks references, catalog entries, dimensions, evidence metrics and hierarchy individually. It rejects queries and publication actions supplied by the model.

### Edit the same draft manually and with AI

Under **Monitoring → Attribution plans**, select a published metric. Start from a blank plan or accept a conversational suggestion. The tree editor and conversation share a draft. Add child nodes or change conditions and evidence. Before deleting a parent, check the entire branch below it. Changes reach the server only when you save.

### Bind metrics and objects

When you save, the UI identifies unmatched metrics, dimensions and source fields so you can return to the editor and fix them. Binding checks also cover branches that did not trigger. If two parents have children with the same name, specify the parent. The diagnostic report and a fresh read of the same periods must agree on metric version, object, periods and values.

## Validate and use the results

### Check calculations, evidence and counterexamples

A formula must hold in both periods before the system breaks down contributions. Dimension analysis retains changes by member and flags measures that cannot be added. Hypotheses and investigation steps show supporting evidence, outstanding questions and counterevidence. Evidence moving in the same direction cannot establish causation. Child nodes follow their parent's trigger conditions.

### Run trials on historical periods

Save first, then select all objects or specific objects. Enter one to five distinct pairs of periods. Use a year and month for monthly data, the Monday date for weekly data and a specific date for daily data. Review each pair separately. If any pair is blocked, the entire batch is ineligible for publication.

Each run preserves the plan, scope, metric definition fingerprints, data and evidence used at the time. If a source rewrites historical records, a new run reads the records available at the time of the rerun. Each interaction has a 90-second limit. Each pair of periods allows up to 150 source requests.

### Publish, link watches and roll back

The latest trial of the draft must pass and trigger at least one step. Saved content and definitions must still match the trial. Running a published version cannot satisfy the draft trial requirement. Add release notes and publish. Under **History and publication**, pin a version to a watch that uses the same metric and execution identity. Reconnect the plan after updating the watch.

Rolling back creates a new published version from the selected older version and restores the draft. Existing links keep their pinned versions. After a metric definition changes, older evidence remains available for review, but an older plan version cannot rerun directly against the new definition.

Once watch diagnosis finishes, the linked plan checks the result within the remaining time and request budget. Both readings, the scope and versions must agree with the original report. Independent recalculations and grouped queries consume requests under their respective platform rules. All count toward the source request limit. Supplementary results are saved under the original report ID and leave the report and notifications unchanged.

## Adapt a plan to new rules and business feedback

### Review changes and impact

Open **Changes and impact** in a saved plan. Describe a change, upload a revised specification or make a manual edit first. Compare additions, removals, threshold changes and affected metrics and watches against the current published version. If none exists, the comparison uses the saved draft.

Accepting a suggestion updates only the draft on the current page. Watches and metric definitions stay unchanged. The interface distinguishes a change in an official metric definition from an error in the draft.

### Record business feedback

For steps that actually ran in a successful run, record agreement, rejection or uncertainty and explain what you checked. If you revise your feedback on the same step of the same run, only one vote counts. Multiple comparison pairs share one run-level assessment. Identify the relevant periods in your notes.

Older comments remain available for review. A suggestion can use them only when the analysis item, parent path and relevant metric definitions still match. Feedback cannot authorize the model to change metrics or thresholds or add or remove steps. After accepting a suggestion, save it manually, run another trial and publish.

### Usage limits

- The assistant can only propose structured changes. Workbooks, specifications, review notes and the model can all be wrong. The publisher remains responsible for business judgment. Confirm that the configured service may receive the documents and feedback before using it.
- Saving preserves a revision. Publication creates a version that can be selected. Rolling back replaces the saved draft and adds a version. Watches run the version they are linked to. Check each link after publishing again.
- The page currently loads the plan's entire run history at once. Long-running, frequent watches require an assessment of pagination, storage and archiving. Local functionality has been tested. Long-term customer use and high concurrency remain unverified.

## Business scenarios and validation results

| Scope | Result |
| --- | --- |
| Focused feature, permission, error-handling and workbook regressions | 114 passed |
| Live assistant, API and cross-industry workbooks | 20 passed, including a check against repeated clarification questions. The suite recorded 22 attribution assistant calls. |
| Production build and Chrome | Three journeys passed across retail, subscriptions and customer support, with 8 additional assistant calls. |
| Delivery workflow using the selected application database directly | One passed on SQLite and one on PostgreSQL 18. |
| Existing cross-industry acceptance script | 1,864 passed on SQLite and 1,859 passed on PostgreSQL. The existing configuration skipped 5 SQLite-only concurrency tests on PostgreSQL. |

All three browser journeys began with primary metric selection, using published workbooks and watches in isolated databases. Retail started with a document, questions and AI-assisted creation. Subscription and support users created plans manually. Each journey ran a trial, published v1, linked a watch, edited with AI, published and ran v2, recorded a rejection, accepted a counterexample check, reviewed the result again, opened v1 from the watch report and rolled back to create v3. Workbook onboarding, watch triggering and some state checks used the actual API. Those steps were excluded from the count of manual browser interactions.

The focused and cross-industry regression suites overlap and are reported separately. The model and browser suites recorded a combined 30 traceable attribution assistant calls. This count excludes troubleshooting retries and upstream modeling calls. The cases verify functionality. Estimating accuracy for a customer would require separate evidence.

### Verify workbooks, drafts and definitions

The tests started with synthetic Excel files for store revenue, subscription monthly active users and weighted customer service ratings. Testers uploaded and published the metrics and created two review approaches for each. Four tests passed, covering edit isolation, stale edits, cycle rejection, access across accounts and changes to source policies. Automation simulated business operations. No customer conducted an on-site acceptance review.

When a worksheet name conflicts with a temporary table in a query, the system chooses another temporary name. Logistics, manufacturing and bird survey workbooks covered conflicts involving `observations`, the snapshot table `ranked`, mixed case and nested business calendar queries. Existing definitions without conflicts remained unchanged. All 26 checks passed, including Excel import, independent ledger reconciliation, publication and watch recalculation for distinct bird species, closing warehouse stock and average delivery time.

Another 25 regression checks passed. These covered switching from an invalid dimension back to region in subscriptions and support, blocking retail execution across sources or with masking, object restrictions in existing manufacturing templates, branches with identical names and exhausted query budgets. The model played no role in deciding whether data was available.

Sixteen checks ran independently. Retail revenue fell from 48 to 40. Transaction count contributed +13 and average transaction value contributed -21, totaling -8. Subscription counts retained the distinct total of 3 when the group counts summed to 4. Other checks covered weighted support ratings, opposing evidence, pending human review and skipped branches.

Four API journeys using actual workbook files passed. Retail, subscription and support users each tested valid pairs and months with missing data in a single batch. After correcting the issue, they reran the trial and changed the draft. The older records remained readable. Readings for the specified region A were all 24. Invalid objects never widened the scope to all objects. The production browser build independently confirmed a subscription count of 3 and a support rating of 8.48, then opened the corresponding historical records.

### Interview users and review model suggestions

Using synthetic retail and subscription materials, Qwen3.6-35B-A3B running locally in LM Studio asked whether to deduct refunds and whether logins or orders defined activity. If a model reply was truncated, the modeling entry point retained the original workspace. After a support specification was uploaded, the live model asked whether the rating covered paying customers or all customers. No automatic save occurred. Other checks covered Word tables, damaged documents, offline editing and invalid references.

The application rejects suggestions containing fields outside the supported schema. Creation tests used the same local Qwen3.6-35B-A3B weights on a separate MLX service with thinking mode disabled. Two-turn conversations in retail and subscriptions produced the expected dimensions and hypotheses for review. The formula test identified paid order count times average transaction value and linked evidence of increased cancellations.

Five live model tests passed. Separate checks covered a live subscription API journey from workspace to confirmed save, plus 20 error-handling checks. Pairs of retail or support sum metrics on the same sheet returned 48 to 40 and 12 to 50 independently. The workspace-local keys matched, while the published keys were distinct.

The conversation distinguishes the user's latest answer from earlier questions. After a subscription user clarified the direction of the effect of a promotion ending, the assistant drafted a regional breakdown and a manual check. The multi-turn retail and subscription journeys passed again, along with four live model API checks. A separate trial published revenue, paid order count and average transaction value from one workbook. After a user described the product relationship, the test checked the actual bindings, both period readings and contributions of +13 and -21, then published the plan.

In manufacturing, the test checked that the model preserved the count of reworked items, avoided converting it into a rate and made no assumption about workshop responsibility. It verified the original metric name, unit, aggregation method, neutral wording, sources for new items and field applicability. User-supplied documents provide business context. Their content still needs verification, and a person must review the wording produced by the model.

The local live model passed 14 consecutive tests. Logistics, manufacturing and bird survey journeys each started with an Excel workbook, independent monthly reconciliation and publication. Users then described a plan, generated it, reviewed it and ran a trial. Delivery time rose from 20 to 26 minutes, reworked items rose from 20 to 29 and observed species fell from 3 to 2. Grouping by route, workshop and habitat worked. Detours, changes in raw material batches and less frequent observations all remained hypotheses awaiting verification.

### Revise plans and act on feedback

Impact checks for retail and support workbooks covered watch links, invalid dimensions, concurrent edits and changed metric definitions. The live model followed the specifications to set thresholds of a 350-yuan decrease and a decrease of 16 people. In another check it changed only the specified manual step to a 5-yuan decrease. An independent snapshot passed 42 focused checks. In the production browser build, the model revised subscription and support plans while the original v1 remained unchanged. With no model configured, the UI indicated that the model was disabled. After configuration, both browser tests passed.

The application generates the change summary from actual differences, including added, removed and modified items and their trigger thresholds. It rejects suggestions that put a numeric threshold on an unconditional check. Retail added and then removed a promotional stockout hypothesis. Subscriptions did the same for a login failure. Field-by-field comparisons confirmed restoration of the previous trees. Sixteen live model journeys with 18 inferences passed, including document revisions and conflicting feedback.

Twenty-one focused checks and two browser journeys passed. The live model proposed counterexample checks for a stockout of a low-traffic product and a login failure in regions without a promotion. When reviewers disagreed, it asked for clarification only. Subscription and support users revised the plan, reran the trial, published v2, ran the published version, recorded a rejection and generated and accepted a feedback suggestion in the browser. Both published versions remained unchanged.

A subscription team can add cross-region logins as a counterexample to a regional breakdown. Users can maintain counterexamples manually for formulas, dimensions, hypotheses and investigation steps. Calculations and historical records display the counterexamples for their own versions. Two steps querying the same dimension keep separate review notes. All 24 regression tests and two live model browser journeys for subscriptions and support passed. Each checked that the text stayed consistent from suggestion and acceptance through saving, reopening the editor and running another trial.

### Browser and watch execution

Three browser journeys passed. Retail used the live model for document upload, clarification, generation and acceptance. The test confirmed there was no automatic save before acceptance. Subscription and support users started from blank plans. All three edited, saved, reloaded and edited again. Tests used a production build, real pages and isolated application databases.

Subscription and support users ran trials and published in the production browser build. Synchronous retail and queued subscription runs both stayed within the default attribution budget. Additional tests covered unlinking, invalidated identities, repeated execution and changed evidence. With a total request limit of 17, only the supplementary result was blocked. The delivery journey ran once each on isolated SQLite and PostgreSQL 18 application databases. The watch continued using v1 after v2 was published. Rollback created v3 and preserved the original report link.

## Reproduce the checks

The business journeys use synthetic Excel workbooks and specifications. The assistant called a local Qwen3.6-35B-A3B model with 4-bit weights. The first interview used LM Studio. The full rerun used a local compatible MLX-LM endpoint with thinking mode disabled. The server determines the model ID.

Start the model service locally, install frontend dependencies and make Chrome or Chromium available. Use a Python environment with the backend test dependencies. Set `LOCAL_MODEL_ID` to the model ID listed by your service and adjust the port to match your configuration.

```sh
AGENTLAB_PLAN_LIVE_MODEL="${LOCAL_MODEL_ID:?}" AGENTLAB_PLAN_LIVE_PORT=18647 \
  python scripts/test-attribution-plans.py
python scripts/test-domain-acceptance.py --workers 6
```

The first command creates a separate output directory with production build logs, test reports, structured model suggestions, browser screenshots and a run summary. The checks fail if the model is unavailable, the assistant uses a fallback response, a focused test is skipped or a browser journey is incomplete. Model output varies. Review the names, units, hypotheses and actual changes in the UI. Unit tests also construct invalid replies to check rejection behavior. Those replies are excluded from the live model results.

Both commands default to temporary SQLite application databases. You can set `AGENTLAB_TEST_DATABASE_URL` to a PostgreSQL test service that allows temporary database creation. The focused test in `live_plan_storage.py` uses the selected application database directly. Most other workbook journeys use separate SQLite databases for isolation. Business data sources and the application database are managed separately. Passing checks on PostgreSQL as the application database does not establish compatibility with every external business database.
