"""AI Business Modeling & Continuous Maintenance Center (`app.modeling`).

Unifies AgentLab's existing capabilities behind a business-friendly modeling & maintenance workflow:
- Multi-document + database joint discovery (`analyzer.py`)
- Business confirmation queue with provenance, sample diffs, audit & undo (`questions.py`)
- Side-by-side trial calculation, independent reference reconciliation & edge-case checks (`verifier.py`)
- Role-gated atomic publish, old-watch protection & rollback (`publisher.py`)
- Incremental v2 spec 3-way B/L/R diff, new-object/unknown-code discovery & review case memory (`maintenance.py`)
"""
from __future__ import annotations

__all__ = [
    "analyzer",
    "maintenance",
    "publisher",
    "questions",
    "verifier",
]
