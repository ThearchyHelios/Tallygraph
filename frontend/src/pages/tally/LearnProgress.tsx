import { Activity, AlertTriangle, CircleHelp, Clock3, Gauge } from 'lucide-react'
import { periodText, short, type Data } from './api'
import { Raw, Table } from './common'
import { currentInterview, registrationView } from './LearnSelection'
import { SectionCard, StatusPill, type PillTone } from './ui/primitives'

const counters: Record<string, string> = {
  turns: '学习轮次', steps: '模型步骤', interviews: '访谈', reads: '读取', queries: '查询', rows: '读取行数',
  input_tokens: '输入词元', output_tokens: '输出词元', cache_hits: '缓存命中', model_ms: '模型用时（毫秒）',
  seconds: '总用时（秒）', model_steps: '模型步骤', probes: '探查读取', trials: '试算读取', calls: '调用', retrievals: '原文或目录检索',
}
const unknownFlags: Record<string, string> = {
  input_tokens: 'input_unknown', output_tokens: 'output_unknown', reads: 'read_unknown',
  queries: 'read_unknown', rows: 'read_unknown',
}
const uncertainty: Record<string, string> = {
  input_unknown: '输入用量未知', output_unknown: '输出用量未知', read_unknown: '读取用量未知', cost_unknown: '费用未知',
}
const statuses: Record<string, string> = {
  unknown: '结果未知', failed: '已失败', active: '处理中', saved: '已保存', abandoned: '已放弃',
}
const statusTones: Record<string, PillTone> = {
  unknown: 'caution', failed: 'danger', active: 'accent', saved: 'good', abandoned: 'neutral',
}
const kinds: Record<string, string> = {
  begin: '首次学习', answer: '提交答复', trial: '手动试算', propose: '提议',
  register: '签认登记', withdraw: '撤回登记', restore: '恢复登记', defer: '暂缓',
}

function measurement(counts: Data, key: string) {
  const n = counts[key]
  if (unknownFlags[key] && counts[unknownFlags[key]]) {
    return typeof n === 'number' && n > 0 ? '至少 ' + n : '未知'
  }
  return typeof n === 'number' && Number.isFinite(n) ? String(n) : '—'
}

function gaps(counts: Data) {
  return Object.entries(uncertainty).filter(([k]) => counts[k]).map(([k, label]) =>
    typeof counts[k] === 'number' ? label + ' ' + counts[k] + ' 次' : label)
}

function usageText(action: Data) {
  // usage also contains internal timing and dispatch metadata. Only show
  // known counters, including uncertainty reported by the host.
  const counts = action.counts || action.usage || {}
  const details = Object.keys(counters)
    .filter(k => counts[k] != null || (unknownFlags[k] && counts[unknownFlags[k]]))
    .map(k => counters[k] + ' ' + measurement(counts, k))
  return [...details, ...gaps(counts)].join(' · ') || '用量待核对'
}

function Resources({ data }: { data: Data }) {
  const used = data.used || {}
  const metrics = used.step_metrics
  const missing = gaps(used)
  const rows = Object.keys(counters).filter(k =>
    used[k] != null || data.limits?.[k] != null || data.remaining?.[k] != null ||
    (unknownFlags[k] && used[unknownFlags[k]]))
  const exhausted = rows.filter(k => data.remaining?.[k] === 0 && data.limits?.[k] > 0)
  if (!rows.length && !missing.length && !metrics?.counts) return null
  return <div className="tg-gov-banner" data-tone={missing.length || exhausted.length ? 'caution' : 'neutral'}>
    <div className="tg-gov-heading">
      <h3><Gauge size={16} aria-hidden /> 学习任务累计用量</h3>
      {!!exhausted.length && <StatusPill tone="caution">额度用尽 · {exhausted.map(k => counters[k]).join('、')}</StatusPill>}
    </div>
    {!!missing.length && <p className="tg-warn">{missing.join(' · ')}。已记录用量仅供核对。</p>}
    {!!rows.length && <details className="tg-details" open={!!exhausted.length}>
      <summary>查看已用、剩余与上限 · {rows.length} 项</summary>
      <Table title="学习任务累计用量" headers={['任务用量', '已用', '剩余', '上限']}>
        {rows.map(k => <tr key={k}>
          <th scope="row">{counters[k]}</th>
          <td>{measurement(used, k)}</td>
          <td className={exhausted.includes(k) ? 'tg-warn' : undefined}>{measurement(data.remaining || {}, k)}</td>
          <td>{measurement(data.limits || {}, k)}</td>
        </tr>)}
      </Table>
    </details>}
    {metrics?.counts && <div>
      <p>确认派发 {metrics.denominator} 步，纠错 {metrics.counts.correction} 步。
        {typeof metrics.shares?.correction === 'number'
          ? '纠错占比 ' + (100 * metrics.shares.correction).toFixed(1) + '%。' : '纠错占比暂不可算。'}</p>
      <p>JSON 错误 {metrics.counts.json_syntax} 步 · 协议错误 {metrics.counts.protocol} 步 ·
        来源绑定错误 {metrics.counts.source_binding} 步 · 主动取证 {metrics.counts.evidence} 步 ·
        自动试算 {metrics.counts.automatic_trial} 步</p>
      <small>同一步可能同时纠错、取证。另有 {metrics.dispatch_unknown} 步派发不明、{metrics.unclassified} 步无法分类。</small>
    </div>}
  </div>
}

function ActionDetail({ action }: { action: Data }) {
  return <dl className="tg-grid-list">
    <dt>操作</dt><dd className="tg-line">{kinds[action.usage?.kind] || '学习操作'}
      <StatusPill tone={statusTones[action.status]}>{statuses[action.status] || '待核对'}</StatusPill></dd>
    <dt>操作编号</dt><dd><code>{action.action}</code></dd>
    <dt>任务版本</dt><dd>{action.saved_study ? '第 ' + action.revision + ' 版' : '尚未保存'}</dd>
    <dt>本轮用量</dt><dd>{usageText(action)}</dd>
  </dl>
}

export function RecentActions({ actions, latest, restore }: {
  actions: Data[]; latest?: Data; restore: (id: string) => void
}) {
  if (!actions.length) return null
  return <div className="tg-section-card tg-gov-recent">
    {latest && <section className="tg-stack" aria-label="最近一轮明细">
      <h3><Clock3 size={16} aria-hidden /> 最近一轮明细</h3>
      <ActionDetail action={latest} />
    </section>}
    <details className="tg-details">
      <summary>我的最近操作 · {actions.length}</summary>
      <ol className="tg-gov-timeline" aria-label="按任务核对最近操作和用量">
        {actions.map(a => <li key={a.action}>
          <div className="tg-line">
            <strong>{kinds[a.usage?.kind] || '学习操作'}</strong>
            <StatusPill tone={statusTones[a.status]}>{statuses[a.status] || '待核对'}</StatusPill>
            {a.saved_study && a.study ? <button type="button" className="tg-link" onClick={() => restore(a.study)}>
              读取 {short(a.study)} · 第 {a.revision} 版</button> : '未保存'}
          </div>
          <p>{usageText(a)}</p>
          <small>操作编号 <code>{a.action}</code></small>
        </li>)}
      </ol>
    </details>
  </div>
}

export function BeginRecovery({ actions, selected, select }: {
  actions: Data[]; selected: string; select: (id: string) => void
}) {
  return <fieldset className="tg-gov-banner tg-gov-recovery" data-tone="caution">
    <legend><AlertTriangle size={16} aria-hidden /> 未保存且结果未知的首次请求</legend>
    <p>请逐项核对操作编号和已记录用量。恢复时须使用原材料、时区、资料表和授权设置。页面不会从操作记录取回材料。</p>
    {actions.map(a => <label key={a.action} className="tg-pick">
      <input type="radio" name="begin_recovery" value={a.action} checked={selected === a.action}
        onChange={() => select(a.action)} />
      <span>恢复操作 {a.action}<br />{usageText(a)}</span>
    </label>)}
    <label className="tg-pick">
      <input type="radio" name="begin_recovery" checked={selected === 'new'} onChange={() => select('new')} />
      另建独立任务，保留以上未决操作
    </label>
  </fieldset>
}

export function Recovery({ action, checked, setAcknowledged, begin = false }: {
  action: Data; checked: boolean; setAcknowledged: (id: string) => void; begin?: boolean
}) {
  return <section className="tg-gov-banner tg-gov-recovery" data-tone="caution" aria-label="核对未确认的操作">
    <p className="tg-warn" role="alert"><AlertTriangle size={16} aria-hidden /> 这次操作结果未知，可能已发生调用。请先核对操作记录与用量。</p>
    <ActionDetail action={action} />
    <label className="tg-pick"><input type="checkbox" checked={checked}
      onChange={e => setAcknowledged(e.target.checked ? action.action : '')} />
      {begin ? '我已核对操作 ' + action.action + '，确认使用相同输入重新发起首次学习，可能再次消耗额度。' :
        '我已核对以上操作。下次提交回答或手动试算时，确认发起一次新操作，可能再次消耗额度。'}</label>
  </section>
}

const stages: Record<string, string> = {
  interview: '等待回答', material: '待补材料', permission: '待核对权限', data: '待核对数据',
  tool: '检查未完成', semantic: '待确认含义', error: '本轮未完成', stalled: '需要新依据',
  budget: '已达使用上限', trial: '待核对试算', review: '待人工复核', history: '历史回执', registration: '待登记',
}

const gapReasons: Record<string, string> = {
  busy_study: '请先核对正在处理或结果未明的操作。',
  registration_missing: '缺少当前有效的签认登记。',
  registration_authority: '当前身份或来源不满足签认权限要求。',
  grant_changed: '原授权已变化，请重新核对登记。',
  invalid_registration: '无法核实原登记及其操作记录。',
  trial_missing: '登记或恢复后需要按登记期间重新试算。',
  invalid_history: '无法核对事件与原始回执。',
  invalid_trial: '缺少本版已完成的试算回执。',
  prior_method: '原学习方法已变更，仅可复看历史。',
  invalid_evidence: '原始读取凭据与试算回执不一致。',
  trial_changed: '试算与当前规则或来源不一致。',
  trial_method: '试算方法已变化。',
  missing_evidence: '缺少该项所需的证据。',
  independence: '尚未证明来源独立。',
  unbound_control: '登记项目没有对应的执行位置。',
  unauthorized_use: '执行位置缺少对应登记。',
  unresolved_quote: '无法核对引文位置。',
}

function Verification({ check }: { check: Data }) {
  const range = (ref: Data) => [ref[0], ref[1]].join('–')
  const support: Data[] = Array.isArray(check.support) ? check.support : []
  return <>
    {check.gaps?.map((g: Data, i: number) => <p className="tg-warn" key={i}>
      {(g.slot || check.positions?.[g.control]) && <>{g.slot || check.positions[g.control]} · </>}
      {g.role && <>{g.role} · </>}
      {Object.hasOwn(gapReasons, g.reason) ? <>{gapReasons[g.reason]} <code>{g.reason}</code></> :
        g.reason || '核验缺口待核对'}</p>)}
    {check.revoked?.map((r: Data, i: number) => <p className="tg-warn" key={i}>
      {r.table && <>{r.table} · </>}{r.reason}</p>)}
    <details className="tg-details">
      <summary>本版核验依据{support.length > 0 && <> · {support.length} 处引用</>}</summary>
      <dl className="tg-grid-list">
        {typeof check.probe_basis === 'boolean' && <><dt>取值探查</dt><dd>{check.probe_basis ? '执行前复核授权与额度' : '暂不可用'}</dd></>}
        {typeof check.trial_basis === 'boolean' && <><dt>本地试算</dt><dd>{check.trial_basis ? '读取前复核权限' :
          check.trial_after ? '请核对未完成的操作后再试算' : '当前无可用的试算依据'}</dd></>}
        {typeof check.share_values === 'boolean' && typeof check.share_trial === 'boolean' &&
          <><dt>模型反馈</dt><dd>取值{check.share_values ? '已授权' : '关闭'} · 试算摘要{check.share_trial ? '已授权' : '关闭'}</dd></>}
      </dl>
      {support.length > 0 && <p>位置按原文从零开始计数，截止位置不含在内。引文只标明依据，效力取决于本版核验。</p>}
      {support.map((v, i) => <p key={i}>{v.slot}{v.ref && <> · {range(v.ref)}</>}
        {v.opposition?.length > 0 && <> · 相反依据 {v.opposition.map(range).join('、')}</>}
        {v.conflicts?.length > 0 && <> · 有分歧的原文 {v.conflicts.map(range).join('、')}</>}</p>)}
      <Raw title="服务端核验明细" data={check} />
    </details>
  </>
}

const decisionLabels: Record<string, string> = {
  necessary: '会改变结果或计入范围', deferrable: '仅本期可暂缓', confirmed: '已由签认解决',
  equivalent: '已证明等价', unknown: '缺少可比依据',
}

function Effort({ effort }: { effort?: Data | null }) {
  if (effort === undefined) return null
  if (!effort) return <p>操作与记录未能一一对应，人工投入暂时无法核对。</p>
  return <details className="tg-details">
    <summary>人工核对记录 · 已发问 {effort.asked} 次 · 探索试算授权 {effort.observations} 次</summary>
    <p>历次发问涉及 {effort.distinct} 个问题编号。补充材料 {effort.supplements} 次，登记 {effort.registrations} 次，暂缓 {effort.deferred} 次，
      撤回 {effort.withdrawn} 次，恢复 {effort.restored} 次。</p>
    {effort.current ? <p>本版对照　{Object.entries(effort.current).map(([key, count]) =>
      (decisionLabels[key] || '未知') + ' ' + count + ' 项').join(' · ')}</p>
      : <p>本版没有可分类的候选差异，无法判断需要多少项业务决定。</p>}
    {effort.retained > 0 && <p>本次试算保留 {effort.retained} 项未决问题。授权只适用于已确认的范围和期间。</p>}
    {effort.review_items && <p>登记复核累计处理 {effort.review_items.paragraphs} 段材料、
      {effort.review_items.differences} 处分歧、{effort.review_items.domain_reviews} 组取值。</p>}
    <p>仅统计已保存的操作。实际阅读时间和独立业务判断数需另行记录。</p>
  </details>
}

const taskLabels: Record<string, string> = {
  metadata: '目录与剖析', relations: '候选关联', fields: '字段语义',
  rules: '规则候选', evidence: '取证', draft: '登记草案',
}
const checkLabels: Record<string, string> = {
  not_run: '未执行', stale: '依据已变', rejected: '需修正', checked: '结构已核对',
  observed: '有观测记录', unmeasured: '缺少实测', draft: '仅有草案',
}

function Tasks({ data }: { data?: Data }) {
  if (!data?.nodes) return null
  return <details className="tg-details">
    <summary>最近一次学习的分项核对</summary>
    <Table title="各项核对与重跑" headers={['任务', '最近状态', '核对次数']}>
      {Object.entries(taskLabels).map(([id, label]) => {
        const check = data.nodes[id]
        return <tr key={id}><th scope="row">{label}</th>
          <td>{checkLabels[check?.status] ?? '未知'}</td><td>{check?.runs ?? '—'}</td></tr>
      })}
    </Table>
    <p>一次模型调用可以提供多项输入。每项独立核对，结果只反映当时的候选和证据。</p>
  </details>
}

export function Progress({ item }: { item: Data }) {
  const p = item.progress
  const interview = currentInterview(item)
  const impact = interview?.impact
  const submit = !!registrationView(item) && p.can_submit === true
  return <SectionCard label="学习进度" title={`学习进度 · 第 ${item.revision} 版`} icon={<Activity size={18} aria-hidden />}
    tone={submit ? 'good' : p?.status === 'budget' ? 'warn' : 'accent'}
    badge={p && <span role="status"><StatusPill tone={submit ? 'good' : 'caution'}>{stages[p.status] || '学习进度'}</StatusPill></span>}>
    {p && <dl className="tg-grid-list">
      <dt>送审</dt><dd>{submit ? '可提交待审副本，正式使用仍需审核' : '本版暂不可送审'}</dd>
      {p.reason && <><dt>当前情况</dt><dd>{p.reason}</dd></>}
      {p.impact && <><dt>业务影响</dt><dd>{p.impact}</dd></>}
      {p.resume && <><dt>如何继续</dt><dd>{p.resume}</dd></>}
    </dl>}
    {interview && <div role="status" className="tg-gov-banner" data-tone="accent">
      <h3><CircleHelp size={16} aria-hidden /> 请澄清当前问题</h3>
      <strong><bdi>{interview.question}</bdi></strong>
      {impact && <p>{periodText(impact.period)}，候选 {impact.a + 1} 与 {impact.b + 1} 的结果值
        {impact.value_changed ? '不同' : '相同'}。按业务日和对象逐条核对，有 {impact.changed_rows} 条明细不同。
        计入资格变化 {impact.eligibility} 条，输入值变化 {impact.values} 条，两类可能重叠。
        暂缓后保留待决事项，本次不会送审。</p>}
    </div>}
    <Effort effort={p?.effort} />
    <Tasks data={item.learning_tasks} />
    {p && Object.entries({ open: '待确认', conflicts: '冲突', facts: '已知事实', actions: '本轮操作' })
      .map(([key, label]) => p[key]?.length > 0 && <details key={key} className="tg-details tg-gov-card" open={key === 'conflicts'}>
        <summary>{label} · {p[key].length}</summary>
        {p[key].map((v: string | Data, i: number) => {
          if (typeof v === 'string') return <p key={i}>{v}</p>
          const title = [v?.question, v?.text, v?.summary, v?.message, v?.reason, v?.title, v?.kind]
            .find(x => typeof x === 'string' && x)
          return <Raw key={i} title={title || label + ' ' + (i + 1)} data={v} />
        })}
      </details>)}
    {p?.verification && <Verification check={p.verification} />}
    {p?.checks?.length > 0 && <Raw title="核对学习建议、取证与后续动作" data={p.checks} />}
    {p?.manual && <Raw title="核对本次手动试算依据" data={p.manual} />}
    {item.resources && <Resources data={item.resources} />}
  </SectionCard>
}
