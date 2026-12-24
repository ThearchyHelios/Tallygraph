import assert from 'node:assert/strict'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, industry, name] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_DIRECTORY_LOGIN
delete process.env.AGENTLAB_DIRECTORY_LOGIN
const labels = JSON.parse(process.env.AGENTLAB_TREE_LABELS)
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const errors = []
const restricted = []
const button = (root, name) => root.getByRole('button', {name, exact: true})
try {
  for (const username of ['editor', 'reader']) {
    const admin = username === 'editor'
    const page = await browser.newPage({serviceWorkers: 'block', viewport: {width: 1360, height: 902}})
    page.on('pageerror', e => errors.push(e.message))
    page.setDefaultTimeout(10000)
    await page.route('**/*', route => {
      const href = route.request().url()
      if (!href.startsWith(url + '/')) return route.abort()
      if (!admin && /^\/api\/(?:semantic-metrics|ontology|ledger\/calibers|workflows)\b/.test(new URL(href).pathname)) {
        restricted.push(new URL(href).pathname)
      }
      return route.continue()
    })
    await page.goto(url + (admin ? '/ledger/calibers' : '/metrics'))
    await page.locator('#login-username').fill(username)
    await page.locator('#login-password').fill(password)
    await button(page, '登录').click()
    const view = page.locator(admin ? '[data-caliber-catalog]' : '[data-definition-directory]')
    const tree = view.locator('[data-metric-tree]')
    const total = admin ? 7 : 5
    await tree.locator('[data-tree-total]').filter({hasText: new RegExp('^' + total + '$')}).waitFor()
    const shot = file => page.screenshot({path: join(out, file + '.png')})
    const factors = tree.locator('[data-relation=factor]')
    const picks = factors.locator('[data-tree-pick]')
    assert.equal(await factors.count(), 2)
    assert.equal(new Set(await factors.evaluateAll(nodes => nodes.map(n => n.dataset.treeEntry))).size, 1)
    assert.equal(await factors.locator('[data-tree-pick]').filter({hasText: '共享'}).filter({hasText: name}).count(), 2)
    assert.equal(await picks.filter({hasText: '分子'}).count(), 1)
    assert.equal(await picks.filter({hasText: '分母'}).count(), 1)
    assert.equal(await tree.locator('[data-relation=upstream_driver][data-reference=true]').filter({hasText: '领先 1 期'}).count(), 1)
    assert.equal(await tree.locator('[data-tree-entry]').filter({hasText: labels.separate}).count(), 1)
    if (admin) {
      assert.match(await tree.innerText(), /草稿/)
      assert.match(await tree.innerText(), /停用/)
    } else assert.doesNotMatch(await view.innerText(), /历史统计|内部草案|eligible|biz_day|visitor|facts|SELECT|COUNT\(/i)
    await shot(admin ? 'management' : 'directory')
    await button(tree, '收起' + labels.first_parent + '的关系').click()
    assert.equal(await factors.count(), 1)
    assert.match(await factors.innerText(), /分母/)
    const search = view.getByLabel(admin ? '查找口径' : '搜索业务口径', {exact:true})
    await search.fill('月度核对')
    assert.equal(await factors.count(), 2)
    assert.equal(await tree.locator('[data-relation=upstream_driver]').count(), 0)
    assert.equal(await tree.locator('[data-tree-total]').innerText(), '2')
    // The draft shares the alias. Only administrators see it and only the directory indexes workflow aliases.
    assert.equal(await tree.locator('[data-tree-entry]').filter({hasText: '内部草案'}).count(), admin ? 1 : 0)
    await search.fill('')
    await picks.filter({hasText: '分子'}).click()
    const focus = view.locator('[data-focused-item]')
    for (const key of ['first_parent', 'second_parent']) assert.ok((await focus.innerText()).includes(labels[key]))
    assert.equal(await tree.locator('[aria-current=true]').count(), 2)
    const cards = view.locator('[data-tree-content]')
    if (admin) {
      assert.equal(await cards.locator('[data-semantic-metric]').count(), 1)
      const metric = cards.locator('[data-semantic-metric=eligible_total]')
      await button(metric, '展开试算').click()
      await metric.locator('[data-metric-inline-preview]').click()
      const value = metric.locator('[data-metric-preview-result] tbody td')
      assert.equal(await value.innerText(), industry === 'subscriptions' ? '2' : '124')
      await picks.filter({hasText: '分母'}).click()
      assert.equal(await value.innerText(), industry === 'subscriptions' ? '2' : '124')
      await shot('trial')
      const dates = metric.locator('input[type=date]')
      await dates.last().fill('2026-12-20')
      assert.equal(await value.count(), 0, 'the previous aggregate must disappear when conditions change')
      await metric.locator('[data-metric-inline-preview]').click()
      assert.equal(await value.innerText(), industry === 'subscriptions' ? '1' : '53')
    } else {
      const local = cards.locator('button[aria-pressed]').filter({hasText: '独立指标'})
      await local.click()
      await picks.filter({hasText: '分母'}).click()
      assert.equal(await local.getAttribute('aria-pressed'), 'true')
      assert.match(await view.innerText(), /已选 1 项/)
      await shot('shared')
    }
    await focus.getByRole('button').filter({hasText: '分子'}).click()
    assert.match(await focus.innerText(), /关联下游/)
    assert.match(await focus.innerText(), /滞后 1 期/)
    if (!admin) {
      const selected = view.getByRole('list', {name: '已选口径'})
      assert.ok((await selected.innerText()).includes(name))
      assert.match(await selected.innerText(), /独立指标/)
      await selected.getByRole('button').click()
      assert.ok(await button(view, '查看说明').isDisabled())
      await picks.filter({hasText: '分母'}).click()
      await cards.locator('button[aria-pressed]').click()
      await focus.getByRole('button').filter({hasText: '分母'}).click()
    }
    assert.match(await focus.innerText(), /构成指标/)
    await button(focus, '返回全部').click()
    await tree.getByLabel('指标树视图').selectOption('sources')
    assert.equal(await tree.locator('[data-tree-entry]').count(), total)
    assert.equal(await tree.locator('[data-relation=factor]').count(), 0)
    await page.setViewportSize({width:390, height:844})
    await button(view, '展开指标树').click()
    await tree.waitFor()
    for (const el of [view, tree, tree.locator('[data-tree-branches]'), cards]) {
      assert.ok(await el.evaluate(e => e.scrollWidth <= e.clientWidth + 1), 'mobile overflow in ' + el)
    }
    await shot(admin ? 'small-management' : 'mobile')
    await tree.locator('[data-tree-pick]').filter({hasText: labels.separate}).click()
    await tree.waitFor({state:'hidden'})
    assert.ok((await focus.innerText()).includes(labels.separate))
    await button(focus, '返回全部').click()
    if (!admin) {
      await cards.locator('button[aria-pressed]').filter({hasText: '工作流已发布口径'}).click()
      await button(view, '对比两项').click()
      const comparison = view.getByRole('table', {name: '口径逐项对比'})
      await comparison.waitFor()
      assert.deepEqual(await comparison.getByRole('row').filter({hasText:'哪些记录计入'}).getByRole('cell').allTextContents(),
        ['仅计入目录确认的有效记录', '含撤销记录'])
    }
    await page.close()
  }
  assert.deepEqual(restricted, [])
  assert.deepEqual(errors, [])
} catch (e) {
  const page = browser.contexts().at(-1)?.pages()[0]
  if (page) {
    console.error(industry, (await page.locator('body').innerText()).slice(0, 960))
    await page.screenshot({path:join(out, 'failure.png')})
  }
  throw e
} finally {
  await browser.close()
}
