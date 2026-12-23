import { useState } from 'react'
import { plansApi, type FeedbackInput, type PlanDocument, type PlanRun } from '../../../api/attributionPlans'
import { toast } from '../../../components/ui'
import { formatDateTime } from '../../../lib/format'
import { PlanAssistant } from './PlanAssistant'
import { type PlanControls, runDetails, runName } from './PlanRuns'
import { kindNames, ordered } from './tree'

const decisions = { confirmed: '核实相符', rejected: '核实不符', uncertain: '仍不确定' }
type Decision = FeedbackInput['decision']
type Note = Pick<FeedbackInput, 'decision' | 'comment'>

function reviewable(run: PlanRun) {
  const checked = new Set(run.pairs.flatMap(pair => pair.results
    .filter(r => r.status === 'verified' || r.status === 'pending').map(r => r.id)))
  return ordered(run.draft.nodes).map(row => row.node).filter(n => checked.has(n.id))
}

function label(run: PlanRun) {
  const pair = run.pairs[0]
  return [runName(run), pair && pair.base_period + ' → ' + pair.target_period, formatDateTime(run.created_at)].filter(Boolean).join(' · ')
}

export function PlanFeedbackPanel({ plan, draft, apply, root, metrics, sync, work, disabled, review, selectRun }: PlanControls & {
  draft: PlanDocument; apply: (proposal: PlanDocument) => void
}) {
  const runs = plan.runs.filter(r => r.status === 'passed' && reviewable(r).length > 0)
  const { runId, nodeId } = review
  const [notes, setNotes] = useState<Record<string, Note>>({})
  const run = runs.find(r => r.id === runId) || runs[0]
  const nodes = run ? reviewable(run) : []
  const node = nodes.find(n => n.id === nodeId) || nodes[0]
  const saved = plan.feedback.find(f => f.run_id === run?.id && f.node_id === node?.id)
  const key = run?.id + '/' + node?.id
  const note = notes[key] || saved || { decision: 'uncertain', comment: '' }
  function edit(patch: Partial<Note>) {
    setNotes(current => ({ ...current, [key]: { decision: note.decision, comment: note.comment, ...patch } }))
  }

  function submit() {
    void work('记录业务反馈', async () => {
      const value = await plansApi.feedback(plan, {
        run_id: run.id, node_id: node.id, decision: note.decision, comment: note.comment.trim(),
      })
      sync(value)
      setNotes(current => {
        const next = { ...current }
        delete next[key]
        return next
      })
      toast.ok('反馈已保存，方案内容保持不变')
    })
  }

  return <div className="grid min-w-0 items-start gap-4 lg:grid-cols-2">
    <div className="min-w-0 space-y-4">
      <section className="min-w-0 space-y-3 rounded-xl border bg-panel p-4">
        <h2 className="text-sm font-semibold">核实运行结果</h2>
        {!run || !node ? <p className="text-dim">请先通过一次试运行或正式执行。可对其中实际执行的步骤提交反馈。</p> : <>
          {runId && runId !== run.id && <p className="text-warn">原记录没有可核实的步骤，已展示最近一条可反馈的记录。</p>}
          <label className="block">运行记录
            <select className="field mt-1" data-testid="plan-feedback-run" value={run.id} onChange={e => selectRun(e.target.value)}>
              {runs.map(r => <option key={r.id} value={r.id}>{label(r)}</option>)}
            </select>
          </label>
          <label className="block">分析项
            <select className="field mt-1" data-testid="plan-feedback-node" value={node.id} onChange={e => selectRun(run.id, e.target.value)}>
              {nodes.map(n => <option key={n.id} value={n.id}>{kindNames[n.kind]} · {n.label}</option>)}
            </select>
          </label>
          <div className="space-y-2 break-words rounded-lg bg-elev p-3">
            {node.description && <p>{node.description}</p>}
            {run.pairs.map((pair, i) => {
              const result = pair.results.find(r => r.id === node.id)
              return result && <div key={i} className="space-y-1">
                <p className="font-medium">{pair.base_period} → {pair.target_period}</p>
                <p>{result.summary}</p>
                {runDetails(result.details, node.countercheck).map((text, j) => <p key={j} className="text-dim">{text}</p>)}
              </div>
            })}
            {node.countercheck && <p className="text-dim">反证线索　{node.countercheck}</p>}
          </div>
          <label className="block">业务核实结果
            <select className="field mt-1" data-testid="plan-decision" value={note.decision}
              onChange={e => edit({ decision: e.target.value as Decision })}>
              {Object.entries(decisions).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
            </select>
          </label>
          <label className="block">核实依据
            <textarea className="field mt-1" rows={3} maxLength={1000} data-testid="plan-comment" value={note.comment}
              placeholder="查了什么记录？哪些期间相符，哪些情况例外？请勿填写敏感信息。"
              onChange={e => edit({ comment: e.target.value })}/>
          </label>
          <p className="text-dim">本条反馈针对这次运行中的该分析项，适用于上方全部期间。更新反馈后只计一次。</p>
          <button type="button" className="btn btn-primary" data-testid="plan-feedback-submit"
            disabled={disabled || !note.comment.trim()} onClick={submit}>{saved ? '更新反馈' : '提交反馈'}</button>
          {disabled && <p className="text-warn">请先保存当前方案或解决版本冲突，再提交反馈。</p>}
        </>}
      </section>
      {!!plan.feedback.length && <section className="space-y-3 rounded-xl border bg-panel p-4" data-testid="plan-feedback-list">
        <h2 className="text-sm font-semibold">已提交的反馈 · {plan.feedback.length} 条</h2>
        <p className="text-dim">这些反馈可能来自不同版本和同一批数据。请结合当时的口径判断，条数不能说明归因准确率。</p>
        <div className="flex flex-wrap gap-2">
          {Object.entries(decisions).map(([value, text]) =>
            <span className="chip" key={value}>{text} {plan.feedback.filter(f => f.decision === value).length}</span>)}
        </div>
        {plan.feedback.map((f, i) => {
          const original = runs.find(r => r.id === f.run_id)
          const title = original?.draft.nodes.find(n => n.id === f.node_id)?.label
          return <button type="button" key={i} disabled={!original || !title} onClick={() => selectRun(f.run_id, f.node_id)}
            className="block w-full space-y-1 break-words rounded-lg border p-3 text-left hover:bg-hover">
            <span className="block font-medium">{title || '历史分析项'} · {decisions[f.decision]}</span>
            {original && <span className="block text-dim">{label(original)}</span>}
            <span className="block whitespace-pre-wrap">{f.comment}</span>
            <span className="block text-2xs text-dim">{formatDateTime(f.created_at)} 提交</span>
          </button>
        })}
      </section>}
    </div>
    <PlanAssistant plan={plan} root={root} metrics={metrics} draft={draft} apply={apply} work={work} purpose="feedback"/>
  </div>
}
