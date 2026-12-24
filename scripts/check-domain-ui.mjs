// Called by test_domain_ui_browser.py against a temporary loopback server.
import assert from 'node:assert/strict'
import {join} from 'node:path'
import {writeFileSync} from 'node:fs'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'
import {checkWatchMaintenance} from './check-watch-maintenance.mjs'

const [port, out, scene] = process.argv.slice(2)
assert(/^\d+$/.test(port) && ['retail', 'subscriptions', 'support'].includes(scene))
const url = 'http://127.0.0.1:' + port
const retail = scene === 'retail'
const {title, expected, kind, unit, table, value, second, grain, periods, cron} = {
  retail: {title: '门店销售达成率', expected: [77, 120], kind: 'ratio', unit: '%', table: 'sales_log',
    value: 'amount', second: 'goal', grain: 'day', periods: ['2026-04-08', '2026-04-15'], cron: '0 8 * * *'},
  subscriptions: {title: '月活用户', expected: [2, 1], kind: 'distinct_count', unit: '人', table: 'visits',
    value: 'member_id', grain: 'month', periods: ['2026-04', '2026-05'], cron: '0 8 1 * *'},
  support: {title: '客服满意度', expected: [4, 3], kind: 'weighted_average', unit: '分', table: 'feedback',
    value: 'score', second: 'respondents', grain: 'week', periods: ['2026-04-06', '2026-04-13'], cron: '0 8 * * 1'},
}[scene]
const deltaUnit = retail ? '个百分点' : unit
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({viewport: {width: 1440, height: 960}})
page.setDefaultTimeout(12000)
await page.route('**/*', r => r.request().url().startsWith(url + '/') ? r.continue() : r.abort())
const errors = []
page.on('pageerror', e => errors.push(e.message))
const id = name => page.getByTestId(name)
const button = name => page.getByRole('button', {name, exact: typeof name === 'string'}).first()
const tab = name => page.getByRole('navigation', {name: '业务建模工作流步骤'}).getByRole('button', {name}).click()
const body = () => page.locator('body').innerText()
async function act(method, suffix, action) {
  const inference = process.env.AGENTLAB_WATCH_LIVE_MODEL && /\/(suggest|parse-nl)$/.test(suffix)
  const response = page.waitForResponse(r => r.request().method() === method && r.url().endsWith(suffix),
    inference ? {timeout: 36000} : {})
  await action()
  const res = await response
  const data = await res.json()
  assert(res.ok(), suffix + ' ' + res.status() + ' ' + JSON.stringify(data).slice(0, 350))
  return data
}
const select = (key, value) => id('map-' + key).selectOption(value)
async function openMapping() {
  await id('business-pack').waitFor()
  if (await button('展开配置字段映射').isVisible()) await button('展开配置字段映射').click()
  await id('map-kind').waitFor()
}

try {
  await page.goto(url + '/modeling')
  await button('新建建模空间').click()
  await id('workspace-name').fill(title)
  const ws = await act('POST', '/modeling/workspaces', () => button('创建空白建模空间').click())
  const path = '/modeling/workspaces/' + ws.id
  await id('upload-source-name').fill('business_' + scene)
  await act('PATCH', path, () => id('upload-datasource-file').setInputFiles(join(out, 'business.xlsx')))
  for (const [role, file] of [['business_spec', 'spec.md'], ['reference_answer', 'ledger.xlsx']]) {
    await page.locator('select').filter({has: page.locator('option[value="reference_answer"]')}).selectOption(role)
    await act('POST', '/documents/upload', () => id('upload-modeling-doc').setInputFiles(join(out, file)))
  }
  await tab(/2. 待我确认/)
  await id('business-pack').waitFor()
  assert.equal(await id('business-intervals').inputValue(), 'none')
  assert.equal(await id('business-cutoff').locator('option').count(), 24)
  const calendar = id('business-calendar')
  assert.doesNotMatch(await calendar.textContent(), /工厂|物流/)
  await id('business-pack').selectOption('manufacturing')
  assert.match(await calendar.textContent(), /工厂/)
  assert.doesNotMatch(await calendar.textContent(), /物流/)
  await id('business-pack').selectOption('logistics')
  assert.match(await calendar.textContent(), /物流/)
  assert.doesNotMatch(await calendar.textContent(), /工厂/)
  await id('business-pack').selectOption('generic')
  await id('business-cutoff').selectOption('3')
  await act('PATCH', path, () => button('保存日历与事件规则').click())
  await openMapping()
  await select('kind', kind)
  if (retail) {
    await select('ratio-policy', 'share')
    await select('ratio-policy', 'unbounded')
  } else {
    await select('kind', 'distinct_count')
    assert.equal(await id('map-den-col').count(), 0)
    assert.equal(await id('map-ratio-policy').count(), 0)
    await select('kind', 'weighted_average')
    await id('map-den-col').waitFor()
    await select('kind', kind)
    await select('grain', grain)
    await id('map-unit').fill(unit)
  }
  await select('fact-table', table)
  await select('date-col', 'biz_date')
  await select('obj-col', 'branch')
  await select('num-col', value)
  if (second) await select('den-col', second)
  await act('PUT', '/field-mappings', () => id('save-field-mappings-btn').click())
  await page.reload()
  await openMapping()
  assert.equal(await id('business-pack').inputValue(), 'generic')
  assert.equal(await id('business-cutoff').inputValue(), '3')
  assert.equal(await id('map-kind').inputValue(), kind)
  assert.equal(await id('map-unit').inputValue(), unit)
  if (retail) assert.equal(await id('map-ratio-policy').inputValue(), 'unbounded')
  else assert.equal(await id('map-grain').inputValue(), grain)
  assert.doesNotMatch(await body(), /工厂|停机|产能|报废|班次|承运商/)
  await id('map-kind').scrollIntoViewIfNeeded()
  await page.screenshot({path: join(out, 'mapping.png')})
  await tab(/4. 试算与发布/)
  await act('POST', '/verify', () => button('执行全量试算与对账').click())
  const pre = await act('POST', '/impact-preview', () => button(/预览发布影响/).click())
  assert(pre.can_publish, JSON.stringify(pre.blockers))
  assert.doesNotMatch(await body(), /工厂|停机|产能|报废|班次|节拍/)
  await act('POST', '/publish', () => button('确认并发布到线上').click())
  const link = page.getByRole('link', {name: /发起指标检查与归因单/})
  await link.waitFor()
  assert((await body()).includes(`下降阈值（${deltaUnit}）`))
  assert(await button('生成静默观察监控草稿').isDisabled())
  await button(/S1/).click()
  const draft = await act('POST', '/watch-draft', () => button('生成静默观察监控草稿').click())
  assert.equal(draft.auto_activated, false)
  const replayUrl = await page.getByRole('link', {name: /前往历史回放验证/}).getAttribute('href')
  assert.match(replayUrl, /\/replay$/)
  await link.click()
  await button('多对象多期批量检查单').click()
  const pairInput = id('batch-period-pairs-input')
  await pairInput.fill(periods.join(' -> '))
  const batch = await act('POST', '/checks/batch', () => button('执行多对象多期检查单').click())
  assert.equal(batch.summary.verified, 1)
  await button('单对象两期检查与归因').click()
  await button(/S1/).click()
  await id('check-base-period').fill(periods[0])
  await id('check-target-period').fill(periods[1])
  const report = await act('POST', '/checks?background=false', () => id('run-single-check-btn').click())
  assert.equal(report.status, 'completed')
  assert.equal(report.trust_level, 'verified_trusted')
  assert.deepEqual([report.base_value, report.target_value], expected)
  await id('check-sheet-card').waitFor()
  assert.doesNotMatch(await body(), /工厂|停机|产能|报废|班次|节拍|运单|调班/)
  await page.screenshot({path: join(out, 'report.png')})
  const replay = await act('POST', '/replay', () => page.goto(url + replayUrl))
  assert(replay.daily_details.some(d => d.period === periods[1] && d.value === expected[1]))
  const input = page.getByLabel('对比方案阈值')
  await input.waitFor()
  assert((await body()).includes(`对比方案阈值（${deltaUnit}）`))
  await input.fill('1')
  const compareRequest = page.waitForRequest(r => r.url().endsWith('/replay') && r.method() === 'POST')
  const compared = await act('POST', '/replay', () => button('对比回放').click())
  assert.deepEqual(compared.companion.daily_details, replay.daily_details)
  assert.equal(compared.changes.comparable + compared.changes.excluded.length, compared.total_checks)
  await page.getByTestId('replay-evidence').getByText(/独立核验通过/).waitFor()
  await page.getByTestId('paired-changes').getByText(/无法比较/).waitFor()
  if (!retail) assert.deepEqual(compared.triggered_dates, [periods[1]])
  assert.deepEqual((await compareRequest).postDataJSON().override_rule,
    retail ? {drop_pp: 1, consecutive: 1} : {threshold_delta: 1, consecutive: 1})
  await page.getByText(/方案 B（模拟阈值 1/).waitFor()
  await page.screenshot({path: join(out, 'replay.png')})
  await page.goto(url + '/monitoring/watches')
  await button('新建指标跟踪').click()
  await button('结构化表单配置').click()
  await page.getByLabel('监控指标').selectOption(draft.watch.metric_key)
  assert.equal(await page.getByLabel('变化单位').inputValue(), retail ? 'pp' : 'abs')
  assert.equal(await page.getByLabel('调度 Cron').inputValue(), cron)
  assert.equal(await page.getByLabel('对比基准模型').inputValue(), retail ? 'same_weekday_prev_week' : 'previous_period')
  if (retail) {
    await page.goto(url + '/ledger/drafts')
    const form = page.locator('[data-draft-start]')
    const filters = form.locator('[data-draft-fixed-filters]')
    await filters.waitFor()
    assert.match(await form.innerText(), /数据源（AI 起草时必选）/)
    assert.doesNotMatch(await form.innerText() + await filters.getAttribute('placeholder'),
      /工厂|产线|班次|FOAM01|line_code|attribute_group|OEE|TEEP/i)
    await filters.fill("region_code = 'EAST'")
    assert.equal(await filters.inputValue(), "region_code = 'EAST'")
    await form.screenshot({path: join(out, 'draft.png')})
  }
  await checkWatchMaintenance({page, act, button, draft, url, out, scene, id})
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'result.json'), JSON.stringify({scene, kind, expected, status: report.status, errors}))
} catch (err) {
  console.error((await body()).slice(-1800))
  await page.screenshot({path: join(out, 'failure.png')})
  throw err
} finally {
  await browser.close()
}
