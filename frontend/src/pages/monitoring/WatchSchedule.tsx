import { FreqPicker } from '../../components/FreqPicker'
import { cronOf, freqOf, freqProblem } from '../../lib/freq'
import { SCHEDULE_TEXT } from '../../lib/terms'
import { scheduleFor } from './metricRules'
import type { WatchFormState } from './watchForm'

export function scheduleText(cron: string) {
  if (!cron.trim()) return '未安排定时检查'
  const f = freqOf(cron)
  switch (f.preset) {
    case 'daily': return '每天 ' + f.time
    case 'monthly': return '每月 ' + f.monthday + ' 日 ' + f.time
    case 'weekly': return '每' + f.weekdays.map(d => SCHEDULE_TEXT.weekdayShort[d]).join('、') + ' ' + f.time
    case 'hourly': return '每隔 ' + f.everyHours + ' 小时的第 ' + f.minute + ' 分钟'
    default: return '自定义检查时间'
  }
}

export function WatchSchedule({form, update}: {form: WatchFormState; update: (draft: WatchFormState) => void}) {
  const freq = form.frequency ?? freqOf(form.cron)
  const scheduled = !!form.frequency || !!form.cron
  return <details className="sm:col-span-2 rounded-lg border p-3" data-testid="check-schedule">
    <summary className="cursor-pointer">
      <b>检查时间</b>　{scheduleText(form.cron)}{scheduled && '（' + form.timezone + '）'}
      {form.on_data_update && ' · 数据更新时也检查'}
      <span className="ml-2 text-accent">调整</span>
    </summary>
    <p className="mt-2 text-dim">每次按指标的统计周期取数。检查时间请安排在数据更新之后。</p>
    <div className="my-3 flex flex-wrap gap-3">
      <label className="flex gap-1"><input type="checkbox" checked={scheduled} onChange={e =>
        update({...form, cron: e.target.checked ? scheduleFor(form.grain) : '', frequency: undefined})} />
        定时检查
      </label>
      <label className="flex gap-1"><input type="checkbox" checked={form.on_data_update} onChange={e =>
        update({...form, on_data_update: e.target.checked})} />
        数据更新或补传时检查
      </label>
    </div>
    {scheduled && <FreqPicker idPrefix="watch" title="多久检查一次" freq={freq} timezone={form.timezone}
      freqError={freqProblem(freq) ?? undefined}
      setTimezone={timezone => update({...form, timezone, timezoneChosen: true})}
      setFreq={patch => {
        const frequency = {...freq, ...patch}
        update({...form, frequency, cron: cronOf(frequency)})
      }}/>}
    {!scheduled && !form.on_data_update && <p className="text-warn">当前设置只能手动检查。</p>}
  </details>
}
