import { useState, type ReactNode } from 'react'
import { distinctExchangeLosses, type BlindAcceptanceReceiptV5, type CutoverRegistryEntryV5,
  type ExchangePreviewV5, type TenantWorkspacePolicyV5 } from '@agentlab/sdk'
import { rollbackRoute, useJob, useRemote, verifyReceipt, type Catalog } from './api'
import { ErrorLine, Table } from './common'

const stages = {
  learn: '主动学习', query_compare: '查询与比较', multidim_discover: '多维排查',
  investigate_redirect: '调查改向', amend_restate: '修订与重述', cutover_parity: '切换一致性',
  exchange_roundtrip: '语义交换往返',
}

function Panel({ title, error, count, children }: {
  title: string; error?: string; count?: number; children: ReactNode
}) {
  return <section className="tg-panel tg-stack" aria-label={title}>
    <h2>{title}</h2>
    {error ? <ErrorLine message={error} /> : count == null ? <p role="status">加载中…</p>
      : count === 0 ? <p>暂无可见记录。</p> : children}
  </section>
}

function Routes({ routes, canManage, onRefresh }: {
  routes: CutoverRegistryEntryV5[]; canManage: boolean; onRefresh: () => void
}) {
  const job = useJob()
  const rollback = (route: CutoverRegistryEntryV5) => {
    if (window.confirm(`将 ${route.tenant_id} / ${route.space_id} 的 ${route.object_id}（${route.purpose}）回退到 legacy？仅影响后续路由，历史原件保持不变。`))
      void job.run(async () => { await rollbackRoute(route); onRefresh() })
  }
  return <>
    <ErrorLine message={job.error} />
    <Table title="统一入口路由" headers={['租户 / 空间', '对象 / 用途', '写入方', '启用入口', '路由约束', ...(canManage ? ['操作'] : [])]}>
      {routes.map(route => <tr key={route.entry_id}>
        <th scope="row">{route.tenant_id}<small>{route.space_id}</small></th>
        <td>{route.object_id}<small>{route.purpose}</small></td>
        <td><span className="tg-pill">{route.writer_authority}</span></td>
        <td className="tg-p5-surfaces">{route.enabled_surfaces.join(' · ')}</td>
        <td><div className="tg-tight">
          <span className={'tg-pill ' + (route.forbid_silent_fallback ? '' : 'caution')}>
            {route.forbid_silent_fallback ? '禁止静默回退' : '未禁止静默回退'}
          </span>
          {route.rollback_routing_only && <span className="tg-pill">仅回退路由</span>}
        </div></td>
        {canManage && <td>{route.writer_authority === 'tsm2' && route.rollback_routing_only
          ? <button className="btn btn-xs btn-ghost" type="button" disabled={job.busy}
              onClick={() => rollback(route)}>回退到 legacy</button> : '—'}</td>}
      </tr>)}
    </Table>
  </>
}

function Quotas({ policies }: { policies: TenantWorkspacePolicyV5[] }) {
  return <Table title="租户策略与配额" headers={['租户 / 空间', '并发任务', '每日查询', '单次查询行数', '每日模型调用', '隔离策略']}>
    {policies.map(policy => <tr key={policy.tenant_id + '/' + policy.space_id}>
      <th scope="row">{policy.tenant_id}<small>{policy.space_id}</small></th>
      <td>{policy.max_concurrent_jobs}</td><td>{policy.max_daily_queries}</td>
      <td>{policy.max_rows_per_query}</td><td>{policy.max_model_calls_per_day}</td>
      <td><div className="tg-tight">
        {policy.allow_cross_tenant_read === false && <span className="tg-pill">跨租户读取已禁止</span>}
        {policy.allow_cross_tenant_template_share === false && <span className="tg-pill">跨租户模板共享已禁止</span>}
      </div></td>
    </tr>)}
  </Table>
}

function Exchange({ record }: { record: ExchangePreviewV5 }) {
  const losses = distinctExchangeLosses(record.losses)
  return <article className="tg-path tg-stack">
    <div className="tg-line">
      <h3>{record.format} · {record.format_version}</h3>
      <span>{record.direction === 'import' ? '导入' : '导出'} · {record.equivalence}</span>
      <span className={'tg-pill ' + (record.executable_in_tse ? 'good' : 'caution')}>
        {record.executable_in_tse ? 'TSE 可执行' : 'TSE 不可执行'}
      </span>
    </div>
    <p>{record.tenant_id} / {record.space_id} · {record.exchange_id}
      {record.auto_published === false && ' · 未自动发布（auto_published: false），发布前须经治理复核。'}</p>
    {losses.length ? <ul className="tg-tight">{losses.map((loss, i) => <li key={i}>
      <span className={'tg-pill ' + (loss.severity === 'info' ? '' : 'caution')}>{loss.severity}</span>
      {' '}{loss.element_path} · {loss.feature} — {loss.reason}
      {loss.affected_operations.length > 0 && <small>　影响操作 {loss.affected_operations.join('、')}</small>}
    </li>)}</ul> : <p>未报告语义损失。</p>}
  </article>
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
  return <article className="tg-path tg-stack">
    <div className="tg-line">
      <h3>{receipt.case_id}</h3>
      <span className={'tg-pill ' + (receipt.accepted ? 'good' : 'caution')}>{receipt.accepted ? '验收通过' : '验收未通过'}</span>
      <span className={'tg-pill ' + (unchanged ? 'good' : 'caution')}>{unchanged ? '核心零改动' : '核心漂移'}</span>
      <div className="tg-actions">
        {verified && <span role="status" className="tg-positive">回执离线复核通过</span>}
        <button className="btn btn-ghost btn-xs" type="button" disabled={job.busy} onClick={verify}>
          {job.busy ? '复核中…' : '离线复核'}
        </button>
      </div>
    </div>
    <ErrorLine message={job.error} />
    <div>
      <p>{receipt.tenant_id} / {receipt.space_id} · {receipt.receipt_id} · 正确性底线违规 {receipt.correctness_floor_violations} 次</p>
      <p>冻结核心摘要 <code>{receipt.frozen_core_digest_before}</code>
        {!unchanged && <> → <code>{receipt.frozen_core_digest_after}</code></>}</p>
      <p>已验证拒收控制　{receipt.refusal_controls_verified.join('、') || '无'}</p>
    </div>
    <ul>{receipt.stages.map(stage => <li key={stage.stage} className="tg-line tg-p5-stage">
      <strong>{stages[stage.stage]}</strong>
      <span className={stage.passed ? 'tg-positive' : 'tg-negative'}>{stage.passed ? '通过' : '未通过'}</span>
      <span className={'tg-pill ' + (stage.offline_verify_passed ? 'good' : 'caution')}>
        {stage.offline_verify_passed ? '离线验真通过' : '离线验真未通过'}
      </span>
      <span className={'tg-pill ' + (stage.zero_business_db_opens_on_verify ? 'good' : 'caution')}>
        {stage.zero_business_db_opens_on_verify ? '零业务库访问' : '复核访问了业务库'}
      </span>
      <span className={'tg-pill ' + (stage.masking_clean ? 'good' : 'caution')}>
        {stage.masking_clean ? '脱敏通过' : '脱敏未通过'}
      </span>
    </li>)}</ul>
  </article>
}

export function PlatformCutover({ catalog, onRefresh }: { catalog: Catalog; onRefresh: () => void }) {
  const routes = useRemote<{ routes: CutoverRegistryEntryV5[] }>('/v2/platform/cutover')
  const policies = useRemote<{ policies: TenantWorkspacePolicyV5[] }>('/v2/platform/tenants/policies')
  const exchanges = useRemote<{ records: ExchangePreviewV5[] }>('/v2/exchange/records')
  const blind = useRemote<{ receipts: BlindAcceptanceReceiptV5[] }>('/v2/blind-acceptance/receipts')
  return <div className="tg-stack tg-p5">
    <Panel title="统一入口路由" error={routes.error} count={routes.data?.routes.length}>
      <Routes routes={routes.data?.routes ?? []} canManage={catalog.builder || catalog.admin} onRefresh={onRefresh} />
    </Panel>
    <Panel title="租户策略与配额" error={policies.error} count={policies.data?.policies.length}>
      <Quotas policies={policies.data?.policies ?? []} />
    </Panel>
    <Panel title="语义交换预览" error={exchanges.error} count={exchanges.data?.records.length}>
      {exchanges.data?.records.map(record => <Exchange key={record.exchange_id} record={record} />)}
    </Panel>
    <Panel title="冻结核心盲验回执" error={blind.error} count={blind.data?.receipts.length}>
      {blind.data?.receipts.map(receipt => <Receipt key={receipt.receipt_id} receipt={receipt} />)}
    </Panel>
  </div>
}
