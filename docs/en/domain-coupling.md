English | [Simplified Chinese](../zh-CN/domain-coupling.md)

# Review industry-specific assumptions

Run `python scripts/audit-domain-coupling.py --summary` for counts by area. Omit the flag to see filenames and line numbers. The script scans tracked code and configuration and prints classifications and locations without the matching text. It includes comments, compatibility fields and examples. Implicit assumptions can escape a keyword search, so test their effect with data.

## Initial findings

At `2bef3fdc` on 2026-12-22 UTC, the scan flagged 51 modeling lines, 34 monitoring lines, 40 frontend lines, 127 other runtime lines, 219 demo lines and 2,144 test and tooling lines. Review them in order of potential business impact.

| Area | What to inspect | Acceptance check |
| --- | --- | --- |
| `backend/app/modeling/compiler.py` | Silent date fallbacks, allocation of coarse deductions and repeated denominators | Compare the main query, independent calculation, publication preview and runtime for two unequal periods. Missing mappings must block publication. Unsupported grain must fail explicitly. |
| Modeling analyzer and maintenance | Industry acronyms, fixed calendars, auxiliary dates, negation and inferred roles overriding manual choices | Compare negated statements, limited use, true conflicts and inputs with no industry hints. Check three-way differences and questions after reanalysis. |
| Modeling verifier and publisher | Object hierarchy inferred from column names and inconsistent definitions | Rename all fields. Changing the mapping must invalidate previous verification. Verify again before publishing or creating a watch. |
| `frontend/src/pages/modeling` | Calendar and role menus specific to manufacturing or logistics | Use registered options to complete the flow with unfamiliar calendars and names. |
| `backend/app/monitoring` | Industry vocabulary in claim selection, model filters and reconciliation | Check whether vocabulary changes evidence collection or only sample text. Inspect questions and explanations for wrong assumptions. |
| Modeling samples and monitoring demos | Synthetic scenarios leaking into normal use | Start with an empty workspace. Samples should appear only when explicitly requested. |
| Harness, data, chat and ledger | Specialized decision models, legacy metrics and examples | Verify that specialized assumptions require explicit selection before adding another model. |

## Onboard a new project

1. Keep authorization, queries, storage, scheduling and audit in the platform. Use typed operations for time, aggregation, deduplication, deductions and verification.
2. A domain pack supplies vocabulary, role hints, candidate questions and available capabilities. Keep customer tables, columns, calendars and exceptions in the workspace. Packs cannot carry executable SQL or arbitrary code.
3. Documents and models suggest candidates. Keep the sources, conflicts and missing fields visible. Check permissions and executability separately. Reserve reference answers for verification.
4. If existing operations support a new industry, limit the work to configuration and tests. For a new operation, document the missing capability, an independent calculation and at least two applicable scenarios.

## Use a domain pack

Builders can select generic, manufacturing, logistics or automatic detection. Detection considers business documents and the domain description first, then approved field names if needed. Ties select the generic pack. After a pack or customer mapping changes, rerun joint analysis and verification before publication.

For a custom archival catalog, send the following body to `PATCH /api/modeling/workspaces/{id}`.

```json
{
  "business_settings": {
    "domain_pack": {
      "id": "archival",
      "version": 1,
      "title": "Archive catalog",
      "period_terms": {"calendar_lookup": ["archive calendar"]},
      "period_prompt": "Which period should receive these catalog entries?",
      "metric_names": {"accession rate": "Archive accession rate"},
      "roles": {"numerator": ["indexed"], "denominator": ["catalogued"]}
    }
  }
}
```

Workspace settings accept known roles, terminology, names and question prompts. Algorithms, permissions and physical tables require separate configuration. Use the API to import the pack and the UI to check its ID and version. Save the original request before replacing a workspace's configuration.

### Map columns and assign periods

1. Choose an authorized fact table. Map the source date, parent, object, detail level, numerator and denominator. Sum additive denominators. Enable deduplication for repeated limits at the same grain. Bind daily limits separately.
2. For intervals, map both endpoints. The source date and full object path identify a logical interval. Assign split rows using the earliest start or latest end across the complete interval. If each fragment has its own calendar date, obtain a stable interval key from the source owner.
3. For calendar assignment, select the calendar table on the same source, source date and reporting date. Regional calendars may map a parent object to a scope column. Each date and scope must match exactly one valid reporting date. Missing or duplicate rows block verification. Operating days and reporting-date mappings are independent.
4. Resolve the questions and compare business documents, two-period calculations and the independent ledger. When deductions or limits exist only at daily grain, detail contributions and unallocated amounts remain visible. Finer net-ratio queries are blocked.
5. On revisions, recheck negation, auxiliary uses and conflicts. Check model suggestions against source text and roles. An unsupported operation blocks publication. Add vocabulary and analyze again if the system misses a term.

The [archive tests](../../backend/tests/test_domain_pack_archive.py) use two naming schemes, two parent institutions, repeated child IDs, different calendars and independent ledgers. Also check [date evidence](../../backend/tests/test_period_evidence.py), [calendar coverage](../../backend/tests/test_semantic_calendar.py) and [drill-down limits](../../backend/tests/test_semantic_operators.py).

The [nursery workspace API test](../../backend/tests/test_domain_pack_nursery_api.py) starts with a blank workspace and uploads a custom spreadsheet. A germination day uses the interval end date. Identically named trays stay separate across sites and an overnight interval crossing leap day belongs to the following day. A new pack version requires fresh analysis and verification.

Use `YYYY-MM-DD` for calendar dates and `YYYY-MM-DD HH:MM:SS` for interval timestamps. The system checks raw records outside the reference period as well. Correct invalid dates or times and retry. A record with no assignable period could belong to either period, so it blocks verification for that object. A tray with the same name at another site can still be checked independently.

### Limits

Modeling candidates, period assignment, major role hints and business confirmation use the pack. Legacy fields and demo scenarios retain older names. Other runtime components still contain specialized logic and examples. Review customer documents manually even when automatic detection or offline text analysis succeeds. Calendar lookup supports exact date and scope matching only.
