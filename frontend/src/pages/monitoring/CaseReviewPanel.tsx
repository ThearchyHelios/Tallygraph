import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ClipboardCheck, RefreshCw } from 'lucide-react'
import { ApiError } from '../../api/http'
import { caseApi, type AvailableSource, type CaseHint, type CaseMaterial, type CaseItem, type ReviewDetails, type ReviewQueue, type Suggestion } from '../../api/monitoringCases'
import { useAuth } from '../../store/auth'
import { Decisions, Methods } from './CaseDecisions'
import { monitoringRequestKey } from './monitoringRequestKey'
import { Modal } from '../../components/ui'
import { formatDateTime } from '../../lib/format'

const verdicts = {
  confirmed: '原因成立', additional: '还有其他原因', rejected: '原因不成立',
  invalid_data: '数据有误', uncertain: '暂无法判断',
}
const states = { draft: '草稿', in_review: '待审核', approved: '已发布', retired: '已撤回', expired: '已过期' }
const fields = [
  ['basis', '现场依据', '说明已核实内容或无法判断的具体缺口'],
  ['method', '核查步骤', '同类异常再次发生时，先查什么、再查什么'],
  ['conditions', '适用条件', '方法适用的范围和禁用条件'],
  ['differences', '关键差异', '不同期间或对象之间可能存在的差别'],
  ['counterexample', '反例与反证', '哪些情况会推翻当前解释'],
] as const
const sourceLabel = (s: AvailableSource | CaseItem['source']) =>
  [s.metric_key + ' v' + s.metric_version, Object.values(s.scope).join(' / ') || '全量', s.period_end].join(' · ')

type Citation = { document: CaseMaterial; code: string; line: number; question: string }

function Material({ source, onCitation }: { source: AvailableSource; onCitation: (c: Citation) => void }) {
  const [found, setFound] = useState<{ doc: CaseMaterial; hits: CaseHint[] }>()
  const [note, setNote] = useState('')
  const [kind, setKind] = useState<CaseMaterial['kind']>('standard')
  const request = useRef(0)
  async function suggest(file?: File) {
    const id = ++request.current
    setFound(undefined)
    if (!file) return setNote('')
    if (file.size > 64_000) return setNote('请选择小于 64 KB 的 UTF-8 纯文本。')
    setNote('正在本机比对文档…')
    try {
      const doc = { kind, title: file.name, text: await file.text() }
      const { items, strategy } = await caseApi.hints(source.incident_id, doc)
      if (request.current !== id) return
      setFound({ doc, hits: items })
      const label = strategy === 'controlled_stub' ? '受控测试建议' : strategy === 'model_assisted' ? '模型辅助建议' : '本地关键词检索'
      setNote(items.length ? label + '。只有选择并核实原文后才会附上引用。' : '未匹配到候选问题，可继续手动复核。')
    } catch {
      if (request.current === id) setNote('文档无法读取，请核对格式和当前权限。')
    }
  }
  return <details className="rounded-lg border p-3">
    <summary className="cursor-pointer font-medium">参考本机资料（可选）</summary>
    <div className="mt-2 flex flex-wrap gap-2">
      <select aria-label="资料类型" className="field w-32" value={kind}
        onChange={e => { setKind(e.target.value as CaseMaterial['kind']); ++request.current; setFound(undefined); setNote('') }}>
        <option value="standard">规范</option><option value="report">历史报表</option><option value="review">复盘记录</option>
      </select>
      <input key={kind} aria-label="选择纯文本资料" type="file" accept=".txt,.csv,.md" className="min-w-0"
        onChange={e => void suggest(e.target.files?.[0])} />
    </div>
    <p role="status" className="mt-2 leading-5 text-dim">{note || '仅选可在本实例使用的纯文本，保存时只留定位与所选摘录。'}</p>
    {found && found.hits.length > 0 && <fieldset className="mt-2 space-y-2">
      <legend>核实引用并在上方选择对应分类</legend>
      <label className="flex gap-2"><input type="radio" name="citation" value="" defaultChecked /> 不引用</label>
      {found.hits.map(h => <label key={h.code} className="flex gap-2">
        <input type="radio" name="citation" value={h.code}
          onChange={() => onCitation({ document: found.doc, code: h.code, line: h.line, question: h.question })} />
        <span className="break-all">已核实第 {h.line} 行 · {h.question} · {h.quote}</span>
      </label>)}
      <label className="flex items-center gap-2">指标口径影响
        <select name="metric_impact" className="field">
          <option value="recheck">需要复查</option><option value="new_version">建议升版</option><option value="unchanged">无变化</option>
        </select>
      </label>
    </fieldset>}
  </details>
}

function Review({ queue, source, setSource, onClose, onSaved, onStale }: {
  source: AvailableSource; setSource: (source: AvailableSource) => void
  queue: ReviewQueue; onClose: () => void; onSaved: () => void; onStale: () => void
}) {
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const selected = useRef<Citation | null>(null)
  const last = useRef({ body: '', key: '' })

  async function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const form = new FormData(e.currentTarget)
    const reasons = form.getAll('reason').map(String)
    if (!reasons.length && !['uncertain', 'invalid_data'].includes(String(form.get('verdict')))) return setError('请至少选择一个原因分类。')
    const citation = String(form.get('citation') || '')
    const data = {
      expected_revision: source.expected_revision, run_id: source.run_id, report_revision: source.report_revision,
      verdict: form.get('verdict') as ReviewDetails['verdict'], reason_codes: reasons,
      impact: String(form.get('impact')), basis: String(form.get('basis')), method: String(form.get('method')), conditions: String(form.get('conditions')),
      differences: String(form.get('differences')), counterexample: String(form.get('counterexample')),
      valid_until: new Date(String(form.get('expires'))).toISOString(),
      citation: citation && selected.current?.code === citation
        ? { ...selected.current, confirmed: true, metric_impact: form.get('metric_impact') } : null,
    }
    const body = JSON.stringify(data)
    if (last.current.body !== body) last.current = { body, key: monitoringRequestKey() }
    setSaving(true)
    try {
      await caseApi.review(source.incident_id, data, last.current.key)
      onSaved()
    } catch (err) {
      if (err instanceof ApiError && [401, 403, 404, 409].includes(err.status)) return onStale()
      setSaving(false)
      setError('保存失败，请检查有效期、引用与原因分类后重试。')
    }
  }
  return <Modal title="现场复核与案例草稿" open onClose={() => { if (!saving) onClose() }} width={720}
    footer={<>
      <button type="button" disabled={saving} className="btn btn-sm" onClick={onClose}>取消</button>
      <button type="submit" form="case-review" disabled={saving} className="btn btn-sm btn-primary">保存复核并生成草稿</button>
    </>}>
    <form id="case-review" onSubmit={save} className="space-y-3 text-xs">
      <label className="block">异常事件与来源
        <select disabled={saving} className="field mt-1 w-full" value={source.incident_id} onChange={e => setSource(queue.sources.find(s => s.incident_id === e.target.value)!)}>
          {queue.sources.map(s => <option key={s.incident_id} value={s.incident_id}>{sourceLabel(s)} · {s.title}</option>)}
        </select>
      </label>
      <fieldset key={source.incident_id} className="min-w-0 space-y-3" disabled={saving}>
        <p className="leading-5 text-dim">报告修订 {source.report_revision} · 现场意见不会自动量化损失或改变指标口径。驳回的解释只能作为反例。</p>
        <label className="block">现场判断
          <select className="field mt-1 w-full" name="verdict" defaultValue="uncertain">
            {Object.entries(verdicts).map(([code, text]) => <option key={code} value={code}>{text}</option>)}
          </select>
        </label>
        <fieldset className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <legend className="mb-1">原因分类（可多选，无法判断或数据有误时可留空）</legend>
          {queue.reasons.map(reason => <label key={reason.code} className="flex items-start gap-2 rounded-lg border p-2">
            <input type="checkbox" name="reason" value={reason.code} className="mt-0.5" />
            <span>{reason.name}<span className="mt-1 block leading-4 text-dim">{reason.evidence}，{reason.counterexample}</span></span>
          </label>)}
        </fieldset>
        <Material source={source} onCitation={c => { selected.current = c }} />
        {fields.map(([name, title, placeholder]) => <label key={name} className="block">{title}
          <textarea name={name} rows={2} className="field mt-1 w-full resize-y" required maxLength={600} placeholder={placeholder} />
        </label>)}
        <label className="block">预期影响
          <input name="impact" className="field mt-1 w-full" maxLength={600} required defaultValue="用于安排核查顺序，实际效果待复核" />
        </label>
        <label className="flex flex-wrap items-center gap-2">有效至（本地时间）<input name="expires" type="datetime-local" required className="field" /></label>
      </fieldset>
      {error && <p role="alert" className="text-[var(--err)]">{error}</p>}
    </form>
  </Modal>
}

function CaseCard({ item, queue, reload }: { item: CaseItem; queue: ReviewQueue; reload: (note?: string) => void }) {
  return <article className="space-y-2 border-t py-3 text-xs leading-5">
    <div className="flex flex-wrap items-center gap-2">
      <span className="rounded-md bg-elev px-2 font-medium">{states[item.state]} · v{item.revision}</span>
      <strong>{[verdicts[item.verdict], ...item.reasons.map(r => r.name)].join(' · ')}</strong>
      <Link className="text-accent hover:underline" to={`/monitoring/checks/${item.source.run_id}`}>原报告 · 修订 {item.source.report_revision}</Link>
    </div>
    <p>{item.method}</p>
    <p className="text-dim">{sourceLabel(item.source)} · {item.reviewed_by} · {formatDateTime(item.reviewed_at)}</p>
    <details>
      <summary className="cursor-pointer font-medium">核对依据和适用范围</summary>
      <dl className="mt-2 grid grid-cols-[6em_1fr] gap-2 break-words">
        {fields.map(([key, title]) => <div key={key} className="contents"><dt className="text-dim">{title}</dt><dd>{item[key]}</dd></div>)}
        <dt className="text-dim">预期影响</dt><dd>{item.impact}</dd>
        <dt className="text-dim">有效期</dt><dd>{formatDateTime(item.valid_until)}</dd>
        {item.document_ref && <><dt className="text-dim">资料定位</dt><dd>{item.document_ref.title} · 第 {item.document_ref.line} 行 · {item.document_ref.quote}
          <span className="block text-dim">口径影响 · {item.document_ref.metric_impact === 'unchanged' ? '无变化' : item.document_ref.metric_impact === 'new_version' ? '建议升版' : '需要复查'}</span>
        </dd></>}
      </dl>
    </details>
    <Decisions item={item} history={queue.history[item.case_id]} actions={queue.actions[item.case_id]} reload={reload} />
  </article>
}

export function CaseReviewPanel({ onSaved }: { onSaved: () => void }) {
  const [search] = useSearchParams()
  const run = search.get('caseRun')
  const [queue, setQueue] = useState<ReviewQueue>()
  const [source, setSource] = useState<AvailableSource>()
  const [methods, setMethods] = useState<Suggestion[] | null>(null)
  const [checking, setChecking] = useState(false)
  const [message, setMessage] = useState('')
  const active = useRef<AbortController | null>(null)
  const reload = useCallback(async (note = '', revalidate = false) => {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    // Preserve in-memory edits while the reviewer consults another tab. Never
    // display them again until both identity and source have been rechecked.
    setChecking(revalidate)
    if (!revalidate) {
      setSource(undefined)
      setQueue(undefined)
    }
    setMessage(note)
    try {
      if (revalidate && !await useAuth.getState().load()) throw new Error()
      if (controller.signal.aborted) return
      const data = await caseApi.queue(controller.signal)
      const suggestions = data.enabled && run
        ? await caseApi.recommendations(run, controller.signal).catch(() => null)
        : null
      if (controller.signal.aborted) return
      setMethods(suggestions?.items ?? null)
      setQueue(data)
      setSource(previous => previous && data.sources.find(s => s.incident_id === previous.incident_id
        && s.expected_revision === previous.expected_revision && s.run_id === previous.run_id
        && s.report_revision === previous.report_revision))
    } catch (err) {
      if (controller.signal.aborted) return
      setSource(undefined)
      setQueue(undefined)
      setMethods(null)
      if (err instanceof ApiError && err.status === 404) return
      setMessage('无法读取案例，请检查当前授权或连接后刷新。')
    } finally {
      if (!controller.signal.aborted) setChecking(false)
    }
  }, [run])
  useEffect(() => {
    void reload()
    const refresh = () => {
      if (document.hidden) {
        active.current?.abort()
        setChecking(true)
      } else void reload('', true)
    }
    document.addEventListener('visibilitychange', refresh)
    return () => { active.current?.abort(); document.removeEventListener('visibilitychange', refresh) }
  }, [reload])
  if (!queue?.enabled && !message) return null
  const sources = queue?.sources.filter(s => !run || s.run_id === run) ?? []
  return <section hidden={checking} className="space-y-3 rounded-xl border bg-panel p-4">
    <div className="flex flex-wrap items-center gap-2">
      <h2 className="mr-auto text-sm font-semibold">现场案例</h2>
      <button type="button" className="btn btn-sm" onClick={() => void reload()}><RefreshCw size={14} /> 刷新案例</button>
      {queue?.enabled && <button type="button" className="btn btn-sm btn-primary" disabled={!sources.length}
        onClick={() => setSource(sources[0])}><ClipboardCheck size={14} /> 新建复核</button>}
    </div>
    {message && <p role="status" className="text-xs">{message}</p>}
    {queue?.enabled && <>
      <p className="text-xs leading-5 text-dim">
        {sources.length ? '复核当前有证据的异常。草稿须经独立审核，历史经验只能用来建议核查方法。' : '暂无可复核的有效异常，请核对报告修订与当前授权。'}
      </p>
      {run && <Methods key={run} run={run} items={methods} reload={reload} />}
      {queue.items.map(item => <CaseCard key={[item.case_id, item.revision, ...queue.actions[item.case_id]].join(':')}
        item={item} queue={queue} reload={reload} />)}
      {source && sources.includes(source) && <Review queue={{ ...queue, sources }} source={source} setSource={setSource}
        onClose={() => setSource(undefined)}
        onSaved={() => { onSaved(); void reload('已保存复核及案例草稿。') }}
        onStale={() => void reload('权限或报告修订已变更，请重新选择。')} />}
    </>}
  </section>
}
