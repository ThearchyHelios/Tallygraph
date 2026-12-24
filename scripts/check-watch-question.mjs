import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, source, payload] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const {question, label, value, grouped} = JSON.parse(payload)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_WORK_LOGIN
delete process.env.AGENTLAB_WORK_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({viewport: {width: 1360, height: 960}, serviceWorkers: 'block'})
const errors = []
page.setDefaultTimeout(12000)
page.on('pageerror', e => errors.push(e.message))
await page.route('**/*', route => route.request().url().startsWith(url + '/') ? route.continue() : route.abort())
const shot = file => page.screenshot({path: join(out, file + '.png'), animations: 'disabled'})
const body = page.locator('body')
try {
  await page.goto(url + '/chat')
  await page.locator('#login-username').fill('reader')
  await page.locator('#login-password').fill(password)
  await page.getByRole('button', {name: '登录', exact: true}).click()
  const composer = page.getByRole('textbox', {name: '向数据提问'})
  await composer.waitFor()
  await page.locator('[data-scope-chip="' + source + '"]').click()
  await composer.fill(question)
  await composer.press('Enter')
  const turn = page.locator('[data-turn]').last()
  const start = page.getByTestId('watch-question')
  await start.waitFor({timeout: 50000})
  const answer = await turn.innerText()
  assert.ok(answer.includes('1050') && answer.includes(String(value)) && answer.includes('2026-12-22'), answer)
  await shot('answer')
  await start.click()
  const objects = page.getByTestId('question-objects')
  await objects.waitFor()
  const summary = await objects.innerText()
  assert.ok(summary.includes('1050') && summary.includes('2026-12-22') && summary.includes(label), summary)
  assert.doesNotMatch(summary, /L_A|L_B|biz_day|location|reported_value/)
  assert.ok(await page.getByLabel('监控指标', {exact: true}).isDisabled())
  const preview = page.getByTestId('preview-watch-draft-btn')
  if (grouped) {
    assert.ok(await preview.isDisabled())
    await objects.getByLabel('1050' + label).check()
    await objects.getByLabel('1051' + label).check()
  }
  await shot('selection')
  await preview.click()
  const review = page.getByTestId('watch-draft-preview-card')
  await review.waitFor()
  assert.match(await review.innerText(), /配置校验通过/)
  assert.ok((await review.innerText()).replace(/\s/g, '').includes('单次预计检查：' + (grouped ? 2 : 1) + '项'))
  await review.scrollIntoViewIfNeeded()
  await shot('preview')
  const response = page.waitForResponse(r => r.request().method() === 'POST' && /\/watches\/[^/]+\/versions$/.test(r.url()))
  await page.getByRole('button', {name: '保存新版本并准备回放'}).click()
  const saved = await response
  assert.equal(saved.status(), 201)
  const id = (await saved.json()).watch_id
  await page.waitForURL(u => u.searchParams.get('watch') === id)
  await page.getByText('请选择左侧监控任务', {exact: false}).waitFor({state: 'hidden'})
  await page.getByText('持续跟踪', {exact: false}).first().waitFor()
  const detail = page.getByTestId('watch-summary')
  if (grouped) await detail.getByText('已确认的跟踪名单', {exact: false}).click()
  const visible = await detail.innerText()
  assert.ok(visible.includes('1050') && visible.includes(label) && (!grouped || visible.includes('1051')), visible)
  assert.doesNotMatch(visible, /全部已授权对象|L_A|L_B|biz_day|reported_value/)
  await shot('saved')
  await page.goBack()
  await start.click()
  await objects.getByRole('button', {name: /持续跟踪.*草稿/}).click()
  await page.waitForURL(u => u.searchParams.get('watch') === id)
  await detail.waitFor()
  assert.equal(await objects.count(), 0)
  assert.deepEqual(errors, [])
} catch (e) {
  console.error((await body.innerText()).slice(-1100))
  await shot('failure')
  throw e
} finally {
  await browser.close()
}
