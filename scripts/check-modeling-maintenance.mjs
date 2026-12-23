import assert from 'node:assert/strict'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, scene, key] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const origin = 'http://127.0.0.1:' + port
const [direction, unit, amount] = {
  retail: ['down', 'pp', '3'], support: ['up', 'abs', '4'], subscriptions: ['both', 'pct', '8'],
}[scene]
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({serviceWorkers: 'block'})
try {
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  await page.route('**/*', r => r.request().url().startsWith(origin + '/') ? r.continue() : r.abort())
  page.setDefaultTimeout(8000)
  await page.goto(origin + '/ledger/calibers')
  const card = page.getByRole('link', {name: '前往建模维护'})
  await card.click()
  await page.waitForURL('**/modeling?**')
  const url = new URL(page.url())
  assert.equal(url.searchParams.get('tab'), 'maintenance')
  assert.equal(url.searchParams.get('version'), '1')
  const metric = url.searchParams.get('metric')
  assert.ok(metric)
  const chosen = page.getByLabel('对比目标指标')
  await chosen.waitFor()
  assert.equal(await chosen.inputValue(), key)
  await page.reload()
  assert.equal(await chosen.inputValue(), key)
  const button = name => page.getByRole('button', {name})
  await button(/试算与发布/).first().click()
  assert.equal(await page.getByLabel('选择业务指标').inputValue(), key)
  assert.equal(await page.getByText('另一项草稿', {exact: true}).count(), 0)
  const preview = page.waitForResponse(r => r.url().includes('/impact-preview'))
  await button(/预览发布影响/).click()
  const res = await preview
  assert.equal(res.status(), 200)
  assert.deepEqual(res.request().postDataJSON().selected_candidate_keys, [key])
  const draft = button('生成静默观察监控草稿')
  await button(/全量范围/).first().click()
  const field = name => page.getByLabel(name, {exact: true})
  await field('监控方向').selectOption(direction)
  await field('变化单位').selectOption(unit)
  const threshold = page.getByLabel(/^(上升|下降|双向)阈值/)
  for (const invalid of ['', '0', '-2', '不确定']) {
    await threshold.fill(invalid)
    assert(await draft.isDisabled())
  }
  await threshold.fill(amount)
  await field('连续异常期数').fill('1.5')
  assert(await draft.isDisabled())
  await field('连续异常期数').fill('1')
  await field('恢复期数').fill('31')
  assert(await draft.isDisabled())
  await field('恢复期数').fill('3')
  await field('恢复阈值').fill('0.5')
  assert(await draft.isEnabled())
  await draft.scrollIntoViewIfNeeded()
  await page.screenshot({path: join(out, 'modeling-watch.png')})
  const saved = page.waitForResponse(r => r.url().includes('/watch-draft'))
  await draft.click()
  const response = await saved
  assert.equal(response.status(), 201, await response.text())
  const record = await response.json()
  assert.equal(record.watch.metric_key, metric)
  assert.equal(record.auto_activated, false)
  assert.equal(record.notifications_enabled, false)
  await page.getByRole('link', {name: /前往历史回放验证/}).waitFor()
  url.searchParams.set('version', '99999')
  await page.goto(url.href)
  await page.getByText(/无法继续维护该指标/).waitFor()
  assert.equal(await chosen.count(), 0)
  assert.equal(await draft.count(), 0)
  assert.deepEqual(errors, [])
} catch (error) {
  await page.screenshot({path: join(out, 'modeling-failure.png')})
  throw error
} finally {
  await browser.close()
}
