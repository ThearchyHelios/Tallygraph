import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, cid, input] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const {turn, label, metric} = JSON.parse(input)
const cookies = JSON.parse(process.env.AGENTLAB_READER_COOKIES)
delete process.env.AGENTLAB_READER_COOKIES
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({
  viewport: label === '网点' ? {width: 390, height: 844} : {width: 1280, height: 900},
  serviceWorkers: 'block',
})
const errors = []
page.on('pageerror', error => errors.push(error.message))
page.setDefaultTimeout(15000)
await page.route('**/*', route => route.request().url().startsWith(url + '/') ? route.continue() : route.abort())
try {
  await page.context().addCookies(Object.entries(cookies).map(([name, value]) => ({name, value, url})))
  await page.goto(url + '/chat/' + encodeURIComponent(cid))
  const tools = page.locator('[data-chat-turn-attribution="' + turn + '"]')
  await tools.locator('[data-chat-turn-toolkit-trigger]').click()
  const fixed = tools.locator('[data-chat-attribution-scope-fixed]')
  assert((await fixed.innerText()).includes('1050' + label))
  assert.equal(await tools.locator('[data-chat-attribution-scope-toggle]').count(), 0)
  assert((await tools.innerText()).includes('2026-12-21 → 2026-12-22'))
  await tools.locator('[data-chat-turn-toolkit-menu]').screenshot({path: join(out, 'scope.png')})
  const submitted = page.waitForResponse(r => r.request().method() === 'POST' && r.url().includes('/attribute?'))
  await tools.locator('[data-chat-run-attribution]').click()
  const response = await submitted
  assert.equal(response.status(), 202)
  const payload = response.request().postDataJSON()
  assert.equal(payload.use_turn_scope, true)
  assert.equal(payload.metric_key, 'reported_value')
  assert.equal(payload.base_period, '2026-12-21')
  assert.equal(payload.target_period, '2026-12-22')
  const card = tools.locator('[data-attribution-funnel-card]')
  await card.waitFor({timeout: 40000})
  await tools.locator('[data-chat-attribution-progress]').waitFor({state: 'hidden'})
  await card.screenshot({path: join(out, 'comparison.png')})
  const text = await card.innerText()
  assert(text.toLowerCase().includes(metric.toLowerCase()) && text.includes('仅供观察') && text.includes('1050' + label))
  assert.doesNotMatch(text, /L_A|L_B|daily_reports/)
  await page.reload()
  await card.getByRole('link', {name: '查看检查依据'}).click()
  const overview = page.getByTestId('comparison-overview')
  const delta = await overview.getByTestId('comparison-delta').innerText()
  assert(delta.includes({'工厂': '16.00', '门店': '60.00', '网点': '1.00'}[label]), delta)
  assert.doesNotMatch(await page.locator('body').innerText(), /L_A|L_B|daily_reports/)
  assert.deepEqual(errors, [])
} catch (error) {
  await page.screenshot({path: join(out, 'failure.png')})
  throw error
} finally {
  await browser.close()
}
