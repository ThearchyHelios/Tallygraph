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
const live = process.env.AGENTLAB_WATCH_LIVE_MODEL
const page = await browser.newPage({serviceWorkers:'block',viewport:scene === 'subscriptions'
  ? {width:390,height:844} : {width:1280,height:900}})
page.setDefaultTimeout(12000)
page.on('pageerror',e=>errors.push(e.message))
await page.route('**/*',r=>r.request().url().startsWith(url+'/') ? r.continue() : r.abort())
const btn = n=>page.getByRole('button',{name:n,exact:true})
const shot = file=>page.screenshot({path:join(out,file+'.png')})
const composer=page.getByRole('textbox',{name:'向数据提问'})
const steps=[]
const calls=[]
page.on('request',req=>{
  if(req.method()!=='POST')return
  const path=new URL(req.url()).pathname
  if(path==='/api/chat/turns'||path==='/api/monitoring/watches'||path==='/api/monitoring/plans'||path==='/api/modeling/workspaces'||
      path.endsWith('/requests')&&req.postDataJSON().action==='submit') calls.push(path)
})
async function open(kind,text,options={}){
  await page.goto(url+'/chat')
  await composer.fill(text)
  await composer.press('Enter')
  const task=page.locator('[data-chat-task="'+kind+'"]')
  await task.waitFor()
  if(!options.direct){
    assert(await btn('继续核对').isDisabled())
    const candidates=task.locator('[data-target-kind]')
    await candidates.first().waitFor()
    assert.equal(await candidates.count(),2)
    if(!steps.length){
      await shot('choose')
      await btn('返回输入框').click()
      assert.equal(await composer.inputValue(),text)
      await composer.press('Enter')
      await task.waitFor()
    }
    await task.locator('[data-target-kind="metric"]').click()
    if(kind==='adjust'){
      const choices=task.getByRole('radio')
      await choices.first().waitFor()
      assert.equal(await choices.count(),2)
      assert(await btn('继续核对').isDisabled())
      await task.getByText(name+'周会',{exact:false}).click()
    }
  }
  await btn('继续核对').click()
  await task.waitFor({state:'hidden'})
  assert(!page.url().includes(encodeURIComponent(text)))
  steps.push(kind)
}
try{
  await page.goto(url+'/chat')
  await page.locator('#login-username').fill('reader')
  await page.locator('#login-password').fill(password)
  await btn('登录').click()
  await composer.waitFor()
  assert.equal(await page.getByLabel('问数模式').inputValue(),'auto')
  const compound='最近'+({retail:'退款',support:'重复工单',subscriptions:'续订'}[scene])+'越来越多，觉得'+name+'的口径不合理，帮我看看怎么调整，顺便确认以前的提醒会不会受影响'
  await composer.fill(compound)
  await composer.press('Enter')
  await page.locator('[data-task-plan]').waitFor()
  if(live){
    const planResponse=page.waitForResponse(r=>r.url().endsWith('/task-suggestions'),{timeout:110000})
    await btn('请助手梳理需求').click()
    const proposal=await (await planResponse).json()
    assert.equal(proposal.audit?.model_name,live)
    assert.deepEqual(proposal.steps.map(step=>step.kind),['inspect','maintain'])
    assert(proposal.steps.every(step=>compound.includes(step.quote)))
    await shot('suggestions')
    await page.locator('[data-proposed="inspect"]').click()
  } else await btn('核对使用影响').click()
  await page.locator('[data-target-kind="metric"]').click()
  const usage=page.locator('[data-task-impact]')
  await usage.waitFor()
  assert.match(await usage.innerText(),/完整影响范围/)
  assert.equal(await usage.getByRole('link').count(),2)
  await shot('scope-check')
  await btn('用这份口径继续核对修改').click()
  await btn('继续核对').click()
  assert.equal(await page.locator('[data-assistant] textarea').inputValue(),compound)
  assert(!page.url().includes(encodeURIComponent(compound)))
  const team={retail:'门店财务组',support:'客服运营组',subscriptions:'会员运营组'}[scene]
  const msg='请把'+name+'口径的业务负责人改为'+team
  await open('maintain',msg)
  const assistant=page.locator('[data-assistant]')
  assert.equal(await assistant.locator('textarea').inputValue(),msg)
  if(live){
    const reply=page.waitForResponse(r=>r.url().endsWith('/maintenance')&&r.request().postDataJSON().action==='suggest',{timeout:45000})
    await btn('生成修改建议').click()
    const response=await reply
    assert(response.ok())
    const data=await response.json()
    assert.equal(data.audit.is_real_llm,true)
    assert.equal(data.audit.model_name,live)
    assert.equal(data.changes.owner,team)
    await page.locator('[data-suggestions]').waitFor()
  }
  await shot('owner')
  for(const [kind,op] of [['disable','停用'],['delete','删除']]){
    const text='申请'+op+name+'指标，改用核对后的新口径'
    await open(kind,text)
    const panel=page.locator('[data-new-request]')
    assert.equal(await panel.locator('textarea').inputValue(),text)
    assert.equal(await panel.getByRole('radio').nth(kind==='delete'?1:0).isChecked(),true)
    await shot(kind)
  }
  await open('restore','申请恢复'+name+'指标',{direct:true})
  await page.locator('[data-definition-requests]').getByText(/当前没有可恢复的停用记录/).waitFor()
  await open('newMetric','帮我创建一个指标，计算每月'+name,{direct:true})
  assert.equal(await page.getByLabel('业务说明',{exact:true}).inputValue(),'帮我创建一个指标，计算每月'+name)
  await shot('modeling')
  const track='每天九点监控'+name+'，下降两成提醒我'
  await open('watch',track)
  assert.equal(await page.getByLabel('业务监控需求').inputValue(),track)
  await shot('watch')
  const adjust='把'+name+'监控的检查时间改为每天九点半'
  await open('adjust',adjust)
  assert.equal(await page.locator('#adjust-prompt').inputValue(),adjust)
  await shot('adjust')
  const plan='请创建'+name+'归因方案，按地区拆分'
  await page.goto(url+'/chat')
  await composer.fill(plan)
  await composer.press('Enter')
  await page.locator('[data-chat-task="plan"]').waitFor()
  assert(await btn('继续核对').isDisabled())
  await btn('选择其他操作').click()
  assert.equal(await btn('编制归因方案').count(),0)
  await btn('返回输入框').click()
  await page.context().clearCookies()
  await page.goto(url+'/chat')
  await page.locator('#login-username').fill('editor')
  await page.locator('#login-password').fill(password)
  await btn('登录').click()
  await composer.waitFor()
  await open('plan',plan)
  await page.getByLabel('指定指标的归因方案').waitFor()
  assert.equal(await page.getByTestId('plan-prompt').inputValue(),plan)
  assert.equal(await page.getByTestId('plan-metric').inputValue(),'eligible_total')
  await shot('plan')
  await page.goto(url+'/chat')
  await composer.fill('把'+name+'的负责人换成'+team)
  await btn('办业务').click()
  await btn('修改口径').click()
  await page.locator('[data-target-kind="metric"]').waitFor()
  await btn('返回输入框').click()
  assert.deepEqual(calls,[])
  assert.deepEqual(errors,[])
  writeFileSync(join(out,'result.json'),JSON.stringify({scene,steps,model:live||null,unexpectedWrites:calls}))
}catch(e){
  await shot('failure')
  console.error(scene,steps,(await page.locator('body').innerText()).slice(-360))
  throw e
}finally{await browser.close()}
