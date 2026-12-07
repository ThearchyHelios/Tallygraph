"""OpenTelemetry GenAI（`gen_ai.*`）语义约定追踪收集器与 Prometheus 指标聚合器。

设计目标：
- 零第三方强依赖：使用标准库 `collections.deque`、`threading.Lock` 与 `contextvars` 实现线程与协程安全的
  内存环形缓冲 Span 收集器（默认保留最近 2,000 条 Span）与指标计数器 / 直方图；
- 遵循 OpenTelemetry GenAI 与 Database 语义约定字段：
  `gen_ai.operation.name`、`gen_ai.system`、`gen_ai.request.model`、
  `gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens`、`db.system`、`agentlab.run_id`；
- 若运行环境安装了 `opentelemetry-api`，自动将 Span 同步桥接至全局 Tracer。
"""
from __future__ import annotations

from collections import deque
import contextvars
from dataclasses import dataclass, field
import math
import os
import threading
import time
from typing import Any

try:
    from opentelemetry import trace as _otel_trace  # type: ignore[import-not-found]
    from opentelemetry.trace import Status as _OtelStatus, StatusCode as _OtelStatusCode  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - 零强依赖兜底
    _otel_trace = None
    _OtelStatus = None
    _OtelStatusCode = None

# OpenTelemetry 语义约定标准属性名
ATTR_GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
ATTR_GEN_AI_SYSTEM = "gen_ai.system"
ATTR_GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
ATTR_GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
ATTR_GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
ATTR_DB_SYSTEM = "db.system"
ATTR_DB_OPERATION = "db.operation.name"
ATTR_DB_STATEMENT = "db.statement"
ATTR_AGENTLAB_RUN_ID = "agentlab.run_id"
ATTR_AGENTLAB_COST_USD = "agentlab.cost_usd"

DEFAULT_MAX_SPANS = 2000
SQL_LATENCY_BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

_KIND_TO_OTLP = {
    "INTERNAL": "SPAN_KIND_INTERNAL",
    "SERVER": "SPAN_KIND_SERVER",
    "CLIENT": "SPAN_KIND_CLIENT",
    "PRODUCER": "SPAN_KIND_PRODUCER",
    "CONSUMER": "SPAN_KIND_CONSUMER",
}


def _new_trace_id() -> str:
    return os.urandom(16).hex()


def _new_span_id() -> str:
    return os.urandom(8).hex()


def _otlp_attr_value(val: Any) -> dict[str, Any]:
    if isinstance(val, bool):
        return {"boolValue": val}
    if isinstance(val, int):
        return {"intValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val if math.isfinite(val) else 0.0}
    return {"stringValue": str(val)}


@dataclass
class SpanRecord:
    """单条追踪 Span 记录。"""

    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str = "INTERNAL"
    start_time_ns: int = 0
    end_time_ns: int = 0
    attributes: dict[str, Any] = field(default_factory=dict)
    status_code: str = "OK"  # UNSET | OK | ERROR
    status_message: str = ""

    @property
    def run_id(self) -> str | None:
        val = self.attributes.get(ATTR_AGENTLAB_RUN_ID)
        return str(val) if val else None

    @property
    def duration_ms(self) -> float:
        if self.end_time_ns <= self.start_time_ns:
            return 0.0
        return round((self.end_time_ns - self.start_time_ns) / 1_000_000.0, 3)

    def to_otlp_dict(self) -> dict[str, Any]:
        attrs = [
            {"key": str(k), "value": _otlp_attr_value(v)}
            for k, v in self.attributes.items()
            if v is not None
        ]
        code_map = {"UNSET": "STATUS_CODE_UNSET", "OK": "STATUS_CODE_OK", "ERROR": "STATUS_CODE_ERROR"}
        return {
            "traceId": self.trace_id,
            "spanId": self.span_id,
            "parentSpanId": self.parent_span_id or "",
            "name": self.name,
            "kind": _KIND_TO_OTLP.get(self.kind.upper(), "SPAN_KIND_INTERNAL"),
            "startTimeUnixNano": str(self.start_time_ns),
            "endTimeUnixNano": str(self.end_time_ns),
            "durationMs": self.duration_ms,
            "attributes": attrs,
            "attributesMap": {str(k): v for k, v in self.attributes.items() if v is not None},
            "status": {
                "code": code_map.get(self.status_code.upper(), "STATUS_CODE_OK"),
                **({"message": self.status_message} if self.status_message else {}),
            },
        }


_ACTIVE_SPAN: contextvars.ContextVar[SpanRecord | None] = contextvars.ContextVar(
    "agentlab_active_span",
    default=None,
)


def _prom_escape(val: str) -> str:
    return str(val).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class TelemetryCollector:
    """线程/协程安全的内存环形缓冲 Span 收集器与 Prometheus 指标存储。"""

    def __init__(self, maxlen: int = DEFAULT_MAX_SPANS) -> None:
        self._maxlen = max(1, int(maxlen))
        self._lock = threading.Lock()
        self._spans: deque[SpanRecord] = deque(maxlen=self._maxlen)
        # (status, run_class) -> count
        self._runs_total: dict[tuple[str, str], int] = {}
        # (direction, system, model) -> token count
        self._tokens_total: dict[tuple[str, str, str], int] = {}
        # (system, model) -> cost usd
        self._cost_usd_total: dict[tuple[str, str], float] = {}
        # db_system -> {"buckets": [int...], "count": int, "sum": float}
        self._sql_hist: dict[str, dict[str, Any]] = {}

    def add_span(self, span: SpanRecord) -> None:
        with self._lock:
            self._spans.append(span)

    def record_run(self, *, status: str = "succeeded", run_class: str = "formal", count: int = 1) -> None:
        key = (str(status or "unknown"), str(run_class or "exploratory"))
        with self._lock:
            self._runs_total[key] = self._runs_total.get(key, 0) + max(0, int(count))

    def record_tokens_and_cost(
        self,
        *,
        system: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        sys_label = str(system or "unknown")
        mod_label = str(model or "unknown")
        in_tok = max(0, int(input_tokens or 0))
        out_tok = max(0, int(output_tokens or 0))
        usd = max(0.0, float(cost_usd or 0.0))
        with self._lock:
            in_key = ("input", sys_label, mod_label)
            out_key = ("output", sys_label, mod_label)
            self._tokens_total[in_key] = self._tokens_total.get(in_key, 0) + in_tok
            self._tokens_total[out_key] = self._tokens_total.get(out_key, 0) + out_tok
            c_key = (sys_label, mod_label)
            self._cost_usd_total[c_key] = self._cost_usd_total.get(c_key, 0.0) + usd

    def observe_sql_latency(self, *, db_system: str, duration_s: float) -> None:
        sys_label = str(db_system or "sql")
        dur = max(0.0, float(duration_s or 0.0))
        with self._lock:
            entry = self._sql_hist.get(sys_label)
            if entry is None:
                entry = {
                    "buckets": [0] * len(SQL_LATENCY_BUCKETS),
                    "count": 0,
                    "sum": 0.0,
                }
                self._sql_hist[sys_label] = entry
            for idx, bound in enumerate(SQL_LATENCY_BUCKETS):
                if dur <= bound:
                    entry["buckets"][idx] += 1
            entry["count"] += 1
            entry["sum"] += dur

    def list_spans(self, *, run_id: str | None = None, limit: int = 200) -> list[SpanRecord]:
        with self._lock:
            snapshot = list(self._spans)
        if run_id:
            target = str(run_id).strip()
            snapshot = [s for s in snapshot if s.run_id == target]
        # 按最新逆序截取后再按时间正序或逆序输出，这里保留最近 limit 条（最新在前便于排查）
        return list(reversed(snapshot))[: max(1, int(limit))]

    def export_otlp(self, *, run_id: str | None = None, limit: int = 200) -> dict[str, Any]:
        spans = self.list_spans(run_id=run_id, limit=limit)
        otlp_spans = [s.to_otlp_dict() for s in spans]
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": "agentlab"}},
                            {"key": "service.version", "value": {"stringValue": "1.0.0"}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "agentlab.telemetry", "version": "1.0.0"},
                            "spans": otlp_spans,
                        }
                    ],
                }
            ],
            "spans": otlp_spans,
            "total": len(otlp_spans),
        }

    def snapshot_metrics(self) -> dict[str, Any]:
        with self._lock:
            return {
                "runs_total": dict(self._runs_total),
                "tokens_total": dict(self._tokens_total),
                "cost_usd_total": dict(self._cost_usd_total),
                "sql_hist": {
                    k: {"buckets": list(v["buckets"]), "count": v["count"], "sum": v["sum"]}
                    for k, v in self._sql_hist.items()
                },
                "spans_buffered": len(self._spans),
            }

    def clear(self) -> None:
        with self._lock:
            self._spans.clear()
            self._runs_total.clear()
            self._tokens_total.clear()
            self._cost_usd_total.clear()
            self._sql_hist.clear()


collector = TelemetryCollector()


class _SpanContextManager:
    """支持同步 `with` 与异步 `async with` 的 Span 上下文管理器，同时桥接全局 OpenTelemetry Tracer。"""

    def __init__(
        self,
        name: str,
        *,
        kind: str = "INTERNAL",
        run_id: str | None = None,
        attributes: dict[str, Any] | None = None,
        target_collector: TelemetryCollector | None = None,
    ) -> None:
        self._name = name
        self._kind = kind
        self._explicit_run_id = run_id
        self._init_attrs = dict(attributes or {})
        self._collector = target_collector or collector
        self._record: SpanRecord | None = None
        self._ctx_token: contextvars.Token[SpanRecord | None] | None = None
        self._otel_cm: Any = None
        self._otel_span: Any = None

    def _enter(self) -> SpanRecord:
        parent = _ACTIVE_SPAN.get()
        trace_id = parent.trace_id if parent is not None else _new_trace_id()
        parent_span_id = parent.span_id if parent is not None else None
        inherited_run_id = self._explicit_run_id or (parent.run_id if parent is not None else None)
        attrs = dict(self._init_attrs)
        if inherited_run_id and ATTR_AGENTLAB_RUN_ID not in attrs:
            attrs[ATTR_AGENTLAB_RUN_ID] = inherited_run_id

        rec = SpanRecord(
            trace_id=trace_id,
            span_id=_new_span_id(),
            parent_span_id=parent_span_id,
            name=self._name,
            kind=self._kind,
            start_time_ns=time.time_ns(),
            attributes=attrs,
        )
        self._record = rec
        self._ctx_token = _ACTIVE_SPAN.set(rec)

        if _otel_trace is not None:
            try:
                tracer = _otel_trace.get_tracer("agentlab.telemetry", "1.0.0")
                self._otel_cm = tracer.start_as_current_span(self._name)
                self._otel_span = self._otel_cm.__enter__()
                for k, v in attrs.items():
                    if v is not None and isinstance(v, (str, bool, int, float)):
                        self._otel_span.set_attribute(str(k), v)
            except Exception:  # noqa: BLE001
                self._otel_cm = None
                self._otel_span = None
        return rec

    def _exit(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        rec = self._record
        if rec is not None:
            rec.end_time_ns = max(rec.start_time_ns, time.time_ns())
            if exc_val is not None:
                rec.status_code = "ERROR"
                rec.status_message = f"{type(exc_val).__name__}: {exc_val}"
            self._collector.add_span(rec)

        if self._otel_span is not None:
            try:
                if rec is not None:
                    for k, v in rec.attributes.items():
                        if v is not None and isinstance(v, (str, bool, int, float)):
                            self._otel_span.set_attribute(str(k), v)
                if exc_val is not None and _OtelStatus is not None and _OtelStatusCode is not None:
                    self._otel_span.record_exception(exc_val)
                    self._otel_span.set_status(_OtelStatus(_OtelStatusCode.ERROR, str(exc_val)))
            except Exception:  # noqa: BLE001
                pass
        if self._otel_cm is not None:
            try:
                self._otel_cm.__exit__(exc_type, exc_val, exc_tb)
            except Exception:  # noqa: BLE001
                pass

        if self._ctx_token is not None:
            _ACTIVE_SPAN.reset(self._ctx_token)

    def __enter__(self) -> SpanRecord:
        return self._enter()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self._exit(exc_type, exc_val, exc_tb)
        return False

    async def __aenter__(self) -> SpanRecord:
        return self._enter()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self._exit(exc_type, exc_val, exc_tb)
        return False


def start_span(
    name: str,
    *,
    kind: str = "INTERNAL",
    run_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> _SpanContextManager:
    """创建并激活一条 Span（支持 `with` 与 `async with`）。"""
    return _SpanContextManager(name, kind=kind, run_id=run_id, attributes=attributes)


def record_genai_span(
    *,
    operation: str = "chat",
    system: str = "openai",
    model: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    duration_s: float = 0.0,
    run_id: str | None = None,
    attributes: dict[str, Any] | None = None,
    error: str | None = None,
) -> SpanRecord:
    """直接记录一条符合 OpenTelemetry `gen_ai.*` 语义约定的模型调用 Span，并累加 token 与估算成本指标。"""
    end_ns = time.time_ns()
    dur_ns = max(0, int(float(duration_s or 0.0) * 1_000_000_000))
    start_ns = max(0, end_ns - dur_ns)
    parent = _ACTIVE_SPAN.get()
    eff_run_id = run_id or (parent.run_id if parent is not None else None)

    attrs: dict[str, Any] = {
        ATTR_GEN_AI_OPERATION_NAME: operation,
        ATTR_GEN_AI_SYSTEM: system,
        ATTR_GEN_AI_REQUEST_MODEL: model or "unknown",
        ATTR_GEN_AI_USAGE_INPUT_TOKENS: max(0, int(input_tokens or 0)),
        ATTR_GEN_AI_USAGE_OUTPUT_TOKENS: max(0, int(output_tokens or 0)),
        ATTR_AGENTLAB_COST_USD: round(max(0.0, float(cost_usd or 0.0)), 8),
    }
    if eff_run_id:
        attrs[ATTR_AGENTLAB_RUN_ID] = eff_run_id
    if attributes:
        attrs.update(attributes)

    span_name = f"{operation} {model}".strip() if model else operation
    rec = SpanRecord(
        trace_id=parent.trace_id if parent is not None else _new_trace_id(),
        span_id=_new_span_id(),
        parent_span_id=parent.span_id if parent is not None else None,
        name=span_name,
        kind="CLIENT",
        start_time_ns=start_ns,
        end_time_ns=end_ns,
        attributes=attrs,
        status_code="ERROR" if error else "OK",
        status_message=error or "",
    )
    collector.add_span(rec)
    collector.record_tokens_and_cost(
        system=system,
        model=model or "unknown",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
    )
    if _otel_trace is not None:
        try:
            tracer = _otel_trace.get_tracer("agentlab.telemetry", "1.0.0")
            with tracer.start_as_current_span(span_name) as ot_span:
                for k, v in attrs.items():
                    if v is not None and isinstance(v, (str, bool, int, float)):
                        ot_span.set_attribute(str(k), v)
        except Exception:  # noqa: BLE001
            pass
    return rec


def record_db_span(
    *,
    operation: str = "SELECT",
    db_system: str = "sqlite",
    statement: str | None = None,
    duration_s: float = 0.0,
    run_id: str | None = None,
    source_name: str = "",
    error: str | None = None,
) -> SpanRecord:
    """记录一条数据库查询 Span（`db.system`）并观测 SQL 执行耗时直方图。"""
    end_ns = time.time_ns()
    dur_ns = max(0, int(float(duration_s or 0.0) * 1_000_000_000))
    start_ns = max(0, end_ns - dur_ns)
    parent = _ACTIVE_SPAN.get()
    eff_run_id = run_id or (parent.run_id if parent is not None else None)

    attrs: dict[str, Any] = {
        ATTR_DB_SYSTEM: db_system or "sql",
        ATTR_DB_OPERATION: operation,
    }
    if statement:
        attrs[ATTR_DB_STATEMENT] = statement[:2000]
    if source_name:
        attrs["agentlab.datasource"] = source_name
    if eff_run_id:
        attrs[ATTR_AGENTLAB_RUN_ID] = eff_run_id

    span_name = f"db.{operation.lower()}" + (f" {source_name}" if source_name else "")
    rec = SpanRecord(
        trace_id=parent.trace_id if parent is not None else _new_trace_id(),
        span_id=_new_span_id(),
        parent_span_id=parent.span_id if parent is not None else None,
        name=span_name,
        kind="CLIENT",
        start_time_ns=start_ns,
        end_time_ns=end_ns,
        attributes=attrs,
        status_code="ERROR" if error else "OK",
        status_message=error or "",
    )
    collector.add_span(rec)
    collector.observe_sql_latency(db_system=db_system or "sql", duration_s=duration_s)
    return rec


def record_run_metric(*, status: str = "succeeded", run_class: str = "formal", run_id: str | None = None) -> None:
    """累加运行总数计数。"""
    collector.record_run(status=status, run_class=run_class)
    if run_id:
        with start_span("agentlab.run", run_id=run_id, attributes={"agentlab.run.status": status, "agentlab.run.class": run_class}):
            pass


def render_prometheus_metrics(
    *,
    db_runs: dict[tuple[str, str], int] | None = None,
    db_tokens: dict[tuple[str, str, str], int] | None = None,
    db_cost_usd: dict[tuple[str, str], float] | None = None,
) -> str:
    """渲染标准 Prometheus `text/plain; version=0.0.4` 指标暴露文本。"""
    snap = collector.snapshot_metrics()

    merged_runs = dict(snap["runs_total"])
    for key, cnt in (db_runs or {}).items():
        merged_runs[key] = max(merged_runs.get(key, 0), int(cnt))

    merged_tokens = dict(snap["tokens_total"])
    for key, cnt in (db_tokens or {}).items():
        merged_tokens[key] = max(merged_tokens.get(key, 0), int(cnt))

    merged_cost = dict(snap["cost_usd_total"])
    for key, val in (db_cost_usd or {}).items():
        merged_cost[key] = max(merged_cost.get(key, 0.0), float(val))

    lines: list[str] = [
        "# HELP agentlab_runs_total Total number of workflow and agent runs.",
        "# TYPE agentlab_runs_total counter",
    ]
    if merged_runs:
        for (status, run_class), cnt in sorted(merged_runs.items()):
            lines.append(
                f'agentlab_runs_total{{status="{_prom_escape(status)}",run_class="{_prom_escape(run_class)}"}} {cnt}'
            )
    else:
        lines.append('agentlab_runs_total{status="succeeded",run_class="formal"} 0')

    lines.extend(
        [
            "# HELP agentlab_genai_tokens_total Total LLM token usage by direction, provider system, and model.",
            "# TYPE agentlab_genai_tokens_total counter",
        ]
    )
    if merged_tokens:
        for (direction, system, model), cnt in sorted(merged_tokens.items()):
            lines.append(
                f'agentlab_genai_tokens_total{{direction="{_prom_escape(direction)}",'
                f'system="{_prom_escape(system)}",model="{_prom_escape(model)}"}} {cnt}'
            )
    else:
        lines.append('agentlab_genai_tokens_total{direction="input",system="none",model="none"} 0')
        lines.append('agentlab_genai_tokens_total{direction="output",system="none",model="none"} 0')

    lines.extend(
        [
            "# HELP agentlab_genai_estimated_cost_usd_total Estimated cumulative LLM spend in USD.",
            "# TYPE agentlab_genai_estimated_cost_usd_total counter",
        ]
    )
    if merged_cost:
        for (system, model), val in sorted(merged_cost.items()):
            lines.append(
                f'agentlab_genai_estimated_cost_usd_total{{system="{_prom_escape(system)}",'
                f'model="{_prom_escape(model)}"}} {val:.8f}'
            )
    else:
        lines.append('agentlab_genai_estimated_cost_usd_total{system="none",model="none"} 0.00000000')

    lines.extend(
        [
            "# HELP agentlab_sql_duration_seconds SQL query execution latency histogram in seconds.",
            "# TYPE agentlab_sql_duration_seconds histogram",
        ]
    )
    sql_hist = snap["sql_hist"]
    if sql_hist:
        for db_sys, entry in sorted(sql_hist.items()):
            esc_sys = _prom_escape(db_sys)
            for bound, b_cnt in zip(SQL_LATENCY_BUCKETS, entry["buckets"]):
                lines.append(f'agentlab_sql_duration_seconds_bucket{{db_system="{esc_sys}",le="{bound:g}"}} {b_cnt}')
            lines.append(f'agentlab_sql_duration_seconds_bucket{{db_system="{esc_sys}",le="+Inf"}} {entry["count"]}')
            lines.append(f'agentlab_sql_duration_seconds_sum{{db_system="{esc_sys}"}} {entry["sum"]:.6f}')
            lines.append(f'agentlab_sql_duration_seconds_count{{db_system="{esc_sys}"}} {entry["count"]}')
    else:
        for bound in SQL_LATENCY_BUCKETS:
            lines.append(f'agentlab_sql_duration_seconds_bucket{{db_system="sql",le="{bound:g}"}} 0')
        lines.append('agentlab_sql_duration_seconds_bucket{db_system="sql",le="+Inf"} 0')
        lines.append('agentlab_sql_duration_seconds_sum{db_system="sql"} 0.000000')
        lines.append('agentlab_sql_duration_seconds_count{db_system="sql"} 0')

    lines.extend(
        [
            "# HELP agentlab_telemetry_spans_buffered Current number of spans held in the ring buffer.",
            "# TYPE agentlab_telemetry_spans_buffered gauge",
            f"agentlab_telemetry_spans_buffered {snap['spans_buffered']}",
            "",
        ]
    )
    return "\n".join(lines)
