import { useState } from 'react'
import { Sparkles } from 'lucide-react'
import {
  guidance, maintain, ruleFields, type Attribution, type Edits, type Maintenance, type Suggestion,
} from '../../api/businessDefinitions'
import { ApiError } from '../../api/http'

const names: Edits = {...guidance, ...ruleFields}

export function AssistanceEvidence({source}: {source?: Attribution}) {
  if (!source) return null
  return <div className="space-y-1 rounded bg-soft p-2" data-assistance-evidence="">
    <p className="font-medium">AI 辅助 · {source.model_name}</p>
    {Object.entries(source.fields).map(([key, item]) => <div key={key}>
      <span>{names[key]}{item.revised && '（采纳后人工调整）'} · 原话“{item.citation}”</span>
      <p className="text-dim">{item.reason}</p>
    </div>)}
  </div>
}

export function DefinitionAssistant({state, sourceIds, suggestion, receive, adopted, adopt, discard, setBusy, message, setMessage}: {
  message: string; setMessage: (text: string) => void
  state: Maintenance; sourceIds: string[]; suggestion?: Suggestion; receive: (value?: Suggestion) => void
  adopted: string[]; adopt: (key: string) => void; discard: () => void; setBusy: (busy: boolean) => void
}) {
  const [error, setError] = useState('')
  const [waiting, setWaiting] = useState(false)
  const propose = async () => {
    setError('')
    setWaiting(true)
    setBusy(true)
    receive()
    try {
      receive(await maintain<Suggestion>(state.current.ref, sourceIds, 'suggest', {message}))
    } catch (e) {
      setError(e instanceof ApiError && [409, 422, 503].includes(e.status)
        ? e.message : '未能生成建议，已保留手工填写的内容。')
    } finally {
      setWaiting(false)
      setBusy(false)
    }
  }
  return <section className="space-y-2 rounded border p-3" data-assistant="">
    <label className="block font-medium">
      <span className="flex items-center gap-1.5"><Sparkles size={14}/>用业务语言告诉 AI 想改什么</span>
      <textarea className="mt-2 block w-full rounded border bg-panel p-2 font-normal" rows={2}
        disabled={!!adopted.length} maxLength={4000} value={message}
        onChange={e => { setMessage(e.target.value); setError(''); receive() }}
        placeholder="例如，业务用途改为核对月报，负责人改为运营组。"/>
    </label>
    <p className="text-dim">生成时会将现有业务说明、可选规则和这段话发送给已配置的模型。建议及引用原话会留存，请勿填写敏感信息。</p>
    {adopted.length ?
      <button type="button" className="btn btn-xs" onClick={discard}>放弃已采纳字段的修改</button> :
      <button type="button" className="btn btn-sm" disabled={!message.trim()} onClick={propose}>
        {waiting ? '正在核对原话…' : '生成修改建议'}
      </button>}
    {error && <p role="alert">{error}</p>}
    {suggestion && <div className="space-y-2" data-suggestions="">
      <p className="text-dim">{suggestion.audit.model_name} · 仅提供建议，尚未发布</p>
      {!!suggestion.questions.length && <div role="status" className="rounded bg-soft p-2">
        <p>请修改上面的表述后重新生成。</p>
        {suggestion.questions.map(q => <p key={q}>{q}</p>)}
      </div>}
      {Object.entries(suggestion.changes).map(([key, value]) => {
        const options = state.options[key]
        const before = options?.find(o => o.current)?.label ?? state.current[key as keyof typeof guidance]
        const after = options?.find(o => o.value === value)?.label ?? value
        const selected = adopted.includes(key)
        return <div key={key} className="space-y-1 border-t pt-2">
          <button type="button" className="btn btn-xs float-right ml-2" disabled={selected} onClick={() => adopt(key)}>
            {selected ? '已采纳' : '采纳'}{names[key]}
          </button>
          <p className="font-medium">{names[key]} · {before || '未填写'} → {after}</p>
          <p>{suggestion.reasons[key]}</p>
          <p className="text-dim">原话“{suggestion.citations[key]}”</p>
        </div>
      })}
      {!!adopted.length && <p>已填入下方表单。请继续核对、填写原因并预览。</p>}
    </div>}
  </section>
}
