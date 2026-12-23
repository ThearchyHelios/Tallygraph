"""1. `config` — 工作区级声明式 Harness 配置引擎（对标 OpenCode `config/`）。

支持从工作区目录及祖先目录发现 `agentlab.json` 或 `.agentlab/harness.json`，
支持将 `.agentlab/{calibers,catalog,workflows}` 中的声明式资产与运行库双向同步，使数据语义、受管口径与编排图随 Git 版本化。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

PermissionAction = Literal["allow", "ask", "deny"]
HarnessMode = Literal["explore", "governed", "architect"]

DEFAULT_PERMISSIONS: dict[str, PermissionAction] = {
    "datasource_read": "allow",
    "datasource_write": "ask",
    "catalog_propose": "allow",
    "catalog_confirm": "ask",
    "ontology_propose": "allow",
    "ontology_confirm": "ask",
    "caliber_promote": "ask",
    "workflow_run": "allow",
    "workflow_publish": "ask",
    "decision_execute": "ask",
    "custom_tool": "allow",
    "sandbox_exec": "ask",
    "external_http": "ask",
}


class HarnessModelConfig(BaseModel):
    provider: str | None = None
    kind: Literal["openai", "anthropic", "openai_compatible", "mock"] | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    api_key_env: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    temperature: float | None = 0.1
    max_tokens: int | None = None


class WebhookSpec(BaseModel):
    id: str | None = None
    url: str
    events: list[str] = Field(default_factory=lambda: ["turn.completed", "session.sealed", "anomaly.detected"])
    secret: str | None = None
    secret_env: str | None = None
    enabled: bool = True
    allow_private: bool = False
    description: str = ""


class DiagnosticsConfig(BaseModel):
    sql_check: bool = True
    coverage_probe: bool = True
    caliber_equivalence: bool = True
    citation_enforcement: bool = True
    analysis_claims_check: bool = True
    attribution_claims_check: bool = True
    max_auto_repairs: int = Field(default=2, ge=0, le=5)


class AttributionConfig(BaseModel):
    max_object_hops: int = Field(default=2, ge=0, le=3)
    mad_z_threshold: float = Field(default=3.0, gt=0.5, le=20.0)
    min_factor_share: float = Field(default=0.15, ge=0.0, le=1.0)
    cohort_max_entities: int = Field(default=200, ge=10, le=1000)
    event_alpha: float = Field(default=0.05, gt=0.0, le=0.5)
    event_page_size: int = Field(default=500, ge=10, le=900)
    event_max_pages: int = Field(default=6, ge=1, le=20)
    auto_l0_hint_on_trend: bool = True


class DecisionConfig(BaseModel):
    default_autonomy: Literal["L1", "L2", "L3", "L4"] = "L2"
    default_ttl_seconds: int = Field(default=14400, ge=60, le=604800)
    default_budget_ms: int = Field(default=10000, ge=500, le=120000)
    default_drift_threshold: float = Field(default=0.10, gt=0.0, le=1.0)
    outcome_harvest_days: int = Field(default=7, ge=1, le=365)


class DeclarativeDataSource(BaseModel):
    name: str
    kind: str = "sqlite"
    database: str = ""
    url: str = ""
    host: str | None = None
    port: int | None = None
    username: str | None = None
    description: str = ""
    readonly: bool = True
    mask_columns: list[str] = Field(default_factory=list)


class HarnessConfig(BaseModel):
    name: str = "agentlab-workspace"
    default_mode: HarnessMode = "governed"
    model: HarnessModelConfig = Field(default_factory=HarnessModelConfig)
    permissions: dict[str, PermissionAction] = Field(default_factory=lambda: dict(DEFAULT_PERMISSIONS))
    diagnostics: DiagnosticsConfig = Field(default_factory=DiagnosticsConfig)
    attribution: AttributionConfig = Field(default_factory=AttributionConfig)
    decision: DecisionConfig = Field(default_factory=DecisionConfig)
    datasources: list[DeclarativeDataSource] = Field(default_factory=list)
    webhooks: list[WebhookSpec] = Field(default_factory=list)
    calibers_dir: str = ".agentlab/calibers"
    catalog_dir: str = ".agentlab/catalog"
    ontology_dir: str = ".agentlab/ontology"
    workflows_dir: str = ".agentlab/workflows"
    instructions: list[str] = Field(default_factory=list)

    def policy_for(self, category: str, *, default: PermissionAction = "ask") -> PermissionAction:
        val = self.permissions.get(category)
        if val in ("allow", "ask", "deny"):
            return val
        return DEFAULT_PERMISSIONS.get(category, default)


def discover_config_path(start_dir: Path | str | None = None) -> Path | None:
    """向上查找 `agentlab.json` 或 `.agentlab/harness.json`。"""
    cur = Path(start_dir or Path.cwd()).resolve()
    for directory in (cur, *cur.parents):
        for rel in ("agentlab.json", ".agentlab/harness.json"):
            candidate = directory / rel
            if candidate.is_file():
                return candidate
        if (directory / ".git").exists():
            break
    return None


def load_config(start_dir: Path | str | None = None) -> tuple[HarnessConfig, Path, Path | None]:
    """加载工作区配置，返回 `(config, workspace_root, config_file_path)`。"""
    base = Path(start_dir or Path.cwd()).resolve()
    cfg_path = discover_config_path(base)
    if cfg_path is None:
        return HarnessConfig(), base, None

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = {k: v for k, v in raw.items() if k != "$schema"}
        merged_perms = dict(DEFAULT_PERMISSIONS)
        if isinstance(raw.get("permissions"), dict):
            for k, v in raw["permissions"].items():
                if v in ("allow", "ask", "deny"):
                    merged_perms[str(k)] = v
        raw["permissions"] = merged_perms
    cfg = HarnessConfig.model_validate(raw)
    ws_root = cfg_path.parent.parent if cfg_path.parent.name == ".agentlab" else cfg_path.parent
    return cfg, ws_root, cfg_path


def init_workspace(
    target_dir: Path | str | None = None,
    *,
    name: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """在目标目录初始化 `agentlab.json` 与 `.agentlab/{calibers,catalog,workflows}` 结构。"""
    root = Path(target_dir or Path.cwd()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    cfg_path = root / "agentlab.json"
    cfg = HarnessConfig(name=name or root.name or "agentlab-workspace")
    created_file = False
    if overwrite or not cfg_path.exists():
        payload = {"$schema": "https://agentlab.local/schemas/harness.v1.json", **cfg.model_dump()}
        cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        created_file = True

    dirs_created: list[str] = []
    for rel in (cfg.calibers_dir, cfg.catalog_dir, cfg.ontology_dir, cfg.workflows_dir):
        d = root / rel
        d.mkdir(parents=True, exist_ok=True)
        dirs_created.append(str(d))

    readme_path = root / ".agentlab" / "README.md"
    if not readme_path.exists():
        readme_path.write_text(
            "# .agentlab 工作区资产目录\n\n"
            "- `calibers/`  : 存放 OSI JSON 或 dbt MetricFlow YAML 语义指标与口径声明\n"
            "- `catalog/`   : 存放按数据源导出的结构化数据目录事实 JSON\n"
            "- `ontology/`  : 存放标准业务实体、对象拓扑关系与离散事件流绑定 JSON\n"
            "- `workflows/` : 存放已固化的受管工作流图定义 JSON\n",
            encoding="utf-8",
        )
    return {
        "workspace_root": str(root),
        "config_path": str(cfg_path),
        "created_config": created_file,
        "directories": dirs_created,
    }


async def sync_workspace_to_db(
    db_session: Any,
    *,
    start_dir: Path | str | None = None,
) -> dict[str, Any]:
    """将工作区中的声明式数据源、OSI/MetricFlow 语义指标与固化工作流同步到运行数据库。"""
    from sqlalchemy import select

    from app.core.artifact_store import graph_hash
    from app.data.semantic_interchange import import_semantic_interchange
    from app.db.models import DataSource, Workflow

    cfg, root, cfg_path = load_config(start_dir)
    synced_sources: list[str] = []
    imported_metrics = 0
    synced_workflows: list[str] = []

    # 1. 声明式数据源
    from app.api.datasources import _reserved_reason

    for ds_spec in cfg.datasources:
        existing = (
            await db_session.execute(select(DataSource).where(DataSource.name == ds_spec.name))
        ).scalar_one_or_none()
        if existing is None:
            db_target = ds_spec.database or ds_spec.url.removeprefix("sqlite:///")
            if ds_spec.kind == "sqlite" and db_target and not Path(db_target).is_absolute():
                db_target = str((root / db_target).resolve())
            if reason := _reserved_reason(ds_spec.kind, db_target):
                raise ValueError(f"工作区数据源 `{ds_spec.name}` 被拒绝：{reason}")
            row = DataSource(
                name=ds_spec.name,
                kind=ds_spec.kind,
                host=ds_spec.host,
                port=ds_spec.port,
                database=db_target,
                username=ds_spec.username,
                description=ds_spec.description,
                readonly=ds_spec.readonly,
                options={"mask_columns": list(ds_spec.mask_columns)} if ds_spec.mask_columns else {},
            )
            db_session.add(row)
            synced_sources.append(ds_spec.name)
    if synced_sources:
        await db_session.flush()

    # 2. .agentlab/calibers/ 下的 OSI / MetricFlow 文件
    cal_dir = root / cfg.calibers_dir
    if cal_dir.is_dir():
        for file_path in sorted(cal_dir.iterdir()):
            if not file_path.is_file() or file_path.suffix.lower() not in (".json", ".yaml", ".yml"):
                continue
            content = file_path.read_text(encoding="utf-8")
            fmt = "metricflow_yaml" if file_path.suffix.lower() in (".yaml", ".yml") else "osi"
            doc_arg: dict[str, Any] | None = None
            if fmt == "osi":
                try:
                    raw_obj = json.loads(content)
                    if isinstance(raw_obj, dict) and isinstance(raw_obj.get("document"), dict):
                        doc_arg = raw_obj["document"]
                except Exception:  # noqa: BLE001
                    doc_arg = None
            try:
                res = await import_semantic_interchange(
                    db_session,
                    document=doc_arg,
                    content=None if doc_arg is not None else content,
                    fmt=fmt,
                    overwrite=True,
                )
                imported_metrics += len(res.get("created") or []) + len(res.get("updated") or [])
            except Exception:  # noqa: BLE001
                continue

    # 3. .agentlab/workflows/ 下的工作流 JSON
    wf_dir = root / cfg.workflows_dir
    if wf_dir.is_dir():
        for file_path in sorted(wf_dir.glob("*.json")):
            try:
                raw_wf = json.loads(file_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(raw_wf, dict) or not isinstance(raw_wf.get("graph"), dict):
                continue
            wf_name = str(raw_wf.get("name") or file_path.stem).strip()
            # 工作流允许同名。同步只补缺失的名称，不选择或覆盖其中任何一份本地编排。
            name_taken = select(Workflow.id).where(Workflow.name == wf_name).exists()
            if not await db_session.scalar(select(name_taken)):
                wf = Workflow(
                    name=wf_name,
                    description=str(raw_wf.get("description") or f"从工作区 {file_path.name} 同步"),
                    graph=raw_wf["graph"],
                )
                db_session.add(wf)
                synced_workflows.append(f"{wf_name} ({graph_hash(raw_wf['graph'])[:8]})")

    # 4. .agentlab/ontology/ 下的标准业务实体与对象关系拓扑 JSON
    synced_entities = 0
    ont_dir = root / cfg.ontology_dir
    if ont_dir.is_dir():
        from app.data import entities as ent_mod

        for file_path in sorted(ont_dir.glob("*.json")):
            try:
                raw_ont = json.loads(file_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            ent_items = (
                raw_ont.get("entities")
                if isinstance(raw_ont, dict) and isinstance(raw_ont.get("entities"), list)
                else (raw_ont if isinstance(raw_ont, list) else [])
            )
            for item in ent_items:
                if not isinstance(item, dict) or not item.get("key"):
                    continue
                ekey = str(item["key"]).strip().lower()
                try:
                    existing_ent = await ent_mod.get_entity_by_key(db_session, ekey)
                    clean_item = {k: v for k, v in item.items() if k not in ("id", "version", "created_at", "updated_at")}
                    if existing_ent is None:
                        await ent_mod.create_entity(db_session, clean_item, actor="workspace_sync")
                    else:
                        await ent_mod.update_entity(db_session, existing_ent.id, clean_item, actor="workspace_sync")
                    synced_entities += 1
                except Exception:  # noqa: BLE001
                    continue

    # 5. .agentlab/catalog/ 下的按数据源导出的结构化数据目录事实 JSON
    synced_catalog_tables = 0
    cat_dir = root / cfg.catalog_dir
    if cat_dir.is_dir():
        from app.db.models import CatalogNote

        for file_path in sorted(cat_dir.glob("*.json")):
            try:
                raw_cat = json.loads(file_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(raw_cat, dict):
                continue
            src_name = str(raw_cat.get("datasource") or raw_cat.get("source") or file_path.stem).strip()
            tables_map = raw_cat.get("tables")
            if not src_name or not isinstance(tables_map, dict):
                continue
            ds_row = (
                await db_session.execute(select(DataSource).where(DataSource.name == src_name))
            ).scalar_one_or_none()
            if ds_row is None:
                continue
            for tname, tnotes in tables_map.items():
                if not isinstance(tname, str) or not isinstance(tnotes, dict):
                    continue
                notes_obj = tnotes.get("notes") if isinstance(tnotes.get("notes"), dict) else tnotes
                existing_note = (
                    await db_session.execute(
                        select(CatalogNote).where(
                            CatalogNote.source_id == ds_row.id,
                            CatalogNote.table_name == tname,
                        )
                    )
                ).scalar_one_or_none()
                if existing_note is None:
                    db_session.add(
                        CatalogNote(
                            source_id=ds_row.id,
                            table_name=tname,
                            notes=notes_obj,
                            version=1,
                            updated_by="workspace_sync",
                        )
                    )
                else:
                    existing_note.notes = notes_obj
                    existing_note.version = int(existing_note.version or 1) + 1
                    existing_note.updated_by = "workspace_sync"
                synced_catalog_tables += 1

    if cfg.webhooks:
        from agentlab_harness.webhooks import webhook_manager

        webhook_manager.sync_from_config(cfg.webhooks)

    await db_session.commit()
    return {
        "workspace_root": str(root),
        "config_path": str(cfg_path) if cfg_path else None,
        "synced_datasources": synced_sources,
        "imported_metrics": imported_metrics,
        "synced_entities": synced_entities,
        "synced_catalog_tables": synced_catalog_tables,
        "synced_workflows": synced_workflows,
    }


async def export_workspace_from_db(
    db_session: Any,
    *,
    start_dir: Path | str | None = None,
) -> dict[str, Any]:
    """将数据库中的语义指标与工作流导出至 `.agentlab/`，便于随 Git 提交审阅。"""
    from sqlalchemy import select

    from app.data import catalog as data_catalog, entities as ent_mod
    from app.data.semantic_interchange import export_semantic_interchange
    from app.db.models import DataSource, Workflow

    cfg, root, _ = load_config(start_dir)
    cal_dir = root / cfg.calibers_dir
    cat_dir = root / cfg.catalog_dir
    ont_dir = root / cfg.ontology_dir
    wf_dir = root / cfg.workflows_dir
    cal_dir.mkdir(parents=True, exist_ok=True)
    cat_dir.mkdir(parents=True, exist_ok=True)
    ont_dir.mkdir(parents=True, exist_ok=True)
    wf_dir.mkdir(parents=True, exist_ok=True)

    osi_payload = await export_semantic_interchange(db_session, fmt="osi")
    mf_yaml = await export_semantic_interchange(db_session, fmt="metricflow_yaml")
    osi_file = cal_dir / "semantic_metrics.osi.json"
    mf_file = cal_dir / "semantic_metrics.metricflow.yaml"
    osi_doc = (
        osi_payload["document"]
        if isinstance(osi_payload, dict) and isinstance(osi_payload.get("document"), dict)
        else osi_payload
    )
    osi_file.write_text(json.dumps(osi_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if isinstance(mf_yaml, dict) and "yaml" in mf_yaml:
        mf_file.write_text(str(mf_yaml["yaml"]), encoding="utf-8")
    elif isinstance(mf_yaml, str):
        mf_file.write_text(mf_yaml, encoding="utf-8")

    workflows = list((await db_session.execute(select(Workflow).order_by(Workflow.updated_at.desc()))).scalars())
    exported_wfs: list[str] = []
    for wf in workflows[:50]:
        slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in wf.name).strip("_") or wf.id[:8]
        out_file = wf_dir / f"{slug}__{wf.id[:8]}.json"
        out_file.write_text(
            json.dumps(
                {
                    "id": wf.id,
                    "name": wf.name,
                    "description": wf.description,
                    "published_version": wf.published_version,
                    "graph": wf.graph,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        exported_wfs.append(str(out_file.name))

    ent_rows = await ent_mod.list_entities(db_session)
    ent_file = ont_dir / "entities.json"
    ent_file.write_text(
        json.dumps(
            {"entities": [ent_mod.entity_to_dict(r) for r in ent_rows]},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    exported_catalogs: list[str] = []
    sources = list((await db_session.execute(select(DataSource).order_by(DataSource.name))).scalars())
    for ds in sources:
        cat_map = await data_catalog.read_catalog(db_session, ds.id)
        if not cat_map:
            continue
        slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in ds.name).strip("_") or ds.id[:8]
        cat_file = cat_dir / f"{slug}.json"
        cat_payload = {
            "datasource": ds.name,
            "kind": ds.kind,
            "tables": {
                tname: {"version": entry.version, "notes": entry.notes}
                for tname, entry in sorted(cat_map.items())
            },
        }
        cat_file.write_text(json.dumps(cat_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        exported_catalogs.append(cat_file.name)

    return {
        "workspace_root": str(root),
        "caliber_files": [osi_file.name, mf_file.name],
        "catalog_files": exported_catalogs,
        "ontology_files": [ent_file.name],
        "workflow_files": exported_wfs,
    }
