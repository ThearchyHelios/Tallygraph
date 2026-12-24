/**
 * 应用页（/apps/:appId、/apps/:appId/p/:pageId）：按服务端解析好的视图模型渲染（apps/ViewRenderer）。
 *
 * 没带页面的落到应用的首页。页面参数（筛选表单交的那一组）在地址的 params 里，换了就重新解析。有视图正在生成时
 * 每 5 秒重取一次，生成完自动换上；引用的版本退役了照实提示，入口暂停发起。
 *
 * 另取一次应用详情：有 manage 的人点「编辑」在页面上直接改（地址上记 edit=1，见 PageEdit.tsx，normal-user-apps N6）；
 * 个人应用（scope 为 personal）顶上写明是个人应用，给「刷新」和「提交审核」（personal.tsx，N7）；开了登录的管理员打开别人的
 * 个人应用只拿到元数据，换成只写名称、拥有者、时间和「归档」的一页。详情取不到不挡页面：照只能用的人画。
 */
import { useMemo, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import clsx from 'clsx'
import { ArrowUpRight, LayoutGrid, MessageSquare, PencilLine, RotateCw, Send, Settings2, Sparkles, X } from 'lucide-react'
import { api } from '../../api/client'
import { ViewRenderer } from '../../apps/ViewRenderer'
import { parseViewParams } from '../../apps/components/input'
import { isComposing, Notice, PageHeader, Skeleton, Spinner, Tabs, toast } from '../../components/ui'
import { Markdown, MarkdownFollowUpContext } from '../../run/Markdown'
import { parseQueryResult } from '../../run/decode'
import { loginOn, useAtLeast, useAuth } from '../../store/auth'
import { useChat } from '../../store/chat'
import { useConversations } from '../../store/conversations'
import { usePageTitle } from '../../lib/notify'
import { APP_TEXT, PAGE_EDIT_TEXT, PERSONAL_TEXT } from '../../lib/termsApp'
import type { AppDetail, ViewModel, ViewNode } from '../../typesApp'
import { AppMeta, BackLink, LoadError, appPath, loadHome, useLoad, usePoll } from './shared'
import { BackfillPanel } from './backfill'
import { PageEditor } from './PageEdit'
import { PersonalBar, PersonalStubPage, isPersonalStub } from './personal'

const POLL_MS = 5000

/** 能在页面上直接改：manage 才拿得到草稿；归档了的不能再改草稿（服务端同样拒绝） */
const editableOf = (d: AppDetail | undefined): boolean =>
  !!d && d.my_role === 'manage' && !!d.draft && d.status !== 'archived'

export function AppPage() {
  const { appId = '', pageId } = useParams()
  const [search, setSearch] = useSearchParams()
  const raw = search.get('params')
  const navigate = useNavigate()
  const { data: detail, error: detailError, reload: reloadDetail } = useLoad((signal) => api.apps.get(appId, { signal }), [appId])
  // 开了登录的管理员打开的可能是别人的个人应用（只有元数据）：等详情回来再决定画哪一种，免得先去取一次看不到的页面
  const mayBeStub = useAuth((s) => loginOn(s.me) && s.me?.role === 'admin')
  const editing = editableOf(detail) && search.get('edit') === '1'
  const setEditing = (on: boolean) => setSearch((prev) => {
    const next = new URLSearchParams(prev)
    if (on) next.set('edit', '1')
    else next.delete('edit')
    return next
  }, { replace: true })
  // 换页带着页面参数，编辑状态下也还在编辑状态
  const go = (id: string) => {
    const q = new URLSearchParams()
    if (raw) q.set('params', raw)
    if (editing) q.set('edit', '1')
    const tail = q.toString()
    navigate(`${appPath(appId)}/p/${encodeURIComponent(id)}${tail ? `?${tail}` : ''}`)
  }

  // 别人的个人应用（开了登录的管理员）：服务端只给元数据，页面、运行都看不到，不去取
  if (detail && isPersonalStub(detail)) return <PersonalStubPage app={detail} onArchived={reloadDetail} />
  if (mayBeStub && !detail && !detailError) return <div className="p-4"><Skeleton rows={6} /></div>
  if (editing && detail) {
    return (
      <PageEditor key={appId} appId={appId} detail={detail} pageId={pageId} rawParams={raw} onNavigate={go}
                  onExit={() => { setEditing(false); reloadDetail() }} onPublished={reloadDetail} />
    )
  }
  return <AppView appId={appId} pageId={pageId} raw={raw} detail={detail} onEdit={() => setEditing(true)} onNavigate={go} />
}

function collectDashboardSummary(model?: ViewModel) {
  if (!model) return { metrics: [] as { label: string; value: string }[], charts: [] as string[] }
  const metrics: { label: string; value: string }[] = []
  const charts: string[] = []
  const walk = (nodes: ViewNode[]) => {
    for (const n of nodes) {
      if (n.type === 'metric' && metrics.length < 6) {
        const label = String(n.props?.label ?? n.data?.name ?? '').trim()
        const value = String(n.data?.text ?? '').trim()
        if (label) metrics.push({ label, value: value || '—' })
      } else if ((n.type === 'chart' || n.type === 'table' || n.type === 'series') && charts.length < 5) {
        const title = String(n.props?.title ?? n.props?.label ?? '').trim()
        if (title && !charts.includes(title)) charts.push(title)
      }
      if (Array.isArray(n.children) && n.children.length > 0) walk(n.children)
    }
  }
  walk(model.tree)
  return { metrics, charts }
}

function tableToMarkdown(columns: string[], rows: unknown[][]): string {
  if (!columns.length || !rows.length) return ''
  const esc = (v: unknown) => (v == null ? '—' : String(v).replace(/\|/g, '\\|').replace(/\r?\n/g, ' '))
  const head = `| ${columns.map(esc).join(' | ')} |`
  const sep = `| ${columns.map(() => '---').join(' | ')} |`
  const body = rows.slice(0, 50).map((r) => `| ${columns.map((_, j) => esc(r[j])).join(' | ')} |`)
  return [head, sep, ...body].join('\n')
}

function extractAnswerText(output: Record<string, any> | null): string {
  if (!output) return ''
  for (const [k, v] of Object.entries(output)) {
    if (k.startsWith('_')) continue
    if (typeof v === 'string' && v.trim()) {
      const parsed = parseQueryResult(v)
      if (parsed && parsed.columns.length > 0 && parsed.rows.length > 0) {
        return tableToMarkdown(parsed.columns, parsed.rows)
      }
      return v.trim()
    }
    if (v && typeof v === 'object' && Array.isArray((v as any).columns) && Array.isArray((v as any).rows)) {
      const md = tableToMarkdown((v as any).columns, (v as any).rows)
      if (md) return md
    }
  }
  return ''
}

function AppAskDrawer({
  appName,
  pageTitle,
  model,
  onClose,
}: {
  appName: string
  pageTitle: string
  model?: ViewModel
  onClose: () => void
}) {
  const navigate = useNavigate()
  const [question, setQuestion] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [inlineConvId, setInlineConvId] = useState<string | null>(null)
  const turns = useChat((s) => (inlineConvId ? s.byConversation[inlineConvId] : undefined))

  const summary = useMemo(() => collectDashboardSummary(model), [model])
  const suggestions = useMemo(() => {
    const out: string[] = []
    if (summary.metrics[0]) {
      out.push(`围绕「${summary.metrics[0].label}」，拆解近期变化的主要驱动因素与异常点`)
    }
    if (summary.charts[0]) {
      out.push(`结合「${summary.charts[0]}」，对比各维度表现差异并指出需要重点关注的项`)
    }
    out.push(`汇总「${appName} · ${pageTitle}」看板的核心结论，并给出下一步行动建议`)
    return out.slice(0, 3)
  }, [appName, pageTitle, summary])

  const submitQuestion = async (rawText: string, mode: 'inline' | 'jump') => {
    const q = rawText.trim()
    if (!q || submitting) return
    setSubmitting(true)
    try {
      let cid = inlineConvId
      if (!cid || mode === 'jump') {
        cid = await useConversations.getState().create()
        if (mode === 'inline') setInlineConvId(cid)
      }
      // Keep the reader's own words intact. Dashboard labels and values can themselves
      // contain other measures, dates or codes. Limit by Unicode character like the API.
      const context = [appName, pageTitle, ...summary.metrics.map(m => `${m.label} 为 ${m.value}`)]
        .filter(Boolean).map(line => line.replace(/\s+/g, ' ').trim()).join('\n')
      const dashboardContext = Array.from(context).slice(0, 1024).join('')
      const started = useChat.getState().ask(cid, q, {dashboardContext})
      if (!started) {
        toast.warn('当前对话正在处理上一问，请稍候再试')
        return
      }
      setQuestion('')
      if (mode === 'jump') {
        navigate(`/chat/${encodeURIComponent(cid)}`)
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <aside
      className="flex w-full shrink-0 flex-col border-l bg-panel sm:w-[360px] lg:w-[390px]"
      aria-label="看板内嵌问数据抽屉"
      data-app-ask-drawer=""
    >
      <div className="flex items-center justify-between gap-2 border-b px-3.5 py-2.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <Sparkles size={13} style={{ color: 'var(--accent)' }} aria-hidden />
          <span className="truncate text-xs font-semibold">围绕当前看板问数据</span>
        </div>
        <div className="flex items-center gap-1">
          {inlineConvId && (
            <button
              type="button"
              className="btn btn-xs btn-ghost text-[var(--accent)]"
              onClick={() => navigate(`/chat/${encodeURIComponent(inlineConvId)}`)}
              title="在完整问数据页面打开此对话"
              data-app-ask-open-chat=""
            >
              <span>打开问数页</span>
              <ArrowUpRight size={11} aria-hidden />
            </button>
          )}
          <button
            type="button"
            className="rounded p-1 text-faint hover:bg-hover hover:text-fg"
            onClick={onClose}
            aria-label="关闭问数据抽屉"
            data-app-ask-close=""
          >
            <X size={13} aria-hidden />
          </button>
        </div>
      </div>

      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-3.5">
        <div className="rounded-lg border bg-elev p-2.5 text-2xs">
          <div className="font-medium text-dim">看板摘要仅供参考</div>
          <div className="mt-1 text-faint">
            应用：{appName}{pageTitle ? ` · 页面：${pageTitle}` : ''}
          </div>
          {summary.metrics.length > 0 && (
            <div className="mt-1.5 flex flex-wrap gap-1">
              {summary.metrics.map((m) => (
                <span key={m.label} className="rounded border bg-panel px-1.5 py-0.5 text-[10px] text-dim">
                  {m.label}：<span className="tnum font-medium text-fg">{m.value}</span>
                </span>
              ))}
            </div>
          )}
        </div>

        {!turns?.length && (
          <div className="space-y-1.5">
            <div className="text-2xs font-medium text-faint">推荐追问</div>
            {suggestions.map((s) => (
              <button
                key={s}
                type="button"
                onClick={() => void submitQuestion(s, 'inline')}
                className="block w-full rounded-lg border bg-bg px-2.5 py-2 text-left text-xs leading-relaxed text-dim transition-colors hover:border-[var(--accent)] hover:text-fg"
                data-app-ask-suggestion=""
              >
                {s}
              </button>
            ))}
          </div>
        )}

        {turns && turns.length > 0 && (
          <div className="space-y-2.5">
            {turns.map((t) => {
              const ans = extractAnswerText(t.output)
              const isRunning = t.phase === 'planning' || t.phase === 'building' || t.phase === 'running' || t.phase === 'checking'
              return (
                <div key={t.id} className="space-y-1.5 rounded-lg border bg-bg p-2.5 text-xs" data-app-ask-turn={t.phase}>
                  <div className="font-medium text-fg">{t.question}</div>
                  {isRunning && (
                    <div className="flex items-center gap-1.5 text-2xs text-dim">
                      <Spinner size={11} />
                      <span>{t.status || '正在分析看板关联数据…'}</span>
                    </div>
                  )}
                  {t.phase === 'error' && (
                    <div className="text-2xs" style={{ color: 'var(--err)' }}>
                      {t.failure?.title || t.error || '本轮分析未完成'}
                    </div>
                  )}
                  {ans && (
                    <div className="border-t border-hairline pt-2 text-xs leading-relaxed">
                      <MarkdownFollowUpContext.Provider value={(q) => void submitQuestion(q, 'inline')}>
                        <Markdown text={ans} dense />
                      </MarkdownFollowUpContext.Provider>
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        )}
      </div>

      <div className="space-y-2 border-t bg-elev p-3">
        <textarea
          rows={2}
          className="field w-full resize-none text-xs"
          placeholder="围绕当前看板输入追问，回车内联查看解答…"
          aria-label="围绕当前看板提问"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !isComposing(e)) {
              e.preventDefault()
              void submitQuestion(question, 'inline')
            }
          }}
          data-app-ask-input=""
        />
        <div className="flex items-center justify-between gap-2">
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            disabled={!question.trim() || submitting}
            onClick={() => void submitQuestion(question, 'jump')}
            title="带着当前看板上下文跳转到完整问数据页面"
            data-app-ask-jump=""
          >
            <ArrowUpRight size={11} aria-hidden /> 跳转问数页提问
          </button>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={!question.trim() || submitting}
            onClick={() => void submitQuestion(question, 'inline')}
            data-app-ask-send=""
          >
            {submitting ? <Spinner size={11} /> : <Send size={11} aria-hidden />} 发送追问
          </button>
        </div>
      </div>
    </aside>
  )
}

function AppView({ appId, pageId, raw, detail, onEdit, onNavigate }: {
  appId: string; pageId?: string; raw: string | null; detail?: AppDetail
  onEdit: () => void; onNavigate: (pageId: string) => void
}) {
  const navigate = useNavigate()
  const builder = useAtLeast('builder')
  const [askOpen, setAskOpen] = useState(false)
  const { data: model, error, loading, reload } = useLoad((signal) => {
    const params = parseViewParams(raw)
    return pageId ? api.apps.page(appId, pageId, { params }, { signal }) : loadHome(appId, params, { signal })
  }, [appId, pageId, raw])
  usePageTitle(model ? `${APP_TEXT.title} · ${model.app.name}` : null)
  const running = !!model && Object.values(model.sources).some((s) => s.state === 'running')
  usePoll(reload, POLL_MS, running)
  const editable = editableOf(detail)
  const personal = detail?.scope === 'personal'
  // 归档了的应用不能在页面上改；搭建者照旧能打开应用编辑器看（编辑器里写明已归档）
  const editorOnly = !editable && builder && detail?.my_role === 'manage' && !personal

  return (
    <div className="flex h-full flex-col" data-app-page={model?.page.id ?? ''} data-app-scope={detail?.scope ?? ''}>
      <PageHeader
        icon={<LayoutGrid size={14} />}
        title={model?.app.name ?? APP_TEXT.title}
        subtitle={model && model.pages.length <= 1 ? model.page.title : undefined}
        actions={(
          <div className="flex items-center gap-1.5">
            {loading && model && <Spinner size={12} />}
            {personal && <span className="chip" title={PERSONAL_TEXT.badgeHint} data-app-personal="">{PERSONAL_TEXT.badge}</span>}
            <button
              type="button"
              className={clsx('btn btn-sm', askOpen && 'btn-primary')}
              aria-expanded={askOpen}
              onClick={() => setAskOpen((v) => !v)}
              title="围绕当前看板指标与图表直接追问原因或下钻分析"
              data-app-ask-toggle=""
            >
              <MessageSquare size={12} aria-hidden /> 问数据
            </button>
            <button type="button" className="btn btn-sm btn-ghost" onClick={reload} aria-label={APP_TEXT.reload} title={APP_TEXT.reload}>
              <RotateCw size={12} aria-hidden />
            </button>
            {editable && (
              <button type="button" className="btn btn-sm" onClick={onEdit} title={PAGE_EDIT_TEXT.editHint} data-page-edit-start="">
                <PencilLine size={12} aria-hidden /> {PAGE_EDIT_TEXT.edit}
              </button>
            )}
            {editorOnly && (
              <button type="button" className="btn btn-sm" onClick={() => navigate(`${appPath(appId)}/edit`)}>
                <Settings2 size={12} aria-hidden /> {PAGE_EDIT_TEXT.openEditor}
              </button>
            )}
          </div>
        )}
      />
      {model && model.pages.length > 1 && (
        <Tabs label={APP_TEXT.pagesLabel} tabs={model.pages.map((p) => ({ key: p.id, label: p.title || p.id }))}
              active={model.page.id} onChange={onNavigate} />
      )}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <div className="min-h-0 flex-1 overflow-y-auto">
          <div className="mx-auto max-w-5xl space-y-3 p-4">
            {error && !model ? <LoadError error={error} onRetry={reload} />
              : !model ? <Skeleton rows={6} />
              : (
                <>
                  <AppMeta app={model.app} back={<BackLink to="/apps?tab=apps" label={APP_TEXT.backToApps} />} />
                  {/* 刷新之后重取页面：来源换成正在运行的那次，生成完自动换上（剩余次数以刷新的回包为准） */}
                  {personal && detail && <PersonalBar detail={detail} onRefreshed={reload} />}
                  {model.app.needs_upgrade && (
                    <Notice tone="warn" attr={{ 'data-app-needs-upgrade': '' }}>
                      <span className="font-medium">{APP_TEXT.needsUpgrade}</span>：{APP_TEXT.needsUpgradeHint}
                    </Notice>
                  )}
                  {/* 按新口径补算（D-f）：只有 manage 看得到，固定版本升了版、处置为按新口径重算时才有 */}
                  {!personal && <BackfillPanel appId={appId} publishedVersion={model.app.version} onDone={reload} />}
                  <ViewRenderer model={model} appId={appId} onNavigate={onNavigate} onReload={reload} />
                </>
              )}
          </div>
        </div>
        {askOpen && (
          <AppAskDrawer
            appName={model?.app.name ?? detail?.name ?? APP_TEXT.title}
            pageTitle={model?.page.title ?? ''}
            model={model}
            onClose={() => setAskOpen(false)}
          />
        )}
      </div>
    </div>
  )
}
