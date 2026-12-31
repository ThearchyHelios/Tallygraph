import { AlertTriangle } from 'lucide-react'
import { change, fmt } from '../api'
import { AttributionWaterfall, chartFraction } from './AttributionWaterfall'
import type { BiTemporalBridgeProps } from './index'

export function BiTemporalBridge({ value, levelUnit }: BiTemporalBridgeProps) {
  if (value.status === 'insufficient_evidence') {
    return <div className="tg-evidence-gap" role="status">
      <AlertTriangle size={18} aria-hidden />
      <div>
        <strong>证据不足</strong>
        {value.uncertain_items.length > 0 && <ul>{value.uncertain_items.map((text, i) => <li key={i}>{text}</li>)}</ul>}
      </div>
    </div>
  }
  return <div className="tg-stack">
    <div className="tg-line tg-bridge-summary">
      <span>原报值 {fmt(chartFraction(value.original_reported), levelUnit)} → 重述值 {fmt(chartFraction(value.current_restated), levelUnit)}</span>
      <strong title={value.total_delta}>总差额 {change(chartFraction(value.total_delta), value.unit)}</strong>
    </div>
    <AttributionWaterfall title="重述过程" unit={value.unit}
      baseLabel="原报值" baseValue={value.original_reported}
      targetLabel="重述值" targetValue={value.current_restated}
      items={[
        { label: '数据修订差额', value: value.data_revision_delta, detail: value.data_revision_delta },
        { label: '规则与资格变更差额', value: value.qualification_and_rule_delta, detail: value.qualification_and_rule_delta },
      ]} />
  </div>
}
