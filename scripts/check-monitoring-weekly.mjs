// Use the isolated application and synthetic history created by test_monitoring_weekly_browser.py.
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'

const [port, out, id] = process.argv.slice(2)
assert(/^\d+$/.test(port))
const origin = 'http://127.0.0.1:' + port
const browser = await chromium.launch({
  executablePath: process.env.CHROME_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  headless: true,
})
try {
  const page = await browser.newPage({acceptDownloads: true})
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  await page.route('**/*', r => r.request().url().startsWith(origin + '/') ? r.continue() : r.abort())
  page.setDefaultTimeout(10000)
  const button = name => page.getByRole('button', {name, exact: true})
  await page.goto(origin + '/monitoring/reports')
  await page.getByText('本周期异常事件共 201 条', {exact: false}).waitFor()
  for (let i = 0; i < 10; i++) await button('本周期异常事件下一页').click()
  assert(await button('本周期异常事件下一页').isDisabled())
  await page.getByText(/显示 201–201/).waitFor()
  await button('数据质量问题下一页').click()
  await page.getByText(/数据质量问题共 21 条 · 显示 21–21/).waitFor()
  const pending = page.getByRole('link', {name: /尚未恢复/})
  assert.equal(await pending.getAttribute('href'), '/monitoring/incidents/' + id)
  await page.screenshot({path: out + '/weekly.png', fullPage: true})
  const saved = page.waitForEvent('download')
  await button('导出 Markdown').click()
  const file = out + '/weekly.md'
  await (await saved).saveAs(file)
  const md = await readFile(file, 'utf8')
  for (const text of ['**本周期异常事件**：201', '**待闭环/未复核**：1', '**数据质量问题**：21', id]) {
    assert(md.includes(text), text)
  }
  await pending.click()
  await page.waitForURL(origin + '/monitoring/incidents/' + id)
  await page.getByText('驳回错误解释', {exact: true}).waitFor({state: 'attached'})
  assert.deepEqual(errors, [])
} finally {
  await browser.close()
}
