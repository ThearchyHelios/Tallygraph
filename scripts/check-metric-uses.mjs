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
const errors = []
const writes = []
const button = (locator, name) => locator.getByRole('button', {name, exact: true})
try {
  for (const username of ['reader', 'editor']) {
    const page = await browser.newPage({serviceWorkers: 'block', viewport: username === 'reader'
      ? {width: 390, height: 844} : {width: 1280, height: 900}})
    page.on('pageerror', e => errors.push(e.message))
    page.setDefaultTimeout(10000)
    await page.route('**/*', r => {
      const req = r.request()
      if (!req.url().startsWith(url + '/')) return r.abort()
      if (req.url().includes('/api/monitoring/') && !['HEAD','GET'].includes(req.method())) writes.push(req.method())
      return r.continue()
    })
    await page.goto(url + '/metrics')
    await page.locator('#login-username').fill(username)
    await page.locator('#login-password').fill(password)
    await button(page, '登录').click()
    const directory = page.locator('[data-definition-directory]')
    await directory.getByRole('button').filter({hasText: '独立指标'}).click()
    await button(directory, '查看说明').click()
    const card = directory.locator('[data-definition-actions]')
    const links = card.getByRole('list', {name: '可查看的关联项'})
    await links.waitFor()
    assert((await card.innerText()).includes(name))
    assert((await card.locator('[data-definition-owner]').innerText()).includes('待补充'))
    assert(await card.evaluate(el => el.scrollWidth <= el.clientWidth + 1))
    await page.screenshot({path: join(out, username + '.png')})
    if (username === 'reader') {
      assert.equal(await links.getByRole('link').count(), 1)
      assert.doesNotMatch(await card.innerText(), /管理复核|归因方案|变化分析/)
      const watch = links.getByRole('link').filter({hasText: name + '个人追踪'})
      const watchId = new URL(await watch.getAttribute('href'), url).searchParams.get('watch')
      assert(watchId)
      const loaded = page.waitForResponse(r => new URL(r.url()).pathname === '/api/monitoring/watches/' + watchId)
      await watch.click()
      const data = await (await loaded).json()
      assert.equal(data.id, watchId)
      assert.equal(data.name, name + '个人追踪')
      await page.locator('button[aria-pressed="true"]').filter({hasText: name + '个人追踪'}).waitFor()
    } else {
      const current = page.url()
      const plan = links.getByRole('link').filter({hasText: name + '变化分析'})
      await plan.click()
      assert.equal(await page.getByTestId('plan-title').inputValue(), name + '变化分析')
      await page.goto(current)
      await card.getByRole('link', {name:'设置归因方案'}).click()
      const entry = page.getByRole('region', {name:'指定指标的归因方案'})
      assert((await entry.innerText()).includes(name))
      assert.equal(new URL(page.url()).searchParams.get('definition'), new URL(current).searchParams.get('ref'))
    }
    await page.close()
  }
  assert.deepEqual(writes, [])
  assert.deepEqual(errors, [])
} catch(e) {
  const page = browser.contexts().at(-1)?.pages()[0]
  if (page) {
    console.error(industry, (await page.locator('body').innerText()).slice(-300))
    await page.screenshot({path:join(out, 'failure.png')})
  }
  throw e
} finally {
  await browser.close()
}
