import { get } from './http'

export interface WatchDefinition {
  metric_key: string
  name: string
  caption: string
  edition: number
}

export function getWatchDefinition(ref: string) {
  return get<WatchDefinition>('/monitoring/metrics/definition?ref=' + encodeURIComponent(ref))
}
