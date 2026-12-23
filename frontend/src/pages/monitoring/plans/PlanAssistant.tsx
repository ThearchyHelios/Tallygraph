import { useState } from 'react'
import { Paperclip, Sparkles, X } from 'lucide-react'
import { plansApi } from '../../../api/attributionPlans'
import type { AttributionPlan, PlanDocument, PlanImpact, PlanMetric, PlanProposal, PlanRequest, PlanTurn } from '../../../api/attributionPlans'
import { ImpactSummary } from './PlanImpact'
import { changes, checkDraft } from './tree'

export function PlanChanges({ before, after, root, metrics }: {
  before: PlanDocument; after: PlanDocument; root: PlanMetric; metrics: PlanMetric[]
}) {
  const diff = changes(before, after, root, metrics)
  return <div className="space-y-2">
    {!diff.length && <p className="text-dim">未发现业务说明或归因结构的变化。</p>}
    {diff.map(change => <div key={change.id} className="space-y-1 break-words rounded-lg border bg-elev p-2">
      {change.before && <p className="text-dim"><b>{change.after ? '原有' : '移除'}</b>　{change.before}</p>}
      {change.after && <p><b className="text-accent">{change.before ? '改为' : '新增'}</b>　{change.after}</p>}
    </div>)}
  </div>
}

export type Work = (label: string, run: () => Promise<void>) => Promise<void>

export function PlanAssistant({ plan, root, metrics, draft, apply, work, purpose = 'editor', requirement = '', definitionRef }: {
  requirement?: string; definitionRef?: string
  plan?: AttributionPlan; root: PlanMetric; metrics: PlanMetric[]; draft: PlanDocument
  apply: (proposal: PlanDocument) => void; work: Work; purpose?: 'editor' | 'revision' | 'feedback'
}) {
  const [prompt, setPrompt] = useState(requirement)
  const [material, setMaterial] = useState({ name: '', text: '' })
  const [turns, setTurns] = useState<PlanTurn[]>([])
  const [last, setLast] = useState<{ output: PlanProposal; signature: string; impact?: PlanImpact }>()
  const [answers, setAnswers] = useState<string[]>([])
  const output = last?.output
  const revision = purpose === 'revision'
  const feedback = purpose === 'feedback'
  const revise = revision || feedback || draft.nodes.length > 0
  const heading = feedback ? 'AI 复盘反馈' : revision ? 'AI 协助调整' : 'AI 归因助手'
  const prefix = purpose === 'editor' ? 'plan-' : 'plan-' + purpose + '-'
  const mode = feedback ? 'feedback' : revise ? 'revise' : 'create'
  const actionLabel = feedback ? '根据反馈建议调整' : revise ? '生成修改建议' : '生成方案草稿'
  const actionId = feedback ? 'plan-feedback-suggest' : revision ? 'plan-revise' : 'plan-generate'
  const acceptId = purpose === 'editor' ? 'plan-apply' : 'plan-accept-' + purpose
  const signature = JSON.stringify([plan?.revision, draft, metrics])
  const stale = last && (last.signature !== signature || !!prompt.trim() || answers.some(value => value?.trim()))

  function attach(file: File) {
    void work('读取文档', async () => {
      const { text } = await plansApi.extract(file)
      setMaterial({ name: file.name, text })
      setLast(undefined)
      setAnswers([])
    })
  }

  function ask(mode: PlanRequest['mode']) {
    const replies = answers.map((answer, i) => answer?.trim() && [output?.questions[i]?.question, answer.trim()].join(' ')).filter(Boolean)
    const message = [prompt.trim(), ...replies].filter(Boolean).join('\n') ||
      (feedback ? '请根据已经提交的业务反馈，建议如何改进当前方案。保留仍有效的分析项。' : draft.objective.trim()) ||
      (material.text ? '请按业务文档梳理归因要求。' : '') ||
      (output && !output.proposal ? turns.findLast(turn => turn.role === 'user')?.content : '')
    void work(mode === 'extract' ? '理解业务需求' : '生成方案建议', async () => {
      if (!message) throw new Error('请先描述业务需求，或上传一份业务规范。')
      if (message.length > 2000) throw new Error('本次需求与答复较长，请分次提交，每次最多 2000 字。')
      checkDraft(draft)
      const result = await plansApi.assist({
        definition_ref: definitionRef, metric_key: root.key, plan_id: plan?.id, draft, mode, message, document: material.text, history: turns,
      })
      const impact = plan && result.proposal ? await plansApi.impact(plan, result.proposal, definitionRef) : undefined
      setTurns([...turns, {role: 'user' as const, content: message},
        {role: 'assistant' as const, content: [result.reply, ...result.questions.map(q => q.question)].join('\n').slice(0, 2000)}].slice(-12))
      setLast({ output: result, signature, impact })
      setAnswers([])
      setPrompt('')
    })
  }

  return <section aria-label={heading} className="min-w-0 space-y-3 rounded-xl border bg-panel p-4">
    <h2 className="flex items-center gap-2 text-sm font-semibold"><Sparkles className="text-accent" size={15}/>{heading}</h2>
    <p className="text-dim">{feedback ? '仅参考分析项、上级步骤和指标口径都与当前草稿一致的反馈。采纳后可在编辑页继续调整规则。' :
      revision ? '描述需要调整的步骤，或上传新版业务规范。核对修改建议与监控影响后再采纳。' :
      '描述要分析的变化和日常排查经验，或上传文档。也可以直接手工编辑归因结构。'}</p>
    {turns.length > 0 && <details className="text-dim">
      <summary className="cursor-pointer">本次对话（保留最近 {turns.length / 2} 轮）</summary>
      {turns.map((turn, i) => <p key={i} className="mt-2 whitespace-pre-wrap break-words">
        <b>{turn.role === 'user' ? '我' : '助手'}</b>　{turn.content}
      </p>)}
    </details>}
    {output && <div aria-live="polite" className="space-y-3 border-l-2 border-accent pl-3">
      <p className="whitespace-pre-wrap break-words">{output.reply}</p>
      <details className="text-2xs text-dim">
        <summary className="cursor-pointer">查看材料依据与模型</summary>
        {output.references.map((text, i) => <p key={i} className="my-1 break-words">「{text}」</p>)}
        <p className="break-words">{output.audit.model_name}</p>
      </details>
      {output.questions.map((question, index) => {
        const answer = (text: string) => setAnswers(current => {
          const copy = current.slice()
          copy[index] = text
          return copy
        })
        return <div key={index} className="space-y-1">
          <label htmlFor={prefix + 'question-' + index}>{question.question}</label>
          <div className="flex flex-wrap gap-1">
            {question.options.map((option, i) => <button type="button" className="btn btn-sm whitespace-normal text-left"
              key={i} onClick={() => answer(option)}>{option}</button>)}
          </div>
          <input className="field" value={answers[index] || ''} maxLength={500} placeholder="选择或直接填写"
            id={prefix + 'question-' + index} data-testid={prefix + 'answer-' + index} onChange={e => answer(e.target.value)}/>
        </div>
      })}
    </div>}
    <label className="block">{turns.length || revise ? '补充要求' : '业务需求'}
      <textarea className="field mt-1" data-testid={prefix + 'prompt'} rows={4} maxLength={2000}
        placeholder={feedback ? '选填，说明需要重点复盘的反馈' : revise ? '希望调整哪些分析项或核查条件？' : '当指标下降时，需要按哪些对象比较？平时会检查哪些记录？'}
        value={prompt} onChange={e => setPrompt(e.target.value)} />
    </label>
    {!feedback && <div className="space-y-1.5">
      <label className="btn btn-sm relative focus-within:ring-2 focus-within:ring-accent">
        <Paperclip size={12}/>上传业务文档
        <input type="file" className="absolute inset-0 w-full cursor-pointer opacity-0" data-testid={prefix + 'document'}
          accept=".txt,.md,.docx" onChange={e => {
            const file = e.target.files?.[0]
            e.target.value = ''
            if (file) attach(file)
          }}/>
      </label>
      <span className="ml-2 text-2xs text-dim">TXT、MD、DOCX · 3 MB 以内，最多 12000 字</span>
      {material.text && <div className="flex items-start justify-between gap-1 text-dim">
        <details className="min-w-0 break-words"><summary className="cursor-pointer">{material.name} · {material.text.length} 字</summary>
          <p className="max-h-40 overflow-auto whitespace-pre-wrap">{material.text}</p></details>
        <button type="button" className="btn btn-xs" aria-label="移除文档" onClick={() => {
          setMaterial({ name: '', text: '' }); setLast(undefined); setAnswers([])
        }}><X size={12}/></button>
      </div>}
    </div>}
    <div className="flex flex-wrap gap-2">
      {!feedback && <button type="button" className="btn" data-testid={prefix + 'ask'} onClick={() => ask('extract')}>梳理需求</button>}
      <button type="button" className="btn btn-primary" data-testid={actionId}
        disabled={feedback && !plan?.feedback.length} onClick={() => ask(mode)}>
        {actionLabel}
      </button>
    </div>
    {revise && <p className="text-dim">采纳后可继续在编辑页补充要求，下一次建议会基于本页最新草稿。正式版和监控关联保持不变。</p>}
    {output?.proposal && <div className="space-y-2 rounded-lg bg-accent-soft p-2.5">
      <p className="font-medium">待确认的修改</p>
      <PlanChanges before={draft} after={output.proposal} root={root} metrics={metrics}/>
      {!stale && last?.impact && plan && <ImpactSummary impact={last.impact} version={plan.active_version}/>}
      {stale && <p className="text-warn">草稿、版本或要求有变化，请重新生成建议。</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className="btn btn-primary" disabled={stale} data-testid={acceptId} onClick={() => {
          if (output.proposal && !stale) apply(output.proposal)
          setLast(undefined); setAnswers([])
        }}>采纳到草稿</button>
        <button type="button" className="btn" onClick={() => { setLast(undefined); setAnswers([]) }}>放弃建议</button>
      </div>
    </div>}
    <p className="text-2xs text-dim">请求建议时会将对话、{feedback ? '业务反馈' : '文档'}、草稿与可用指标说明发给配置的模型。对话仅在当前页面保留，建议需采纳后手动保存。</p>
    {!!turns.length && <button type="button" className="btn btn-sm btn-ghost" onClick={() => {
      setTurns([]); setAnswers([]); setLast(undefined); setPrompt(''); setMaterial({name:'', text:''})
    }}>清空对话与材料</button>}
  </section>
}
