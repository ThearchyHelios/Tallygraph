import { get } from './http'

export type MonitoringChannel = { id: string; name: string; format: string; revision: string }

export function monitoringChannels() {
  return get<{items: MonitoringChannel[]}>('/notify/monitoring-channels')
}
