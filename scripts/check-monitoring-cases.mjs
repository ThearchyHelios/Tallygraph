// Launched only by tests/test_monitoring_cases_browser.py with disposable identities.
import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, actor, run] = process.argv.slice(2)
const password = process.env.CASE_TEST_PASSWORD
delete process.env.CASE_TEST_PASSWORD
assert(/^\d+$/.test(port) && run && password)
// Exercise the HTTP intranet path. Chromium treats 127.0.0.1 as a secure
// context even on HTTP, which masks APIs unavailable on a site hostname.
const base = 'http://reviews.test:' + port
const browser = await chromium.launch({
  executablePath: resolveChrome(), headless: true,
  args: ['--host-resolver-rules=MAP reviews.test 127.0.0.1', '--no-proxy-server'],
})
const errors = []
const log = { browser: browser.version(), run }
function request(page, path, method = 'GET', data) {
  return page.evaluate(async ({ path, method, data }) => {
    const response = await fetch(path, {
      method, headers: { 'X-AgentLab-Request': '1', 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    })
    return { status: response.status, body: await response.json() }
  }, { path, method, data })
}
async function open(user) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 990 }, serviceWorkers: 'block' })
  const page = await context.newPage()
  page.setDefaultTimeout(7000)
  page.on('pageerror', e => { errors.push(e.name); console.error(e.message) })
  await page.route('**/*', route => {
    if (route.request().url().startsWith(base + '/')) return route.continue()
    errors.push('outside')
    return route.abort()
  })
  await page.goto(base + '/monitoring')
  await page.locator('#login-username').fill(user)
  await page.locator('#login-password').fill(password)
  await page.locator('[data-login-form] button[type="submit"]').click()
  await page.waitForURL(base + '/monitoring')
  const nav = page.getByRole('navigation', { name: '智能监控子导航' })
  const link = name => nav.getByRole('link', { name, exact: true })
  await link('分析周报').waitFor()
  assert.deepEqual(await nav.getByRole('group', { name: '日常监控' }).getByRole('link').allTextContents(),
    ['待处理', '我的监控', '经营概览'])
  if (user === 'observer') {
    await page.getByRole('heading', { name: '还没有监控' }).waitFor()
    assert.equal(await page.getByRole('button', { name: /加载双行业合成演示/ }).count(), 0)
  }
  await link('我的监控').click()
  await link('归因分析').waitFor()
  assert.equal(await link('归因方案').count(), user === 'observer' ? 0 : 1)
  assert.equal(await link('批量维护').count(), user === 'observer' ? 0 : 1)
  if (user === actor) {
    await link('批量维护').click()
    const target = page.locator('[data-maintenance]').getByRole('link', {name: '待处理', exact: true}).first()
    const watchId = new URL(await target.getAttribute('href'), base).searchParams.get('watch_id')
    assert(watchId)
    const filtered = page.waitForResponse(r => {
      const endpoint = new URL(r.url())
      return endpoint.pathname === '/api/monitoring/incidents' && endpoint.searchParams.get('watch_id') === watchId
    })
    await target.click()
    const incidents = (await (await filtered).json()).items
    assert(incidents.length && incidents.every(i => i.watch_id === watchId && i.needs_followup))
    await page.getByText(incidents[0].watch_name, {exact: true}).first().waitFor()
    await page.getByRole('link', {name: '查看全部监控'}).click()
    await page.waitForURL(base + '/monitoring/incidents')
  } else await link('待处理').click()
  const status = page.getByLabel('事件状态')
  assert.equal(await status.inputValue(), 'needs_followup')
  if (user === actor) {
    await page.locator('tbody a[href^="/monitoring/incidents/"]').first().waitFor()
    await page.screenshot({ path: join(out, 'followup.png') })
  } else {
    await page.getByText('当前筛选条件下没有匹配的异常事件。').waitFor()
    const request = page.waitForResponse(r => {
      const route = new URL(r.url())
      return route.pathname === '/api/monitoring/incidents' && !route.searchParams.has('state')
    })
    await status.selectOption('')
    const history = await request
    assert(history.ok())
    if (user === 'manager') await page.locator('tbody a[href^="/monitoring/incidents/"]').first().waitFor()
    else assert.deepEqual((await history.json()).items, [])
  }
  await link('复核记录').click()
  await page.waitForURL(base + '/monitoring/reviews')
  assert.equal(await page.evaluate(() => window.isSecureContext), false)
  log.intranetLogin = true
  return page
}
const button = (p, name) => p.getByRole('button', { name, exact: true })
async function consultNotes(page, target = '/api/monitoring/cases') {
  const rechecked = page.waitForResponse(r => r.url().endsWith(target))
  const notes = await page.context().newPage()
  await notes.bringToFront()
  const hidden = await page.evaluate(() => document.hidden)
  await notes.close()
  await page.bringToFront()
  // Some headless builds leave all tabs visible. Use the browser's event handler there.
  if (!hidden) await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  log.realTabOcclusion = hidden
  await (await rechecked).finished()
}
try {
  const observer = await open('observer')
  await observer.context().close()
  const page = await open(actor)
  const start = button(page, '新建复核')
  const dialog = page.getByRole('dialog', { name: '现场复核与案例草稿' })
  await start.focus()
  await page.keyboard.press('Enter')
  await dialog.waitFor()
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'hidden' })
  assert(await start.evaluate(el => document.activeElement === el))
  await start.click()
  await dialog.locator('select[name="verdict"]').selectOption('additional')
  await dialog.locator('input[value="mix"]').check()
  await dialog.locator('input[value="availability"]').check()
  await dialog.getByText('参考本机资料（可选）').click()
  await dialog.getByLabel('选择纯文本资料').setInputFiles({
    name: '合成核验规范.txt', mimeType: 'text/plain',
    buffer: Buffer.from('UNSELECTED_RAW_DOCUMENT_LINE\n对象构成变化，比较对象占比与分母。'),
  })
  await dialog.getByLabel(/已核实第 2 行 · 比较对象占比与分母/).check()
  assert(!(await dialog.innerHTML()).includes('UNSELECTED_RAW_DOCUMENT_LINE'))
  for (const [key, text] of Object.entries({
    basis: '现场核对排程变更和对象构成，仍缺对照记录', method: '先核对排程，再比较对象构成',
    conditions: '对象和口径一致', differences: '计划区间长度可能不同', counterexample: '排程变动但指标未变化',
  })) await dialog.locator('textarea[name="' + key + '"]').fill(text)
  const expires = new Date(Date.now() + 10 * 86400000).toISOString().slice(0, 16)
  await dialog.locator('input[name="expires"]').fill(expires)
  await consultNotes(page)
  await dialog.waitFor()
  assert.equal(await dialog.locator('textarea[name="basis"]').inputValue(), '现场核对排程变更和对象构成，仍缺对照记录')
  assert(await dialog.getByLabel(/已核实第 2 行 · 比较对象占比与分母/).isChecked())
  log.draftPreserved = true
  await page.route('**/incidents/*/cases', route => route.fulfill({ status: 503 }), { times: 1 })
  await button(dialog, '保存复核并生成草稿').click()
  await dialog.getByText(/保存失败/).waitFor()
  const response = page.waitForResponse(r => r.url().includes('/incidents/') && r.url().endsWith('/cases'))
  await button(dialog, '保存复核并生成草稿').click()
  const draft = await (await response).json()
  assert.equal(draft.state, 'draft')
  assert.equal(draft.document_ref.metric_impact, 'recheck')
  assert.equal(draft.document_ref.line, 2)
  assert(draft.impact.includes('核查顺序') && !JSON.stringify(draft).includes('UNSELECTED_RAW_DOCUMENT_LINE'))
  log.citationConfirmed = true
  assert.equal(draft.source.run_id, run)
  assert.equal(draft.source.report_revision, 1)
  assert.deepEqual(draft.reason_codes.sort(), ['availability', 'mix'])
  log.draft = { id: draft.case_id, ref: draft.review_ref, revision: draft.revision, reportRevision: draft.source.report_revision }
  await page.reload()
  const card = page.getByRole('article').filter({ hasText: '对象构成变化' })
  await card.getByText('核对依据和适用范围').click()
  assert((await card.innerText()).includes('仍缺对照记录'))
  assert.equal(await card.getByRole('link', { name: /原报告/ }).getAttribute('href'), '/monitoring/checks/' + run)
  await card.screenshot({ path: join(out, 'draft.png') })
  log.retried = log.keyboard = log.persisted = true
  // Close the incident through the ordinary review record before submitting
  // the method. Completion of the work does not retract the field finding.
  await page.locator('a[href="/monitoring/incidents/' + draft.source.incident_id + '"]').first().click()
  // The previous page has a filter with the same value while the new route loads.
  await button(page, '提交人工复核意见').waitFor()
  await page.locator('select').filter({ has: page.locator('option[value="resolve"]') }).selectOption('resolve')
  await page.getByPlaceholder(/现场已核对原始单据与事件记录/).fill('已完成处置，保留复核依据')
  const closed = page.waitForResponse(r => r.url().endsWith('/incidents/' + draft.source.incident_id + '/actions'))
  await button(page, '提交人工复核意见').click()
  const closedResponse = await closed
  assert.equal(closedResponse.request().postDataJSON().action, 'resolve')
  assert.equal((await closedResponse.json()).state, 'closed')
  await page.getByRole('navigation', { name: '智能监控子导航' }).getByRole('link', { name: '复核记录' }).click()
  await card.waitFor()
  assert(await start.isDisabled())
  log.preservedOnClosure = true
  const decide = async (p, action, reason) => {
    await button(p, action).click()
    const decision = p.getByRole('dialog')
    await decision.getByLabel('操作依据').fill(reason)
    await consultNotes(p)
    await decision.waitFor()
    assert.equal(await decision.getByLabel('操作依据').inputValue(), reason)
    const waiting = p.waitForResponse(r => r.url().includes('/cases/') && r.request().method() === 'POST')
    await button(decision, '确认' + action).click()
    const result = await waiting
    assert.equal(result.status(), 200)
    await decision.waitFor({ state: 'hidden' })
    return result.json()
  }
  assert.equal((await decide(page, '提交审核', '已核对适用对象与时效')).state, 'in_review')
  await page.getByText(/待审核 · v2/).waitFor()
  assert.equal(await button(page, '审核发布').count(), 0)
  const manager = await open('manager')
  const published = await decide(manager, '审核发布', '确认来源和反例完整，仅用于同范围核查')
  assert.equal(published.state, 'approved')
  assert.equal(published.revision, 3)
  await manager.getByText(/已发布 · v3/).waitFor()
  await manager.getByText('审核记录').click()
  await manager.getByText(/确认来源和反例完整/).waitFor()
  await manager.getByRole('article').filter({ hasText: '已发布' }).screenshot({ path: join(out, 'approval.png') })
  const next = await request(page, '/api/monitoring/checks?background=false', 'POST', {
    metric_key: draft.source.metric_key, scope: draft.source.scope, ...JSON.parse(process.env.CASE_TEST_INPUT),
  })
  assert.equal(next.status, 200)
  const target = next.body.diagnosis_run_id
  await page.goto(base + '/monitoring/checks/' + target)
  await page.getByRole('link', { name: '查看现场复核与案例' }).click()
  await page.getByText('本次核查可参考的方法').waitFor()
  await page.getByText(/统计期不同，必须重新取得本期证据/).waitFor()
  await page.getByRole('region', { name: '本次核查可参考的方法' }).screenshot({ path: join(out, 'suggestion.png') })
  await button(manager, '修订方法').click()
  await manager.getByRole('dialog').getByLabel('操作依据').fill('未完成的修订意见')
  const feedback = await decide(page, '导致错误方向', '对照期取值不具代表性')
  assert.equal(feedback.state, 'retired')
  await page.reload()
  await page.getByText(/暂无符合当前范围和截止时间的方法/).waitFor()
  assert.equal(await button(page, '导致错误方向').count(), 0)
  await consultNotes(manager)
  await manager.getByText(/已撤回 · v4/).waitFor()
  assert.equal(await manager.locator('#case-decision').count(), 0)
  log.staleRevisionCleared = true
  log.publication = { target, revision: published.revision, harmfulRetired: true, authorCannotApprove: true }
  const people = (await request(manager, '/api/users')).body
  const owner = (people.items ?? people).find(u => u.username === actor)
  assert(owner)
  const revoked = await request(manager, '/api/users/' + owner.id, 'PATCH', { role: 'user' })
  assert.equal(revoked.status, 200)
  await consultNotes(page, '/api/auth/me')
  await page.locator('article').filter({ hasText: '对象构成变化' }).waitFor({ state: 'detached' })
  await page.reload()
  await page.waitForLoadState('networkidle')
  assert.equal(await start.count(), 0)
  assert.equal((await request(page, '/api/monitoring/cases')).status, 403)
  log.revoked = true
  assert.deepEqual(errors, [])
  log.pageErrors = 0
  writeFileSync(join(out, 'review-browser.json'), JSON.stringify(log, null, 2) + '\n')
} finally {
  await browser.close()
}
