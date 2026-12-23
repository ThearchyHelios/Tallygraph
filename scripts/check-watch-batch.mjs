import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, scene, name] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_WORK_LOGIN
delete process.env.AGENTLAB_WORK_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const errors = []
const page = await browser.newPage({serviceWorkers:'block',viewport:{width:1280,height:900}})
page.setDefaultTimeout(10000)
page.on('pageerror',e=>errors.push(e.message))
await page.route('**/*',r=>r.request().url().startsWith(url+'/') ? r.continue() : r.abort())
const btn = name=>page.getByRole('button',{name,exact:true})
const shot = file=>page.screenshot({path:join(out,file+'.png')})
const panel = page.locator('[data-maintenance]')
const budget = form=>panel.locator('[data-'+form+'] [name=max_seconds]')
try {
  await page.goto(url+'/manage')
  await page.locator('#login-username').fill('editor')
  await page.locator('#login-password').fill(password)
  await btn('登录').click()
  await page.getByRole('link',{name:'批量维护监控',exact:true}).click()
  await panel.locator('summary').first().click()
  await budget('defaults').fill('70')
  await btn('预览组织设置').click()
  await btn('确认保存默认值').click()
  await panel.getByText(/已保存组织默认值/).waitFor()
  const drafts=panel.locator('section label:has(input[type=checkbox])').filter({hasText:/提醒/})
  assert.equal(await drafts.count(),2)
  const selectBoth=async()=>{
    for (const check of await drafts.locator('input').all()) await check.check()
  }
  await selectBoth()
  await panel.locator('[data-batch] input[type=checkbox]').check()
  await btn('预览草稿差异').click()
  const review=panel.locator('[data-review]')
  await review.waitFor()
  assert.equal((await review.innerText()).match(/45 → 70/g)?.length,2)
  await budget('batch').fill('55')
  assert.equal(await review.count(),0)
  await btn('预览草稿差异').click()
  assert.equal((await review.innerText()).match(/45 → 55/g)?.length,2)
  await btn('确认保存草稿').scrollIntoViewIfNeeded()
  await shot('preview')
  await btn('确认保存草稿').click()
  await panel.getByText(/已保存 2 条草稿/).waitFor()
  await page.reload()
  await drafts.first().waitFor()
  assert.equal((await panel.innerText()).match(/诊断秒数 55/g)?.length,2)
  await shot('saved')
  await panel.getByText('我的批量记录',{exact:true}).click()
  await btn('预览撤销').click()
  assert.equal((await review.innerText()).match(/55 → 45/g)?.length,2)
  await btn('确认保存草稿').click()
  await panel.getByText(/已保存 2 条草稿/).waitFor()
  await page.reload()
  await drafts.first().waitFor()
  assert.equal((await panel.innerText()).match(/诊断秒数 45/g)?.length,2)
  await page.setViewportSize({width:390,height:844})
  assert.ok(await panel.evaluate(el=>el.scrollWidth<=el.clientWidth+1))
  await shot('restored')
  assert.deepEqual(errors,[])
  writeFileSync(join(out,'result.json'),JSON.stringify({scene,name,drafts:2,initial:45,defaults:70,changed:55,restored:45}))
} catch (e) {
  console.error((await panel.textContent().catch(()=>''))?.slice(-420))
  await shot('failure')
  throw e
} finally {
  await browser.close()
}
