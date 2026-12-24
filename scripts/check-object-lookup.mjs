import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, source] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_WORK_LOGIN
delete process.env.AGENTLAB_WORK_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({viewport: {width: 1360, height: 960}, serviceWorkers: 'block'})
const errors = []
page.setDefaultTimeout(12000)
page.on('pageerror', e => errors.push(e.message))
await page.route('**/*', route => route.request().url().startsWith(url + '/') ? route.continue() : route.abort())
const composer = page.getByRole('textbox', {name: '向数据提问'})
const shot = file => page.screenshot({path: join(out, file + '.png'), animations: 'disabled'})
const choices = page.getByRole('group', {name: '确认统计条件'})
const turns = page.locator('[data-turn]')

async function ask(question, choice = false) {
  const next = turns.nth(await turns.count())
  const sent = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/api/chat/turns'))
  if (choice) await choices.getByRole('button', {name: question, exact: true}).click()
  else {
    await composer.fill(question)
    await composer.press('Enter')
  }
  const result = await sent
  assert.equal(result.status(), 202)
  const body = result.request().postDataJSON()
  assert.equal(body.question, question)
  assert.deepEqual(body.datasource_ids, [source])
  await next.waitFor()
  return next
}

async function answer(question, dimension, value, file, choice = false) {
  const turn = await ask(question, choice)
  const scope = turn.locator('[data-answer-scope]')
  await scope.waitFor({timeout: 50000})
  await scope.locator('[data-evidence-assessment="sourced"]').waitFor()
  const applied = await scope.innerText()
  assert.ok(applied.includes(dimension) && applied.includes('1050'), applied)
  assert.ok(!applied.includes(dimension === '工厂' ? '产线' : '工厂'), applied)
  const text = (await turn.innerText()).replace(/\s/g, '')
  assert.ok(text.includes(value + '%') && text.includes('1050') && text.includes('2026-12-22'), text)
  assert.doesNotMatch(text, /无法确认筛选范围|plant_code|line_code/)
  assert.equal(await choices.count(), 0)
  await scope.scrollIntoViewIfNeeded()
  await shot(file)
}

try {
  await page.goto(url + '/chat')
  await page.locator('#login-username').fill('reader')
  await page.locator('#login-password').fill(password)
  await page.getByRole('button', {name: '登录', exact: true}).click()
  await composer.waitFor()
  assert.equal(await page.getByLabel('问数模式').inputValue(), 'auto')
  await page.locator('[data-scope-chip="' + source + '"]').click()
  const first = await ask('1050 12月22的teep是多少？')
  await choices.waitFor()
  assert.deepEqual(await choices.getByRole('button').allInnerTexts(), ['工厂', '产线'])
  assert.equal(await first.locator('[data-answer-scope]').count(), 0)
  await shot('choice')
  await answer('工厂', '工厂', 76, 'plant', true)
  await answer('1050产线 12月22的teep是多少？', '产线', 97, 'line')
  await answer('1050工厂 12月22的teep是多少？', '工厂', 76, 'direct')
  assert.equal(await turns.count(), 4)
  assert.deepEqual(errors, [])
} catch (e) {
  console.error((await page.locator('body').innerText()).slice(-1050))
  await shot('failure')
  throw e
} finally {
  await browser.close()
}
