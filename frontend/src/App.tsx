import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import type { ComponentType, ReactNode, RefObject } from 'react'
import { Link, NavLink, Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { Bell, BellOff, LogOut, Moon, RotateCw, Sun, UserRound } from 'lucide-react'
import clsx from 'clsx'
import { resolveBootSession } from './store/authSession'
import { CATALOG_TIMEOUT_MS, catalogListState, useCatalog, useOnReconnect } from './store/catalog'
import type { CatalogCheck } from './store/catalog'
import { ErrorBoundary, Kbd, OfflineBanner, Spinner, StatusBadge, isComposing, toast, useTicker } from './components/ui'
import { BackgroundTasksPopover } from './components/BackgroundTasksPopover'
import { useBackgroundTasks } from './store/backgroundTasks'
import { ariaShortcut, isTypingTarget, matchShortcut } from './lib/keys'
import { formatDateTime, formatDuration, formatRelative, shortId } from './lib/format'
import { humanizeError } from './lib/errors'
import type { useStudio as UseStudioHook } from './store/studio'
import type { useChat as UseChatHook } from './store/chat'
import type { useConversations as UseConversationsHook } from './store/conversations'
import type { isActivePhase as IsActivePhaseFn } from './run/trace'
import type { Attention, FaviconDot } from './lib/notify'


// 页面按需加载；外壳和导航始终可用，加载失败由现有错误边界提供恢复入口。
const ChatPage = lazy(() => import('./pages/ChatPage').then((module) => ({ default: module.ChatPage })))
const WorkPage = lazy(() => import('./pages/WorkPage').then(m => ({ default: m.WorkPage })))
const StudioPage = lazy(() => import('./pages/StudioPage').then((module) => ({ default: module.StudioPage })))
const RunsPage = lazy(() => import('./pages/RunsPage').then((module) => ({ default: module.RunsPage })))
const ComparePage = lazy(() => import('./pages/runs/ComparePage').then((module) => ({ default: module.ComparePage })))
const DataPage = lazy(() => import('./pages/DataPage').then((module) => ({ default: module.DataPage })))
const CatalogPage = lazy(() => import('./pages/catalog/CatalogPage').then((module) => ({ default: module.CatalogPage })))
const ToolsPage = lazy(() => import('./pages/ToolsPage').then((module) => ({ default: module.ToolsPage })))
const KnowledgePage = lazy(() => import('./pages/KnowledgePage').then((module) => ({ default: module.KnowledgePage })))
const SettingsPage = lazy(() => import('./pages/SettingsPage').then((module) => ({ default: module.SettingsPage })))
const SchedulesPage = lazy(() => import('./pages/schedules/SchedulesPage').then((module) => ({ default: module.SchedulesPage })))
const EvalsPage = lazy(() => import('./pages/evals/EvalsPage').then((module) => ({ default: module.EvalsPage })))
const CaliberCatalog = lazy(() => import('./pages/ledger/CaliberCatalog').then((module) => ({ default: module.CaliberCatalog })))
const DefinitionDirectory = lazy(() => import('./pages/ledger/DefinitionGuide').then(m => ({ default: m.DefinitionDirectory })))
const CaliberDrafts = lazy(() => import('./pages/ledger/CaliberDrafts').then((module) => ({ default: module.CaliberDrafts })))
const DecisionsHome = lazy(() => import('./pages/decisions/DecisionsHome').then((module) => ({ default: module.DecisionsHome })))
const DecisionsOverview = lazy(() => import('./pages/decisions/DecisionsOverview').then((module) => ({ default: module.DecisionsOverview })))
const WorksheetView = lazy(() => import('./pages/decisions/WorksheetView').then((module) => ({ default: module.WorksheetView })))
const DecisionDetail = lazy(() => import('./pages/decisions/DecisionDetail').then((module) => ({ default: module.DecisionDetail })))
const ModelLibrary = lazy(() => import('./pages/decisions/ModelLibrary').then((module) => ({ default: module.ModelLibrary })))
const MonitoringBriefingPage = lazy(() => import('./pages/monitoring/MonitoringBriefingPage').then((module) => ({ default: module.MonitoringBriefingPage })))
const MonitoringMaintenancePage = lazy(() => import('./pages/monitoring/MonitoringMaintenancePage').then(m => ({ default: m.MonitoringMaintenancePage })))
const MonitoringWatchesPage = lazy(() => import('./pages/monitoring/MonitoringWatchesPage').then((module) => ({ default: module.MonitoringWatchesPage })))
const MonitoringReplayPage = lazy(() => import('./pages/monitoring/MonitoringReplayPage').then((module) => ({ default: module.MonitoringReplayPage })))
const MonitoringIncidentsPage = lazy(() => import('./pages/monitoring/MonitoringIncidentsPage').then((module) => ({ default: module.MonitoringIncidentsPage })))
const MonitoringAttributionDetailPage = lazy(() => import('./pages/monitoring/MonitoringAttributionDetailPage').then((module) => ({ default: module.MonitoringAttributionDetailPage })))
const MonitoringPlansPage = lazy(() => import('./pages/monitoring/MonitoringPlansPage').then((module) => ({ default: module.MonitoringPlansPage })))
const MonitoringReviewsPage = lazy(() => import('./pages/monitoring/MonitoringReviewsPage').then((module) => ({ default: module.MonitoringReviewsPage })))
const MonitoringWeeklyReportPage = lazy(() => import('./pages/monitoring/MonitoringWeeklyReportPage').then((module) => ({ default: module.MonitoringWeeklyReportPage })))
const ModelingWorkspacePage = lazy(() => import('./pages/modeling/ModelingWorkspacePage').then((module) => ({ default: module.ModelingWorkspacePage })))
const NotFound = lazy(() => import('./pages/NotFound').then((module) => ({ default: module.NotFound })))
const AppsHome = lazy(() => import('./pages/apps/AppsHome').then((module) => ({ default: module.AppsHome })))
const AppPage = lazy(() => import('./pages/apps/AppPage').then((module) => ({ default: module.AppPage })))
const EntryPage = lazy(() => import('./pages/apps/EntryPage').then((module) => ({ default: module.EntryPage })))
const InstancePage = lazy(() => import('./pages/apps/InstancePage').then((module) => ({ default: module.InstancePage })))
const TaskPage = lazy(() => import('./pages/apps/TaskPage').then((module) => ({ default: module.TaskPage })))
const AppEditor = lazy(() => import('./pages/apps/edit/AppEditor').then((module) => ({ default: module.AppEditor })))
const NewAppStart = lazy(() => import('./pages/blueprints/NewAppStart').then((module) => ({ default: module.NewAppStart })))
const BlueprintPage = lazy(() => import('./pages/blueprints/BlueprintPage').then((module) => ({ default: module.BlueprintPage })))
const LoginPage = lazy(() => import('./pages/LoginPage').then((module) => ({ default: module.LoginPage })))
const SharePage = lazy(() => import('./pages/apps/SharePage').then((module) => ({ default: module.SharePage })))

/** 身份请求超过这个时间就显示恢复入口。确认身份后才加载目录。 */
const AUTH_WAIT_MS = 2500

/** 页面开始加载外壳的时刻（头一回取目录的卡住从这里算，见 useStalledChecks） */
const BOOT_AT = typeof performance !== 'undefined' ? performance.now() : 0
/** 头一回取目录还没有着落 */
let bootLoad = true

/**
 * 分享页（/s#<分享 key>，04 细案 C2）不在外壳里，比登录页还早一步分开：拿到链接的人没有登录这回事，外壳的认人、取目录、
 * 心跳、读主题一样都不做（开了登录时它们会 401，再被请求层送去登录页）。整页加载时定一次：分享页上没有通往外壳的链接
 */
const SHARE_PAGE = typeof window !== 'undefined' && window.location.pathname === '/s'

export default function App() {
  return SHARE_PAGE ? <Suspense fallback={<PageLoading />}><SharePage /></Suspense> : <ShellGate />
}

function PageLoading() {
  return <div role="status" aria-live="polite" className="flex h-full min-h-40 items-center justify-center gap-2 text-sm text-dim">
    <Spinner />正在加载页面…
  </div>
}

/**
 * 登录门禁与主工作区外壳按需分片：/login 与 /s 不拉取编排画布、问数据、目录及全局命令依赖。
 */
function ShellGate() {
  const location = useLocation()
  const navigate = useNavigate()
  const [status, setStatus] = useState<'loading' | 'slow' | 'failed' | 'login' | 'ready'>('loading')
  const [attempt, setAttempt] = useState(0)
  const retry = () => {
    setStatus('loading')
    setAttempt((n) => n + 1)
  }

  // 身份服务可能单独不可用，等目录重连未必能等到。失败时独立重试，手动重试和网络恢复都无需等下一轮。
  useEffect(() => {
    if (status !== 'failed') return
    const timer = window.setTimeout(retry, Math.min(30_000, 4000 * 2 ** attempt))
    window.addEventListener('online', retry)
    return () => {
      window.clearTimeout(timer)
      window.removeEventListener('online', retry)
    }
  }, [status, attempt])

  useEffect(() => {
    let cancelled = false
    void (async () => {
      const { authMod, me, loading } = await resolveBootSession(AUTH_WAIT_MS)
      if (cancelled) return
      if (me === undefined) setStatus('slow')
      const who = me === undefined ? await loading : me
      if (cancelled) return
      if (!who) {
        setStatus('failed')
        return
      }
      if (authMod.needsLogin(who)) {
        setStatus('login')
        if (window.location.pathname !== '/login') navigate(authMod.loginUrl(), { replace: true })
      } else setStatus('ready')
    })()
    return () => { cancelled = true }
    // 只在启动和重试时认人。登录、退出都整页重新加载。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [attempt])

  if (status === 'slow' || status === 'failed') {
    const slow = status === 'slow'
    return <main className="flex h-full items-center justify-center overflow-auto bg-bg p-6" data-auth-check={status}>
      <div className="max-w-sm space-y-3 text-center">
        <h1 role={slow ? 'status' : 'alert'} className="text-base font-semibold text-fg">
          {slow ? '确认登录状态比平时慢' : '暂时无法确认登录状态'}
        </h1>
        <p className="text-sm text-dim">{slow
          ? '正在等待服务端确认你的访问权限。你可以继续等待或重新加载页面。'
          : '请检查网络连接。系统会自动重试，确认权限后会继续打开原页面。'}</p>
        <button type="button" className="btn btn-primary" onClick={slow ? () => window.location.reload() : retry}>
          <RotateCw size={14} aria-hidden />{slow ? '重新加载页面' : '立即重试'}
        </button>
      </div>
    </main>
  }
  if (status === 'loading') return <PageLoading />
  // 将等待分片的边界放在门禁内，避免外壳挂起再恢复时重复触发身份请求。
  return <Suspense fallback={<PageLoading />}>
    {location.pathname === '/login' ? <LoginPage /> : status === 'ready' ? <LazyWorkspaceShell /> : <PageLoading />}
  </Suspense>
}

interface WorkspaceDeps {
  useStudio: typeof UseStudioHook
  useChat: typeof UseChatHook
  useConversations: typeof UseConversationsHook
  isActivePhase: typeof IsActivePhaseFn
}

let workspaceDepsPromise: Promise<WorkspaceDeps> | null = null

function loadWorkspaceDeps(): Promise<WorkspaceDeps> {
  if (!workspaceDepsPromise) {
    workspaceDepsPromise = Promise.all([
      import('./store/studio'),
      import('./store/chat'),
      import('./store/conversations'),
      import('./run/trace'),
    ]).then(([studioMod, chatMod, convMod, traceMod]) => ({
      useStudio: studioMod.useStudio,
      useChat: chatMod.useChat,
      useConversations: convMod.useConversations,
      isActivePhase: traceMod.isActivePhase,
    }))
  }
  return workspaceDepsPromise
}

async function loadShellComponent(): Promise<{ default: ComponentType }> {
  const [
    authMod,
    clientMod,
    sharedMod,
    logoMod,
    shellCommandsMod,
    themeMod,
    notifyMod,
    leaveMod,
    actorMod,
    termsMod,
  ] = await Promise.all([
    import('./store/auth'),
    import('./api/client'),
    import('./pages/blueprints/shared'),
    import('./components/Logo'),
    // 注册键盘快捷键时搜索框也要能立即挂载，首次打开期间输入的字不能落到旧页面。
    import('./components/CommandPalette'),
    import('./lib/theme'),
    import('./lib/notify'),
    import('./lib/leave'),
    import('./lib/actor'),
    import('./lib/terms'),
  ])

  const { atLeast, authSettled, loginOn, needsLogin, prefsLocalOnly, principalName, useAuth } = authMod
  const { ApiError, NETWORK_MESSAGE, api } = clientMod
  const { personalAppsOn } = sharedMod
  const { Logo } = logoMod
  const {
    CommandPalette, ShortcutHelp, PAGES, flushThemePref, openShortcutHelp, toggleCommandPalette, toggleNotify,
    toggleTheme, usePages, useTheme, visiblePages, navigationPages, waitedFor,
  } = shellCommandsMod
  const { applyTheme, normalizeTheme } = themeMod
  const { composeTitle, flagAttention, notifyInBackground, notifySupported, paintFavicon, useSignals } = notifyMod
  const { useLeaveBlocker } = leaveMod
  const { useLocalActor } = actorMod
  const { APP_TEXT, AUTH_MODE_LABEL, AUTH_TEXT, ROLE_LABEL, RUN_COMPARE_TEXT, TASK_NOTIFY_TEXT, runName } = termsMod

  const LazyBrandLink = lazy(() => loadWorkspaceDeps().then((deps) => ({
    default: function LiveBrandLink() {
      const studio = useStudioActivity(deps.useStudio)
      const chat = useChatActivity(deps.useChat)
      return <BrandLink live={studio.startsWith('run') || chat === 'run'} />
    },
  })))

  const LazyShellSignals = lazy(() => loadWorkspaceDeps().then((deps) => ({
    default: function ConnectedShellSignals() {
      return <ShellSignals {...deps} />
    },
  })))

  function Shell() {
    const loaded = useCatalog((s) => s.loaded)
    const backend = useCatalog((s) => s.backend)
    const everOk = useCatalog((s) => s.lastOkAt != null)
    const allFailed = useCatalog((s) => s.checks.length > 0 && s.checks.every((c) => c.state === 'error'))
    const location = useLocation()
    const [offlineOk, setOfflineOk] = useState(false)

    useEffect(() => {
      void useCatalog.getState().refresh()
    }, [])

    // 连着时每 4 秒拉一次待审批和待办数，顺带当心跳；断开后的退避重试由 catalog 自己排。没登录时不拉
    const signedOut = useAuth((s) => needsLogin(s.me))
    useEffect(() => (signedOut ? undefined : useCatalog.getState().startHeartbeat()), [signedOut])
    const roleRedirect = useRoleRedirect()

    // 主题的真源在后端设置里。启动时没连上就等恢复再读一次，不然这次会话一直用缓存。
    // 读到过、或者人在这台设备上换过（导航、⌘K 都派发 agentlab:theme），就不再读，
    // 路上的那一次读回来也不应用：断线时换的主题不能在重连时被服务端的旧值翻回去
    // 开了登录、又不是管理员（D-s）：主题只存本机，不读服务端那份全站共用的（使用者也读不到），先等认出人再决定
    const themeSettled = useRef(false)
    const loadTheme = () => {
      if (themeSettled.current) return
      void authSettled().then((me) => {
        if (themeSettled.current) return
        if (prefsLocalOnly(me)) { themeSettled.current = true; return }
        api.settings.get().then((s) => {
          if (themeSettled.current) return
          themeSettled.current = true
          applyTheme(normalizeTheme(s?.ui?.theme))
        }).catch(() => {})
      })
    }
    useEffect(loadTheme, [])
    useEffect(() => {
      const onLocal = () => { themeSettled.current = true }
      window.addEventListener('agentlab:theme', onLocal)
      return () => window.removeEventListener('agentlab:theme', onLocal)
    }, [])
    // 断线时换的那一下当时没存上：恢复后补存，而不是去读服务端
    useOnReconnect(() => { if (!flushThemePref()) loadTheme() })

    // 在 App 这一层算，从启动那一刻起计时：从启动页「先进去看看」时已经卡了好几秒，
    // 进门那一下就得是琥珀，不能进了门再从头等
    const stalled = useStalledChecks()

    // 从没连上过就断着：停在启动页说清楚原因，而不是放人进去看一屏「还没有…」
    const offlineAtBoot = !everOk && (backend === 'down' || (allFailed && backend === 'checking'))
    const booting = !offlineOk && (!loaded || offlineAtBoot)
    // 启动页的清单自己会说哪几项还在等、哪几项失败了；进了外壳才需要当面提醒
    useCatalogWarning(stalled, !booting && location.pathname !== '/login')
    if (booting) return <BootScreen onEnterOffline={() => setOfflineOk(true)} />

    return (
      // 横向裁掉：导航项的悬停提示（不可见时也占位）在窄屏上伸出视口，整页就能左右滚出一块空白。clip 不建滚动容器，
      // 粘性定位和纵向都照旧
      <div className="flex h-full overflow-x-clip">
        <Nav stalled={stalled} />

        <main className="flex min-w-0 flex-1 flex-col">
          {/* 横幅必须是 main 的第一个孩子：它把自己的高度写给 toast，toast 才会跟着下移 */}
          <OfflineBanner />
          <div className="relative min-h-0 flex-1">
            {/* 「在看哪个」属于 URL，不属于 store。
                每页写成两条显式路由（带 id / 不带 id），而不是可选参数 `:id?`：
                「没带 id」是真要单独处理的一种情况（落到上次那个、或列表第一个），
                藏在一个问号里下次就没人记得它存在了。
                导航高亮不用动——NavLink 默认前缀匹配，/chat/abc 照样点亮「问数据」。*/}
            <ErrorBoundary resetKey={location.pathname}>
              {/* 开了登录的使用者只到得了「应用」和「设置」：别的地址（旧书签、手输）送回应用首页 */}
              {roleRedirect ? <Navigate to={roleRedirect} replace /> : (
              <Suspense fallback={<PageLoading />}><Routes>
                {/* 默认落到对话页：多数人要的是答案，画布留给要自己编排的人。使用者落到应用首页 */}
                <Route path="/" element={<HomeRedirect />} />
                <Route path="/work" element={<WorkPage />} />
                <Route path="/manage" element={<WorkPage management />} />
                <Route path="/chat" element={<ChatPage />} />
                <Route path="/chat/:conversationId" element={<ChatPage />} />
                <Route path="/studio" element={<StudioPage />} />
                <Route path="/studio/:workflowId" element={<StudioPage />} />
                <Route path="/runs" element={<RunsPage />} />
                {/* 固定路径写在 /runs/:runId 前面：读的人一眼看出 compare 不是运行 id */}
                <Route path="/runs/compare" element={<ComparePage />} />
                <Route path="/runs/:runId" element={<RunsPage />} />
                <Route path="/data" element={<DataPage />} />
                <Route path="/data/:tab" element={<DataPage />} />
                {/* 数据源的数据目录：两段以上的 /data 地址不会落到上面的标签页 */}
                <Route path="/data/catalog/:sourceId" element={<CatalogPage />} />
                <Route path="/data/catalog/:sourceId/:table" element={<CatalogPage />} />
                <Route path="/tools" element={<ToolsPage />} />
                <Route path="/tools/:tab" element={<ToolsPage />} />
                <Route path="/tools/:tab/:id" element={<ToolsPage />} />
                <Route path="/knowledge" element={<KnowledgePage />} />
                <Route path="/knowledge/:tab" element={<KnowledgePage />} />
                <Route path="/knowledge/:tab/:id" element={<KnowledgePage />} />
                <Route path="/schedules" element={<SchedulesPage />} />
                <Route path="/schedules/:id" element={<SchedulesPage />} />
                {/* 评测：/evals 题集列表，/evals/signals、/evals/snapshots 两个页签，/evals/suites/:id 题集，/evals/runs/:id 一次评测 */}
                <Route path="/evals" element={<EvalsPage />} />
                <Route path="/evals/:section" element={<EvalsPage />} />
                <Route path="/evals/:section/:id" element={<EvalsPage />} />
                <Route path="/ledger/calibers" element={<CaliberCatalog />} />
                <Route path="/metrics" element={<DefinitionDirectory />} />
                {/* 从业务文档起草口径：草稿只到定义为止，取数路径接一次真实运行 */}
                <Route path="/ledger/drafts" element={<CaliberDrafts />} />
                {/* 企业决策智能：统一入口、管理概览、路径 A 假设推演工作表、受管模型库与路径 B 决策详情 */}
                <Route path="/decisions" element={<DecisionsHome />} />
                <Route path="/decisions/overview" element={<DecisionsOverview />} />
                <Route path="/decisions/new" element={<DecisionsHome />} />
                <Route path="/decisions/models" element={<ModelLibrary />} />
                <Route path="/decisions/worksheets/:worksheetId" element={<WorksheetView />} />
                <Route path="/decisions/:decisionId" element={<DecisionDetail />} />
                {/* 智能监控：经营简报、指标跟踪、历史回放、异常中心、归因分析详情、复核记录与分析周报 */}
                <Route path="/monitoring" element={<MonitoringBriefingPage />} />
                <Route path="/monitoring/maintenance" element={<MonitoringMaintenancePage />} />
                <Route path="/monitoring/watches" element={<MonitoringWatchesPage />} />
                <Route path="/monitoring/watches/:watchId/replay" element={<MonitoringReplayPage />} />
                <Route path="/monitoring/incidents" element={<MonitoringIncidentsPage />} />
                <Route path="/monitoring/incidents/:incidentId" element={<MonitoringAttributionDetailPage />} />
                <Route path="/monitoring/attribution" element={<MonitoringAttributionDetailPage />} />
                <Route path="/monitoring/checks/:runId" element={<MonitoringAttributionDetailPage />} />
                <Route path="/monitoring/plans/:planId?" element={<MonitoringPlansPage />} />
                <Route path="/monitoring/reviews" element={<MonitoringReviewsPage />} />
                <Route path="/monitoring/reports" element={<MonitoringWeeklyReportPage />} />
                {/* AI 业务建模与日常维护中心 */}
                <Route path="/modeling" element={<ModelingWorkspacePage />} />
                <Route path="/modeling/:workspaceId" element={<ModelingWorkspacePage />} />
                {/* 旧 Harness 孤岛地址平滑重定向回「问数据」 */}
                <Route path="/harness" element={<Navigate to="/chat" replace />} />
                <Route path="/harness/:sessionId" element={<Navigate to="/chat" replace />} />
                {/* 应用：固定路径（inbox）写在 /apps/:appId 前面，读的人一眼看出它不是应用 id */}
                <Route path="/apps" element={<AppsHome />} />
                {/* 要在 /apps/:appId 之前：create 不是应用 id */}
                <Route path="/apps/create" element={<NewAppStart />} />
                <Route path="/blueprints/:blueprintId" element={<BlueprintPage />} />
                <Route path="/blueprints/:blueprintId/:section" element={<BlueprintPage />} />
                <Route path="/apps/inbox/:taskId" element={<TaskPage />} />
                <Route path="/apps/:appId" element={<AppPage />} />
                <Route path="/apps/:appId/p/:pageId" element={<AppPage />} />
                <Route path="/apps/:appId/new/:entryId" element={<EntryPage />} />
                <Route path="/apps/:appId/i/:runId" element={<InstancePage />} />
                <Route path="/apps/:appId/edit" element={<AppEditor />} />
                <Route path="/apps/:appId/edit/:section" element={<AppEditor />} />
                {/* /login 不在这里：它不在外壳里，App 开头就单独画了 */}
                {/* 数据源搬到了顶级「数据」页；旧书签和各处「去设置 → 数据源」的链接还在 */}
                <Route path="/settings/datasources" element={<Navigate to="/data" replace />} />
                <Route path="/settings" element={<SettingsPage />} />
                <Route path="/settings/:tab" element={<SettingsPage />} />
                <Route path="*" element={<NotFound />} />
              </Routes></Suspense>
              )}
            </ErrorBoundary>
          </div>
        </main>

        <CommandPalette />
        <ShortcutHelp />
        <ShellKeys />
        <Suspense fallback={null}><LazyShellSignals /></Suspense>
        <LeaveBlocker />
      </div>
    )
  }

  /** 首页：使用者（开了登录的 user 角色）落到应用首页，其余落到问数据 */
  function HomeRedirect() {
    const me = useAuth((s) => s.me)
    return <Navigate to={loginOn(me) && !atLeast(me, 'builder') ? '/apps' : '/chat'} replace />
  }

  /** 使用者到了看不到的页面：送回应用首页。搭建者以上、关登录时不管 */
  function useRoleRedirect(): string | null {
    const me = useAuth((s) => s.me)
    const { pathname } = useLocation()
    if (!loginOn(me) || atLeast(me, 'builder') || pathname === '/') return null
    // 个人蓝图：管理员开了个人应用时，使用者能进自己的蓝图页。它不是导航页，不在页面目录里
    if (personalAppsOn(me) && pathname.startsWith('/blueprints/')) return null
    // 企业决策审批深链：普通审批人可从待办卡直达单笔决策的审批与证据视图
    if (pathname.startsWith('/decisions/')) return null
    if (pathname === '/monitoring/maintenance' || pathname.startsWith('/monitoring/maintenance/')) return '/monitoring'
    const ok = visiblePages(me).some((p) => pathname === p.to || pathname.startsWith(`${p.to}/`))
    return ok ? null : '/apps'
  }

  // -------------------------------------------------------------------------
  // 全局快捷键
  // -------------------------------------------------------------------------

  /**
   * 离开前确认的那一个 blocker（lib/leave）：导航、链接、⌘K、⌥ 数字、浏览器后退，
   * 换页都先经过页面登记的守卫。单独成一个组件，blocker 变了只重绘它
   */
  function LeaveBlocker() {
    useLeaveBlocker()
    return null
  }

  /** 启动页上不挂：那时按下的 ⌘K 会在加载完之后才突然弹出面板 */
  function ShellKeys() {
    const navigate = useNavigate()
    const navRef = useRef(navigate)
    navRef.current = navigate

    useEffect(() => {
      // 捕获阶段注册：比各页面自己挂在 window 上的监听先到，? 只弹一层
      const onKey = (e: KeyboardEvent) => {
        if (e.defaultPrevented || isComposing(e)) return
        // 别的弹窗开着时键盘归它：在弹窗上再叠一层命令面板，Esc 该关谁就乱了
        const modal = document.querySelector('[aria-modal="true"]:not([data-command-palette])')
        if (matchShortcut(e, 'Mod+K')) {
          if (modal) return
          e.preventDefault()
          // 按住不放会连发：面板开了又关、关了又开
          if (!e.repeat) toggleCommandPalette()
          return
        }
        // 其余的都让给打字：输入框里的 ? 是问号，⌥1 在 Mac 上是「¡」
        if (modal || document.querySelector('[data-command-palette]') || isTypingTarget(e.target)) return
        if (matchShortcut(e, '?')) {
          e.preventDefault()
          e.stopPropagation()
          openShortcutHelp()
          return
        }
        if (matchShortcut(e, 'Alt+J')) {
          e.preventDefault()
          e.stopPropagation()
          useBackgroundTasks.getState().togglePopover()
          return
        }
        const page = visiblePages(useAuth.getState().me).find((p) => matchShortcut(e, p.shortcut))
        if (page) {
          e.preventDefault()
          // 有没保存的改动时由 LeaveBlocker 先问，这里照常跳
          navRef.current(page.to)
        }
      }
      window.addEventListener('keydown', onKey, true)
      return () => window.removeEventListener('keydown', onKey, true)
    }, [])
    return null
  }

  // -------------------------------------------------------------------------
  // 导航
  // -------------------------------------------------------------------------

  /** 悬停提示：挂在导航右侧，读屏不念（导航项自己有文字，提示只是补充） */
  function Tip({ children, badge = false }: { children: ReactNode; badge?: boolean }) {
    return (
      <span
        aria-hidden
        className={clsx(
          'pointer-events-none invisible absolute left-full top-1/2 z-40 ml-2.5 flex -translate-y-1/2 items-center gap-2',
          'whitespace-nowrap rounded-md border bg-elev px-2 py-1 text-xs font-normal text-fg opacity-0 shadow-elev-2',
          'transition-opacity duration-150',
          badge
            ? 'group-hover/badge:visible group-hover/badge:opacity-100 group-focus-visible/badge:visible group-focus-visible/badge:opacity-100'
            : 'group-hover:visible group-hover:opacity-100 group-hover:delay-300 group-focus-visible:visible group-focus-visible:opacity-100',
        )}
      >
        {children}
      </span>
    )
  }

  /** 有没有运行在跑：品牌标的起点节点亮起、标题加前缀都看它 */
  function useStudioActivity(useStudio: typeof UseStudioHook): string {
    return useStudio((s) => {
      if (s.runPhase === 'running' || s.runPhase === 'queued') {
        const total = s.trace.nodesTotal ?? s.nodes.length
        let done = 0
        for (const n of Object.values(s.trace.nodes)) if (n.state === 'done' || n.state === 'skipped') done++
        return total ? `run:${Math.min(done, total)}/${total}` : 'run'
      }
      return s.copilot.active ? 'gen' : ''
    })
  }

  function useChatActivity(useChat: typeof UseChatHook): '' | 'run' | 'gen' {
    return useChat((s) => {
      let gen = false
      for (const turns of Object.values(s.byConversation)) {
        for (const t of turns) {
          if (t.phase === 'running') return 'run'
          if (t.phase === 'planning' || t.phase === 'building') gen = true
        }
      }
      return gen ? 'gen' : ''
    })
  }

  function BrandLink({ live }: { live: boolean }) {
    return (
      <Link
        to="/"
        aria-label={live ? 'AgentLab 首页（有运行正在进行）' : 'AgentLab 首页'}
        className="group relative mx-auto mb-2 mt-3 flex h-10 w-10 shrink-0 items-center justify-center rounded-lg outline-none hover:bg-hover focus-visible:ring-2 focus-visible:ring-[var(--accent)] [@media(max-height:860px)]:my-0 [@media(max-height:860px)]:h-6"
      >
        <Logo size={22} live={live} className="text-accent" title="" />
        <Tip>
          <span className="font-semibold">AgentLab</span>
          <span className="text-faint">受限动态编排{live ? ' · 有运行正在进行' : ''}</span>
        </Tip>
      </Link>
    )
  }

  function Nav({ stalled }: { stalled: CatalogCheck[] }) {
    const me = useAuth((s) => s.me)
    const key = 'agentlab.navigation.' + JSON.stringify([me?.mode, me?.username])
    return <Navigation key={key} preferenceKey={key} stalled={stalled} builder={atLeast(me, 'builder')} />
  }

  function Navigation({ stalled, preferenceKey, builder }: {
    stalled: CatalogCheck[]; preferenceKey: string; builder: boolean
  }) {
    const [professional, setProfessional] = useState(() => {
      try { return sessionStorage.getItem(preferenceKey) === 'professional' } catch { return false }
    })
    const pages = navigationPages(usePages(), professional)
    const switchView = () => {
      setProfessional(!professional)
      try { sessionStorage.setItem(preferenceKey, professional ? 'daily' : 'professional') }
      catch { /* Keep the switch usable with storage disabled. */ }
    }
    // 导航项按可用高度均分收缩，底部任务和遥测始终留在视口内。提示和浮层向侧面展开。
    return (
      <nav aria-label="主导航" className="relative z-30 flex w-16 shrink-0 flex-col border-r bg-panel">
        <Suspense fallback={<BrandLink live={false} />}>
          <LazyBrandLink />
        </Suspense>
        <button type="button" className="mx-1 mb-1 h-6 shrink-0 [@media(max-height:860px)]:mb-0 rounded-md border bg-elev text-2xs text-dim hover:bg-hover focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
          aria-label={professional ? '切换到日常导航' : '切换到专业导航'} onClick={switchView}>
          {professional ? '日常导航' : '专业导航'}
        </button>

        <ul className="flex min-h-0 flex-col [@media(min-height:900px)]:gap-0.5">
          {pages.map((p) => (
            <li key={p.to} className="relative h-12 min-h-0 px-1">
              <NavLink
                to={p.to}
                aria-keyshortcuts={ariaShortcut(p.shortcut)}
                className={({ isActive }) => clsx(
                  'group relative flex h-full w-full flex-col items-center justify-center gap-1 rounded-md text-2xs leading-none outline-none',
                  '[@media(max-height:660px)]:gap-0',
                  'transition-colors focus-visible:ring-2 focus-visible:ring-[var(--accent)]',
                  isActive ? 'bg-hover font-medium text-fg' : 'text-dim hover:bg-hover hover:text-fg',
                )}
              >
                {({ isActive }) => (
                  <>
                    {/* 选中态三条通道：左缘竖条、图标变强调色、底色——只靠淡灰底根本认不出在哪一页 */}
                    {isActive && <span aria-hidden className="absolute -left-1 bottom-2 top-2 w-0.5 rounded-r bg-accent" />}
                    <p.icon size={17} strokeWidth={isActive ? 2 : 1.75} className={isActive ? 'text-accent' : undefined} />
                    <span className="[@media(max-height:580px)]:sr-only">{p.label}</span>
                    <Tip>
                      <span className="font-medium">{p.label}</span>
                      <span className="text-faint">{p.hint}</span>
                      <Kbd combo={p.shortcut} />
                    </Tip>
                  </>
                )}
              </NavLink>
              {builder && (p.to === '/runs' || p.to === '/work') && <ApprovalBadge />}
              {p.to === '/apps' && <AppsBadge />}
              {(p.to === '/decisions' || p.to === '/manage') && <DecisionBadge />}
            </li>
          ))}
        </ul>

        <div className="mt-auto flex shrink-0 flex-col items-center gap-1.5 pb-2 pt-2 [@media(max-height:860px)]:gap-0.5 [@media(max-height:860px)]:py-0.5">
          <div className="flex items-center gap-0.5">
            <NotifyToggle />
            <ThemeToggle />
          </div>
          {/* 开了登录：账户（显示名、角色、退出），没有署名框——签批记的是登录身份 */}
          <AccountOrActor />
          <div aria-hidden className="h-px w-8 bg-hairline [@media(max-height:540px)]:hidden" />
          <div className="flex flex-col items-center gap-1 [@media(max-height:540px)]:flex-row [@media(max-height:540px)]:gap-0.5">
            <BackgroundTasksPopover />
            <Telemetry stalled={stalled} />
          </div>
        </div>
      </nav>
    )
  }

  /** 导航项右上角的徽标：图标右上角外侧，外圈一道面板底色的描边把它从图标上抠开 */
  const BADGE_CLASS = clsx(
    'group/badge absolute left-[calc(50%+9px)] top-0 z-10 flex h-4 min-w-4 items-center justify-center rounded-full px-1',
    'bg-warn-solid text-[10px] font-semibold leading-none text-on-warn tnum ring-2 ring-[var(--bg-panel)]',
    'outline-none focus-visible:ring-[var(--accent)]',
  )

  /**
   * 待审批徽标（「记录」上）。
   *
   * 它是一个单独的链接（直达记录页的待审批页签），不是「记录」的一部分：导航
   * 项本身永远进 /runs，否则同一个入口时而进列表、时而进某条详情，人就摸不准
   * 点下去会到哪。浅色下用 warn-solid 配 on-warn，不再是黑字压在深琥珀上糊成一团。
   *
   * 徽标按来源分开、不重复计数：这里只数不属于应用的运行的待办（画布、定时任务的审批），应用里的数在「应用」上。
   * 老服务端没有待办数时按待审批数。「最久已等待」按待审批列表算，所以只在应用里没有待办时写
   */
  function ApprovalBadge() {
    const approvals = useCatalog((s) => s.approvals)
    const counts = useCatalog((s) => s.taskCounts)
    const pending = approvals.filter((a) => a.status === 'pending')
    const count = counts ? counts.other : pending.length
    if (!count) return null
    const oldest = pending.length && (!counts || !counts.apps)
      ? pending.reduce((a, b) => ((a.created_at ?? '') <= (b.created_at ?? '') ? a : b)) : null
    const waited = oldest ? waitedFor(oldest.created_at) : null
    const text = `${count} 项待审批${waited ? `，最久已等待 ${waited}` : ''}`
    return (
      <Link to="/runs?tab=approvals" aria-label={`${text}。打开待审批`} data-approval-badge="" className={BADGE_CLASS}>
        {count > 99 ? '99+' : count}
        <Tip badge>
          <span className="font-medium">{text}</span>
          <span className="text-faint">点击处理</span>
        </Tip>
      </Link>
    )
  }

  /** 应用里派给我的待办（「应用」上）：直达应用首页的待办页签 */
  function AppsBadge() {
    const count = useCatalog((s) => s.taskCounts?.apps ?? 0)
    if (!count) return null
    const text = APP_TEXT.navBadge(count)
    return (
      <Link to="/apps?tab=inbox" aria-label={`${text}。${APP_TEXT.navBadgeOpen}`} data-apps-badge="" className={BADGE_CLASS}>
        {count > 99 ? '99+' : count}
        <Tip badge>
          <span className="font-medium">{text}</span>
          <span className="text-faint">{APP_TEXT.navBadgeOpen}</span>
        </Tip>
      </Link>
    )
  }

  /** 企业决策待签批与后台推演提醒（「决策」上） */
  function DecisionBadge() {
    const activeDecisionJobs = useBackgroundTasks(
      (s) => s.tasks.filter((t) => t.category === 'decision' && (t.status === 'queued' || t.status === 'running')).length,
    )
    const pendingDecisions = useCatalog(
      (s) => s.approvals.filter((a) => a.status === 'pending' && a.node_id === 'decision_gate6').length,
    )
    const count = pendingDecisions || activeDecisionJobs
    if (!count) return null
    const text = pendingDecisions > 0 ? `${pendingDecisions} 项企业决策待签批` : `${activeDecisionJobs} 项决策推演进行中`
    return (
      <Link
        to={pendingDecisions > 0 ? '/apps?tab=inbox' : '/decisions'}
        aria-label={`${text}。点击查看`}
        data-decision-badge=""
        className={BADGE_CLASS}
      >
        {count > 99 ? '99+' : count}
        <Tip badge>
          <span className="font-medium">{text}</span>
          <span className="text-faint">点击处理</span>
        </Tip>
      </Link>
    )
  }

  function NotifyToggle() {
    const notify = useSignals((s) => s.notify)
    const permission = useSignals((s) => s.permission)
    if (!notifySupported()) return null
    const Icon = notify ? Bell : BellOff
    const tip = notify
      ? '后台提醒：已开启 · 运行结束、失败或有新的待审批、待办时发送系统通知'
      : permission === 'denied'
        ? '后台提醒：浏览器已拒绝通知权限，请在站点设置中允许'
        : '后台提醒：已关闭 · 开启时浏览器将请求通知权限'
    return (
      <button
        type="button"
        aria-label="后台提醒"
        aria-pressed={notify}
        onClick={() => void toggleNotify()}
        className={clsx(
          'group relative flex h-8 w-7 items-center justify-center rounded-md outline-none hover:bg-hover [@media(max-height:660px)]:h-7',
          'focus-visible:ring-2 focus-visible:ring-[var(--accent)]',
          notify ? 'text-accent' : 'text-faint hover:text-fg',
        )}
      >
        <Icon size={15} aria-hidden />
        <Tip>{tip}</Tip>
      </button>
    )
  }

  function ThemeToggle() {
    const { pref, resolved } = useTheme()
    const now = resolved === 'dark' ? '深色' : '浅色'
    const next = resolved === 'dark' ? '浅色' : '深色'
    const Icon = resolved === 'dark' ? Moon : Sun
    return (
      <button
        type="button"
        aria-label={`切换到${next}主题`}
        onClick={toggleTheme}
        className="group relative flex h-8 w-7 items-center justify-center rounded-md text-faint outline-none hover:bg-hover hover:text-fg focus-visible:ring-2 focus-visible:ring-[var(--accent)] [@media(max-height:660px)]:h-7"
      >
        <Icon size={15} aria-hidden />
        <Tip>
          切换到{next}主题
          <span className="text-faint">当前{pref === 'system' ? `跟随系统（${now}）` : now}</span>
        </Tip>
      </button>
    )
  }

  /** 关登录：本机署名；开登录：账户 */
  function AccountOrActor() {
    const on = useAuth((s) => loginOn(s.me))
    return on ? <AccountButton /> : <ActorButton />
  }

  /**
   * 账户（开了登录时）：首字圆钮，点开是显示名、用户名、角色、登录方式和「退出登录」。没有署名框：发布、审批、发起都记
   * 登录的用户名。退出后整页回到登录页，各个 store 里上一个人的数据一并丢掉
   */
  function AccountButton() {
    const me = useAuth((s) => s.me)
    const [open, setOpen] = useState(false)
    const [busy, setBusy] = useState(false)
    const btnRef = useRef<HTMLButtonElement>(null)
    const panelRef = useRef<HTMLDivElement>(null)
    useEffect(() => {
      if (!open) return
      panelRef.current?.focus()
      const onDown = (e: MouseEvent) => {
        const t = e.target as Node
        if (!panelRef.current?.contains(t) && !btnRef.current?.contains(t)) setOpen(false)
      }
      window.addEventListener('mousedown', onDown)
      return () => window.removeEventListener('mousedown', onDown)
    }, [open])
    if (!me) return null
    const name = principalName(me)
    const initial = Array.from(me.display_name || me.username || '?')[0].toUpperCase()
    const logout = async () => {
      setBusy(true)
      try {
        await useAuth.getState().logout()
        window.location.assign('/login')
      } catch (e) {
        toast.error(e)
        setBusy(false)
      }
    }
    return (
      <div className="relative">
        <button ref={btnRef} type="button" aria-label={`${AUTH_TEXT.signedInAs(name)}。${AUTH_TEXT.accountTip}`}
                aria-expanded={open} aria-haspopup="dialog" data-account={me.role} onClick={() => setOpen((o) => !o)}
                className="group relative flex h-7 w-7 items-center justify-center rounded-full border bg-elev text-xs font-semibold text-fg outline-none hover:border-[var(--border-strong)] hover:bg-hover focus-visible:ring-2 focus-visible:ring-[var(--accent)]">
          {initial}
          {!open && <Tip>{AUTH_TEXT.signedInAs(name)}<span className="text-faint">{ROLE_LABEL[me.role]}</span></Tip>}
        </button>
        {open && (
          <div ref={panelRef} role="dialog" aria-label={AUTH_TEXT.account} tabIndex={-1} data-account-menu=""
               onKeyDown={(e) => { if (e.key === 'Escape' && !isComposing(e)) { e.stopPropagation(); setOpen(false); btnRef.current?.focus() } }}
               className="fade-up absolute bottom-0 left-full z-40 ml-2.5 w-60 rounded-lg border bg-panel text-xs shadow-elev-3 outline-none">
            <div className="border-b px-3 py-2.5">
              <div className="truncate font-semibold text-fg" title={name}>{me.display_name || me.username}</div>
              {me.display_name && me.username && <div className="mono truncate text-2xs text-faint">{me.username}</div>}
            </div>
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 px-3 py-2 text-2xs">
              <dt className="text-faint">{AUTH_TEXT.roleLabel}</dt><dd className="text-dim" data-account-role={me.role}>{ROLE_LABEL[me.role]}</dd>
              <dt className="text-faint">{AUTH_TEXT.modeLabel}</dt><dd className="text-dim">{AUTH_MODE_LABEL[me.mode]}</dd>
              {me.groups.length > 0 && <><dt className="text-faint">{AUTH_TEXT.groupsLabel}</dt><dd className="text-dim">{me.groups.join('、')}</dd></>}
            </dl>
            <div className="flex border-t px-3 py-2">
              <button type="button" className="btn btn-sm w-full justify-center" disabled={busy} data-logout=""
                      onClick={() => void logout()}>
                {busy ? <Spinner size={12} /> : <LogOut size={12} aria-hidden />} {AUTH_TEXT.logout}
              </button>
            </div>
          </div>
        )}
      </div>
    )
  }

  /** 操作者署名的首字：发布、审批、正式运行都记在这个名下，得一直看得见是谁 */
  function ActorButton() {
    const actor = useLocalActor()
    // 兜底：绕开 setLocalActor 直接写 localStorage 的地方不会通知，导航重绘时也重读一次
    useLocation()
    const initial = actor ? Array.from(actor)[0].toUpperCase() : ''
    return (
      <Link
        to="/settings/prefs"
        aria-label={actor ? `署名：${actor}。前往设置修改` : '尚未署名。前往设置填写'}
        className={clsx(
          'group relative flex h-7 w-7 items-center justify-center rounded-full border text-xs font-semibold outline-none',
          'hover:border-[var(--border-strong)] hover:bg-hover focus-visible:ring-2 focus-visible:ring-[var(--accent)]',
          actor ? 'bg-elev text-fg' : 'border-dashed text-faint',
        )}
      >
        {initial || <UserRound size={13} aria-hidden />}
        <Tip>
          {actor ? <span>署名 <span className="font-medium">{actor}</span></span> : <span>未署名</span>}
          <span className="text-faint">发布、审批和正式运行以此署名记录 · 点击修改</span>
        </Tip>
      </Link>
    )
  }

  /** 延迟超过这个数就算慢：本机和内网通常是几十毫秒 */
  const SLOW_MS = 1500

  interface Tone { color: string; text: string; label: string; word: string }

  /**
   * 五档：离线（红）、加载中（琥珀：连得上，但请求卡着没回来）、降级（琥珀：连得上，
   * 但有几张表报错）、偏慢（琥珀）、在线（绿）。加载中和降级单列出来：那几张表对应
   * 的下拉和列表是空的，不说就像"没有"
   */
  function backendTone(backend: string, latency: number | null, failing: number, stalled: number): Tone {
    if (backend === 'down') return { color: 'var(--st-failed)', text: '离线', label: '服务端未连接', word: '未连接' }
    if (backend === 'checking') return { color: 'var(--text-faint)', text: '检测中', label: '正在检测服务端', word: '检测中' }
    if (stalled > 0) {
      return { color: 'var(--st-waiting)', text: '加载中', label: `服务端在线，但仍有 ${stalled} 项未加载完成`, word: '加载中' }
    }
    if (failing > 0) {
      return { color: 'var(--st-waiting)', text: '降级', label: `服务端在线，但有 ${failing} 项加载失败`, word: '降级' }
    }
    if (latency != null && latency >= SLOW_MS) {
      return { color: 'var(--st-waiting)', text: `${latency}ms`, label: `服务端响应慢，延迟 ${latency} 毫秒`, word: '偏慢' }
    }
    return {
      color: 'var(--st-done)',
      text: latency != null ? `${latency}ms` : '在线',
      label: latency != null ? `服务端在线，延迟 ${latency} 毫秒` : '服务端在线',
      word: '在线',
    }
  }

  const useFailingChecks = () => useCatalog((s) => s.checks.filter((c) => c.state === 'error').length)

  const NO_CHECKS: CatalogCheck[] = []

  /** 请求发出去这么久还没回来，就不算「还在加载」，算卡住了 */
  const STALL_MS = 3000

  /**
   * 卡着没回来的 catalog 请求（后端没断时）。
   *
   * refresh 按表各自请求、先回先填，每个请求最多等 CATALOG_TIMEOUT_MS。一张表卡住
   * （后端连得上、就是不回）只拖它自己：卡着的这段时间遥测点是「加载中」，到点那一项
   * 记成出错，遥测点转成「降级」。正常刷新几十毫秒就回，不到 STALL_MS 不算，免得
   * 每次刷新遥测点都闪一下琥珀。
   */
  function useStalledChecks(): CatalogCheck[] {
    const waiting = useCatalog((s) => s.checks.some((c) => c.state === 'pending'))
    const down = useCatalog((s) => s.backend === 'down')
    const checks = useCatalog((s) => s.checks)
    const [stalled, setStalled] = useState(false)
    useEffect(() => {
      if (!waiting) {
        // 头一回取目录有了着落（取回来了或出错了）：之后的刷新都从发出请求算
        if (checks.length) bootLoad = false
        return
      }
      // 启动时先确认身份再取目录，头一回加载从启动算起，等待身份的时间也算在内。
      // 等了那么久，进来以后不能还说「在线」
      const wait = bootLoad ? Math.max(0, STALL_MS - (performance.now() - BOOT_AT)) : STALL_MS
      const t = setTimeout(() => setStalled(true), wait)
      return () => { clearTimeout(t); setStalled(false) }
    }, [waiting, checks.length])
    // 断开时归离线横幅说，这里不再叠一层
    return stalled && waiting && !down ? checks.filter((c) => c.state === 'pending') : NO_CHECKS
  }

  /** 失败的那一项怎么说：回了错误码写码；等满 CATALOG_TIMEOUT_MS 才断的是超时；其余是够不着 */
  function failWord(c: CatalogCheck): string {
    if (c.status) return String(c.status)
    return c.ms != null && c.ms >= CATALOG_TIMEOUT_MS ? '超时' : '连接失败'
  }

  /**
   * 眼下是空的、却不能当「没有」的那几张表：从没取回来过（catalogListState 不是 ok），
   * 请求又卡着（超过 STALL_MS）或者已经失败了（回了错误码、超时）。人眼前是「还没有
   * 工作流」和一个「新建」按钮，得当面说一句，而且一直挂着，直到那几张表取回来：
   * 卡着的那一项到点超时，提示跟着改口说「没加载成功」，不能悄悄撤掉。
   *
   * 取回来过的表刷新卡住、失败了都不算：失败不清空，手上的还是真数据，遥测点说一声
   * 就够。后端断开归离线横幅说；启动页上清单自己会说（enabled=false）。
   */
  function useCatalogWarning(stalled: CatalogCheck[], enabled: boolean) {
    // 选成字符串：只在「是哪几张表」变了的时候才换提示
    const waiting = useCatalog((s) => stalled
      .filter((c) => catalogListState(s, c.key) === 'loading').map((c) => c.key).join(','))
    const failed = useCatalog((s) => s.checks
      .filter((c) => catalogListState(s, c.key) === 'error').map((c) => c.key).join(','))
    useEffect(() => {
      if (!enabled || (!waiting && !failed)) return
      const { checks } = useCatalog.getState()
      const pick = (keys: string) => keys.split(',').filter(Boolean)
        .map((k) => checks.find((c) => c.key === k)).filter((c): c is CatalogCheck => !!c)
      const w = pick(waiting)
      const f = pick(failed)
      const text = [
        w.length ? `仍有 ${w.length} 项未加载完成（${w.map((c) => c.label).join('、')}）` : '',
        f.length ? `${w.length ? '' : '有 '}${f.length} 项加载失败（${f.map((c) => `${c.label} ${failWord(c)}`).join('、')}）` : '',
      ].filter(Boolean).join('，')
      const detail = [
        w.length ? '服务端可以连接，但这些请求已等待数秒仍未返回。' : '',
        ...f.map((c) => `${c.label}：${c.error ?? failWord(c)}`),
        '加载完成前，相关列表和下拉选项可能为空，不代表数据丢失。可在导航底部的连接指示灯中查看各项状态。',
      ].filter(Boolean).join('\n')
      // 键跟着「是哪几张表」走：同一个键的提示只会累计次数，不会换字
      const id = toast.warn(`${text}：列表可能不完整，建议加载完成后再新建`, {
        sticky: true,
        key: `catalog-unknown:${waiting}|${failed}`,
        detail,
        action: { label: '重试', onClick: () => void useCatalog.getState().refresh() },
      })
      return () => toast.dismiss(id)
    }, [enabled, waiting, failed])
  }

  /** 连接遥测点：导航最底下，像仪表盘上的指示灯。点开看地址、延迟、最近一次错误 */
  function Telemetry({ stalled }: { stalled: CatalogCheck[] }) {
    const backend = useCatalog((s) => s.backend)
    const latency = useCatalog((s) => s.latencyMs)
    const failing = useFailingChecks()
    const [open, setOpen] = useState(false)
    const btnRef = useRef<HTMLButtonElement>(null)
    const tone = backendTone(backend, latency, failing, stalled.length)
    return (
      <div className="relative">
        <button
          ref={btnRef}
          type="button"
          aria-label={`${tone.label}。查看连接详情`}
          aria-expanded={open}
          aria-haspopup="dialog"
          data-telemetry={backend}
          data-tone={tone.word}
          onClick={() => setOpen((o) => !o)}
          className={clsx(
            'group relative flex h-6 w-14 items-center justify-center gap-1.5 rounded-md text-2xs outline-none',
            'hover:bg-hover focus-visible:ring-2 focus-visible:ring-[var(--accent)]',
            backend === 'down' ? 'text-[var(--st-failed)]' : 'text-faint hover:text-dim',
          )}
        >
          <span aria-hidden className="h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: tone.color }} />
          <span className="mono tnum">{tone.text}</span>
          {!open && <Tip>{tone.label}<span className="text-faint">点击查看详情</span></Tip>}
        </button>
        {open && (
          <TelemetryPanel
            stalled={stalled}
            anchor={btnRef}
            onClose={(refocus) => { setOpen(false); if (refocus) btnRef.current?.focus() }}
          />
        )}
      </div>
    )
  }

  function TelemetryPanel({ onClose, anchor, stalled }: {
    onClose: (refocus: boolean) => void
    anchor: RefObject<HTMLButtonElement | null>
    stalled: CatalogCheck[]
  }) {
    const backend = useCatalog((s) => s.backend)
    const latency = useCatalog((s) => s.latencyMs)
    const lastOkAt = useCatalog((s) => s.lastOkAt)
    const backendError = useCatalog((s) => s.backendError)
    const retryAt = useCatalog((s) => s.retryAt)
    const checks = useCatalog((s) => s.checks)
    const [busy, setBusy] = useState(false)
    const ref = useRef<HTMLDivElement>(null)
    const down = backend === 'down'
    const now = useTicker(1000, down)
    const tone = backendTone(backend, latency, useFailingChecks(), stalled.length)
    // 卡着的里头有没有从没取回来过的：有的话那张表眼下是空的，才要劝一句别急着新建
    const unknown = useCatalog((s) => stalled.some((c) => catalogListState(s, c.key) !== 'ok'))

    const onCloseRef = useRef(onClose)
    onCloseRef.current = onClose
    useEffect(() => { ref.current?.focus() }, [])
    useEffect(() => {
      const onDown = (e: MouseEvent) => {
        const t = e.target as Node
        if (!ref.current?.contains(t) && !anchor.current?.contains(t)) onCloseRef.current(false)
      }
      window.addEventListener('mousedown', onDown)
      return () => window.removeEventListener('mousedown', onDown)
    }, [anchor])

    const secs = down && retryAt ? Math.max(0, Math.ceil((retryAt - now) / 1000)) : null
    const retry = async () => {
      if (busy) return
      setBusy(true)
      try {
        const ok = await useCatalog.getState().checkBackend()
        if (ok && !down) await useCatalog.getState().refresh()
      } finally {
        setBusy(false)
      }
    }

    return (
      <div
        ref={ref}
        role="dialog"
        aria-label="服务端连接"
        tabIndex={-1}
        onKeyDown={(e) => {
          if (e.key === 'Escape' && !isComposing(e)) {
            e.stopPropagation()
            onClose(true)
          }
        }}
        className="fade-up absolute bottom-0 left-full z-40 ml-2.5 w-80 rounded-lg border bg-panel text-xs shadow-elev-3 outline-none"
      >
        <div className="flex items-center justify-between border-b px-3 py-2">
          <span className="font-semibold text-fg">服务端连接</span>
          <span className="flex items-center gap-1.5" style={{ color: tone.color }}>
            <span aria-hidden className="h-1.5 w-1.5 rounded-full" style={{ background: tone.color }} />
            {tone.word}
          </span>
        </div>
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 px-3 py-2.5">
          <dt className="text-faint">地址</dt>
          <dd className="mono truncate text-dim" title={`${window.location.origin}/api`}>{window.location.origin}/api</dd>
          <dt className="text-faint">延迟</dt>
          <dd className="mono tnum text-dim">{latency != null ? `${latency} ms` : '—'}</dd>
          <dt className="text-faint">最后连通</dt>
          <dd className="text-dim" title={lastOkAt ? formatDateTime(lastOkAt) : undefined}>
            {lastOkAt ? formatRelative(lastOkAt) : '—'}
          </dd>
          {secs != null && (
            <>
              <dt className="text-faint">自动重试</dt>
              <dd className="tnum text-dim">{secs} 秒后</dd>
            </>
          )}
        </dl>
        {backendError && (
          <div className="mx-3 mb-2.5 rounded-md border px-2 py-1.5 text-2xs leading-relaxed"
               style={{ borderColor: 'color-mix(in srgb, var(--err) 35%, var(--border))', background: 'var(--st-failed-soft)' }}>
            <div className="text-[var(--st-failed)]">最近一次错误</div>
            <div className="mono mt-0.5 break-all text-dim">{backendError}</div>
          </div>
        )}
        {stalled.length > 0 && (
          <div className="mx-3 mb-2.5 rounded-md border px-2 py-1.5 text-2xs leading-relaxed"
               style={{ borderColor: 'color-mix(in srgb, var(--warn) 35%, var(--border))', background: 'var(--st-waiting-soft)' }}>
            <div className="text-[var(--st-waiting)]">{stalled.map((c) => c.label).join('、')}尚未返回</div>
            <div className="mt-0.5 text-dim">
              {unknown
                ? '加载完成前各页面的列表可能不完整，不代表数据丢失，建议暂缓新建。'
                : '页面显示的是上次加载的列表，加载完成后将自动更新。'}
            </div>
          </div>
        )}
        {checks.length > 0 && (
          <div className="border-t px-3 py-2">
            <div className="mb-1 text-2xs text-faint">最近一次全量加载</div>
            <CheckList checks={checks} />
          </div>
        )}
        <div className="flex justify-end border-t px-3 py-2">
          {/* 忙着时用 aria-disabled 而不是 disabled：按钮一 disabled 焦点就掉到 body，
              Esc 到不了浮层，键盘用户关不掉它 */}
          <button type="button" className="btn btn-sm aria-disabled:cursor-not-allowed aria-disabled:opacity-45"
                  aria-disabled={busy || undefined} onClick={() => void retry()}>
            {busy ? <Spinner size={12} /> : <RotateCw size={12} aria-hidden />} {down ? '立即重试' : '重新检测'}
          </button>
        </div>
      </div>
    )
  }

  /** catalog.refresh 的逐项结果：每一行都是一个真实请求，✓ 带耗时，✕ 带状态码 */
  function CheckList({ checks, lead }: { checks: CatalogCheck[]; lead?: ReactNode }) {
    return (
      <ul className="flex flex-col">
        {lead}
        {checks.map((c) => (
          <li key={c.key} className="flex h-6 items-center gap-2 text-xs" data-check={c.key} data-state={c.state}>
            <CheckGlyph state={c.state} />
            <span className={c.state === 'error' ? 'text-fg' : 'text-dim'}>{c.label}</span>
            <span className="mono ml-auto tnum text-2xs" style={{ color: c.state === 'error' ? 'var(--st-failed)' : 'var(--text-faint)' }}
                  title={c.error}>
              {/* 勾叉是装饰图形，读屏靠这一个词分辨成败 */}
              <span className="sr-only">{c.state === 'pending' ? '等待中' : c.state === 'ok' ? '已加载 ' : '失败 '}</span>
              {c.state === 'pending'
                ? <span aria-hidden>…</span>
                : c.state === 'ok' ? `${c.ms ?? '—'} ms` : failWord(c)}
            </span>
          </li>
        ))}
      </ul>
    )
  }

  /** 启动慢的时候读屏念什么：还在等哪几项、哪几项失败了 */
  function bootProgress(checks: CatalogCheck[]): string | null {
    const waiting = checks.filter((c) => c.state === 'pending').map((c) => c.label)
    const failed = checks.filter((c) => c.state === 'error').map((c) => c.label)
    return [waiting.length && `正在等待${waiting.join('、')}`, failed.length && `${failed.join('、')}加载失败`]
      .filter(Boolean).join('；') || null
  }

  function CheckGlyph({ state }: { state: CatalogCheck['state'] }) {
    if (state === 'pending') return <span className="flex w-3.5 justify-center text-faint"><Spinner size={11} /></span>
    return <StatusBadge status={state === 'ok' ? 'done' : 'failed'} size={13} decorative animate={false} />
  }

  // -------------------------------------------------------------------------
  // 启动页
  // -------------------------------------------------------------------------

  /** 这么久还没加载完就不再只是「正在连接」：主动探一次、给出重试 */
  const SLOW_BOOT_MS = 5000

  /**
   * 启动页：品牌标 + 启动清单。
   *
   * 之前只有一个转圈和「正在连接后端…」，后端没起就永远转下去，看不出卡在哪。
   * 清单的每一行都是 catalog.refresh 的一个真实请求——✓ 带耗时，✕ 带状态码；
   * 从没连上过就停在这里说清原因和怎么办，给重试，也允许先进去（离线横幅会一直
   * 挂着），不放人进一屏「还没有工作流」。
   */
  function BootScreen({ onEnterOffline }: { onEnterOffline: () => void }) {
    const checks = useCatalog((s) => s.checks)
    const backend = useCatalog((s) => s.backend)
    const latency = useCatalog((s) => s.latencyMs)
    const backendError = useCatalog((s) => s.backendError)
    const retryAt = useCatalog((s) => s.retryAt)
    const loaded = useCatalog((s) => s.loaded)
    const [t0] = useState(() => Date.now())
    const now = useTicker(250)
    const [busy, setBusy] = useState(false)
    const elapsed = now - t0
    const down = backend === 'down'
    const slow = !down && !loaded && elapsed > SLOW_BOOT_MS
    // 一闪而过的启动（本机几十毫秒）不画清单，免得整屏跳一下
    const reveal = down || elapsed > 300

    // 每张表要等满 CATALOG_TIMEOUT_MS 才记成失败，后端卡死（连得上但不回）时启动页得
    // 干等 15 秒：到点先主动探一次 /health，它的超时短得多，卡死和断开都能在这里先判出来
    useEffect(() => { if (slow) void useCatalog.getState().checkBackend() }, [slow])

    const retry = async () => {
      setBusy(true)
      try {
        const ok = await useCatalog.getState().checkBackend()
        // 从断开恢复时 catalog 自己会重拉；本来就连着（只是慢）就再拉一遍
        if (ok && !down) await useCatalog.getState().refresh()
      } finally {
        setBusy(false)
      }
    }

    const done = checks.filter((c) => c.state !== 'pending').length
    const secs = down && retryAt ? Math.max(0, Math.ceil((retryAt - now) / 1000)) : null
    const h = down ? humanizeError(new ApiError(0, backendError || NETWORK_MESSAGE, { kind: 'network' })) : null
    const headline = down ? '无法连接服务' : slow ? '比平时慢' : '正在连接服务'
    // 读屏只播这一句：阶段变了（连接中 → 比平时慢 → 连不上）、慢的时候哪几项回来了。
    // 计时器和倒计时一秒一跳，放进播报区就是一秒念一遍
    const spoken = down ? h?.reason : slow ? bootProgress(checks) : null

    return (
      <div className="flex h-full items-center justify-center overflow-auto bg-bg p-6" data-boot={down ? 'down' : slow ? 'slow' : 'loading'}>
        <div className="w-full max-w-[360px]">
          <div className="flex items-center gap-3">
            <Logo size={34} className="text-accent" title="AgentLab" />
            <div>
              <div className="text-lg font-semibold leading-tight text-fg">AgentLab</div>
              <div className="text-2xs text-faint">受限动态编排</div>
            </div>
          </div>

          <div className={clsx('mt-6 overflow-hidden rounded-lg border bg-panel shadow-elev-1 transition-opacity duration-200', reveal ? 'opacity-100' : 'opacity-0')}>
            {/* 进度条只按「已经回来了几个请求」走，不插值、不做假进度 */}
            <div aria-hidden className="h-px bg-hairline">
              <div
                className="h-px origin-left transition-transform duration-200"
                style={{
                  transform: `scaleX(${checks.length ? done / checks.length : 0})`,
                  background: down ? 'var(--st-failed)' : 'var(--accent)',
                }}
              />
            </div>
            <div className="flex items-center justify-between px-3 pb-1.5 pt-2.5">
              <span role="status" className="flex items-center gap-2 text-sm font-medium" style={{ color: down ? 'var(--st-failed)' : slow ? 'var(--st-waiting)' : undefined }}>
                {!down && <Spinner size={13} />}
                {headline}
                {spoken && <span className="sr-only">：{spoken}</span>}
              </span>
              {!down && <span aria-hidden className="mono text-2xs text-faint tnum">{formatDuration(elapsed)}</span>}
            </div>
            <div className="px-3 pb-2.5">
              <CheckList
                checks={checks}
                lead={
                  <li className="flex h-6 items-center gap-2 text-xs" data-check="backend" data-state={backend}>
                    {backend === 'checking'
                      ? <span className="flex w-3.5 justify-center text-faint"><Spinner size={11} /></span>
                      : <StatusBadge status={down ? 'failed' : 'done'} size={13} decorative animate={false} />}
                    <span className={down ? 'text-fg' : 'text-dim'}>服务端</span>
                    <span className="mono ml-auto text-2xs tnum" style={{ color: down ? 'var(--st-failed)' : 'var(--text-faint)' }}>
                      {down ? '连接失败' : backend === 'ok' && latency != null ? `${latency} ms` : '/api'}
                    </span>
                  </li>
                }
              />
            </div>

            {(down || slow) && (
              <div className="border-t px-3 py-3 text-xs leading-relaxed">
                {down ? (
                  <>
                    <div className="text-fg">{h?.reason ?? backendError ?? '请求未到达服务端'}</div>
                    <div className="mt-1 text-dim">
                      请确认服务端已启动；如问题持续，请联系管理员。
                    </div>
                    <div className="mono mt-1 break-all text-2xs text-faint">
                      {window.location.origin}/api · 开发环境：./scripts/dev.sh
                      {backendError && backendError !== NETWORK_MESSAGE && <> · {backendError}</>}
                    </div>
                  </>
                ) : (
                  <>
                    <div className="text-dim">
                      请求已发出 {Math.floor(elapsed / 1000)} 秒，仍有部分未返回：服务端可能正在启动，或某个请求处理缓慢。
                    </div>
                    {/* 后端连得上时「先进去」也还是一条路：一个请求卡死就把人永远关在门外更糟。
                        但进去之前先说清楚代价，进去以后遥测点和提示会接着说 */}
                    <div className="mt-1 text-faint">直接进入时，未返回的数据在页面上将显示为空，不代表没有数据。</div>
                  </>
                )}
                <div className="mt-3 flex items-center gap-2">
                  <button type="button" className="btn btn-sm btn-primary" disabled={busy} onClick={() => void retry()}>
                    {busy ? <Spinner size={12} /> : <RotateCw size={12} aria-hidden />} 立即重试
                  </button>
                  <button type="button" className="btn btn-sm btn-ghost" onClick={onEnterOffline}>直接进入</button>
                  {secs != null && !busy && <span className="ml-auto text-2xs text-faint tnum">{secs} 秒后自动重试</span>}
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    )
  }

  // -------------------------------------------------------------------------
  // 后台信号：标题、favicon、系统通知
  // -------------------------------------------------------------------------

  const PAGE_LABEL: Record<string, string> = Object.fromEntries(
    PAGES.map((p) => [p.to.split('/').filter(Boolean)[0], p.label]),
  )

  function describePath(
    pathname: string, search: string, ctx: { workflowName: string | null; conversationTitle: string | null },
  ): [string, string | null] {
    const [seg, id] = pathname.split('/').filter(Boolean)
    if (!seg) return ['问数据', null]
    const page = PAGE_LABEL[seg]
    if (!page) return ['页面不存在', null]
    if (seg === 'ledger' && id === 'drafts') return [page, '口径草稿']
    if (seg === 'studio' && id) return [page, ctx.workflowName]
    if (seg === 'chat' && id) return [page, ctx.conversationTitle || null]
    if (seg === 'runs') {
      if (id === 'compare') return [page, RUN_COMPARE_TEXT.title]
      if (id) return [page, `运行 ${shortId(id)}`]
      return [page, new URLSearchParams(search).get('tab') === 'approvals' ? '待审批' : null]
    }
    if (seg === 'decisions') {
      if (id === 'models') return [page, '受管模型库']
      if (id === 'worksheets') return [page, '假设推演工作表']
      if (id === 'new') return [page, '新建决策分析']
      if (id) return [page, `决策 ${shortId(id)}`]
      return [page, null]
    }
    return [page, null]
  }

  type Go = (to: string | null) => void

  /** 在后台时结束的事：挂到标题和 favicon 上，开了提醒就再发一条系统通知 */
  function report(go: Go, n: { attention: Attention; title: string; body?: string; to: string | null; tag: string }) {
    if (!document.hidden) return
    flagAttention(n.attention)
    notifyInBackground({ title: n.title, body: n.body, tag: n.tag, onClick: () => go(n.to) })
  }

  /** 回放、打开历史运行时事件是一口气灌进来的：活跃不到这么久就结束的，不算"刚跑完" */
  const MIN_LIVE_MS = 1000

  function watchStudio(go: Go, useStudio: typeof UseStudioHook, isActivePhase: typeof IsActivePhaseFn): () => void {
    let watch: { runId: string; since: number } | null = null
    return useStudio.subscribe((s, p) => {
      if (s.runPhase === p.runPhase && s.run?.id === p.run?.id) return
      const id = s.run?.id ?? null
      if (!id) { watch = null; return }
      if (isActivePhase(s.runPhase)) {
        if (watch?.runId !== id) watch = { runId: id, since: Date.now() }
        return
      }
      const w = watch
      watch = null
      if (!w || w.runId !== id || s.trace?.lastReplay || Date.now() - w.since < MIN_LIVE_MS) return
      const name = s.workflow?.name || (s.run?.workflow_name && runName(s.run)) || '工作流'
      // 人多半还停在这张画布上：点通知回来就行，不跳走
      const here = s.workflow && window.location.pathname.startsWith(`/studio/${s.workflow.id}`)
      const to = here ? null : `/runs/${id}`
      const tag = `run:${id}`
      if (s.runPhase === 'succeeded') {
        const t = s.trace
        const wall = t.timing?.wallMs ?? (t.startedAt && t.endedAt ? t.endedAt - t.startedAt : null)
        report(go, {
          attention: { tone: 'ok', text: '✓ 运行完成' }, title: `「${name}」运行完成`,
          body: wall != null ? `总时长 ${formatDuration(wall)}` : undefined, to, tag,
        })
      } else if (s.runPhase === 'failed') {
        const nodeId = s.trace.failedNodeId
        const label = nodeId ? s.nodes.find((n) => n.id === nodeId)?.data?.label || nodeId : null
        const error = (nodeId && s.trace.nodes[nodeId]?.error) || s.run?.error || ''
        report(go, {
          attention: { tone: 'err', text: '✕ 运行失败' }, title: `「${name}」运行失败`,
          body: [label && `停在「${label}」`, error.split('\n')[0]].filter(Boolean).join('：') || undefined, to, tag,
        })
      } else if (s.runPhase === 'suspended') {
        report(go, {
          attention: { tone: 'warn', text: '‖ 运行中断' }, title: `「${name}」运行已中断`,
          body: '服务重启中断了本次运行，可从断点继续运行', to, tag,
        })
      }
    })
  }

  function watchChat(go: Go, useChat: typeof UseChatHook): () => void {
    const seen = new Map<string, number | null>()
    return useChat.subscribe((s, p) => {
      if (s.byConversation === p.byConversation) return
      for (const [cid, turns] of Object.entries(s.byConversation)) {
        for (const t of turns) {
          const active = t.phase === 'planning' || t.phase === 'building' || t.phase === 'running'
          const since = seen.get(t.id) ?? null
          if (active) {
            if (since == null) seen.set(t.id, Date.now())
            continue
          }
          if (since == null) continue
          seen.set(t.id, null)
          if (t.restored || Date.now() - since < MIN_LIVE_MS) continue
          const to = window.location.pathname === `/chat/${cid}` ? null : `/chat/${cid}`
          const question = t.question.length > 60 ? `${t.question.slice(0, 60)}…` : t.question
          if (t.phase === 'done') {
            report(go, { attention: { tone: 'ok', text: '✓ 已回答' }, title: '问数据：回答已生成', body: question, to, tag: `turn:${t.id}` })
          } else if (t.phase === 'error') {
            report(go, { attention: { tone: 'err', text: '✕ 回答失败' }, title: '问数据：本次提问失败', body: question, to, tag: `turn:${t.id}` })
          }
        }
      }
    })
  }

  function watchApprovals(go: Go): () => void {
    const pendingIds = (list: { id: string; status: string }[]) => list.filter((a) => a.status === 'pending').map((a) => a.id)
    // 已有的那些不算「新来的」：拿到过一次真列表才记底。启动时那一拉若失败了，
    // 列表是兜底的空数组，拿它记底，下一拍心跳就会把老的全当成新的
    const listed = (s: ReturnType<typeof useCatalog.getState>) =>
      s.loaded && s.checks.find((c) => c.key === 'approvals')?.state === 'ok'
    let seen: Set<string> | null = listed(useCatalog.getState()) ? new Set(pendingIds(useCatalog.getState().approvals)) : null
    return useCatalog.subscribe((s, p) => {
      if (s.approvals === p.approvals) return
      if (!seen) {
        if (listed(s) || (s.loaded && s.backend === 'ok')) seen = new Set(pendingIds(s.approvals))
        return
      }
      const fresh = s.approvals.filter((a) => a.status === 'pending' && !seen!.has(a.id))
      fresh.forEach((a) => seen!.add(a.id))
      for (const a of fresh) {
        notifyInBackground({
          title: `新的待审批：${a.title || '有步骤等待处理'}`,
          body: [a.workflow_name && runName(a), a.node_label].filter(Boolean).join(' · ') || undefined,
          tag: `approval:${a.id}`,
          onClick: () => go(`/runs/${a.run_id}`),
        })
      }
    })
  }

  /**
   * 派给自己的新待办：规则同待审批——拿到过一次真列表才记底，之后新来的、标签页在后台时发系统通知。不每拍都取列表：
   * 心跳取的「派给我的」待办数或最新一条的时间（taskCounts.mine / latest）变了才取一次派给我的待处理待办。搭建者以上已经按待审批发过通知的
   * （待办带着那条审批）不再发第二条；核实、等外部系统这类没有审批的待办只在这里通知
   */
  function watchTasks(go: Go): () => void {
    let seen: Set<string> | null = null
    let inflight = false
    let again = false
    const pull = async () => {
      if (inflight) { again = true; return }
      inflight = true
      try {
        const { items } = await api.tasks.list({ assigned: 'me', status: 'pending', limit: 100 })
        const pending = items.filter((t) => t.status === 'pending')
        if (!seen) { seen = new Set(pending.map((t) => t.id)); return }
        const fresh = pending.filter((t) => !seen!.has(t.id))
        fresh.forEach((t) => seen!.add(t.id))
        const builder = atLeast(useAuth.getState().me, 'builder')
        const approvals = useCatalog.getState().approvals
        for (const t of fresh) {
          if (builder && t.approval_id && approvals.some((a) => a.id === t.approval_id)) continue
          const owner = t.app_name ?? (t.workflow_name || t.workflow_id ? runName(t) : null)
          notifyInBackground({
            title: `${TASK_NOTIFY_TEXT.title}${t.title || TASK_NOTIFY_TEXT.untitled}`,
            body: [owner, t.node_label].filter(Boolean).join(' · ') || undefined,
            tag: `task:${t.id}`,
            // 应用里的待办、口径召回（挂在召回运行上，记录页里没有这张卡）、使用者（进不了记录页）都去待办页；
            // 搭建者的别的待办去那次运行
            onClick: () => go(t.app_id || t.kind === 'recall' || !builder
              ? `/apps/inbox/${encodeURIComponent(t.id)}` : `/runs/${t.run_id}`),
          })
        }
      } catch {
        // 下次待办数变了再取；没记底之前不发通知
      } finally {
        inflight = false
        if (again) { again = false; void pull() }
      }
    }
    // 待办数随目录在启动时就取了，常常早于外壳挂上这个订阅：已经有数时当场记底，别等到它下一次变——那时新来的
    // 已经在列表里，会被当成「已有的」记进底里，一条通知都不发
    if (useCatalog.getState().taskCounts && !needsLogin(useAuth.getState().me)) void pull()
    return useCatalog.subscribe((s, p) => {
      if (s.taskCounts === p.taskCounts || !s.taskCounts) return
      if (seen && s.taskCounts.mine === p.taskCounts?.mine && s.taskCounts.latest === p.taskCounts?.latest) return
      if (needsLogin(useAuth.getState().me)) return
      void pull()
    })
  }

  /** 跨页后台任务完成/失败提醒：切到别的页面时弹出可直达结果页的 toast，标签页隐藏时触发系统通知 */
  function watchBackgroundTasks(go: Go): () => void {
    const activeSet = new Map<string, { title: string; href: string; category: string }>()
    const seed = useBackgroundTasks.getState().tasks
    for (const t of seed) {
      if (t.status === 'queued' || t.status === 'running') {
        activeSet.set(t.id, { title: t.title, href: t.href, category: t.category })
      }
    }
    return useBackgroundTasks.subscribe((s, p) => {
      if (s.tasks === p.tasks) return
      const byId = new Map(s.tasks.map((t) => [t.id, t]))
      for (const [id, meta] of [...activeSet.entries()]) {
        const cur = byId.get(id)
        if (!cur || cur.status === 'queued' || cur.status === 'running') continue
        activeSet.delete(id)
        // 工作流运行与问数据已有专属观察器，避免重复提示
        if (meta.category === 'workflow' || meta.category === 'chat') continue
        const targetPath = (cur.href || meta.href || '/').split('?')[0]
        const onSamePage = targetPath !== '/' && window.location.pathname.startsWith(targetPath)
        if (cur.status === 'succeeded') {
          if (!onSamePage) {
            toast.ok(`后台任务已完成：${cur.title}`, {
              action: { label: '前往查看', onClick: () => go(cur.href) },
            })
          }
          report(go, {
            attention: { tone: 'ok', text: '✓ 任务完成' },
            title: `后台任务完成：${cur.title}`,
            body: cur.phase || undefined,
            to: onSamePage ? null : cur.href,
            tag: `bgjob:${id}`,
          })
        } else if (cur.status === 'failed') {
          if (!onSamePage) {
            toast.error(`后台任务失败：${cur.title}`, {
              detail: cur.phase || undefined,
              action: { label: '查看详情', onClick: () => go(cur.href) },
            })
          }
          report(go, {
            attention: { tone: 'err', text: '✕ 任务失败' },
            title: `后台任务失败：${cur.title}`,
            body: cur.phase || undefined,
            to: onSamePage ? null : cur.href,
            tag: `bgjob:${id}`,
          })
        }
      }
      for (const t of s.tasks) {
        if (t.status === 'queued' || t.status === 'running') {
          activeSet.set(t.id, { title: t.title, href: t.href, category: t.category })
        }
      }
    })
  }

  function ShellSignals({ useStudio, useChat, useConversations, isActivePhase }: WorkspaceDeps) {
    const { pathname, search } = useLocation()
    const navigate = useNavigate()
    // 标签页标题上的待处理数：搭建者以上照旧数待审批；使用者没有待审批列表，数派给自己的待办
    const builder = useAuth((s) => atLeast(s.me, 'builder'))
    const pending = useCatalog((s) => (builder ? s.approvals.filter((a) => a.status === 'pending').length : s.taskCounts?.mine ?? 0))
    const studio = useStudioActivity(useStudio)
    const chat = useChatActivity(useChat)
    const bgActive = useBackgroundTasks((s) => s.activeCount)
    const attention = useSignals((s) => s.attention)
    const pageTitle = useSignals((s) => s.pageTitle)
    const workflowName = useStudio((s) => s.workflow?.name ?? null)
    const conversationTitle = useConversations((s) => s.list.find((c) => c.id === s.currentId)?.title ?? null)

    const [page, object] = describePath(pathname, search, { workflowName, conversationTitle })
    const progress = studio.startsWith('run:') ? ` ${studio.slice(4)}` : ''
    const activity = studio.startsWith('run') || chat === 'run'
      ? `● 运行中${progress}`
      : bgActive > 0
        ? `● 后台任务中（${bgActive}）`
        : studio === 'gen' || chat === 'gen' ? '● 生成中' : null

    useEffect(() => {
      document.title = composeTitle({
        pending, activity, attention, page: pageTitle ?? page, object: pageTitle ? null : object,
      })
    })

    // 点的优先级：失败 > 等人 > 在跑 > 后台时跑完了
    const dot: FaviconDot | null = attention?.tone === 'err'
      ? 'failed'
      : pending > 0 || attention?.tone === 'warn'
        ? 'waiting'
        : activity ? 'running' : attention?.tone === 'ok' ? 'done' : null
    useEffect(() => { paintFavicon(dot) }, [dot])

    const navRef = useRef(navigate)
    navRef.current = navigate
    useEffect(() => {
      const go: Go = (to) => { if (to) navRef.current(to) }
      const stops = [
        watchStudio(go, useStudio, isActivePhase),
        watchChat(go, useChat),
        watchApprovals(go),
        watchTasks(go),
        watchBackgroundTasks(go),
      ]
      return () => stops.forEach((stop) => stop())
    }, [useStudio, useChat, isActivePhase])
    return null
  }

  return { default: Shell }
}

const LazyWorkspaceShell = lazy(loadShellComponent)
