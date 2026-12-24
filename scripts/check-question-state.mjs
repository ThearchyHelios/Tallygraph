import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, source, payload] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const {label, term, original, switched, action} = JSON.parse(payload)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_WORK_LOGIN
delete process.env.AGENTLAB_WORK_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({viewport: {width: label === "门店" ? 412 : 1360, height: 960}, serviceWorkers: 'block'})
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

  const latest = page.locator('[data-turn]').last()
  async function change(action, code, day, value, message) {
    const received = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/api/chat/turns'))
    if (typeof action === 'string') {
      await composer.fill(action)
      await composer.press('Enter')
    } else {
      await action.click()
    }
    const {turn_id} = await (await received).json()
    await page.locator('[data-chat-turn-attribution="' + turn_id + '"]').waitFor({timeout: 55000})
    const scope = await latest.locator('[data-answer-scope]').innerText()
    assert.ok(scope.includes(code) && scope.includes(day), scope)
    assert.ok((await latest.innerText()).includes(String(value)))
    if (message) assert.ok(scope.includes(message), scope)
    assert.doesNotMatch(scope, /L_A|L_B|reported_value|biz_day/)
  }
  await page.getByLabel('问数模式').selectOption(label === '网点' ? 'deep' : 'fast')
  await change('1050' + label + '12月21日的' + term + '是多少？', '1050', '2026-12-21', original)
  await composer.fill({diagnose: '那为什么变少了？', correct: '我想纠正这个口径', watch: '帮我监控这个结果'}[action])
  await composer.press('Enter')
  if (action === 'diagnose') {
    await page.getByRole('button', {name: '回到原结果核对归因范围'}).click()
    await page.locator('[data-chat-turn-toolkit-menu]').waitFor()
    await shot('action')
    await page.keyboard.press('Escape')
  } else if (action === 'correct') {
    await page.locator('[data-answer-definition]').click()
    const editor = page.locator('[data-maintenance]')
    await editor.waitFor()
    assert.match(await editor.innerText(), /实收金额/)
    await editor.getByText('提出修改建议', {exact: true}).waitFor()
    await shot('action')
    await page.keyboard.press('Escape')
  } else {
    await page.getByTestId('watch-question').nth(1).waitFor()
    const links = await page.getByTestId('watch-question').evaluateAll(nodes => nodes.map(n => n.href))
    assert.equal(links[0], links[1])
    await shot('action')
  }
  await change('那12月22日换成1051' + label + '呢？', '1051', '2026-12-22', switched, '日期、筛选')
  await page.reload()
  const undo = page.getByRole('button', {name: '撤销这次修改'})
  await undo.waitFor()
  assert.equal(await undo.count(), 1)
  await shot('changed')
  await change(undo, '1050', '2026-12-21', original, '已恢复上次条件')
  await shot('restored')
  await page.getByRole('button', {name: '不再沿用条件'}).click()
  await page.getByText('已清空沿用条件', {exact: false}).first().waitFor()
  assert.equal(await undo.count(), 0)
  assert.deepEqual(errors, [])
} catch (error) {
  console.error((await body.innerText()).slice(-900))
  await shot('failure')
  throw error
} finally {
  await browser.close()
}
