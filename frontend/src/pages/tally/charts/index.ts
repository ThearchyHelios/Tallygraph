import type {
  TallyBiTemporalAttributionResult,
  TallyCommonWatermarkClosure,
  TallyMetricDag,
  TallyMultiDimSearchResult,
} from '@agentlab/sdk'

export interface WaterfallItem {
  label: string
  value: string
  detail?: string
  kind?: 'base' | 'delta' | 'total'
}

export interface AttributionWaterfallProps {
  title?: string
  items: WaterfallItem[]
  unit: string
  baseValue?: string
  targetValue?: string
  baseLabel?: string
  targetLabel?: string
}

export interface BiTemporalBridgeProps {
  value: TallyBiTemporalAttributionResult
  levelUnit: string
}

export interface MetricDagGraphProps {
  dag: TallyMetricDag
  closure?: TallyCommonWatermarkClosure | null
  reusedAliases?: Record<string, string>
  preview?: boolean
}

export interface CancellationTornadoProps {
  search: TallyMultiDimSearchResult
  axisLabels: Map<string, string>
}

export interface BudgetMeterItem {
  label: string
  used: number
  limit?: number
  unit?: string
}

export interface BudgetMetersProps {
  items: BudgetMeterItem[]
}

export { AttributionWaterfall } from './AttributionWaterfall'
export { BiTemporalBridge } from './BiTemporalBridge'
export { MetricDagGraph } from './MetricDagGraph'
export { CancellationTornado } from './CancellationTornado'
export { BudgetMeters } from './BudgetMeters'
