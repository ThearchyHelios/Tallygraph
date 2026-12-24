import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, app, payload] = process.argv.slice(2)
const {inline, jump, choice, expected} = JSON.parse(payload)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_WORK_LOGIN
delete process.env.AGENTLAB_WORK_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({viewport: {width: 1360, height: 960}, serviceWorkers: 'block'})
const errors = []
page.setDefaultTimeout(15000)
page.on('pageerror', e => errors.push(e.message))
await page.route('**/*', route => route.request().url().startsWith(url + '/') ? route.continue() : route.abort())
const shot = name => page.screenshot({path: join(out, name + '.png'), animations: 'disabled'})

async function send(button, question) {
  const request = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/api/chat/turns'))
  await button.click()
  const response = await request
  assert.equal(response.status(), 202)
  const body = response.request().postDataJSON()
  assert.equal(body.question, question)
  if (question === choice) {
    assert.ok(!('dashboard_context' in body))
  } else {
    assert.ok(Array.from(body.dashboard_context).length <= 1024)
    assert.match(body.dashboard_context, /12月21日销售额/)
    assert.match(body.dashboard_context, /销售额.*4,321\.5元/)
    assert.ok(!body.dashboard_context.includes(question))
  }
}

async function verifyAnswer(answer) {
  await answer.waitFor({timeout: 45000})
  const text = (await answer.innerText()).replace(/\s/g, '')
  for (const term of [choice, '1050', '2026-12-22', expected]) assert.ok(text.includes(term), text)
  assert.doesNotMatch(text, /销售额|4,321|12月21日|无法确认筛选范围/)
}

try {
  await page.goto(url + '/chat')
  await page.locator('#login-username').fill('reader')
  await page.locator('#login-password').fill(password)
  await page.getByRole('button', {name: '登录', exact: true}).click()
  await page.getByRole('textbox', {name: '向数据提问'}).waitFor()
  await page.goto(url + '/apps/' + encodeURIComponent(app) + '/p/home?params=' +
    encodeURIComponent(JSON.stringify({week: 'W40'})))
  await page.locator('[data-app-page="home"]').waitFor()
  await page.locator('[data-app-ask-toggle]').click()
  const drawer = page.locator('[data-app-ask-drawer]')
  await drawer.getByText('4,321.5元', {exact: true}).waitFor()
  const input = drawer.locator('[data-app-ask-input]')
  await input.fill(inline)
  await send(drawer.locator('[data-app-ask-send]'), inline)
  await verifyAnswer(drawer.locator('[data-app-ask-turn="done"]'))
  await shot('inline')

  await input.fill(jump)
  await send(drawer.locator('[data-app-ask-jump]'), jump)
  const choices = page.getByRole('group', {name: '确认统计条件'})
  await choices.waitFor({timeout: 30000})
  assert.deepEqual(await choices.getByRole('button').allInnerTexts(), [choice, '区域'])
  await shot('choice')
  // Labels starting with 监控 must continue the original question without launching a watch task.
  await send(choices.getByRole('button', {name: choice, exact: true}), choice)
  await page.locator('[data-answer-scope] [data-evidence-assessment="sourced"]').waitFor({timeout: 45000})
  await verifyAnswer(page.locator('[data-turn]').last())
  assert.equal(await choices.count(), 0)
  await shot('answer')
  assert.deepEqual(errors, [])
} catch (error) {
  console.error((await page.locator('body').innerText()).slice(-1000))
  await shot('failure')
  throw error
} finally {
  await browser.close()
}
