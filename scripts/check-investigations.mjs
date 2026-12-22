import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, run] = process.argv.slice(2)
assert(/^\d+$/.test(port) && run)
const base = 'http://127.0.0.1:' + port
const browser = await chromium.launch({ executablePath: resolveChrome(), headless: true })
const errors = []
const log = { browser: browser.version(), run }
const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, serviceWorkers: 'block' })
page.setDefaultTimeout(10000)
page.on('pageerror', e => errors.push(e.name))
await page.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort())
const panel = page.getByRole('region', { name: '调查记录' })
const action = name => panel.getByRole('button', { name, exact: true })
async function send(name, suffix) {
  const done = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(suffix))
  await action(name).focus()
  await page.keyboard.press('Enter')
  const response = await done
  assert(response.ok(), (await response.text()).slice(0, 200))
  return response.json()
}
try {
  await page.goto(base + '/monitoring/checks/' + run)
  await panel.getByLabel('逐步执行').check()
  const item = await send('发起调查', '/investigations')
  const id = item.id
  await send('执行下一步', '/actions')
  await panel.getByText(/来源请求 1 \/ 4/).waitFor()
  await send('暂停调查', '/actions')
  await page.reload()
  await panel.getByText(/已暂停/).waitFor()
  log.paused = await panel.innerText()
  await send('继续调查', '/actions')
  await send('执行下一步', '/actions')
  await panel.locator('li').nth(1).waitFor()
  await panel.scrollIntoViewIfNeeded()
  await panel.screenshot({ path: join(out, 'timeline.png') })
  await send('停止调查', '/actions')
  await panel.getByText('已按要求停止').waitFor()
  const snapshot = await (await page.request.get(base + '/api/monitoring/investigations/' + id)).json()
  assert.equal(snapshot.state, 'cancelled')
  assert.equal(snapshot.usage.source_requests, 1)
  assert.equal(snapshot.steps.length, 2)
  log.stopped = await panel.innerText()
  assert(log.stopped.includes('反证') && log.stopped.includes('支持') && log.stopped.includes('待补'))
  await panel.getByLabel('逐步执行').uncheck()
  const next = await send('新建调查修订', '/investigations')
  assert.equal(next.previous_id, id)
  await panel.getByText(/核查受限|已完成/).first().waitFor()
  log.newRevision = await panel.innerText()
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'browser.json'), JSON.stringify(log, null, 2))
} catch (e) {
  writeFileSync(join(out, 'failure.txt'), await page.locator('body').innerText())
  throw e
} finally {
  await browser.close()
}
