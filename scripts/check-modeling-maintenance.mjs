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
  const field = name => page.getByLabel(name, {exact: true})
  const requirement = {
    support: '口径定义为每月客服工单总件数。',
    retail: '口径定义为每月门店营业额相对上月增长的百分比。',
    subscriptions: '口径定义为每月有过活动的不同订阅用户数。',
  }[scene]
  assert(await chosen.isDisabled())
  const compare = button('保存资料并比较修改')
  assert(await compare.isDisabled())
  await field('新版业务规范').fill(requirement)
  const comparing = page.waitForResponse(r => r.url().includes('/reimport-v2'))
  await compare.click()
  const compared = await comparing
  assert.equal(compared.status(), 200)
  const comparedData = await compared.json()
  assert.equal(compared.request().postDataJSON().candidate_key, key)
  const review = page.getByRole('region', {name: '核对规范变化'})
  await review.waitFor()
  assert((await review.innerText()).includes(requirement))
  assert(!(await review.innerText()).includes('B / L / R'))
  assert(!(await page.locator('body').innerText()).includes('另一项草稿'))
  await page.reload()
  await review.waitFor()
  for (const label of ['当前草稿', '新版建议', requirement, '保存到草稿不会切换正在使用的口径']) {
    assert((await review.innerText()).includes(label))
  }
  await field('采纳业务口径说明').check()
  await page.screenshot({path: join(out, 'modeling-review.png')})
  const applying = page.waitForResponse(r => r.url().includes('/v2-diff/apply'))
  await button('将所选修改保存到草稿').click()
  const applied = await applying
  assert.equal(applied.status(), 200, await applied.text())
  const change = applied.request().postDataJSON()
  assert.equal(change.candidate_key, key)
  assert(change.review_ref)
  assert.equal(change.review_ref, comparedData.diff_items[0].review_ref)
  assert.deepEqual(change.reject_fields, [])
  assert.deepEqual(change.accept_fields, ['business_summary'])
  await page.waitForURL('**tab=verify**')
  await button(/试算与发布/).first().click()
  assert.equal(await page.getByLabel('选择业务指标').inputValue(), key)
  assert.equal(await page.getByText('另一项草稿', {exact: true}).count(), 0)
  const publish = button('确认并发布到线上')
  assert(await publish.isDisabled())
  const preview = page.waitForResponse(r => r.url().includes('/impact-preview'))
  await button(/预览发布影响/).click()
  const res = await preview
  assert.equal(res.status(), 200)
  assert.deepEqual(res.request().postDataJSON().selected_candidate_keys, [key])
  const impact = await res.json()
  assert.equal(impact.can_publish, true)
  await page.locator('button:enabled').filter({hasText: '确认并发布到线上'}).waitFor()
  const selected = page.getByRole('checkbox', {name: /业务指标/})
  await selected.uncheck()
  await selected.check()
  assert(await publish.isDisabled())
  const draft = button('生成静默观察监控草稿')
  await button(/全量范围/).first().click()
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
  // Reuse the route state supplied by the ask screen. Opening and cancelling never create records.
  const writes = []
  page.on('request', req => {
    if (req.method() === 'POST' && req.url().includes('/modeling/')) writes.push(req.url())
  })
  const prefill = async () => {
    await page.goto(origin + '/modeling?create=1')
    await page.evaluate(requirement => history.replaceState(
      {...history.state, usr: {requirement}}, '', location.href,
    ), requirement)
    await page.reload()
    assert.equal(await field('业务说明').inputValue(), requirement)
    assert(!(await field('同时保存为业务规范').isChecked()))
    assert(!page.url().includes(encodeURIComponent(requirement)))
  }
  await prefill()
  await button(/^取消$/).click()
  await page.waitForURL(origin + '/modeling')
  await page.reload()
  await button('新建建模空间').first().waitFor()
  assert.equal(await field('业务说明').count(), 0)
  await prefill()
  await page.getByTestId('workspace-name').fill('新的指标工作区')
  await field('同时保存为业务规范').check()
  await page.getByRole('checkbox', {name: /branch_data/}).check()
  assert.deepEqual(writes, [])
  const creating = page.waitForResponse(r => r.url().endsWith('/modeling/workspaces') && r.request().method() === 'POST')
  const loading = page.waitForResponse(r => /\/modeling\/workspaces\/[^/?]+$/.test(r.url()) && r.request().method() === 'GET')
  await button('创建并保存业务规范').click()
  const created = await creating
  assert.equal(created.status(), 201, await created.text())
  const ws = await (await loading).json()
  assert.equal(ws.id, (await created.json()).id)
  assert.equal(ws.description, requirement)
  assert.equal(ws.source_ids.length, 1)
  assert.equal(ws.documents.length, 1)
  assert.equal(ws.documents[0].excerpt, requirement)
  assert.equal(ws.candidates.length, 0)
  assert.equal(writes.length, 1)
  await page.getByRole('heading', {name: '导入业务规范与核对报表'}).waitFor()
  assert(!new URL(page.url()).searchParams.has('create'))
  await page.screenshot({path: join(out, 'modeling-create.png')})
  assert.deepEqual(errors, [])
} catch (error) {
  await page.screenshot({path: join(out, 'modeling-failure.png')})
  throw error
} finally {
  await browser.close()
}
