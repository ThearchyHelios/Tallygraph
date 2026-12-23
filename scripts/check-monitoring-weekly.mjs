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
  await page.getByText(/修订复算 · line=\d+/).first().waitFor()
  await page.getByText('该对象在本期没有可用读数').first().waitFor()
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
  assert.equal(new Set(md.match(/（line=\d+）/g)).size, 21)
  assert(!md.includes('None'))
  await pending.click()
  await page.waitForURL(origin + '/monitoring/incidents/' + id)
  const timing = page.getByTestId('incident-timing')
  const limit = '2026-11-29 已出现下降，2026-11-30 记录的事件无法单独解释此前的下降。'
  assert(md.includes(limit))
  assert((await timing.innerText()).includes(limit))
  assert((await timing.innerText()).includes('触发期 2026-11-30'))
  await page.screenshot({path: out + '/onset.png'})
  await page.getByLabel('复核动作', {exact: true}).selectOption('reject')
  await page.getByPlaceholder(/现场已核对原始单据/).fill('班组已核对，停机无法解释前一天的下降')
  await button('提交人工复核意见').click()
  const verdict = page.getByTestId('incident-resolution-state')
  await verdict.getByText('已驳回解释', {exact: true}).waitFor()
  assert.equal(await page.getByTestId('incident-recovery-state').innerText(), '尚未恢复')
  assert((await timing.innerText()).includes(limit))
  await page.goto(origin + '/monitoring')
  await page.getByText(limit, {exact: true}).first().waitFor()
  await page.getByText('解释已驳回，待复核').waitFor()
  const outage = await page.request.post(origin + '/test-only/outage/' + id)
  assert.equal((await outage.json()).pending, '2026-12-01')
  await page.goto(origin + '/monitoring/watches')
  await page.getByRole('button', {name: /修订复算/}).first().click()
  const retry = button('从 2026-12-01 重新补查')
  await retry.waitFor()
  await page.getByText(/最早未完成业务期 2026-12-01/).waitFor()
  await page.screenshot({path: out + '/retry.png', fullPage: true})
  await retry.click()
  await page.getByText('已保留原排期，下次调度将从未完成期开始补查').waitFor()
  await retry.waitFor({state: 'detached'})
  const next = await page.request.post(origin + '/test-only/next-day/' + id)
  assert.equal((await next.json()).id, id)
  await page.reload()
  await page.getByText('最近检查期 2026-12-01').waitFor()
  await page.getByText(/应检明细/).click()
  await page.getByText(/首次观察/).first().waitFor()
  await page.goto(origin + '/monitoring')
  await page.getByText('解释已驳回，待复核').waitFor()
  await page.locator('a[href="/monitoring/incidents/' + id + '"]').first().click()
  await verdict.getByText('已驳回解释', {exact: true}).waitFor()
  assert((await page.getByTestId('incident-four-dimensions').innerText()).includes('累计 2 次'))
  await page.screenshot({path: out + '/continued.png'})
  assert.deepEqual(errors, [])
} finally {
  await browser.close()
}
