import assert from 'node:assert/strict'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, industry, name] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_DIRECTORY_LOGIN
delete process.env.AGENTLAB_DIRECTORY_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const page = await browser.newPage({serviceWorkers: 'block', viewport: industry === 'support'
  ? {width: 390, height: 844} : {width: 1280, height: 900}})
const errors = [], actions = []
const button = name => page.getByRole('button', {name, exact: true})
try {
  page.on('pageerror', e => errors.push(e.message))
  page.setDefaultTimeout(12000)
  await page.route('**/*', r => {
    const req = r.request()
    if (!req.url().startsWith(url + '/')) return r.abort()
    if (req.url().endsWith('/definitions/maintenance')) actions.push(req.postDataJSON().action)
    return r.continue()
  })
  await page.goto(url + '/metrics')
  await page.locator('#login-username').fill('editor')
  await page.locator('#login-password').fill(password)
  await button('登录').click()
  const directory = page.locator('[data-definition-directory]')
  await directory.getByRole('button').filter({hasText: '独立指标'}).click()
  await button('查看说明').click()
  await button('维护口径').click()
  const view = directory.locator('[data-maintenance]')
  await view.getByLabel('统计范围', {exact:true}).selectOption('all')
  await button('添加核对期间').click()
  for (const [i, n] of (industry === 'subscriptions' ? [2, 1] : [853, 71]).entries()) {
    const row = view.locator('[data-ledger-row]').nth(i)
    await row.getByLabel('核对开始日期').fill('2026-12-2' + i)
    await row.getByLabel('核对结束日期').fill('2026-12-2' + i)
    await row.getByLabel('台账核对值').fill(String(n))
  }
  await view.getByLabel('修改、退回或撤销原因').fill('核对' + name + '调整前后，过去哪些提醒会变化')
  await button('试算并预览').click()
  await button('试算提醒 · 有效记录提醒').click()
  const proof = view.locator('[data-watch-effect]')
  const result = await proof.innerText()
  assert.match(result, /可比较 1 次，无法判断 1 次/)
  assert.match(result, /新增触发 1 次 · 2026-12-21/)
  assert.match(result, /不再触发 0 次/)
  assert.match(result, /不发送通知/)
  assert(await proof.evaluate(el => el.scrollWidth <= el.clientWidth + 1))
  await proof.scrollIntoViewIfNeeded()
  await page.screenshot({path: join(out, 'trial.png')})
  await button('返回编辑').click()
  assert.equal(await view.getByLabel('台账核对值').count(), 2)
  assert.deepEqual(actions.filter(a => a !== 'state'), ['preview', 'preview'])
  assert.deepEqual(errors, [])
} catch (e) {
  await page.screenshot({path: join(out, 'failure.png')})
  throw e
} finally {
  await browser.close()
}
