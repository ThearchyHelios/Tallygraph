import { useState, type ReactNode } from 'react'
import {
  ArrowLeftRight, CheckCircle2, CircleDashed, CircleX, FileCheck2, Network, RotateCcw,
  SearchX, ShieldCheck, SlidersHorizontal, type LucideIcon,
} from 'lucide-react'
import { distinctExchangeLosses, type BlindAcceptanceReceiptV5, type CutoverRegistryEntryV5,
  type ExchangePreviewV5, type TenantWorkspacePolicyV5 } from '@agentlab/sdk'
import { rollbackRoute, useJob, useRemote, verifyReceipt, type Catalog } from './api'
import { ErrorLine, Table } from './common'
import { EmptyState, FilterBar, KpiCard, KpiStrip, SectionCard, StatusPill } from './ui/primitives'

const stages = {
  learn: '主动学习', query_compare: '查询与比较', multidim_discover: '多维排查',
  investigate_redirect: '调查改向', amend_restate: '修订与重述', cutover_parity: '切换一致性',
  exchange_roundtrip: '语义交换往返',
}

function Panel({ title, icon: Icon, error, count, children }: {
  title: string; icon: LucideIcon; error?: string; count?: number; children: ReactNode
}) {
  return <SectionCard title={title} label={title} icon={<Icon size={18} aria-hidden />}
    badge={count != null && <StatusPill>{count} 条</StatusPill>}>
    {error ? <ErrorLine message={error} /> : count == null ? <p role="status">加载中…</p>
      : count === 0 ? <EmptyState icon={<Icon size={18} />} title="暂无可见记录" /> : children}
  </SectionCard>
}

function NoMatches() {
  return <EmptyState icon={<SearchX size={18} />} title="没有匹配的记录" description="请更改搜索内容或筛选条件。" />
}

function Routes({ routes, canManage, onRefresh }: {
  routes: CutoverRegistryEntryV5[]; canManage: boolean; onRefresh: () => void
}) {
  const job = useJob()
  const [query, setQuery] = useState('')
  const [writer, setWriter] = useState('all')
  const search = query.trim().toLowerCase()
  const visible = routes.filter(r => (writer === 'all' || r.writer_authority === writer) &&
    [r.tenant_id, r.space_id, r.object_id, r.purpose, ...r.enabled_surfaces].some(v => v?.toLowerCase().includes(search)))
  const rollback = (route: CutoverRegistryEntryV5) => {
    if (window.confirm(`将 ${route.tenant_id} / ${route.space_id} 的 ${route.object_id}（${route.purpose}）回退到 legacy？仅影响后续路由，历史原件保持不变。`))
      void job.run(async () => { await rollbackRoute(route); onRefresh() })
  }
  return <>
    {routes.length > 1 && <FilterBar query={query} onQuery={setQuery} placeholder="搜索租户、对象或入口"
      options={[{ id: 'all', label: '全部' }, { id: 'tsm2', label: 'tsm2' }, { id: 'legacy', label: 'legacy' }]}
      active={writer} onSelect={setWriter} countText={`${visible.length} / ${routes.length} 条路由`} />}
    <ErrorLine message={job.error} />
    {!visible.length ? <NoMatches /> :
      <Table title="统一入口路由" headers={['租户 / 空间', '对象 / 用途', '写入方', '启用入口', '路由约束', ...(canManage ? ['操作'] : [])]}>
        {visible.map(route => <tr key={route.entry_id}>
          <th scope="row">{route.tenant_id}<small>{route.space_id}</small></th>
          <td>{route.object_id}<small>{route.purpose}</small></td>
          <td><StatusPill tone={route.writer_authority === 'tsm2' ? 'accent' : 'neutral'}>{route.writer_authority}</StatusPill></td>
          <td className="tg-p5-surfaces"><div className="tg-gov-chips">
            {route.enabled_surfaces.map(surface => <StatusPill key={surface}>{surface}</StatusPill>)}
          </div></td>
          <td><div className="tg-tight">
            <StatusPill tone={route.forbid_silent_fallback ? 'good' : 'caution'}>
              {route.forbid_silent_fallback ? '禁止静默回退' : '未禁止静默回退'}
            </StatusPill>
            {route.rollback_routing_only && <StatusPill>仅回退路由</StatusPill>}
          </div></td>
          {canManage && <td>{route.writer_authority === 'tsm2' && route.rollback_routing_only
            ? <button className="btn btn-sm" type="button" disabled={job.busy}
                onClick={() => rollback(route)}><RotateCcw size={13} aria-hidden />回退到 legacy</button> : '—'}</td>}
        </tr>)}
      </Table>}
  </>
}

function Quotas({ policies }: { policies: TenantWorkspacePolicyV5[] }) {
  return <Table title="租户策略与配额" headers={['租户 / 空间', '并发任务', '每日查询', '单次查询行数', '每日模型调用', '隔离策略']}>
    {policies.map(policy => <tr key={policy.tenant_id + '/' + policy.space_id}>
      <th scope="row">{policy.tenant_id}<small>{policy.space_id}</small></th>
      <td>{policy.max_concurrent_jobs}</td><td>{policy.max_daily_queries}</td>
      <td>{policy.max_rows_per_query}</td><td>{policy.max_model_calls_per_day}</td>
      <td><div className="tg-tight">
        {policy.allow_cross_tenant_read === false && <StatusPill tone="good">跨租户读取已禁止</StatusPill>}
        {policy.allow_cross_tenant_template_share === false && <StatusPill tone="good">跨租户模板共享已禁止</StatusPill>}
      </div></td>
    </tr>)}
  </Table>
}

function Exchanges({ records }: { records: ExchangePreviewV5[] }) {
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('all')
  const search = query.trim().toLowerCase()
  // Search only public preview fields. Envelopes and source metadata are never part of the index.
  const visible = records.filter(r => (status === 'all' || status === (r.executable_in_tse ? 'ready' : 'blocked')) &&
    [r.tenant_id, r.space_id, r.exchange_id, r.format, r.format_version, r.equivalence,
      r.direction === 'import' ? '导入' : '导出'].some(v => v?.toLowerCase().includes(search)))
  return <>
    {records.length > 1 && <FilterBar query={query} onQuery={setQuery} placeholder="搜索租户、交换编号或格式"
      options={[{ id: 'all', label: '全部' }, { id: 'ready', label: 'TSE 可执行' }, { id: 'blocked', label: 'TSE 不可执行' }]}
      active={status} onSelect={setStatus} countText={`${visible.length} / ${records.length} 条交换记录`} />}
    {visible.length ? visible.map(record => <Exchange key={record.exchange_id} record={record} />) : <NoMatches />}
  </>
}

const severityTone = { blocking: 'danger', scoped: 'caution', info: 'neutral' } as const

function Exchange({ record }: { record: ExchangePreviewV5 }) {
  const losses = distinctExchangeLosses(record.losses)
  return <article className="tg-gov-card tg-stack">
    <div className="tg-gov-heading">
      <div>
        <div className="tg-line">
          <h3>{record.format} · {record.format_version}</h3>
          <StatusPill>{record.direction === 'import' ? '导入' : '导出'} · {record.equivalence}</StatusPill>
        </div>
        <p className="tg-meta">{record.tenant_id} / {record.space_id} · {record.exchange_id}</p>
      </div>
      <StatusPill tone={record.executable_in_tse ? 'good' : 'caution'}>
        {record.executable_in_tse ? 'TSE 可执行' : 'TSE 不可执行'}
      </StatusPill>
    </div>
    {losses.length ? <ul className="tg-gov-losses" aria-label="语义损失">{losses.map((loss, i) =>
      <li key={i}>
        <StatusPill tone={severityTone[loss.severity]}>{loss.severity}</StatusPill>
        <div><bdi>{loss.element_path}</bdi> · {loss.feature}<p>{loss.reason}</p></div>
        {!!loss.affected_operations.length && <small>影响操作 {loss.affected_operations.join('、')}</small>}
      </li>)}</ul> : <p>未报告语义损失。</p>}
    {record.auto_published === false && <p className="tg-gov-disclosure">
      <ShieldCheck size={15} aria-hidden />未自动发布（auto_published: false），发布前须经治理复核。
    </p>}
  </article>
}

function VerificationStages({ receipt }: { receipt: BlindAcceptanceReceiptV5 }) {
  return <ol className="tg-gov-stages" aria-label="盲验阶段核对">
    {Object.entries(stages).map(([id, label]) => {
      const stage = receipt.stages.find(s => s.stage === id)
      const Icon = !stage ? CircleDashed : stage.passed ? CheckCircle2 : CircleX
      return <li key={id} data-result={!stage ? 'missing' : stage.passed ? 'passed' : 'failed'}>
        <div className="tg-gov-heading">
          <strong>{label}</strong>
          <span><Icon size={14} aria-hidden /> {!stage ? '未提供' : stage.passed ? '通过' : '未通过'}</span>
        </div>
        {stage && <ul>
          <li className={stage.offline_verify_passed ? '' : 'tg-negative'}>
            {stage.offline_verify_passed ? '离线验真通过' : '离线验真未通过'}
          </li>
          <li className={stage.zero_business_db_opens_on_verify ? '' : 'tg-negative'}>
            {stage.zero_business_db_opens_on_verify ? '零业务库访问' : '复核访问了业务库'}
          </li>
          <li className={stage.masking_clean ? '' : 'tg-negative'}>{stage.masking_clean ? '脱敏通过' : '脱敏未通过'}</li>
        </ul>}
      </li>
    })}
  </ol>
}

function Receipt({ receipt }: { receipt: BlindAcceptanceReceiptV5 }) {
  const job = useJob()
  const [verified, setVerified] = useState(false)
  const unchanged = receipt.generality_zero_core_edits && receipt.frozen_core_digest_before === receipt.frozen_core_digest_after
  const verify = () => job.run(async () => {
    setVerified(false)
    await verifyReceipt(receipt)
    setVerified(true)
  })
  const digest = receipt.frozen_core_digest_before
  return <article className="tg-gov-card tg-stack">
    <div className="tg-gov-heading">
      <div>
        <div className="tg-line">
          <h3>{receipt.case_id}</h3>
          <StatusPill tone={receipt.accepted ? 'good' : 'danger'}>{receipt.accepted ? '验收通过' : '验收未通过'}</StatusPill>
          <StatusPill tone={unchanged ? 'good' : 'danger'}>{unchanged ? '核心零改动' : '核心漂移'}</StatusPill>
        </div>
        <p className="tg-meta">{receipt.tenant_id} / {receipt.space_id} · {receipt.receipt_id}</p>
      </div>
      <div className="tg-line">
        {verified && <span role="status" className="tg-positive">回执离线复核通过</span>}
        <button className="btn" type="button" disabled={job.busy} onClick={verify}>
          <FileCheck2 size={15} aria-hidden />{job.busy ? '复核中…' : '离线复核'}
        </button>
      </div>
    </div>
    <ErrorLine message={job.error} />
    <div className="tg-gov-facts">
      <StatusPill tone={receipt.correctness_floor_violations ? 'danger' : 'good'}>
        正确性底线违规 {receipt.correctness_floor_violations} 次
      </StatusPill>
      <span>已验证拒收控制　{receipt.refusal_controls_verified.join('、') || '无'}</span>
      <details className="tg-details">
        <summary>冻结核心摘要 <code>{digest.slice(0, 10)}…{digest.slice(-6)}</code></summary>
        <p>验收前 <code>{digest}</code></p>
        <p>验收后 <code>{receipt.frozen_core_digest_after}</code></p>
      </details>
    </div>
    <VerificationStages receipt={receipt} />
  </article>
}

export function PlatformCutover({ catalog, onRefresh }: { catalog: Catalog; onRefresh: () => void }) {
  const routes = useRemote<{ routes: CutoverRegistryEntryV5[] }>('/v2/platform/cutover')
  const policies = useRemote<{ policies: TenantWorkspacePolicyV5[] }>('/v2/platform/tenants/policies')
  const exchanges = useRemote<{ records: ExchangePreviewV5[] }>('/v2/exchange/records')
  const blind = useRemote<{ receipts: BlindAcceptanceReceiptV5[] }>('/v2/blind-acceptance/receipts')
  const entries = routes.data?.routes
  const records = exchanges.data?.records
  const receipts = blind.data?.receipts
  const accepted = receipts?.filter(r => r.accepted).length
  return <div className="tg-stack tg-p5 tg-gov">
    <KpiStrip label="平台运营概览">
      <KpiCard label="统一入口路由" icon={<Network size={17} aria-hidden />} tone="accent"
        value={entries ? `${entries.filter(r => r.writer_authority === 'tsm2').length} / ${entries.length}` : '—'}
        meta={routes.error ? '读取失败' : 'tsm2 写入 / 全部路由'} />
      <KpiCard label="租户配额策略" icon={<SlidersHorizontal size={17} aria-hidden />}
        value={policies.data?.policies.length ?? '—'} meta={policies.error ? '读取失败' : '可见的租户与空间策略'} />
      <KpiCard label="语义交换记录" icon={<ArrowLeftRight size={17} aria-hidden />}
        value={records?.length ?? '—'} meta={records ? `TSE 可执行 ${records.filter(r => r.executable_in_tse).length} 条` : exchanges.error ? '读取失败' : '加载中…'} />
      <KpiCard label="冻结核心盲验" icon={<ShieldCheck size={17} aria-hidden />}
        value={receipts ? `${accepted} / ${receipts.length}` : '—'} meta={blind.error ? '读取失败' : '验收通过 / 全部回执'}
        tone={!receipts?.length ? 'neutral' : accepted === receipts.length ? 'positive' : 'warn'} />
    </KpiStrip>
    <Panel title="统一入口路由" icon={Network} error={routes.error} count={entries?.length}>
      <Routes routes={entries ?? []} canManage={catalog.builder || catalog.admin} onRefresh={onRefresh} />
    </Panel>
    <Panel title="租户策略与配额" icon={SlidersHorizontal} error={policies.error} count={policies.data?.policies.length}>
      <Quotas policies={policies.data?.policies ?? []} />
    </Panel>
    <Panel title="语义交换预览" icon={ArrowLeftRight} error={exchanges.error} count={records?.length}>
      <Exchanges records={records ?? []} />
    </Panel>
    <Panel title="冻结核心盲验回执" icon={ShieldCheck} error={blind.error} count={receipts?.length}>
      {receipts?.map(receipt => <Receipt key={receipt.receipt_id + receipt.receipt_digest} receipt={receipt} />)}
    </Panel>
  </div>
}
