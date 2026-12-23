import type { Defaults } from '../../api/monitoringMaintenance'
import { freqOf } from '../../lib/freq'
import { scheduleText } from './WatchSchedule'

export const budget = {max_seconds: '诊断秒数', max_queries: '查询次数', max_llm_calls: '模型调用次数'}
const labels = {cron: '检查时间', timezone: '时区', ...budget}
const keys = Object.keys(labels) as (keyof Defaults)[]

export function summary(d: Defaults, old?: Defaults) {
  const value = (k: keyof Defaults, v: Defaults) => k === 'cron' && v.cron
    ? scheduleText(v.cron) + (freqOf(v.cron).preset === 'custom' ? ' ' + v.cron : '') : v[k] ?? '未指定'
  return keys.filter(k => old ? old[k] !== d[k] : d[k] != null).map(k =>
    labels[k] + ' ' + (old ? value(k, old) + ' → ' : '') + value(k, d)).join(' · ') || (old ? '不变' : '尚未设置')
}
