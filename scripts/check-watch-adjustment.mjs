// Reuse an isolated running watch with a pending, independently replayed version.
import assert from 'node:assert/strict'
import {join} from 'node:path'
import {writeFileSync} from 'node:fs'

export async function checkWatchAdjustment({page, act, button, read, second, path, route, out, scene}) {
  const model = process.env.AGENTLAB_WATCH_LIVE_MODEL
  const [phrase, key, value] = {
    retail: ['下降阈值改为12%', 'drop_pct', 12],
    subscriptions: ['上限改为9人', 'upper', 9],
    support: ['异常阈值改为5分', 'value', 5],
  }[scene]
  const prompt = phrase + '，改为上午九点半检查，连续三期才提醒。'
  const before = await read()
  const index = await page.request.post(new URL('/api/chat/definitions', route).href, {
    headers: {'X-AgentLab-Request': '1'}, data: {datasource_ids: []},
  })
  assert(index.ok())
  const definitions = (await index.json()).items.filter(d => d.kind === 'metric')
  assert.equal(definitions.length, 1)
  const linked = {definitionRef: definitions[0].ref, watchRevision: before.revision}
  const writes = []
  const record = r => {
    if (r.method() !== 'GET' && r.url().includes('/api/monitoring/watches')) writes.push(r.url())
  }
  page.on('request', record)
  // Pass only ephemeral React Router state. No text belongs in a shared URL.
  async function enter(query, handoff = {}) {
    await page.evaluate(({url, usr}) => {
      const state = {usr, key: crypto.randomUUID(), idx: history.state.idx + 1}
      history.pushState(state, '', url)
      dispatchEvent(new PopStateEvent('popstate', {state}))
    }, {url: route + query, usr: {requirement: prompt, ...handoff}})
    await page.waitForURL(route)
  }
  await enter('?create=1')
  assert.equal(await page.getByLabel('业务监控需求').inputValue(), prompt)
  await button('取消').click()
  await enter('?edit=' + before.id, {definitionRef: linked.definitionRef})
  await page.getByText(/缺少问数中选择的口径或监控版本/).waitFor()
  assert.equal(await page.getByRole('dialog').count(), 0)
  await enter('?edit=' + before.id, {...linked, watchRevision: before.revision + 1})
  await page.getByText(/监控已变更，请返回问数/).waitFor()
  assert.equal(await page.getByRole('dialog').count(), 0)
  await enter('?edit=' + before.id, {...linked, definitionRef: 'unavailable'})
  await page.getByText(/所选口径已变更或无法用于跟踪/).waitFor()
  assert.equal(await page.getByRole('dialog').count(), 0)
  await enter('?edit=' + before.id, linked)
  await page.getByText(/已核对问数选择的口径/).waitFor()
  const panel = page.getByRole('region', {name: '调整已有监控'})
  assert.equal(await panel.getByRole('textbox').inputValue(), prompt)
  assert.deepEqual(writes, [])
  const advice = await act('POST', path + '/suggest', () => button('AI 核对修改建议').click())
  const apply = button('仅将勾选项填入表单')
  if (!model) {
    assert.equal(advice.source, 'unavailable')
    await panel.getByText(/暂时无法获取 AI 建议/).waitFor()
    assert.deepEqual(advice.changes, [])
    assert.deepEqual(await read(), before)
    return
  }
  assert.equal(advice.source, 'assisted')
  assert.equal(advice.model_meta.provider_kind, 'real')
  assert.equal(advice.model_meta.is_real_llm, true)
  assert.equal(advice.model_meta.model_name, model)
  assert.deepEqual(advice.changes.map(c => c.field).sort(), ['consecutive', 'cron', key === 'upper' ? 'upper' : 'threshold'])
  await apply.waitFor()
  assert(await apply.isDisabled())
  assert.equal(await panel.getByRole('checkbox', {checked: true}).count(), 0)
  await panel.getByRole('checkbox', {name: /检查时间/}).check()
  await panel.getByRole('checkbox', {name: /阈值|上限/}).check()
  await page.screenshot({path: join(out, 'watch-proposal.png')})
  await apply.click()
  assert.equal(await page.getByLabel('连续期数', {exact: true}).inputValue(), '1')
  assert.equal(await page.getByLabel('调度 Cron').inputValue(), '30 9 * * *')
  assert.deepEqual(await read(), before)
  assert.equal(writes.length, 1)
  const third = await act('POST', path + '/versions', () => button('保存新版本并准备回放').click())
  assert.equal(third.version, 3)
  for (const field of ['budget', 'notifications', 'baseline', 'scope', 'calendar_tags', 'monitoring_target']) {
    assert.deepEqual(third[field], second[field], field)
  }
  assert.deepEqual(third.schedule, {...second.schedule, cron: '30 9 * * *'})
  assert.deepEqual(third.rule, {...second.rule, [key]: value})
  assert.equal((await read()).active_version, 1)
  await page.getByText(/最新 v3/).waitFor()
  const replay = await act('POST', path + '/replay', () => button(/历史回放验证/).click())
  assert.equal(replay.version, 3)
  assert.equal(replay.notifications_sent, 0)
  assert(replay.total_checks > 0)
  writeFileSync(join(out, 'watch-proposal.json'), JSON.stringify({
    scene, provider: advice.model_meta, changes: advice.changes, selected: [key, 'cron'], replayed: replay.version,
  }))
}
