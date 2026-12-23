import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, industry, input] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const {source, primary, name, other} = JSON.parse(input)
const password = process.env.AGENTLAB_WORK_LOGIN
delete process.env.AGENTLAB_WORK_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless:true})
const page = await browser.newPage({viewport:industry==='subscriptions' ? {width:390,height:844} : {width:1280,height:900},serviceWorkers:'block'})
const errors = []
page.setDefaultTimeout(14000)
page.on('pageerror', e => errors.push(e.message))
await page.route('**/*', r => r.request().url().startsWith(url+'/') ? r.continue() : r.abort())
const mode = page.getByLabel('问数模式')
const composer = page.getByRole('textbox',{name:'向数据提问'})
const shot = name => page.screenshot({path:join(out, name+'.png')})
async function ask(depth, text, amount) {
  await mode.selectOption(depth)
  await composer.fill(text)
  const response = page.waitForResponse(r=>r.request().method()==='POST' && r.url().endsWith('/api/chat/turns'))
  await composer.press('Enter')
  const sent = await response
  assert.equal(sent.status(),202)
  assert.equal(sent.request().postDataJSON().auto_route,false)
  const {turn_id} = await sent.json()
  const tools = page.locator('[data-chat-turn-attribution="'+turn_id+'"]')
  await tools.waitFor({timeout:60000})
  const {turn} = await (await page.request.get(url+'/api/chat/turns/'+turn_id)).json()
  const lines = turn.answer.split('\n')
  const revenue = industry === 'subscriptions'
  assert(lines.some(line=>line.includes(name) && line.includes(revenue ? '1 人' : amount+' ')))
  assert(lines.some(line=>line.includes(other) && line.includes(revenue ? amount+' 元' : '1 人')))
  await shot(depth)
  return tools
}
try {
  await page.goto(url+'/chat')
  await page.locator('#login-username').fill('reader')
  await page.locator('#login-password').fill(password)
  await page.getByRole('button',{name:'登录',exact:true}).click()
  assert.equal(await mode.inputValue(),'auto')
  await page.locator('[data-scope-chip="'+source+'"]').click()
  await ask('deep','2026年12月20日'+primary+'和'+other+'分别是多少？',53)
  const tools = await ask('fast','那2026年12月21日呢？',71)
  const choose = tools.getByLabel('选择归因口径指标')
  const run = tools.locator('[data-chat-run-attribution]')
  assert.equal(await choose.inputValue(),'')
  assert.equal(await choose.locator('option').count(),3)
  assert(await run.isDisabled())
  await choose.selectOption('other_total')
  assert.equal((await choose.locator('option:checked').innerText()).trim(), other)
  assert(await choose.evaluate(el => el.getBoundingClientRect().right <= innerWidth))
  assert(await tools.evaluate(el => el.scrollWidth <= el.clientWidth + 1))
  assert((await tools.innerText()).includes('2026-12-20 → 2026-12-21'))
  await tools.scrollIntoViewIfNeeded()
  await tools.screenshot({path:join(out, 'choose.png'), animations:'disabled'})
  const start = page.waitForResponse(r=>r.request().method()==='POST' && r.url().includes('/attribute?'))
  await run.click()
  const response = await start
  assert(response.ok())
  assert.equal(response.request().postDataJSON().metric_key,'other_total')
  const card = tools.locator('[data-attribution-funnel-card]')
  await card.waitFor()
  assert((await card.innerText()).includes(other))
  await tools.locator('[data-chat-attribution-progress]').waitFor({state:'hidden'})
  await card.scrollIntoViewIfNeeded()
  await card.screenshot({path:join(out, 'diagnosis.png'), animations:'disabled'})
  const comparison = await card.innerText()
  assert(comparison.includes('仅供观察') && comparison.includes('2026-12-20') && comparison.includes('2026-12-21'))
  assert(!/常规波动|强制下钻|已绑定可验证证据|因子拆解/.test(comparison))
  await page.reload()
  await card.locator('[data-attribution-open-run]').waitFor()
  assert.match(await card.innerText(),/仅供观察/)
  const link = card.getByRole('link',{name:'查看检查依据'})
  const key = (await link.getAttribute('href')).split('/').at(-1)
  await link.click()
  await page.locator('[data-run-id="'+key+'"]').first().waitFor()
  const overview = page.getByTestId('comparison-overview')
  const delta = await overview.getByTestId('comparison-delta').innerText()
  assert.equal(delta.trim(),industry==='subscriptions' ? '上升 18.00 元' : '持平')
  const details = overview.locator('details')
  assert.equal(await details.getAttribute('open'),null)
  assert(!(await page.getByTestId('check-sheet-card').innerText()).includes('observation_only'))
  await shot('detail')
  await details.locator('summary').click()
  assert((await details.innerText()).includes(key))
  assert.deepEqual(errors,[])
} catch(e) {
  console.error(industry,(await page.locator('body').innerText()).slice(-380))
  await shot('failure')
  throw e
} finally {
  await browser.close()
}
