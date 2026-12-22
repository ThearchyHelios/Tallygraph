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
const base = 'http://127.0.0.1:' + port
const headers = { 'X-AgentLab-Request': '1' }
const browser = await chromium.launch({ executablePath: resolveChrome(), headless: true })
const errors = []
const log = { browser: browser.version(), run }
async function open(user) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 990 }, serviceWorkers: 'block' })
  page.setDefaultTimeout(7000)
  page.on('pageerror', e => errors.push(e.name))
  await page.route('**/*', route => {
    if (route.request().url().startsWith(base + '/')) return route.continue()
    errors.push('outside')
    return route.abort()
  })
  const login = await page.request.post(base + '/api/auth/login', { headers, data: { username: user, password } })
  assert.equal(login.status(), 200)
  await page.goto(base + '/monitoring/reviews')
  return page
}
const button = (p, name) => p.getByRole('button', { name, exact: true })
try {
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
  for (const [key, text] of Object.entries({
    basis: '现场核对排程变更和对象构成，仍缺对照记录', method: '先核对排程，再比较对象构成',
    conditions: '对象和口径一致', differences: '计划区间长度可能不同', counterexample: '排程变动但指标未变化',
  })) await dialog.locator('textarea[name="' + key + '"]').fill(text)
  const expires = new Date(Date.now() + 10 * 86400000).toISOString().slice(0, 16)
  await dialog.locator('input[name="expires"]').fill(expires)
  await page.route('**/incidents/*/cases', route => route.fulfill({ status: 503 }), { times: 1 })
  await button(dialog, '保存复核并生成草稿').click()
  await dialog.getByText(/保存失败/).waitFor()
  const response = page.waitForResponse(r => r.url().includes('/incidents/') && r.url().endsWith('/cases'))
  await button(dialog, '保存复核并生成草稿').click()
  const draft = await (await response).json()
  assert.equal(draft.state, 'draft')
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
  const manager = await open('manager')
  const people = await (await manager.request.get(base + '/api/users')).json()
  const owner = (people.items ?? people).find(u => u.username === actor)
  assert(owner)
  const revoked = await manager.request.patch(base + '/api/users/' + owner.id, { headers, data: { role: 'user' } })
  assert.equal(revoked.status(), 200)
  await button(page, '刷新案例').click()
  await card.waitFor({ state: 'detached' })
  await page.reload()
  await page.waitForLoadState('networkidle')
  assert.equal(await start.count(), 0)
  assert.equal((await page.request.get(base + '/api/monitoring/cases')).status(), 403)
  log.revoked = true
  assert.deepEqual(errors, [])
  log.pageErrors = 0
  writeFileSync(join(out, 'review-browser.json'), JSON.stringify(log, null, 2) + '\n')
} finally {
  await browser.close()
}
