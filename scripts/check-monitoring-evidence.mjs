import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, original, legacy] = process.argv.slice(2)
assert(/^\d+$/.test(port) && original && legacy)
const base = 'http://127.0.0.1:' + port
const browser = await chromium.launch({ executablePath: resolveChrome(), headless: true })
const errors = []
const page = await browser.newPage({ viewport: { width: 1360, height: 940 }, serviceWorkers: 'block' })
page.setDefaultTimeout(10000)
page.on('pageerror', e => errors.push(e.message))
await page.route('**/*', route => route.request().url().startsWith(base + '/') ? route.continue() : route.abort())
const byTest = id => page.getByTestId(id)
const open = run => page.goto(base + '/monitoring/checks/' + run)
const button = name => page.getByRole('button', { name, exact: true })
try {
  await open(legacy)
  await page.getByText(/历史报告未逐条核验/).waitFor()
  assert.equal(await byTest('claim-toggle').count(), 0)
  assert.equal(await byTest('create-watch-from-check-btn').count(), 0)
  assert(!(await page.locator('body').innerText()).includes('62.22'))
  const get = page.waitForResponse(r => r.url().endsWith('/api/monitoring/checks/' + original))
  await open(original)
  const projection = await (await get).json()
  const summary = byTest('monitoring-summary')
  await summary.waitFor()
  assert.equal(await summary.getAttribute('data-run-id'), original)
  const rows = byTest('claim-toggle')
  assert.deepEqual(await rows.allTextContents(), projection.verified_claims.map(c => c.text))
  const night = rows.filter({ hasText: /NIGHT.*-8.89/ })
  await night.press('Enter')
  const trace = byTest('claim-evidence')
  await trace.getByText(/独立复算/).waitFor()
  assert.match(await trace.innerText(), /2026-11-23.*2026-11-30/)
  await trace.locator('summary').first().press('Space')
  assert.match(await trace.innerText(), /检查记录.*修订 1/)
  await trace.screenshot({ path: join(out, 'evidence.png') })
  await night.press('Space')
  await trace.waitFor({ state: 'detached' })
  assert.equal(await page.getByRole('link', { name: '查看现场复核与案例' }).count(), 0)
  await page.getByRole('button', { name: /证据抽屉/ }).click()
  const post = page.waitForResponse(r => r.url().endsWith('/checks/' + original + '/reevaluate'))
  await button('按原冻结规则重评（保留原件）').click()
  const revised = await post
  assert(revised.ok(), String(revised.status()))
  const newRun = (await revised.json()).diagnosis_run_id
  assert.notEqual(original, newRun)
  await page.waitForURL(base + '/monitoring/checks/' + newRun)
  await button('对照原检查').press('Enter')
  const comparison = byTest('revision-comparison')
  await comparison.waitFor()
  assert.equal((await comparison.innerText()).match(/62\.22/g)?.length, 2)
  await comparison.screenshot({ path: join(out, 'compare.png') })
  const revoke = await page.request.post(base + '/test-only/revoke')
  assert(revoke.ok())
  await rows.first().press('Enter')
  await button('重试').waitFor()
  assert.equal(await summary.count(), 0)
  assert.equal(await comparison.count(), 0)
  assert(!(await page.locator('body').innerText()).includes('62.22'))
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'display.json'), JSON.stringify({
    run: original, revision: projection.report_revision, summary_markdown: projection.summary_markdown,
    comparison: newRun, revoked: true, browser: browser.version(),
  }))
} catch (error) {
  writeFileSync(join(out, 'failure.txt'), await page.locator('body').innerText())
  throw error
} finally {
  await browser.close()
}
