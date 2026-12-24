// Browser checks use the same isolated workbook, watch and HTTP session as the modeling journey.
import assert from 'node:assert/strict'
import {join} from 'node:path'
import {checkWatchAdjustment} from './check-watch-adjustment.mjs'

export async function checkWatchMaintenance({page, act, button, draft, url, out, scene, id}) {
  const base = url + '/api/monitoring/watches'
  const route = url + '/monitoring/watches'
  const metric = page.getByLabel('监控指标')
  const save = button('保存新版本并准备回放')
  async function post(path, data) {
    const res = await page.request.post(base + path, {data})
    assert(res.ok(), await res.text())
    return res.json()
  }

  // Prepare a running configuration with options the UI cannot reconstruct from defaults.
  const source = await (await page.request.get(base + '/' + draft.watch.id)).json()
  const {metric_key} = source
  const channels = await page.request.get(url + '/api/notify/monitoring-channels')
  assert(channels.ok())
  const {items:[channel]} = await channels.json()
  assert.equal(channel.name, '测试提醒')
  assert(channel.revision)
  const config = {
    ...source.draft_config,
    metric_key,
    baseline: {kind: 'previous_period', lag_periods: 1},
    rule: {...source.draft_config.rule, direction: 'both', change_unit: 'pct',
      drop_pct: 75, rise_pct: 91, recover_pct: 1, consecutive: 1, recover_periods: 2,
      z_threshold: 7, require_both_delta_and_z: false, event_window_lag_periods: 0},
    notifications: [{kind: 'notify_channel', id: channel.id, revision: channel.revision}],
    budget: {...source.draft_config.budget, max_depth: 0, max_hops: 0, max_llm_calls: 0,
      max_source_requests: 0, max_queries: 5, max_seconds: 33, custom_key: 4},
    schedule: {cron: '0 6 * * *', on_data_update: true, business_setting: 17},
  }
  if (scene === 'support') {
    config.baseline = {kind: 'fixed_threshold'}
    config.rule = {direction: 'up', op: 'gte', value: 4, recover_value: 3, consecutive: 1, recover_periods: 2}
  }
  if (scene === 'subscriptions') {
    config.baseline = {kind: 'fixed_threshold'}
    config.rule = {direction: 'both', op: 'outside', lower: 1, upper: 5, consecutive: 1, recover_periods: 2}
  }
  const saved = await post('', {name: '同指标范围核对', metric_key, draft_config: config})
  const path = '/' + saved.id
  const first = await post(path + '/versions', {expected_revision: saved.revision, config})
  await post(path + '/state', {expected_revision: first.watch_revision, state: 'shadow', version: first.version})
  await page.goto(route + '?watch=' + saved.id)
  await id('watch-summary').waitFor()
  const summary = await id('watch-summary').innerText()
  assert.match(summary, /每天 06:00/)
  assert.match(summary, /当前状态不发送外部提醒/)
  assert.doesNotMatch(summary, /drop_pct|cron|require_both_delta_and_z/)
  if (scene === 'retail') assert.match(summary, /下降至少 75% 或上升至少 91%/)
  if (scene === 'support') assert.match(summary, /高于或等于 4分/)
  if (scene === 'subscriptions') assert.match(summary, /1 至 5人 以外/)
  const ready = page.waitForResponse(r => r.url().includes(path + '/activation?'))
  await button('正式启用').click()
  const assessment = await (await ready).json()
  await id('activation-preview').getByText(assessment.message).waitFor()
  assert.equal(await button('确认启用').count(), assessment.allowed ? 1 : 0)
  await button('保持原状态').click()
  assert.equal((await (await page.request.get(base + path)).json()).state, 'shadow')
  await button('编辑配置').click()
  const receiver = id('watch-recipients').getByRole('checkbox', {name: /测试提醒/})
  assert(await receiver.isChecked())
  assert.doesNotMatch(await id('watch-recipients').innerText(), /example.invalid|notify_channel|https?:/)
  await receiver.click()
  assert(await save.isDisabled())
  assert(await button('仅存草稿').isDisabled())
  await button('取消移除').click()
  assert(await receiver.isChecked())
  const cron = page.getByLabel('调度 Cron')
  assert.equal(await cron.inputValue(), '0 6 * * *')
  assert(!await cron.isVisible())
  assert(!await id('watch-max-source-requests').isVisible())
  assert(!await page.locator('[data-freq-time]').isVisible())
  await page.screenshot({path: join(out, 'daily-rules.png'), animations: 'disabled'})
  if (scene === 'retail') {
    assert.equal(await page.getByLabel('上升阈值').inputValue(), '91')
    await page.getByLabel('下降阈值').fill('')
    assert(await save.isDisabled())
    await page.getByLabel('下降阈值').fill('75')
  }
  if (scene === 'subscriptions') {
    await page.getByLabel('下限', {exact: true}).fill('7')
    assert(await save.isDisabled())
    await page.getByLabel('下限', {exact: true}).fill('1')
  }
  await page.getByLabel('连续期数', {exact: true}).fill('1.5')
  assert(await save.isDisabled())
  await page.getByLabel('连续期数', {exact: true}).fill('1')
  await id('watch-advanced').locator('summary').click()
  await cron.fill('0 90 * * *')
  const invalid = await act('POST', path + '/validate', () => save.click())
  assert(!invalid.valid && invalid.issues.some(issue => issue.code === 'invalid_cron'))
  const read = async () => (await page.request.get(base + path)).json()
  const unmodified = await read()
  assert.equal(unmodified.latest_version, 1)
  assert.equal(unmodified.draft_config.schedule.cron, '0 6 * * *')
  await id('watch-advanced').locator('summary').click()
  await id('check-schedule').locator('summary').click()
  await page.locator('[data-freq-preset="daily"]').click()
  await page.locator('[data-freq-time]').fill('07:00')
  assert.equal(await cron.inputValue(), '0 7 * * *')
  const second = await act('POST', path + '/versions', () => save.click())
  assert.equal(second.version, 2)
  for (const field of ['rule', 'budget', 'notifications', 'baseline', 'scope', 'calendar_tags', 'monitoring_target']) {
    assert.deepEqual(second[field], first[field], field)
  }
  assert.deepEqual(second.schedule, {...first.schedule, cron: '0 7 * * *'})
  await page.reload()
  await page.getByText(/最新 v2/).waitFor()
  const replay = await act('POST', path + '/replay', () => button(/历史回放验证/).click())
  assert.equal(replay.version, 2)
  const previous = await act('POST', path + '/replay', () => id('compare-existing').click())
  assert.equal(previous.version, 1)
  assert.equal(previous.companion.version, 2)
  assert.deepEqual(previous.companion.daily_details, previous.daily_details)
  assert.equal(previous.changes.added.length + previous.changes.removed.length, 0)
  assert.equal(previous.changes.comparable + previous.changes.excluded.length, previous.total_checks)
  await id('paired-changes').getByText(/两套规则使用同一批数据/).waitFor()
  assert.equal(previous.notifications_sent, 0)
  assert.equal(replay.notifications_sent, 0)
  assert.equal((await read()).active_version, 1)
  assert(replay.total_checks > 0)
  for (const field of ['total_checks', 'triggered_dates', 'recovery_count', 'start_period', 'end_period']) {
    assert.deepEqual(replay[field], previous[field], field)
  }
  await id('version-results').waitFor()
  await page.screenshot({path: join(out, 'version-comparison.png')})

  await page.goto(route)
  await button('新建指标跟踪').click()
  await metric.waitFor()
  assert.deepEqual(await page.locator('[data-watch-question]').evaluateAll(questions => questions.map(q => q.ariaLabel)),
    ['想跟踪什么指标？', '要看哪些业务对象？', '什么变化算异常？', '何时检查？', '谁能看到提醒？'])
  assert.equal(await metric.inputValue(), '')
  await metric.selectOption(metric_key)
  assert.match(await page.getByPlaceholder('请输入业务监控名称').inputValue(), /持续跟踪/)
  assert.match(await id('watch-history').innerText(), /读到 2 期.*不足以验证连续 2 期/s)
  await page.screenshot({path: join(out, 'watch-questions.png'), animations: 'disabled'})
  assert.match(await id('watch-review').innerText(), /范围待确认/)
  assert(!await receiver.isChecked())
  await page.setViewportSize({width: 390, height: 844})
  await receiver.check()
  const dialog = page.getByRole('dialog')
  assert(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth))
  assert((await save.boundingBox()).height < 48)
  await page.screenshot({path: join(out, 'watch-mobile.png'), animations: 'disabled'})
  await page.setViewportSize({width: 1440, height: 960})
  assert.match(await id('watch-review').innerText(), /核对 1 个外部渠道/)
  await page.getByPlaceholder('请输入业务监控名称').fill('核对经营情况')
  assert(await save.isDisabled())
  await button('设为全量范围').click()
  assert(await save.isEnabled())
  await id('watch-review').scrollIntoViewIfNeeded()
  await page.screenshot({path: join(out, 'watch-recipients.png'), animations: 'disabled'})

  // An unrecognized metric must remain unset, including when the optional live model is enabled.
  await button('自然语言起草').click()
  await page.locator('textarea').first().fill('每月对比尚未建立的观展人数，下降时提醒')
  const unknown = await act('POST', '/watches/parse-nl', () => button('AI 生成结构化草稿').click())
  if (process.env.AGENTLAB_WATCH_LIVE_MODEL) {
    assert.equal(unknown.parser_source, 'llm_assisted')
    assert.equal(unknown.model_meta.model_name, process.env.AGENTLAB_WATCH_LIVE_MODEL)
  }
  assert.equal(unknown.metric_key, '')
  await id('watch-confirm').waitFor()
  assert(!await receiver.isChecked())
  assert.equal(await metric.inputValue(), '')
  assert(await save.isDisabled())
  assert.equal((await read()).latest_version, 2)

  await page.goto(url + '/monitoring')
  const nav = page.getByRole('navigation', {name: '智能监控子导航'})
  await nav.getByRole('link', {name: '待处理', exact: true}).click()
  assert.equal(await page.getByLabel('事件状态').inputValue(), 'needs_followup')
  const picker = page.getByLabel('按指标筛选')
  const pending = page.waitForResponse(r => {
    const endpoint = new URL(r.url())
    return endpoint.pathname === '/api/monitoring/incidents' &&
      endpoint.searchParams.get('state') === 'needs_followup' && endpoint.searchParams.get('metric_key') === metric_key
  })
  await picker.selectOption(metric_key)
  assert((await pending).ok())
  assert(!(await picker.locator('option:checked').innerText()).includes(metric_key))
  await nav.getByRole('link', {name: '我的监控', exact: true}).click()
  await nav.getByRole('link', {name: '归因方案', exact: true}).waitFor()
  await checkWatchAdjustment({page, act, button, read, second, path, route, out, scene})

  // A channel removed from a new version must remain attached to the running shadow version.
  await page.goto(route + '?watch=' + saved.id)
  await page.route(url + '/api/notify/monitoring-channels', r => r.fulfill({json: {items: []}}), {times: 1})
  await button('编辑配置').click()
  await button('移除失效渠道').waitFor()
  assert.equal(await receiver.count(), 0)
  assert.doesNotMatch(await id('watch-recipients').innerText(), /测试提醒|example.invalid|notify_channel|https?:/)
  assert(!(await id('watch-recipients').innerText()).includes(channel.id))
  await button('移除失效渠道').click()
  assert(await save.isDisabled())
  await button('确认移除渠道').click()
  assert.match(await id('watch-recipients').innerText(), /未配置外部提醒/)
  const stripped = await act('POST', path + '/versions', () => save.click())
  assert.deepEqual(stripped.notifications, [])
  assert.match(stripped.note, /调整提醒渠道/)
  const after = await read()
  assert.equal(after.state, 'shadow')
  assert.equal(after.active_version, first.version)
  assert.deepEqual(after.active_version_detail.notifications, first.notifications)
}
