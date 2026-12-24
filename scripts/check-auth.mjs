// 登录与按角色收起的外壳（/login、导航、账户菜单、401 跳登录、防跨站请求头）的回归检查。
//
// 守的是这些「看着没坏、其实不对」的地方：
//   - 开了登录、没登录：任何页面都送到 /login?next=原处，登录成功后回到原处；登录页按服务端说的登录方式给账号密码表单
//     或单点登录按钮（单点登录时本地账号收在下面）；密码不对写人话；单点登录回调失败带回的原因照写；next 只认站内路径；
//     进门只认一次人（/auth/me 只请求一次：认人接口的 401 不整页跳，开发模式下 effect 执行两次也共用一个请求）；
//   - 账号密码登录的新部署（/auth/me 的 401 带 can_bootstrap）：登录页给「建第一个管理员」，确认密码对不上不让提交，
//     建好即登录、回到原处；已有账号的人可以展开登录表单；
//   - 会话中途失效：任何接口回 401 都整页跳登录页，带上原处；
//   - 非 GET 请求都带 X-AgentLab-Request 头（服务端开登录时据此防跨站）；
//   - 使用者（user 角色）按权限显示工作台、问数据、指标、监控与应用，未开放的编排地址送回应用首页，⌥ 数字切不到看不见的页；没有署名框，
//     账户菜单写显示名、角色、退出登录；待办卡写「以登录身份处理」；
//   - 搭建者：导航包含所有业务入口（「评测」对搭建者及以上角色可见），账户菜单写搭建者；
//   - 关登录：/login 直接回首页；导航底部是署名入口，没有账户菜单；应用首页挂「未开启登录」的说明；
//   - 管理员允许使用者问数据时（D-c）：问数据页只取数据源的名字（/api/datasources/names），不取完整列表和表结构；
//   - 建模页在进入和刷新时等工作区权限确认，只向获准的搭建者展示数据源列表；
//   - 使用者的设置页只剩偏好设置（主题）和通知，换主题只存本机、不写服务端（D-s）；
//   - 管理员的「使用者可以建个人应用」开关（认人接口的 user_personal_apps）：关着时使用者
//     没有「新建应用」、新建页写明管理员还没开放、进不了蓝图页；开着时有「新建应用」（建的是个人应用），自己的个人应用单列
//     一组「我的应用」，能进自己的蓝图页。
//
// 浏览器按 state 模拟身份和页面读取，未模拟的 GET 放行，写请求记在探针里。
// 编排者的完整关口另起一套开着 local 登录的服务跑真接口。
//
//   node scripts/check-auth.mjs
// 对别的实例跑时带上地址：AGENTLAB_WEB=http://localhost:<前端端口> node scripts/check-auth.mjs
import { professionalNavigation } from './lib/navigation.mjs'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const WEB = process.env.AGENTLAB_WEB ?? 'http://localhost:5273'
const CHROME = resolveChrome()

let failed = 0
const check = (name, cond, detail = '') => {
  console.log(`  ${cond ? '✓' : '✗'} ${name}${detail ? ` — ${detail}` : ''}`)
  if (!cond) failed++
}
const ONLY = (process.env.CHECK_ONLY ?? '').split(',').map((s) => s.trim()).filter(Boolean)
const opened = new Set()
async function section(name, fn) {
  if (ONLY.length && !ONLY.some((k) => name.includes(k))) return
  console.log(`\n=== ${name} ===`)
  try {
    await fn()
  } catch (e) {
    check(`${name} 中途出错`, false, String(e?.message ?? e).split('\n')[0])
  } finally {
    for (const c of opened) await c.close().catch(() => {})
    opened.clear()
  }
}

const PEOPLE = {
  user: { username: 'zhangsan', display_name: '张三', role: 'user', groups: ['财务'] },
  builder: { username: 'lisi', display_name: '李四', role: 'builder', groups: [] },
  admin: { username: 'root', display_name: '管理员甲', role: 'admin', groups: [] },
}

const TASK = {
  id: 'task_x', approval_id: 'ap_x', run_id: 'run_x', node_id: 'finance', app_id: 'app_claim', app_name: '报销审批',
  app_version: 2, workflow_name: '报销流程', kind: 'approve', title: '财务审批', form: null, policy: { kind: 'any' },
  status: 'pending', due_at: null, escalation_level: 0, payload: { kind: 'human_node', message: '请审批' },
  assignments: [{ id: 'a1', principal_kind: 'user', principal: 'zhangsan', source: 'slot:finance', status: 'pending',
    responded_by: null, responded_at: null, decision: null, verified: false }],
  can_respond: true, outcome: null, resolved_by: null, resolved_at: null, created_at: new Date().toISOString(),
}

// 使用者自己建的个人应用和它的蓝图（形状同服务端 api/apps._summary、blueprints/store.blueprint_out）
const ago = (ms) => new Date(Date.now() - ms).toISOString()
const MY_APP = {
  id: 'app_mine', name: '我的退款周报', description: '每周看自己门店的退款', icon: 'app', status: 'active', published_version: null,
  level: null, needs_upgrade: false, pending_tasks: 0, my_role: 'manage', created_at: ago(86_400_000), updated_at: ago(600_000),
  scope: 'personal', owner: 'zhangsan', blueprint_id: 'bp_mine',
}
const SHARED_APP = {
  id: 'app_weekly', name: '门店周报', description: '每周一看各门店的销售概况', icon: 'app', status: 'active', published_version: 3,
  level: 'published', needs_upgrade: false, pending_tasks: 0, my_role: 'use', created_at: ago(7 * 86_400_000),
  updated_at: ago(3600_000), scope: 'shared', owner: null, blueprint_id: null,
}
const item = (value, status = 'confirmed') => ({ value, source: 'user', status, why: null })
const MY_BLUEPRINT = {
  id: 'bp_mine', name: '我的退款周报', owner: 'zhangsan', scope: 'personal', status: 'personal',
  spec: { format: 'agentlab.blueprint/1', purpose: item('每周看自己门店的退款'), template: null, data: [],
    cadence: item(null, 'missing'), people: [], fields: [], writeback: null, access: { use: [], observe: [], manage: [] }, asks: [] },
  template_id: null, template_version: null, source: { kind: 'conversation' }, conversation_id: null, workflow_id: null,
  app_id: 'app_mine', last_trial_run_id: null, graph_hash: null, joints: {}, copied_from: null, issues: [],
  created_at: ago(86_400_000), updated_at: ago(600_000),
}

const browser = await chromium.launch({ executablePath: CHROME })

/**
 * state.mode：off / local / oidc；state.who：登录了是谁（user / builder），没登录为空；state.expire：之后的接口一律回 401
 */
async function open(state) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } })
  opened.add(ctx)
  const page = await ctx.newPage()
  page.errors = []
  page.on('pageerror', (e) => page.errors.push(e.message))
  // 同一浏览器里的多个标签页共用会话。单个页面的故障注入优先于这里的正常响应。
  await ctx.route((url) => url.pathname.startsWith('/api/'), (route) => {
    const r = route.request()
    const p = new URL(r.url()).pathname
    const headers = r.headers()
    if (r.method() !== 'GET') {
      state.writes.push({ method: r.method(), path: p, csrf: headers['x-agentlab-request'], body: r.postData() })
      if (p === '/api/auth/login') {
        const body = JSON.parse(r.postData() || '{}')
        if (body.password !== 'right') return route.fulfill({ status: 401, json: { detail: '用户名或密码不正确' } })
        state.who = body.username === 'lisi' ? 'builder' : 'user'
        return route.fulfill({ json: { mode: state.mode, ...PEOPLE[state.who], verified: true } })
      }
      if (p === '/api/auth/logout') { state.who = null; return route.fulfill({ status: 204, body: '' }) }
      if (p === '/api/auth/bootstrap') {
        if (!state.bootstrap) return route.fulfill({ status: 409, json: { detail: '已经有管理员了，请用管理员账号登录' } })
        const body = JSON.parse(r.postData() || '{}')
        state.bootstrap = false
        state.who = 'admin'
        return route.fulfill({ json: { mode: state.mode, ...PEOPLE.admin, username: body.username,
          display_name: body.display_name || body.username, verified: true } })
      }
      return route.fulfill({ json: {} })
    }
    if (p === '/api/health') return route.continue()
    if (p === '/api/auth/me') {
      state.meHits = (state.meHits ?? 0) + 1
      if (state.mode === 'off') return route.fulfill({ json: { mode: 'off', username: null, display_name: null, role: 'admin', groups: [], verified: false } })
      // 会话过期时认人接口也回 401（同服务端）：不然登录页认得出人、又把人送回原处，来回跳
      if (!state.who || state.expire) {
        return route.fulfill({ status: 401, json: { detail: '请先登录', code: 'auth_required', mode: state.mode,
          can_bootstrap: !!state.bootstrap } })
      }
      return route.fulfill({ json: { mode: state.mode, ...PEOPLE[state.who], verified: true, user_can_chat: !!state.chat,
        user_personal_apps: !!state.personal } })
    }
    state.reads?.push(p)
    if (state.mode !== 'off' && (!state.who || state.expire)) {
      return route.fulfill({ status: 401, json: { detail: '请先登录', code: 'auth_required', mode: state.mode } })
    }
    // 模拟登录没有真实会话。外壳轮询也必须使用同一身份，否则真实服务的 401 会触发反复跳转。
    // 个人工作台与账户使用同一模拟会话，避免把两项读取发给没有该浏览器会话的宿主服务。
    if (p === '/api/work/capacity') return route.fulfill({
      json: {classes: {}, max_total: 4, interactive_reserve: 1, bulk_limit: 2},
    })
    if (p.startsWith('/api/work/')) return route.fulfill({
      json: {
        items: p === '/api/work/inbox'
          ? [{title:TASK.title, to:'/apps/inbox/' + TASK.id, action:'办理', detail:TASK.app_name, due:null}]
          : [],
        next_cursor: null,
        no_watches: p === '/api/work/incidents',
      },
    })
    if (p === '/api/monitoring/briefing') return route.fulfill({
      json: { summary_counts: { total_watches: 0, open_incident_count: 0, pending_review_count: 0 }, top_incidents: [] },
    })
    if (p === '/api/modeling/workspaces') return route.fulfill({ json: { items: [], total: 0 } })
    if (p === '/api/jobs') return route.fulfill({ json: { count: 0, active_count: 0, jobs: [] } })
    if (p === '/api/jobs/summary') {
      if (state.legacyJobs) return route.fulfill({ status: 404, json: { detail: '无聚合接口' } })
      return route.fulfill({ json: { count: 0, active_count: 0, items: [] } })
    }
    if (p === '/api/apps') {
      return route.fulfill({ json: { items: state.apps ?? [], can_create: { shared: state.who !== 'user', personal: !!state.personal } } })
    }
    // 蓝图：使用者自己的个人蓝图（开关开着时能进）；没有准备的一律当没有
    if (p === '/api/blueprints') return route.fulfill({ json: { items: state.personal ? [MY_BLUEPRINT] : [] } })
    if (p === '/api/blueprints/bp_mine') return route.fulfill({ json: MY_BLUEPRINT })
    if (p.startsWith('/api/blueprints')) return route.fulfill({ status: 404, json: { detail: '蓝图不存在或已被删除' } })
    if (p === '/api/templates') return route.fulfill({ json: { items: [] } })
    if (p === '/api/tasks/count') return route.fulfill({ json: { mine: 1, apps: 1, other: 0 } })
    if (p === '/api/tasks') return route.fulfill({ json: { items: [TASK] } })
    if (p === '/api/tasks/task_x') return route.fulfill({ json: TASK })
    // 管理员允许使用者问数据时，问数据页只拿得到数据源的名字和说明
    if (p === '/api/datasources/names') {
      return state.chat ? route.fulfill({ json: { items: [{ id: 'src1', name: 'shop', description: '门店销售' }] } })
        : route.fulfill({ status: 403, json: { detail: '没有权限' } })
    }
    if (p === '/api/conversations') return route.fulfill({ json: [] })
    if (p === '/api/settings') {
      if (state.who === 'user') return route.fulfill({ status: 403, json: { detail: '没有权限' } })
      return route.fulfill({ json: {} })
    }
    // 使用者碰不到这些：服务端回 403
    if (state.who === 'user' && /^\/api\/(workflows|approvals|runs|tools|providers|skills|kb|datasources)/.test(p)) {
      return route.fulfill({ status: 403, json: { detail: '没有权限' } })
    }
    // 管理员和搭建者启动时会加载目录。仅模拟这些列表，保留上面普通账号的拒绝响应。
    if (['/api/workflows', '/api/approvals', '/api/datasources', '/api/kb/collections',
      '/api/providers', '/api/skills', '/api/tools'].includes(p)) return route.fulfill({ json: [] })
    return route.continue()
  })
  return page
}

const nav = (page) => page.locator('nav[aria-label="主导航"]')
// 独立列出每个角色的入口与去向，能抓到数量相同但角色或链接配错的页面。
const userNav = ['应用:/apps', '监控:/monitoring', '建模:/modeling', '设置:/settings']
const fullNav = ['问数据:/chat', '编排:/studio', '应用:/apps', '记录:/runs', '数据:/data', '工具:/tools',
  '知识:/knowledge', '定时任务:/schedules', '评测:/evals', '口径:/ledger/calibers', '决策:/decisions',
  '监控:/monitoring', '建模:/modeling', '设置:/settings']
const everyday = ['我的工作:/work', '监控:/monitoring', '应用:/apps']
const withMetrics = ['我的工作:/work', '问数据:/chat', '指标:/metrics', '监控:/monitoring', '应用:/apps']
async function checkNav(page, name, expected) {
  const allowed = expected === fullNav ? [...withMetrics, '管理:/manage'] : expected === userNav ? everyday : withMetrics
  const regular = await nav(page).locator('li > a[aria-keyshortcuts]').evaluateAll((links) =>
    links.map((link) => link.querySelector('span:not([aria-hidden])')?.innerText + ':' + link.getAttribute('href')))
  check('日常导航按授权展示业务入口', regular.join(',') === allowed.join(','), regular.join(','))
  await professionalNavigation(page)
  const actual = await nav(page).locator('li > a[aria-keyshortcuts]').evaluateAll((links) =>
    links.map((link) => link.querySelector('span:not([aria-hidden])')?.innerText + ':' + link.getAttribute('href')))
  check('专业导航 · ' + name, actual.join(',') === expected.join(','), actual.join(','))
}

await section('身份服务临时失败：保留原页面，确认权限前不加载目录', async () => {
  const state = { mode: 'local', who: 'user', reads: [], writes: [] }
  const page = await open(state)
  await page.route('**/api/auth/me', route => route.fulfill({ status: 503, json: { detail: '服务暂时不可用' } }))
  await page.goto(`${WEB}/work`)
  const retry = page.getByRole('button', { name: '立即重试' })
  await retry.waitFor({ timeout: 10000 })
  check('工作台显示身份重试入口，无管理菜单和跳过按钮', await page.getByRole('alert').filter({ hasText: '暂时无法确认登录状态' }).isVisible()
    && !await nav(page).count() && !await page.getByRole('button', { name: '直接进入' }).count())
  check('仅身份服务失败时不拉取业务数据', !state.reads.length && !state.writes.length, state.reads.join(','))
  await page.unroute('**/api/auth/me')
  await retry.click()
  await page.locator('[data-work-page="personal"]').waitFor({ timeout: 15000 })
  check('恢复后留在原工作台，能处理本人待办', new URL(page.url()).pathname === '/work'
    && await page.locator('main a[href="/apps/inbox/task_x"]').waitFor({ timeout: 6000 }).then(() => true, () => false))
  await page.getByText('还没有跟踪任务。可先新建监控，核对规则后再启用。', {exact:true}).waitFor()
  check('重试后显示本人的监控和工作区状态', state.reads.includes('/api/work/incidents')
    && state.reads.includes('/api/work/modeling'))
  const personal = ['/api/tasks/count', '/api/jobs/summary', '/api/tasks', '/api/work/inbox', '/api/work/incidents', '/api/work/modeling']
  check('重试仅请求一次身份', state.meHits === 1, String(state.meHits))
  check('按使用者权限恢复，仅读取个人工作台资源', !await nav(page).locator('a[href="/manage"]').count()
    && state.reads.every(p => personal.includes(p)), state.reads.join(','))
})

await section('身份服务无响应：等待真正的权限结果', async () => {
  const state = { mode: 'local', who: null, reads: [], writes: [] }
  const page = await open(state)
  let release
  const waiting = new Promise(resolve => { release = resolve })
  await page.route('**/api/auth/me', async route => { await waiting; await route.fallback() })
  await page.goto(`${WEB}/apps?tab=inbox`)
  try {
    await page.getByRole('button', { name: '重新加载页面' }).waitFor({ timeout: 8000 })
    check('慢响应有恢复入口，未挂载外壳、目录或待办', !await nav(page).count() && !state.reads.length && !state.writes.length)
  } finally {
    release()
  }
  await page.locator('#login-username').waitFor({ timeout: 8000 })
  check('迟到的未登录响应保留去向，未重复认人', new URL(page.url()).searchParams.get('next') === '/apps?tab=inbox'
    && state.meHits === 1 && !state.reads.length)
})

await section('身份服务断线：登录入口自动恢复', async () => {
  const state = { mode: 'local', who: null, reads: [], writes: [] }
  const page = await open(state)
  await page.route('**/api/auth/me', route => route.abort('connectionrefused'), { times: 1 })
  await page.goto(`${WEB}/login?next=%2Fwork`)
  await page.getByRole('button', { name: '立即重试' }).waitFor({ timeout: 8000 })
  await page.locator('#login-username').waitFor({ timeout: 12000 })
  check('自动恢复后给出登录表单，不加载任何业务列表', state.meHits === 1 && !state.reads.length && !state.writes.length
    && new URL(page.url()).searchParams.get('next') === '/work', state.reads.join(','))
})

await section('身份服务兼容：仅无错误码的旧接口按关闭登录处理', async () => {
  for (const status of [404, 405]) {
    const page = await open({ mode: 'off', who: null, writes: [] })
    await page.route('**/api/auth/me', route => route.fulfill({ status, json: { detail: '未提供身份接口' } }))
    await page.goto(`${WEB}/apps`)
    await page.locator('[data-auth-off]').waitFor({ timeout: 10000 })
    check(`旧服务 ${status} 仍可进入本地工作区`, await nav(page).locator('a[href="/manage"]').isVisible())
  }
  for (const [status, json] of [[404, { code: 'missing_account' }], [200, {}]]) {
    const state = { mode: 'local', who: 'user', reads: [], writes: [] }
    const page = await open(state)
    await page.route('**/api/auth/me', route => route.fulfill({ status, json }))
    await page.goto(`${WEB}/manage`)
    await page.getByRole('button', { name: '立即重试' }).waitFor({ timeout: 8000 })
    check(`身份不明的响应 ${status} 不能进入管理页`, !await nav(page).count() && !state.reads.length && !state.writes.length)
  }
})

await section('没登录：送到登录页，登录后回原处', async () => {
  const state = { mode: 'local', who: null, writes: [] }
  const page = await open(state)
  await page.goto(`${WEB}/apps?tab=inbox`)
  check('送到 /login 并带上原处', await page.waitForURL(/\/login\?next=%2Fapps%3Ftab%3Dinbox/, { timeout: 15000 }).then(() => true, () => false), page.url())
  await page.locator('[data-login-form]').waitFor({ timeout: 8000 })
  await page.waitForTimeout(500)
  check('进门只认一次人（/auth/me 只请求一次）', state.meHits === 1, `${state.meHits} 次`)
  check('账号密码登录：有表单、没有单点登录按钮', (await page.locator('[data-login-oidc]').count()) === 0)
  check('已有管理员：不给建管理员的表单', (await page.locator('[data-login-bootstrap]').count()) === 0)
  check('登录页不在外壳里（没有导航）', (await nav(page).count()) === 0)
  await page.locator('#login-username').fill('zhangsan')
  await page.locator('#login-password').fill('wrong')
  await page.getByRole('button', { name: '登录' }).click()
  check('密码不对写人话', (await page.locator('[data-login-error]').innerText()).includes('用户名或密码不正确'))
  const tried = state.writes.find((w) => w.path === '/api/auth/login')
  check('登录请求带 X-AgentLab-Request 头', tried?.csrf === '1', String(tried?.csrf))
  check('密码不对不跳走（登录接口自己的 401 不触发跳转）', /\/login/.test(page.url()))
  await page.locator('#login-password').fill('right')
  await page.getByRole('button', { name: '登录' }).click()
  check('登录后回到原处', await page.waitForURL(/\/apps\?tab=inbox/, { timeout: 15000 }).then(() => true, () => false), page.url())
  check('没有未捕获的运行时错误', page.errors.length === 0, page.errors[0] ?? '')
})

await section('新部署：登录页建第一个管理员，建好即登录、回原处', async () => {
  const state = { mode: 'local', who: null, bootstrap: true, writes: [] }
  const page = await open(state)
  await page.goto(`${WEB}/apps`)
  check('送到 /login 并带上原处', await page.waitForURL(/\/login\?next=%2Fapps/, { timeout: 15000 }).then(() => true, () => false), page.url())
  const form = page.locator('[data-login-bootstrap]')
  check('给「建第一个管理员」的表单', await form.waitFor({ timeout: 8000 }).then(() => true, () => false))
  check('不先给登录表单', (await page.locator('[data-login-form]').count()) === 0)
  check('写明这是新部署、建好直接登录', (await form.innerText()).includes('还没有能登录的管理员'))
  const submit = form.getByRole('button', { name: '建立并登录' })
  await page.locator('#boot-username').fill('root')
  await page.locator('#boot-display').fill('管理员甲')
  await page.locator('#boot-password').fill('password-123')
  await page.locator('#boot-confirm').fill('password-124')
  check('两次密码不一致：当场说、不让提交', (await form.locator('[data-login-mismatch]').count()) === 1 && await submit.isDisabled())
  // 已有别的账号的人：展开登录表单，再收回来
  await page.locator('[data-login-have-account]').click()
  check('「已有账号」展开登录表单', await page.locator('[data-login-form]').waitFor({ timeout: 3000 }).then(() => true, () => false)
    && (await page.locator('[data-login-bootstrap]').count()) === 0)
  await page.reload()
  await form.waitFor({ timeout: 8000 })
  await page.locator('#boot-username').fill('root')
  await page.locator('#boot-display').fill('管理员甲')
  await page.locator('#boot-password').fill('password-123')
  await page.locator('#boot-confirm').fill('password-123')
  await submit.click()
  check('建好即登录、回到原处', await page.waitForURL(/\/apps(\?|$)/, { timeout: 15000 }).then(() => true, () => false), page.url())
  const sent = state.writes.find((w) => w.path === '/api/auth/bootstrap')
  const body = JSON.parse(sent?.body || '{}')
  check('请求带用户名、显示名、密码，带 X-AgentLab-Request 头', body.username === 'root' && body.display_name === '管理员甲'
    && body.password === 'password-123' && !('confirm' in body) && sent?.csrf === '1', sent?.body)
  check('没有未捕获的运行时错误', page.errors.length === 0, page.errors[0] ?? '')
})

await section('使用者：业务导航、账户菜单、没有署名框', async () => {
  const state = { mode: 'local', who: 'user', writes: [], legacyJobs: true }
  const page = await open(state)
  const polling = ['/api/jobs/summary', '/api/jobs'].map(path =>
    page.waitForResponse(r => new URL(r.url()).pathname === path, { timeout: 15000 }).catch(() => null))
  await page.goto(`${WEB}/apps`)
  await nav(page).waitFor({ timeout: 15000 })
  await checkNav(page, '使用者只有应用、监控、建模和设置', userNav)
  const jobStatus = (await Promise.all(polling)).map(response => response?.status() ?? 0)
  check('旧服务没有摘要时读取后台任务列表，仍停留在应用页',
    jobStatus.join(',') === '404,200' && new URL(page.url()).pathname === '/apps', jobStatus.join(','))
  check('没有署名入口', (await nav(page).locator('a[href="/settings/prefs"]').count()) === 0)
  check('没有「未开启登录」的说明', (await page.locator('[data-auth-off]').count()) === 0)
  await nav(page).locator('[data-account]').click()
  const menu = page.locator('[data-account-menu]')
  check('账户菜单：显示名、角色', (await menu.innerText()).includes('张三') && (await menu.locator('[data-account-role]').innerText()) === '使用者')
  await page.keyboard.press('Escape')
  await page.goto(`${WEB}/studio`)
  check('看不到的页面送回应用首页', await page.waitForURL(/\/apps(\?|$)/, { timeout: 8000 }).then(() => true, () => false), page.url())
  await page.locator('main').click({ position: { x: 600, y: 400 } }).catch(() => {})
  await page.keyboard.press('Alt+Digit2')
  await page.waitForTimeout(500)
  check('⌥2 切不到编排', !/\/studio/.test(page.url()), page.url())
  await page.goto(`${WEB}/apps/inbox/task_x`)
  await page.locator('[data-task]').waitFor({ timeout: 8000 })
  check('待办卡写登录身份，不写署名', (await page.locator('[data-task-signer]').getAttribute('data-task-signer')) === 'verified'
    && (await page.locator('[data-task-signer]').innerText()).includes('张三（zhangsan）'))
  await nav(page).locator('[data-account]').click()
  await page.locator('[data-logout]').click()
  const loggedOut = await page.waitForURL(/\/login/, { timeout: 15000, waitUntil: 'domcontentloaded' }).then(() => true, () => false)
  check('退出登录回到登录页', loggedOut, loggedOut ? page.url() : `${page.url()} ${await page.locator('body').innerText()}`)
  check('退出没有未捕获的运行时错误', page.errors.length === 0, page.errors.join('；'))
  check('退出请求带 X-AgentLab-Request 头', state.writes.find((w) => w.path === '/api/auth/logout')?.csrf === '1')
})

await section('会话中途失效：401 整页跳登录', async () => {
  const state = { mode: 'local', who: 'user', writes: [] }
  const page = await open(state)
  await page.goto(`${WEB}/apps?tab=apps`)
  await nav(page).waitFor({ timeout: 15000 })
  state.expire = true
  // 点一下触发一次取数；外壳的心跳可能先收到 401、整页已经跳走了，那时点不到也不要紧——要核对的是跳到了哪里
  await page.getByRole('tab', { name: '我发起的' }).click({ timeout: 3000 }).catch(() => {})
  check('任何接口回 401 都跳 /login，带上原处', await page.waitForURL(/\/login\?next=/, { timeout: 15000 }).then(() => true, () => false), page.url())
})

await section('多标签页退出：工作台下次请求时返回登录页', async () => {
  const state = { mode: 'local', who: 'user', writes: [] }
  const apps = await open(state)
  const work = await apps.context().newPage()
  await work.goto(`${WEB}/work`)
  await work.locator('main a[href="/apps/inbox/task_x"]').waitFor({ timeout: 15000 })
  await apps.goto(`${WEB}/apps`)
  await nav(apps).locator('[data-account]').click()
  await apps.locator('[data-logout]').click()
  await apps.locator('#login-username').waitFor({ timeout: 10000 })
  await work.bringToFront()
  await work.locator('#login-username').waitFor({ timeout: 15000 })
  check('其他标签页退出后收起工作台并保留返回地址', !await nav(work).count() && new URL(work.url()).searchParams.get('next') === '/work')
})

await section('搭建者：完整导航、账户菜单', async () => {
  const state = { mode: 'local', who: 'builder', writes: [] }
  const page = await open(state)
  const summary = page.waitForResponse(r => new URL(r.url()).pathname === '/api/jobs/summary').catch(() => null)
  await page.goto(`${WEB}/apps`)
  await nav(page).waitFor({ timeout: 15000 })
  check('搭建者读取任务摘要后仍停留在应用页',
    (await summary)?.status() === 200 && new URL(page.url()).pathname === '/apps')
  await checkNav(page, '搭建者有完整导航，含评测、口径和决策', fullNav)
  await nav(page).locator('[data-account]').click()
  check('账户菜单写搭建者', (await page.locator('[data-account-role]').innerText()) === '搭建者')
})

await section('单点登录：按钮、本地账号收在下面、回调失败的原因', async () => {
  const state = { mode: 'oidc', who: null, writes: [] }
  const page = await open(state)
  await page.goto(`${WEB}/login?next=%2Fapps&error=${encodeURIComponent('身份提供方拒绝了授权')}`)
  const btn = page.locator('[data-login-oidc]')
  await btn.waitFor({ timeout: 15000 })
  check('单点登录按钮带上 next', (await btn.getAttribute('href')) === '/api/auth/oidc/start?next=%2Fapps', await btn.getAttribute('href'))
  check('本地账号收在下面', (await page.locator('[data-login-form]').count()) === 0)
  check('回调失败的原因照写', (await page.locator('[data-login-error]').innerText()).includes('拒绝了授权'))
  await page.goto(`${WEB}/login?next=${encodeURIComponent('//evil.example/x')}`)
  await btn.waitFor({ timeout: 8000 })
  check('站外的 next 不认', (await btn.getAttribute('href')) === '/api/auth/oidc/start?next=%2F', await btn.getAttribute('href'))
})

await section('关登录：登录页回首页、署名入口、说明行', async () => {
  const state = { mode: 'off', who: null, writes: [] }
  const page = await open(state)
  await page.goto(`${WEB}/login`)
  check('/login 回首页', await page.waitForURL(/\/chat/, { timeout: 15000 }).then(() => true, () => false), page.url())
  await nav(page).waitFor({ timeout: 8000 })
  await checkNav(page, '关闭登录时有完整导航', fullNav)
  check('底部是署名入口', (await nav(page).locator('a[href="/settings/prefs"]').count()) === 1)
  check('没有账户菜单', (await nav(page).locator('[data-account]').count()) === 0)
  await page.goto(`${WEB}/apps`)
  check('应用首页挂「未开启登录」的说明', await page.locator('[data-auth-off]').waitFor({ timeout: 8000 }).then(() => true, () => false))
  check('没有未捕获的运行时错误', page.errors.length === 0, page.errors[0] ?? '')
})

await section('使用者问数据（管理员开了）：只取数据源的名字，不取完整列表和表结构', async () => {
  const state = { mode: 'local', who: 'user', chat: true, writes: [], reads: [] }
  const page = await open(state)
  await page.goto(`${WEB}/chat`)
  await nav(page).waitFor({ timeout: 15000 })
  await checkNav(page, '开放问数据后只增加问数据入口', ['问数据:/chat', ...userNav])
  await page.waitForTimeout(1200)
  check('取了数据源的名字', state.reads.includes('/api/datasources/names'), state.reads.filter((x) => x.includes('datasources')).join(','))
  check('没取完整的数据源列表和表结构', !state.reads.some((x) => x === '/api/datasources' || /^\/api\/datasources\/[^/]+\/schema/.test(x)),
    state.reads.filter((x) => x.includes('datasources')).join(','))
  check('没取只给搭建者的目录（工作流、工具、模型接入）', !state.reads.some((x) => /^\/api\/(workflows|tools|providers|skills)$/.test(x)),
    state.reads.filter((x) => /workflows|tools|providers|skills/.test(x)).join(','))
  check('没有未捕获的运行时错误', page.errors.length === 0, page.errors[0] ?? '')
})

for (const who of ['user', 'builder']) {
  await section(`建模空间按权限读取数据源（${who}）`, async () => {
    const page = await open({ mode: 'local', who, writes: [] })
    // 外壳启动时会预载搭建者的目录。先等启动结束，再单独观察建模页发出的请求。
    await page.goto(`${WEB}/apps`)
    await nav(page).waitFor()
    await page.waitForLoadState('networkidle')
    let sourceReads = 0
    await page.route('**/api/datasources', (route) => {
      sourceReads++
      if (who === 'user') return route.fulfill({ status: 403, json: { detail: '没有权限' } })
      return route.fulfill({ json: [{ id: 'support', name: 'support_cases', kind: 'sqlite', enabled: true }] })
    })
    const source = page.getByRole('checkbox', { name: /support_cases/ })
    const notice = page.getByText(/请搭建人员关联数据源/)
    const create = page.getByRole('button', { name: '创建空白建模空间', exact: true })
    let permissions
    await page.route('**/api/modeling/workspaces', async (route) => {
      const allowed = await permissions
      await route.fulfill({ json: { items: [], caller_role: allowed ? 'builder' : 'business_user',
        can_publish: allowed, can_view_technical: allowed } })
    })
    const actions = who === 'user' ? ['进入', '刷新'] : ['进入', '刷新', '重新授权']
    for (const action of actions) {
      const start = sourceReads
      const allowed = action !== '刷新' && who === 'builder'
      // 刷新时让服务端收回建模权限，登录身份仍是上次读到的搭建者。
      let release
      permissions = new Promise((resolve) => { release = resolve })
      const requested = page.waitForRequest('**/api/modeling/workspaces', { timeout: 6000 })
      if (action === '进入') {
        await professionalNavigation(page)
        await nav(page).locator('a[href="/modeling"]').click()
        await page.getByRole('button', { name: '新建建模空间', exact: true }).click()
      } else await page.getByRole('button', { name: '刷新', exact: true }).click()
      await requested
      check(`${action}时权限未确认，不请求数据源、不保留选项、不提交`,
        sourceReads === start && !await source.count() && await create.isDisabled())
      release(allowed)
      await (allowed ? source : notice).waitFor({ timeout: 6000 })
      if (allowed) {
        check(`${action}后不沿用以前选中的数据源`, !await source.isChecked())
        await source.check()
        check('获准搭建者能选择已保存的数据源', sourceReads === start + 1 && await source.isChecked())
      } else {
        check(`${action}后无技术权限，只允许创建空白空间`,
          sourceReads === start && !await source.count() && await create.isEnabled())
      }
    }
    check('没有未捕获的运行时错误', page.errors.length === 0, page.errors[0] ?? '')
  })
}

await section('使用者的设置页：只剩偏好设置和通知，换主题只存本机', async () => {
  const state = { mode: 'local', who: 'user', writes: [], reads: [] }
  const page = await open(state)
  await page.goto(`${WEB}/settings`)
  await page.locator('[role=tab]').first().waitFor({ timeout: 15000 })
  const tabs = (await page.locator('[role=tab]').allInnerTexts()).map((t) => t.trim())
  check('页签只剩偏好设置和通知', tabs.length === 2 && tabs.some((t) => t.includes('偏好')) && tabs.some((t) => t.includes('通知')), tabs.join(' | '))
  await page.getByRole('radio', { name: /深色/ }).click()
  await page.waitForTimeout(400)
  check('换主题不往服务端写', !state.writes.some((w) => w.path === '/api/settings'), state.writes.map((w) => w.path).join(','))
  check('不提示「未能保存到设置」', !(await page.locator('body').innerText()).includes('未能保存到设置'))
  check('启动时也不去读服务端的设置', !state.reads.includes('/api/settings'))
})

await section('使用者：个人应用开关关着时没有新建入口，开着时有「新建应用」和「我的应用」', async () => {
  // 关着：首页没有「新建应用」，也没有「我的应用」一组；直接打开新建页写明管理员还没开放；进不了蓝图页
  const off = { mode: 'local', who: 'user', personal: false, apps: [SHARED_APP], writes: [] }
  const page = await open(off)
  await page.goto(`${WEB}/apps?tab=apps`)
  await page.locator('[data-app="app_weekly"]').waitFor({ timeout: 15000 })
  check('关着：页头没有「新建应用」', await page.locator('[data-app-create]').count() === 0)
  check('……没有「我的应用」一组', await page.locator('[data-app-group="personal"]').count() === 0)
  await page.goto(`${WEB}/apps/create`)
  await page.getByText('管理员还没有开放个人应用', { exact: true }).waitFor({ timeout: 8000 })
  check('……打开新建页：写明管理员还没有开放个人应用，不给起点', (await page.locator('[data-new-app]').getAttribute('data-new-app')) === 'none'
    && (await page.locator('main').innerText()).includes('管理员还没有开放个人应用'))
  await page.goto(`${WEB}/blueprints/bp_mine`)
  check('……进不了蓝图页（送回应用首页）', await page.waitForURL(/\/apps(\?|$)/, { timeout: 8000 }).then(() => true, () => false), page.url())
  check('没有未捕获的运行时错误', page.errors.length === 0, page.errors[0] ?? '')

  // 开着：页头有「新建应用」（建的是个人应用），自己的个人应用单列「我的应用」；能进自己的蓝图页
  const on = { mode: 'local', who: 'user', personal: true, apps: [MY_APP, SHARED_APP], writes: [] }
  const p2 = await open(on)
  await p2.goto(`${WEB}/apps?tab=apps`)
  const mine = p2.locator('[data-app-group="personal"]')
  check('开着：自己的个人应用单列「我的应用」', await mine.waitFor({ timeout: 15000 }).then(() => true, () => false)
    && await mine.locator('[data-app="app_mine"]').count() === 1)
  check('……共享的应用另列一组', await p2.locator('[data-app-group="shared"] [data-app="app_weekly"]').count() === 1)
  const create = p2.locator('[data-app-create]')
  check('……页头有「新建应用」，建的是个人应用', await create.count() === 1 && (await create.getAttribute('data-app-create')) === 'personal'
    && (await create.getAttribute('href')) === '/apps/create', String(await create.getAttribute('data-app-create').catch(() => '')))
  await p2.goto(`${WEB}/apps/create`)
  await p2.locator('[data-new-app]').waitFor({ timeout: 8000 })
  check('……新建页按个人应用给起点', (await p2.locator('[data-new-app]').getAttribute('data-new-app')) === 'personal'
    && await p2.locator('[data-new-app-personal]').count() === 1)
  await p2.goto(`${WEB}/blueprints/bp_mine`)
  await p2.waitForTimeout(800)
  check('……能进自己的蓝图页', /\/blueprints\/bp_mine/.test(p2.url()), p2.url())
  check('没有未捕获的运行时错误', p2.errors.length === 0, p2.errors[0] ?? '')
})

await browser.close()
console.log(failed ? `\n✗ ${failed} 项未通过` : '\n✓ 全部通过')
process.exit(failed ? 1 : 0)
