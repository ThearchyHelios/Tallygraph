import {pathToFileURL} from 'node:url'
import {writeFileSync} from 'node:fs'
import assert from 'node:assert/strict'
// Run through backend/tests/test_monitoring_scenario_browser.py on the disposable loopback fixture.
const {chromium}=await import(pathToFileURL(process.cwd()+'/frontend/node_modules/playwright-core/index.mjs'))
const [port,dir,scene]=process.argv.slice(2)
const mfg=scene.startsWith('mfg'),pack=mfg?'mfg_teep_pack':'logistics_sla_renamed_pack'
const url='http://127.0.0.1:'+port
assert(/^\d+$/.test(port))
assert(/^[a-f0-9]{32}$/.test(process.env.SCENARIO_FIXTURE ?? ''))
const fixture=url+'/test-only/'+process.env.SCENARIO_FIXTURE
const guard=await fetch(fixture,{redirect:'error'})
assert.deepEqual(await guard.json(),{fixture:'monitoring-scenarios',scene})
// Chrome exposes more APIs on http://127.0.0.1 than on an HTTP intranet host.
const site='http://scenarios.test:'+port
const browser=await chromium.launch({args:['--host-resolver-rules=MAP scenarios.test 127.0.0.1','--no-proxy-server'],executablePath:process.env.CHROME_BIN||'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',headless:true})
const p=await browser.newPage({viewport:{width:1500,height:1100},acceptDownloads:true})
p.setDefaultTimeout(13000)
await p.route('**/*',r=>r.request().url().startsWith(url+'/')?r.continue():r.abort())
const errors=[]
p.on('pageerror',e=>errors.push(e.message))
const btn=name=>p.getByRole('button',{name,exact:typeof name==="string"}).first(),field=s=>p.getByPlaceholder(s),tab=name=>p.getByRole('navigation',{name:"业务建模工作流步骤"}).getByRole("button",{name}).click()
const pause=()=>p.waitForTimeout(340)
const shot=async key=>{
  await p.screenshot({path:dir+'/'+key+'.png'})
  writeFileSync(dir+'/'+key+'.txt',await p.locator('body').innerText())
}
async function act(verb,end,action,allowFailure=false){
 const r=p.waitForResponse(res=>(res.url().includes('/api/')&&res.url().endsWith(end)&&res.request().method()===verb)||
    (verb==='PATCH'&&res.url().endsWith('/datasources/upload')&&!res.ok()),{timeout:120000})
 await action()
 const res=await r
 const data=await res.json()
 console.log(res.request().method(),new URL(res.url()).pathname,res.status(),data.can_publish??'',data.open_question_count??'',data.snapshot_version??'')
 if(!res.ok()&&!allowFailure)throw Error(JSON.stringify(data).slice(0,250))
 // Saving a scenario triggers a separate read. Its visible revision is checked by the caller.
 if (!['/scenarios/control','/scenarios','/decisions'].includes(end)) await pause()
 return data
}
async function run(){
 const adjusted=scene==='mfg_scrap8'
 const pw=crypto.randomUUID()
 const enableLogin=async()=>{
   const headers={'X-AgentLab-Request':'1'}
   const admin=p.request
   // Bootstrap two real local accounts only after the test-only fixture check.
   const login=await admin.put(url+'/api/auth/settings',{headers,data:{mode:'local',bootstrap:{username:'firstadmin',password:pw}}})
   assert.equal(login.status(),200, 'enable temp local auth: '+login.status())
   const created=await admin.post(url+'/api/users',{headers,data:{username:"reviewer",role:"admin",password:pw}})
   assert.equal(created.status(),201,'create temporary reviewer: '+created.status())
 }
 // Test authenticated modeling from day one and enabling login on an existing check.
 if (mfg) await enableLogin()
 await p.goto(url+'/modeling')
 await btn('样例与空白说明').click()
 const files={}
 for(const type of ['data_xlsx','spec_docx',...(mfg?['conflict_md']:[]),'reference_xlsx']){
    const link=p.locator('a[href*="'+pack+'/download/'+type+'"]')
    const dl=p.waitForEvent('download')
    await link.click()
    const f=await dl
    files[type]=dir+'/'+f.suggestedFilename()
    await f.saveAs(files[type])
 }
 if(adjusted) assert.equal((await (await p.request.post(fixture+'/adjust-scrap')).json()).edited,2)
 await btn("收起").click()
 await btn('新建建模空间').click()
 await p.getByTestId("workspace-name").fill(mfg?"产线 TEEP 合成复核 SITE_CANARY":"仓配履约率合成复核 SITE_CANARY")
 await p.getByTestId("workspace-domain").fill(mfg?"离散制造":"供应链物流")
 const w=await act('POST','/modeling/workspaces',()=>btn('创建空白建模空间').click())
 const ws="/workspaces/"+w.id
 console.log('workspace',w.id)
 await p.getByTestId("upload-source-name").fill("trial_a")
 await act("PATCH",ws,()=>p.getByTestId("upload-datasource-file").setInputFiles(files.data_xlsx))
 for(const [f,role] of [['spec_docx','business_spec'],...(mfg?[['conflict_md','supplement']]:[]),['reference_xlsx','reference_answer']]){
    await p.locator('select').filter({has:p.locator('option[value="reference_answer"]')}).selectOption(role)
    await act("POST","/documents/upload",()=>p.getByTestId('upload-modeling-doc').setInputFiles(files[f]))
 }
 await tab(/2. 待我确认/)
 await p.getByTestId('business-pack').selectOption(mfg?'manufacturing':'logistics')
 await p.getByTestId('business-calendar').selectOption(mfg?'factory_2shift':'logistics_7d')
 if (mfg) {
   await p.getByTestId('business-intervals').selectOption('two_shift')
   await p.getByTestId('business-cutoff').selectOption('8')
 }
 await act('PATCH',ws,()=>btn("保存日历与事件规则").click())
 await tab(/1. 资料导入/)
 await act('POST','/analyze',()=>btn('执行 AI 文档与数据联合分析').click())
 await tab(/2. 待我确认/)
 if(await btn('展开配置字段映射').isVisible())await btn('展开配置字段映射').click()
 await p.getByTestId('map-ratio-policy').selectOption('share')
 if(mfg){
   await p.getByTestId("map-fact-table").selectOption('mfg_shift_prod')
   await p.getByTestId("map-den-col").selectOption('theory_racks_shift')
   await p.getByLabel(/多行记录共享同一分母/).check()
 }else{
   for(const [k,v] of Object.entries({'fact-table':'ops_daily_fact','date-col':'biz_dt','num-col':'pkg_delivered_ok','den-col':'pkg_total','inter-col':'pkg_shipped_ok','parent-obj-col':'hub_zone','obj-col':'depot_id','sub-col':'vendor_id','event-table':'ops_incident_log','ev-ts-col':'log_ts','ev-parent-col':'hub_zone','ev-obj-col':'depot_id','ev-type-col':'issue_cat'}))await p.getByTestId('map-'+k).selectOption(v)
 }
 await act('PUT','/field-mappings',()=>p.getByTestId("save-field-mappings-btn").click())
 const choose=async (text,value)=>p.locator("label").filter({hasText:text}).locator('select').first().selectOption(value)
 await choose('异常事件关联窗口','0')
 await act('PATCH',ws,()=>btn("保存日历与事件规则").click())
 await shot('settings')
 if(mfg&&await p.locator('label').filter({hasText:'仅关联异常当日'}).count())await p.locator('label').filter({hasText:'仅关联异常当日'}).first().click()
 for(let n=0;n<10&&await btn('确认并局部重算').isVisible();n++)await act('POST','/resolve',()=>btn('确认并局部重算').click())
 await tab(/4. 试算与发布/)
 await btn('保存进度并退出').click()
 await field(/可选：留下待继续/).fill("合成验收续办")
 await act("PATCH",ws,()=>btn("确认保存并退出").click())
 await p.reload()
 await p.getByText(/合成验收续办/).first().waitFor()
 await btn(/继续建模/).click()
 await act("POST","/verify",()=>btn("执行全量试算与对账").click())
 await shot('verified')

 await btn(/预览发布影响/).scrollIntoViewIfNeeded()
 const pre=await act('POST','/impact-preview',()=>btn(/预览发布影响/).click())
 console.log('can_publish',pre.can_publish,pre.blockers?.map(x=>x.code))
 await shot("preview")
 const res=await act('POST','/publish',()=>btn("确认并发布到线上").click(),true)
 console.log('publish result',res.snapshot_version??res.issues?.map(x=>x.code))
 await p.reload()
 await p.getByText(/空间 ID/).first().waitFor()
 await shot("published")
 const link=p.getByRole("link",{name:/发起指标检查与归因单/}).first()
 const href=await link.getAttribute('href')
 console.log('published link',href)
 await link.click()
 const metric=mfg?'cand_mfg_shift_prod_rate':'cand_ops_daily_fact_rate'
 const [date1,date2,ref1,ref2,obj1,obj2,event]=mfg?['2026-11-23','2026-11-30','72.22',adjusted?'60':'62.22','F01','L01','EQUIPMENT_STOP']:['2026-12-04','2026-12-11','90','80','EAST','WH01','LINEHAUL_OUTAGE']
 const tid=n=>p.getByTestId(n)
 async function entry(){
   await tid("check-metric-select").waitFor()
   await pause()
   console.log("auto-selected",await tid("check-metric-select").inputValue())
   await tid('check-metric-select').selectOption(metric)
   await btn(new RegExp(obj1)).click()
   await btn(new RegExp(obj2)).click()
   await tid('check-base-period').fill(date1)
   await tid('check-target-period').fill(date2)
 }
 async function check(which,b,t,tol){
   await entry()
   await tid('check-base-ref').fill(b)
   await tid('check-target-ref').fill(t)
   await tid('check-tolerance').fill(tol)
   await shot(which+'-input')
   const r=await act('POST','/checks?background=false',()=>tid("run-single-check-btn").click())
   const cs=r.check_sheet
   console.log('check',which,r.diagnosis_run_id,JSON.stringify(r.scope),cs.status,cs.attribution_allowed,cs.tolerance,cs.periods.map(x=>[x.primary_value,x.external_reference,x.independent_value]),r.conclusions?.evidenced_associations?.map(e=>e.event_type))
   await tid("check-sheet-card").waitFor()
   await pause()
   await shot(which)
   return r
 }
 const ok=await check('correct',ref1,ref2,'0.05')
 assert.equal(ok.check_sheet.attribution_allowed,true)
 assert(ok.conclusions.evidenced_associations.some(x=>x.event_type===event))
 const id=ok.diagnosis_run_id
 const correctText=await p.locator("body").innerText()
 console.log('correct match',correctText.includes(event),correctText.includes(id.slice(0,10)))
 if(mfg){
   assert(correctText.includes('Σgood_racks − Σscrap_racks'))
   assert(correctText.includes('无完整可比较的排名'))
   assert(!correctText.includes('影响最大？'))
   const value=adjusted?'-2.22':'0.00'
   for(const view of ['dimension-chart','dimension-tree']){
     const body=await tid(view).innerText()
     for(const text of ['扣减前产出','-8.89','-1.11','未分摊扣减',value+' 个百分点'])assert(body.includes(text),view+' '+text)
   }
   const response=await act('POST','/ask',()=>btn(/如何核对各切片/).click())
   assert(response.answer_markdown.includes('未分摊扣减'))
   assert(response.answer_markdown.includes(value+' 个百分点'))
   assert(!response.live_exploration_executed)
   assert.equal(ok.check_sheet.period_delta.delta,adjusted?-12.22:-10)
   await shot('deduction')
   if(adjusted){
     assert.equal(ok.reconciliation.target.numerator,"108")
     assert.deepEqual(errors,[])
     return
   }
 }else{
   assert(correctText.includes('如何核对「vendor_id=JD」对本次下降的贡献？'))
   assert.equal(await tid('dimension-chart').getByText('未分摊扣减').count(),0)
 }
 if (!mfg) await enableLogin()
 const scenarioUrl=url+'/api/monitoring/checks/'+id+'/scenarios'
 await p.route(scenarioUrl,r=>r.fulfill({status:503,json:{detail:"合成中断"}}),{times:1})
 assert.equal(p.url(),url+'/monitoring/checks/'+id)
 await p.reload()
 await btn("刷新重试").click()
 const read=await (await p.request.get(url+"/api/monitoring/checks/"+id)).json()
 assert.equal(read.reconciliation.target.numerator,mfg?"112":"160")
 assert.equal(read.reconciliation.target.denominator,mfg?"180":"200")
 const panel=tid('monitoring-scenarios')
 await panel.locator('summary').first().focus()
 await p.keyboard.press("Enter")
 const verifyText=async (text,scope=panel)=>{
   await scope.getByText(text).first().waitFor()
   assert((await scope.innerText()).includes(text), '情景对比未显示「'+text+'」')
 }
 const waitForReceipt=(revision,state)=>panel.getByRole('heading',{
   name:'决策凭证 · 修订 '+revision+' · '+state, exact:true,
 }).waitFor()
 await verifyText(mfg?"62.22%":"80.00%")
 await panel.locator('input[name=maximum]').fill(mfg?'6':'16')
 await panel.locator('input[name=step]').fill("1")
 await panel.locator('input[name=owner]').fill("合成主管")
 await panel.locator('input[name=source]').fill("合成实验来源，按件数确认净数量与固定总量")
 const until=new Date(Date.now()+86400000)
 until.setMinutes(until.getMinutes()-until.getTimezoneOffset())
 await panel.locator('input[name=valid_until]').fill(until.toISOString().slice(0,16))
 // The operator switches to a source document to confirm the capacity limit.
 const revalidated=p.waitForResponse(r=>r.url()===scenarioUrl && r.request().method()==='GET')
 await p.evaluate(()=>window.dispatchEvent(new Event('focus')))
 assert((await revalidated).ok())
 await panel.locator('input[name=owner]').waitFor()
 assert.equal(await panel.locator('input[name=owner]').inputValue(),'合成主管')
 assert.equal(await panel.locator('input[name=maximum]').inputValue(),mfg?'6':'16')
 const rule=await act("POST","/scenarios/control",()=>btn("保存可控量").click())
 assert.equal(rule.maximum,mfg?6:16)
 assert.equal(rule.verified_actor,true)
 await verifyText('合成主管')
 await p.reload()
 await panel.locator('summary').first().click()
 await verifyText('合成主管')

 await panel.scrollIntoViewIfNeeded()
 await shot("control")
 console.log("control",rule.id,rule.revision)
 writeFileSync(dir+"/basis.json",JSON.stringify({id,rule,metric},null,2))
 const input=(name,v)=>panel.locator('input[name="'+name+'"]').fill(v)
 await input("low",mfg?"3":"8")
 await input("high",mfg?"6":"16")
 await input("target",mfg?"66":"89")
 await input("assumption","仅假设净数量可以回收，按固定分母计算")
 const sheet=await act("POST","/scenarios",()=>btn("计算并保存方案修订").click())
 assert.deepEqual(sheet.result.options.map(r=>r.value),mfg?["62.22","63.89","65.56"]:["80.00","84.00","88.00"])
 assert.equal(sheet.result.goal.required_increment,mfg?7:18)
 assert.equal(sheet.result.goal.reachable,false)
 const output=panel.getByRole("region",{name:"条件试算结果"}).first()
 await output.waitFor()
 await verifyText("目标不可达",output)
 await verifyText("成本未知",output)
 await output.scrollIntoViewIfNeeded()
 await shot("plans")
 writeFileSync(dir+"/sheet.json",JSON.stringify(sheet,null,2))
 await panel.locator("select[name=choice]").selectOption("high")
 await panel.locator("textarea[name=reason]").fill("在合成试验范围内验证上限，目标缺口单独保留")
 // Hold the read after a successful submission. The old form must not accept a second decision.
 let release,receipt
 const hold=new Promise(resolve=>{release=resolve})
 await p.route(scenarioUrl,async route=>{await hold;await route.fallback()},{times:1})
 try {
   const submit=panel.getByRole('button',{name:'提交决定',exact:true})
   const [decision]=await Promise.all([
     act("POST","/decisions",()=>submit.click()),
     p.waitForRequest(req=>req.url()===scenarioUrl&&req.method()==='GET'),
   ])
   receipt=decision
   assert(await submit.isDisabled(),'已提交决定，刷新凭证期间仍可重复提交')
   await panel.getByRole('status').filter({hasText:'正在更新情景对比…'}).waitFor()
   assert.equal(await panel.getByRole('region',{name:'决策凭证'}).count(),0)
 } finally {
   release()
 }
 assert.equal(receipt.state,"pending")
 assert.equal(receipt.actor,"firstadmin")
 assert.equal(receipt.can_review,false)
 await waitForReceipt(1,"等待独立审批")
 assert.equal(await panel.getByRole("button",{name:"提交决定"}).count(),0)
 assert.equal(await panel.locator("textarea[name=note]").count(),0)
 await shot("pending")
 const other=await browser.newPage({viewport:{width:1500,height:1100}})
 other.setDefaultTimeout(15000)
 other.on('pageerror',e=>errors.push(e.message))
 await other.route('**/*',r=>r.request().url().startsWith(site+'/')?r.continue():r.abort())
 const loginAs=async name=>{
   await other.locator('#login-username').fill(name)
   await other.locator('#login-password').fill(pw)
   await other.locator('[data-login-form] button[type="submit"]').click()
 }
 await other.goto(site+'/')
 await loginAs("reviewer")
 await other.locator('[data-approval-badge]').waitFor()
 assert.equal(await other.evaluate(()=>window.isSecureContext),false)
 const myCount=()=>other.evaluate(async ()=>(await (await fetch('/api/tasks/count')).json()).mine)
 assert.equal(await myCount(),1)
 if (mfg) {
   await other.locator('[data-approval-badge]').click()
   await other.locator('[data-task-id="'+receipt.approval_task_id+'"]').click()
 } else {
   await other.locator('a[href="/apps"]').first().click()
   await other.locator('[data-inbox-task="'+receipt.approval_task_id+'"]').click()
 }
 const goToScenario=other.getByRole("link",{name:"前往情景对比"})
 await goToScenario.waitFor()
 writeFileSync(dir+"/reviewer-before.txt",await other.locator('body').innerText())
 await goToScenario.click()
 const otherPanel=other.getByTestId('monitoring-scenarios')
 await otherPanel.waitFor()
 assert.equal(await otherPanel.evaluate(el=>el.open),true)
 assert.equal(await otherPanel.locator('input[name=maximum], input[name=high]').count(),0)
 assert.equal(new URL(other.url()).searchParams.get('scenarioTask'),receipt.approval_task_id)
 if (!mfg) {
   // The same browser can be shared at a shift change. Identity and task must
   // be checked again when a saved approval link is opened after signing out.
   const approval=other.url()
   const reopenAs=async user=>{
     await other.locator('[data-account]').click()
     await other.locator('[data-logout]').click()
     await other.locator('#login-username').waitFor()
     await other.goto(approval)
     await loginAs(user)
     await other.waitForURL(approval)
     await otherPanel.getByText(/决策凭证 · 修订 1/).waitFor()
   }
   await reopenAs('firstadmin')
   assert.equal(await otherPanel.locator('textarea[name=note]').count(),0)
   assert.equal(await myCount(),0)
   await reopenAs('reviewer')
   assert.equal(await myCount(),1)
   console.log("saved link retained its task and rechecked both accounts after logout")
 }
 await otherPanel.locator("textarea[name=note]").fill(mfg?"仅限当前数量、期限与责任范围的合成试验":"本期没有可用资源，暂不采纳")
 const sign=otherPanel.getByRole("button",{name:mfg?"批准本修订":"驳回本修订"})
 let originalKey
 await other.route('**/actions',async route=>{
   originalKey=route.request().headers()['idempotency-key']
   await route.fulfill({status:503,json:{detail:"审批暂时中断"}})
 },{times:1})
 await sign.click()
 await otherPanel.getByRole('alert').waitFor()
 assert(originalKey)
 const finish=other.waitForResponse(res=>res.url().endsWith('/actions')&&res.request().method()==='POST')
 await sign.click()
 const resolved=await finish
 assert.equal(resolved.request().headers()['idempotency-key'],originalKey)
 const reviewed=await resolved.json()
 assert.equal(resolved.status(),200,JSON.stringify(reviewed).slice(0,180))
 assert.equal(reviewed.id,receipt.id)
 assert.equal(reviewed.receipt_hash,receipt.receipt_hash)
 assert.equal(reviewed.reviewed_by,"reviewer")
 assert.equal(reviewed.state,mfg?"approved":"rejected")
 const yes=mfg?/已批准/:/已驳回/
 await otherPanel.getByText(yes).waitFor()
 await otherPanel.getByRole("region",{name:"决策凭证"}).scrollIntoViewIfNeeded()
 await other.screenshot({path:dir+"/review.png"})
 assert.equal(await myCount(),0)
 writeFileSync(dir+"/receipt.json",JSON.stringify(reviewed,null,2))
 console.log("reviewed",reviewed.id,reviewed.state,reviewed.revision)
 await panel.getByRole("button",{name:"刷新推演依据"}).click()
 await panel.getByText(yes).waitFor()
 await input("high",mfg?"7":"17")
 const update=await act("POST","/scenarios",()=>btn("计算并保存方案修订").click())
 assert.equal(update.revision,2)
 assert.equal(update.result.options[2].feasible,false)
 await verifyText("不可行",output)
 const declined=mfg?"baseline":"supplement"
 await panel.locator("select[name=choice]").selectOption(declined)
 await panel.locator("textarea[name=reason]").fill(mfg?"已超过上限，保留原状":"资源仍需补充核验，待新证据")
 const final=await act("POST","/decisions",()=>btn("提交决定").click())
 assert.equal(final.choice,declined)
 assert.equal(final.state,"recorded")
 assert.equal(final.approval_task_id,null)
 await waitForReceipt(2,"已记录")
 writeFileSync(dir+"/no-action.json",JSON.stringify(final,null,2))
 await btn("对照修订 1").click()
 await panel.getByText(/方案修订 1/).waitFor()
 await verifyText("历史修订")
 await verifyText("仅作历史留存")
 await panel.getByText(yes).waitFor()
 assert.equal(await panel.getByRole("region",{name:"决策凭证"}).count(),2)
 await panel.getByText(/方案修订 1/).scrollIntoViewIfNeeded()
 await shot("history")
 console.log("worksheet",sheet.id,sheet.revision,sheet.result.goal,update.changed)
 if (mfg) {
   // Keep a pending approval link open while the proposer replaces the worksheet.
   const replace=async (revision,amount,choice)=>{
     await input("high",amount)
     const newer=await act("POST","/scenarios",()=>btn("计算并保存方案修订").click())
     assert.equal(newer.revision,revision)
     await panel.locator("select[name=choice]").selectOption(choice)
     await panel.locator("textarea[name=reason]").fill("按当前可回收数量重新申请，核对修订 "+revision)
     const requested=await act("POST","/decisions",()=>btn("提交决定").click())
     assert.equal(requested.state,"pending")
     await waitForReceipt(revision,"等待独立审批")
     return requested
   }
   const first=await replace(3,"6","high")
   await other.locator('a[href="/apps"]').first().click()
   const inboxItem=item=>other.locator('[data-inbox-task="'+item.approval_task_id+'"]')
   await inboxItem(first).click()
   await goToScenario.click()
   await otherPanel.getByText(/决策凭证 · 修订 3/).waitFor()
   const reviewLink=other.url()
   const next=await replace(4,"5","low")
   assert.notEqual(first.approval_task_id,next.approval_task_id)
   await other.reload()
   await otherPanel.getByRole("alert").waitFor()
   assert.equal(other.url(),reviewLink)
   writeFileSync(dir+"/stale.txt",await otherPanel.innerText())
   assert.equal(await otherPanel.locator('textarea[name=note]').count(),0,'obsolete task must not present a different approval')
   await otherPanel.getByRole("link",{name:"返回待办箱"}).click()
   await inboxItem(next).click()
   await goToScenario.click()
   await otherPanel.getByText(/决策凭证 · 修订 4/).waitFor()
   await otherPanel.getByText(/采用保守方案/).waitFor()
   await otherPanel.locator('textarea[name=note]').fill("根据最新可用资源审批修订四")
   const result=other.waitForResponse(res=>res.url().endsWith('/actions')&&res.request().method()==='POST')
   await sign.click()
   const signed=await (await result).json()
   assert.equal(signed.id,next.id)
   assert.equal(signed.state,"approved")
   assert.equal(await myCount(),0)
   console.log("superseded link blocked and refreshed approval signed",signed.revision)
 }
 await other.close()
 const disabled=await p.request.post(fixture+"/revoke")
 assert((await disabled.json()).disabled>=1)
 const refreshed=p.waitForResponse(res=>res.url()===scenarioUrl)
 await panel.getByRole("button",{name:"刷新推演依据"}).click()
 assert.equal((await refreshed).status(),403)
 await panel.waitFor({state:"detached"})
 assert.equal(await p.getByRole("region",{name:"决策凭证"}).count(),0)
 assert.deepEqual(errors,[])
 console.log("keyboard, retry, role separation, reload, intranet login, inbox, receipts and source revocation passed")
}
try{await run()}catch(e){
 console.error(String(e.stack).slice(0,620),errors)
 console.log('buttons',(await p.getByRole("button").allInnerTexts()).slice(-45))
 await shot("error")
 process.exitCode=1
}finally{await browser.close()}
