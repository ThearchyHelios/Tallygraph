import { useEffect, useState } from 'react'
import { businessDefinitions, type BusinessDefinition } from '../../api/businessDefinitions'
import { ApiError } from '../../api/http'
import { Modal, Spinner } from '../../components/ui'
import { DefinitionMaintenance } from './DefinitionMaintenance'
import { DefinitionComparison, definitionLabel } from './DefinitionGuide'

const sources: string[] = []

function AnswerDefinitions({turnId, runId}: {turnId: string; runId: string}) {
  const [items, setItems] = useState<BusinessDefinition[]>()
  const [selected, select] = useState<BusinessDefinition>()
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    businessDefinitions.answer(turnId, runId).then(({items}) => {
      if (!active) return
      setItems(items)
      if (items.length === 1) select(items[0])
    }).catch(e => {
      if (active) setError(e instanceof ApiError && e.status < 500 ? e.message : '暂时无法核对原回答，请稍后重试。')
    })
    return () => { active = false }
  }, [turnId, runId])
  if (error) return <p role="alert">{error}</p>
  if (!items) return <Spinner size={14}/>
  if (selected) return <DefinitionMaintenance initial={selected} sourceIds={sources}
    answer={{turn_id: turnId, run_id: runId}} onBack={ref => {
      if (ref !== selected.ref) setError('本次问数所用的口径已更新，请重新问数后再核对。')
      else select(undefined)
    }}/>
  return <div className="space-y-3 text-xs">
    <p>请核对本次实际使用的口径，选择一项提出修改。</p>
    {items.map(item => <div key={item.ref} className="space-y-2 rounded border p-3">
      <button type="button" className="btn btn-sm h-auto whitespace-normal break-words" onClick={() => select(item)}>
        修改「{item.name}」· {definitionLabel(item)}
      </button>
      <DefinitionComparison items={[item]} compact/>
    </div>)}
  </div>
}

export default function AnswerDefinitionAction({turnId, runId, standalone}: {turnId: string; runId: string; standalone?: boolean}) {
  const [open, setOpen] = useState(false)
  return <div className="mt-2 space-y-1 rounded border bg-panel p-2">
    {!standalone && <p>如果口径本身有误，可以核对本次使用的版本并提出修改。仅反馈这次回答，请用下方的提交纠错。</p>}
    <button type="button" className="btn btn-xs" data-answer-definition="" onClick={() => setOpen(true)}>
      核对并修改本次口径
    </button>
    <Modal title="核对本次问数口径" width={760} open={open} onClose={() => setOpen(false)}>
      {open && <AnswerDefinitions turnId={turnId} runId={runId}/>}
    </Modal>
  </div>
}
