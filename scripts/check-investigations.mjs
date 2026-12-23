import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, entry] = process.argv.slice(2)
const password = process.env.INVESTIGATION_TEST_PASSWORD
delete process.env.INVESTIGATION_TEST_PASSWORD
assert(/^\d+$/.test(port) && entry)
const base = 'http://127.0.0.1:' + port
const browser = await chromium.launch({ executablePath: resolveChrome(), headless: true })
const errors = []
const log = { browser: browser.version() }
const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, serviceWorkers: 'block', timezoneId: 'Asia/Shanghai' })
page.setDefaultTimeout(10000)
page.on('pageerror', e => errors.push(e.name))
await page.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort())
const panel = page.getByRole('region', { name: '调查记录' })
const action = name => panel.getByRole('button', { name, exact: true })
async function send(name, suffix) {
  const done = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(suffix))
  if (password) await action(name).click()
  else {
    await action(name).focus()
    await page.keyboard.press('Enter')
  }
  const response = await done
  assert(response.ok(), (await response.text()).slice(0, 200))
  return response.json()
}
try {
  let run = entry
  await page.goto(base + (password ? '/monitoring/attribution' : '/monitoring/checks/' + run))
  if (password) {
    await page.locator('#login-username').fill('investigator')
    await page.locator('#login-password').fill(password)
    await page.locator('[data-login-form] button').click()
    const metric = page.getByTestId('check-metric-select')
    await metric.selectOption(entry)
    await page.getByRole('button', { name: /F01/ }).first().click()
    await page.getByRole('button', { name: /L01/ }).first().click()
    for (const [field, value] of Object.entries({
      'base-period': '2026-11-23', 'target-period': '2026-11-30', 'base-ref': '72.22', 'target-ref': '62.22',
    })) await page.getByTestId('check-' + field).fill(value)
    const created = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/checks?background=false'))
    await page.getByTestId('run-single-check-btn').click()
    const report = await (await created).json()
    assert.equal(report.metric_key, entry)
    assert.equal(report.check_sheet?.status, 'verified')
    assert.deepEqual(report.scope, { factory_code: 'F01', line_code: 'L01' })
    run = report.diagnosis_run_id
    log.check = { scope: report.scope, status: report.check_sheet.status, metric: report.metric_key }
    await page.waitForURL(base + '/monitoring/checks/' + run)
  }
  log.run = run
  await panel.getByLabel('逐步执行').check()
  const item = await send('发起调查', '/investigations')
  const id = item.id
  const dispatch = await send('执行下一步', '/actions')
  assert.equal(dispatch.state, 'running')
  assert(!dispatch.allowed_actions.includes('advance'))
  if (password) {
    // The worker has committed before the panel's next scheduled poll.
    const url = base + '/api/monitoring/investigations/' + id
    let done = false
    for (let i = 0; i < 50; i++) {
      const view = await (await page.request.get(url)).json()
      if (view.state === 'queued' && view.steps?.length === 1) { done = true; break }
      await page.waitForTimeout(30)
    }
    assert(done)
  } else await panel.getByText(/来源请求 1 \/ 4/).waitFor()
  await send('暂停调查', '/actions')
  await page.reload()
  await panel.getByText(/已暂停/).waitFor()
  log.paused = await panel.innerText()
  if (password) {
    // A second tab resumed this job. Keep the current tab actionable on conflict.
    const status = base + '/api/monitoring/investigations/' + id
    const paused = await (await page.request.get(status)).json()
    const other = await page.request.post(status + '/actions', {
      headers: { 'X-AgentLab-Request': '1', 'Idempotency-Key': 'other-tab-resume' },
      data: { action: 'resume', expected_revision: paused.revision },
    })
    assert.equal(other.status(), 200)
    await action('继续调查').click()
    await panel.getByText(/调查进度已变化/).waitFor()
    await action('执行下一步').waitFor()
    log.conflict = await panel.innerText()
    assert(log.conflict.includes('来源请求 1 / 4'))
    await send('暂停调查', '/actions')
  }
  await send('继续调查', '/actions')
  await send('执行下一步', '/actions')
  await panel.locator('li').nth(1).waitFor()
  await panel.scrollIntoViewIfNeeded()
  await panel.screenshot({ path: join(out, 'timeline.png') })
  await send('停止调查', '/actions')
  await panel.getByText('已按要求停止').waitFor()
  const snapshot = await (await page.request.get(base + '/api/monitoring/investigations/' + id)).json()
  assert.equal(snapshot.state, 'cancelled')
  assert.equal(snapshot.usage.source_requests, 1)
  assert.equal(snapshot.steps.length, 2)
  log.stopped = await panel.innerText()
  assert(log.stopped.includes('反证') && log.stopped.includes('支持') && log.stopped.includes('待补'))
  await panel.getByLabel('逐步执行').uncheck()
  await panel.getByLabel('补充时间记录').check()
  const list = base + '/api/monitoring/checks/' + run + '/investigations'
  for (const [name, value] of Object.entries({
    记录时间: '2026-11-30T20:00', 计划开始: '2026-11-30T15:00', 计划结束: '2026-11-30T16:00',
    中断开始: '2026-11-30T17:00', 中断结束: '2026-11-30T18:00',
  })) await panel.getByLabel(name, { exact: true }).fill(value)
  if (password) {
    // Looking up a shift record in another window must not discard an unsent
    // draft when the same builder is still entitled to this exact report.
    const draft = '切回排产记录后继续核对中断时段'
    const question = panel.getByLabel('核查问题')
    await question.fill(draft)
    const checkURL = base + '/api/monitoring/checks/' + run
    const revalidated = page.waitForResponse(r => r.request().method() === 'GET' && r.url() === checkURL)
    await page.evaluate(() => window.dispatchEvent(new Event('focus')))
    const response = await revalidated
    assert.equal(response.status(), 200)
    assert.equal((await response.json()).diagnosis_run_id, run)
    await panel.getByText('已按要求停止').waitFor()
    assert.equal(await page.locator('section[aria-label="调查记录"]').count(), 1)
    assert.equal(await question.inputValue(), draft)
    assert(await panel.getByLabel('补充时间记录').isChecked())
    assert.equal(await panel.getByLabel('中断开始', { exact: true }).inputValue(), '2026-11-30T17:00')
    log.refocus = { report: run, status: response.status(), draftRetained: true }
    const end = panel.getByLabel('中断结束', { exact: true })
    await end.fill('2026-11-30T16:30')
    await action('新建调查修订').click()
    await panel.getByRole('alert').waitFor()
    log.invalidInterval = await panel.innerText()
    assert(log.invalidInterval.includes('已按要求停止'))
    assert(log.invalidInterval.includes('中断结束须晚于中断开始'))
    assert(log.invalidInterval.includes('Asia/Shanghai') && log.invalidInterval.includes('目标业务时段'))
    assert.equal(await panel.getByLabel('计划结束', { exact: true }).inputValue(), '2026-11-30T16:00')
    await end.fill('2026-11-30T18:00')
    await panel.getByLabel('记录时间', { exact: true }).fill('2026-11-30T17:30')
    await action('新建调查修订').click()
    await panel.getByText('记录时间不能早于中断结束。').waitFor()
    await panel.getByLabel('记录时间', { exact: true }).fill('2026-11-30T20:00')
    await page.route(list, r => r.fulfill({ status: 422, json: { detail: 'test_only_validation' } }), { times: 1 })
    await action('新建调查修订').click()
    await panel.getByText(/请核对调查范围/).waitFor()
    assert.equal(await end.inputValue(), '2026-11-30T18:00')
  }
  const next = await send('新建调查修订', '/investigations')
  assert.equal(next.previous_id, id)
  await panel.getByText(/核查受限|已完成/).first().waitFor()
  log.newRevision = await panel.innerText()
  assert(log.newRevision.includes('中断均在计划活动时段之外'))
  assert(!/factor\.\d|dimension\.\d|base、target/.test(log.newRevision))
  await page.route(list, r => r.fulfill({ status: 503, json: { detail: 'test_only_unavailable' } }), { times: 1 })
  await action('刷新调查').click()
  await panel.getByRole('alert').waitFor()
  log.transient = await panel.innerText()
  assert(!log.transient.includes('中断均在计划活动时段之外'))
  await action('刷新调查').click()
  await panel.getByText(/中断均在计划活动时段之外/).waitFor()
  if (password) {
    // Choose a short deadline via the public API; the scheduler is deliberately off.
    const setup = await page.request.post(list, {
      headers: { 'X-AgentLab-Request': '1', 'Idempotency-Key': 'short-manual' },
      data: { expected_revision: 1, manual: true, previous_id: next.id, budget: { max_seconds: 2 } },
    })
    assert.equal(setup.status(), 202)
    const short = await setup.json()
    await action('刷新调查').click()
    await send('暂停调查', '/actions')
    await panel.getByText('已到调查截止时间').waitFor()
    log.expired = await panel.innerText()
    assert(!log.expired.includes('继续调查'))
    await panel.getByLabel('逐步执行').check()
    await panel.getByLabel('核查问题').fill('暂停到期后另起修订')
    const renewed = await send('新建调查修订', '/investigations')
    assert.equal(renewed.previous_id, short.id)
    assert.equal(renewed.usage.source_requests, 0)
    await send('停止调查', '/actions')
    await panel.getByText('已按要求停止').waitFor()
  }
  const disabled = await page.request.post(base + '/test-only/revoke')
  assert(disabled.ok())
  const refused = page.waitForResponse(r => r.url() === list && r.status() === 403)
  await action('刷新调查').click()
  log.revoked = (await refused).status()
  await panel.waitFor({ state: 'detached' })
  assert(!(await page.locator('body').innerText()).includes('中断均在计划活动时段之外'))
  assert(!(await page.locator('body').innerText()).includes('暂停到期后另起修订'))
  assert(!(await page.locator('body').innerText()).includes('切回排产记录后继续核对中断时段'))
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'browser.json'), JSON.stringify(log, null, 2))
} catch (e) {
  writeFileSync(join(out, 'failure.txt'), await page.locator('body').innerText())
  throw e
} finally {
  await browser.close()
}
