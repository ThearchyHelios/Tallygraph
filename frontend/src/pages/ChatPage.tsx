import AnswerDefinitionAction from './ledger/AnswerDefinitionAction'
import { WatchQuestionAction } from './WatchQuestionAction'
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from 'react'
import { ChatTasks, needsTaskReview, proposeTask, type TaskPrompt } from './ChatTasks'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  AlertCircle, ArrowRight, BookOpen, Check, ChevronDown, ChevronRight, CloudOff, Database, History, Layers, LayoutGrid, ListTree,
  MessageSquare, PenLine, Pin, Play, Plus, RotateCw, Settings2, ShieldCheck, StepForward, Tag, Trash2, Wrench, Zap,
} from 'lucide-react'
import clsx from 'clsx'
import type { ChatDepth, GroundingSummary } from '../api/chatTurns'
import { ApiError, api } from '../api/client'
import { ApprovalCard } from '../run/RunPanel'
import { AssistantStream, type StreamTurn, type TurnFailure } from '../run/AssistantStream'
import { PromptBox } from '../run/Composer'
import { createRunDecoder, decodeCopilot, exitLabels, type ExitLabelOf, type RunDecoder, type Step } from '../run/decode'
import { catalogPatchesOf } from '../run/catalogPatch'
import { ChatTurnAttributionBar } from '../run/AttributionFunnelCard'
import { LedgerTurn } from '../run/LedgerTurn'
import { DefinitionChoices, DefinitionGuide, definitionLabel } from './ledger/DefinitionGuide'
import { businessDefinitions, type BusinessDefinition } from '../api/businessDefinitions'
import { sourceHandles } from '../canvas/nodeDefs'
import { isComposing, PageHeader, Skeleton, Spinner, StatusBadge, TechDetails, toast } from '../components/ui'
import { humanizeError } from '../lib/errors'
import { explainRunError } from '../lib/explain'
import { canLeave, leavePass } from '../lib/leave'
import { formatNumber, formatTime } from '../lib/format'
import { CHAT_BLUEPRINT_TEXT, CHAT_TURN_TEXT, REJECTED_TEXT, TURN_COST_TEXT, runCostText } from '../lib/terms'
import { useCatalog, useCatalogListState, useDatasources, useOnReconnect, type CatalogListState } from '../store/catalog'
import { useAtLeast } from '../store/auth'
import { useBlueprint } from '../store/blueprint'
import type { BlueprintScope } from '../typesBlueprint'
import { blueprintPath, useCreateScope } from './blueprints/shared'
import {
  agentSteps, busyTurn, isBusy, stepsVisible, turnCost, usageOfTurn, useChat, type Attempt, type ChatTurn, type Failure,
  type ScopeSource,
} from '../store/chat'
import { lastVisited, useConversations } from '../store/conversations'
import {
  ConversationList, purgeConversation, restoreConversation, RUNNING_NO_DELETE, stillRunning,
} from './ConversationList'

/** 页面和会话列表可能晚到。用户已经在操作浮层或其他控件时，保留那里的键盘焦点。 */
function focusOnArrival(input: HTMLTextAreaElement | null) {
  if (!input) return
  const active = document.activeElement
  if (active && active !== document.body && active !== input) return
  input.focus()
  input.setSelectionRange(input.value.length, input.value.length)
}

/**
 * 对话式入口。
 *
 * 画布是给编排的人用的：15 种节点、每种十几个配置项，那是把控制权交到手里的
 * 代价。但大多数时候人要的只是一个答案——"上季度华东销量怎么样"，不关心它
 * 是 input→agent→output 还是别的什么。
 *
 * 所以这一页把图藏起来：你问，它自己接数据源、建流程、跑完、给结论。图仍然
 * 真实存在（可以展开看，也能拿到画布里继续改），只是不再是必经之路。
 *
 * 这里和画布右栏用的是同一个 AssistantStream、同一个 decode.ts——差别只有
 * dense 一个开关。两边各写一套的话，同一次运行在两个页面会讲出不同的故事。
 */
export function ChatPage() {
  const builder = useAtLeast('builder')
  const ask = useChat((s) => s.ask)
  const stop = useChat((s) => s.stop)
  const load = useChat((s) => s.load)
  const hydrate = useChat((s) => s.hydrate)
  const recheck = useChat((s) => s.recheck)
  const setScope = useChat((s) => s.setScope)
  const setDepth = useChat((s) => s.setDepth)
  const depth = useChat((s) => s.depth)
  const { conversationId } = useParams()
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const initialQuery = (searchParams.get('q') || '').trim()
  const focusTurnId = (searchParams.get('turn') || '').trim()
  const focusMode = (searchParams.get('focus') || '').trim()
  const prefilledQueryRef = useRef<string | null>(null)
  const currentId = useConversations((s) => s.currentId)
  const create = useConversations((s) => s.create)
  const select = useConversations((s) => s.select)
  const list = useConversations((s) => s.list)
  const listLoading = useConversations((s) => s.loading)
  const turns = useChat((s) => (currentId ? s.byConversation[currentId] : undefined))
  const loadState = useChat((s) => (currentId ? s.loadState[currentId] : undefined))
  const loadError = useChat((s) => (currentId ? s.loadError[currentId] : undefined))
  const elsewhereId = useChat((s) => {
    for (const [id, ts] of Object.entries(s.byConversation)) {
      if (id !== currentId && isBusy(ts)) return id
    }
    return null
  })
  const backend = useCatalog((s) => s.backend)
  // 在回收站里的对话可以点开看，但不能接着问：问了它也还在回收站里，左栏找不到
  const trashed = useConversations((s) => (currentId ? s.trash.find((c) => c.id === currentId) : undefined))
  const scopeKey = currentId ?? ''
  const scope = useChat((s) => s.scopes[scopeKey]) ?? NO_SCOPE
  const definitionSources = useMemo(() => scope.map(s => s.id), [scope])
  const [chosen, setChosen] = useState<BusinessDefinition>()
  const [taskPrompt, setTaskPrompt] = useState<TaskPrompt>()
  useEffect(() => { setTaskPrompt(undefined) }, [conversationId])
  const [draft, setDraft] = useState('')
  const [tip, setTip] = useState<string | null>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const sources = useDataSources()
  // 停用的库后端不给查（限定了它会被 400 拒掉），范围里只摆启用着的
  const usable = useMemo(() => sources.list.filter((s) => s.enabled !== false), [sources.list])
  const refreshCatalog = useCatalog((s) => s.refresh)
  const pickScope = (next: ScopeSource[]) => setScope(scopeKey, next)

  // URL → store。这是 currentId 唯一的写入口，别处一律靠导航
  useEffect(() => {
    select(conversationId ?? null)
    setChosen(undefined)
    if (conversationId) prefilledQueryRef.current = null
  }, [conversationId, select])

  // 外部页面（如企业决策的诊断分流卡片）通过 /chat?q=... 跳过来时，预填问题到干净的新对话输入框，
  // 不弹回历史对话，也不丢失用户原问题
  useEffect(() => {
    if (!initialQuery || prefilledQueryRef.current === initialQuery) return
    prefilledQueryRef.current = initialQuery
    setChosen(undefined)
    setDraft(initialQuery)
    setTip('已带入来自企业决策的诊断问题，直接发送即可启动查数与异动归因')
    const next = new URLSearchParams(searchParams)
    next.delete('q')
    setSearchParams(next, { replace: true })
    requestAnimationFrame(() => focusOnArrival(inputRef.current))
  }, [initialQuery, searchParams, setSearchParams])

  const incomingDefinition = searchParams.get('definition')
  useEffect(() => {
    if (!incomingDefinition || conversationId || initialQuery) return
    let active = true
    setChosen(undefined)
    businessDefinitions.describe(definitionSources, [incomingDefinition]).then(({items}) => {
      if (!active) return
      const item = items.find(d => d.ref === incomingDefinition)
      if (!item) throw new Error()
      setChosen(item)
      setDraft(text => text.trim() || item.name)
      setTip('已带入指定口径，请确认时间和范围后发送。')
      requestAnimationFrame(() => focusOnArrival(inputRef.current))
    }).catch(() => {
      if (active) setTip('所选口径已变更或不可用，请在当前范围内重新选择。')
    }).finally(() => {
      if (!active) return
      prefilledQueryRef.current = incomingDefinition
      const next = new URLSearchParams(searchParams)
      next.delete('definition')
      setSearchParams(next, {replace: true})
    })
    return () => { active = false }
  }, [incomingDefinition, initialQuery, conversationId, definitionSources, searchParams, setSearchParams])

  // /chat 不带 id：落到上次那个，没有就列表第一条。用 replace 而不是 push，
  // 否则按后退会回到这个空壳地址、又被弹回来，人就卡在这儿出不去了
  useEffect(() => {
    if (conversationId || listLoading || !list.length || initialQuery || incomingDefinition || prefilledQueryRef.current) return
    const last = lastVisited()
    const target = list.find((c) => c.id === last)?.id ?? list[0].id
    navigate(`/chat/${target}`, { replace: true })
  }, [conversationId, listLoading, list, navigate, initialQuery, incomingDefinition])

  // 地址指着一个不存在的对话（被删了、链接过期了）。不能白屏，也不能一声不响
  // 地跳走——点开一个链接却到了别的地方，得让人知道为什么。
  //
  // 必须等列表加载完再判：列表是异步取的，在那之前"找不到"是假的，
  // 照着它跳会让每次深链接进入都先闪一下错误提示
  //
  // 「不存在」以取详情的 404 为准，而不是「列表里没有」：刚建出来的会话可能被
  // 一次更早发出、更晚回来的列表请求盖掉；断网时列表和详情都取不到，那是「没取
  // 回来」，得留在原地给重试，不能当成坏地址把人带走
  const reported = useRef<string | null>(null)
  const missing = loadState === 'error' && loadError instanceof ApiError && loadError.status === 404
  useEffect(() => {
    if (reported.current !== conversationId) reported.current = null
    if (!conversationId || listLoading || !missing) return
    // 同一个坏地址只说一次。StrictMode 会把 effect 跑两遍，依赖里的 list
    // 变一次又会再跑一遍——不记着的话同一句提示会连弹好几条
    if (reported.current === conversationId) return
    reported.current = conversationId
    useChat.getState().forget(conversationId)
    // 列表里还挂着它，说明列表是过时的（别的标签页删掉了）：顺手刷新
    if (list.some((c) => c.id === conversationId)) void useConversations.getState().load()
    const next = list.find((c) => c.id !== conversationId)
    toast.info(next ? '该对话不存在，已为你打开最近的对话' : '该对话不存在')
    navigate(next ? `/chat/${next.id}` : '/chat', { replace: true })
  }, [conversationId, listLoading, list, navigate, missing])

  // 切到哪个会话就把哪个会话的内容取回来。内存里已经有的不会回源——
  // 那一份带着这次跑出来的完整步骤，回源拿到的只有问题和答案
  useEffect(() => { if (currentId) void load(currentId) }, [currentId, load])

  // 后端断开又连上：只补取加载失败的那个，正在进行的轮次一个都不碰；
  // 停在「正在核对」的轮次（核对请求撞上了断网）再核对一次
  useOnReconnect(() => {
    if (!currentId) return
    const st = useChat.getState()
    if (st.loadState[currentId] === 'error') void load(currentId, { force: true })
    for (const t of st.byConversation[currentId] ?? []) {
      if (t.phase === 'checking' && !t.hydrated) void hydrate(currentId, t.id)
      if (t.phase === 'unknown') void recheck(currentId, t.id)
    }
  })

  // 范围里的库不在了（删了、停用了）：从范围里拿掉并说一声。不拿掉的话下一问会被
  // 后端 400 拒掉；悄悄拿掉的话，人以为还只查那个库
  useEffect(() => {
    if (sources.state !== 'ready' || !scope.length) return
    const alive = new Set(usable.map((s) => s.id))
    const gone = scope.filter((s) => !alive.has(s.id))
    if (!gone.length) return
    const left = scope.filter((s) => alive.has(s.id))
    setScope(scopeKey, left)
    toast.info(`数据源「${gone.map((s) => s.name).join('、')}」已删除或停用，`
      + (left.length ? '已从本对话的查询范围中移除' : '本对话已恢复为不限数据源'))
  }, [sources.state, usable, scope, scopeKey, setScope])

  const busy = busyTurn(turns)
  // 回收站里接回了一次还活着的运行：和列表里一样，停下来之前不给彻底删除
  const trashBusy = !!trashed && stillRunning(trashed, turns)
  // 另一个会话在跑：这里照样能问（各跑各的），但得让人知道那边没停
  const elsewhere = useMemo(() => {
    if (!elsewhereId) return null
    const ts = useChat.getState().byConversation[elsewhereId]
    return { id: elsewhereId, title: list.find((c) => c.id === elsewhereId)?.title || ts?.[ts.length - 1]?.question || '' }
  }, [elsewhereId, list])

  const blocked = loadState === 'loading' ? '正在加载对话历史…'
    : loadState === 'error' ? '对话历史加载失败，请点击上方的「重试」'
    : trashed ? '该对话在回收站中，恢复后才能继续提问'
    : backend === 'down' ? '无法连接服务，暂时不能发送'
    : null

  const send = async (text?: string, choiceTurn?: string, questionOnly = false) => {
    const q = (text ?? draft).trim()
    if (!q || busy || blocked) return
    if (!questionOnly && !choiceTurn && needsTaskReview(q)) {
      setTaskPrompt({text: q, compound: true})
      return
    }
    // Let the server resolve references to the last answer before opening a generic task picker.
    const last = turns?.[turns.length - 1]?.meta
    const refersToAnswer = (last?.questionScope?.metric_name || last?.questionScope?.metrics?.length || last?.answerAction)
      && /(?:这|那|上次|刚才)(?:个|些|几个|次|的)?(?:结果|数字|指标|口径|定义|对象|数据)|这几个|它们/.test(q)
    const task = !questionOnly && !choiceTurn && !refersToAnswer && proposeTask(q)
    if (task) {
      setTaskPrompt({task, text: q})
      return
    }
    if (chosen && ![chosen.name, ...chosen.aliases].some(term =>
      q.normalize('NFKC').toLowerCase().includes(term.normalize('NFKC').toLowerCase()))) {
      toast.info('请在问题中写明已选的指标名称，或先取消口径选择。')
      return
    }
    // 没有会话就先开一个。第一次进来的人不该先被要求"新建对话"
    let id = currentId
    if (!id) {
      try {
        id = await create()
      } catch (e) {
        toast.error(e)
        return
      }
    }
    // 首屏上点过的范围跟着带进新建出来的会话，首屏那份用完就清掉
    if (!currentId) {
      setScope(id, scope)
      setScope('', [])
    }
    // 地址要跟上，否则内容已经在新对话里、地址栏还停在 /chat
    if (id !== currentId) navigate(`/chat/${id}`, { replace: true })
    if (!ask(id, q, { scope, choiceTurn, definitionRef: chosen?.ref })) return
    prefilledQueryRef.current = null
    setChosen(undefined)
    setDraft('')
    setTip(null)
  }

  /** 「换个说法」：原问题填回来，光标放到末尾，让人改而不是重打 */
  const rephrase = (question: string) => {
    setChosen(undefined)
    setDraft(question)
    setTip('换个说法：写明要查询的数据库、时间范围和指标，更容易一次查询准确')
    requestAnimationFrame(() => {
      const el = inputRef.current
      if (!el) return
      el.focus()
      el.setSelectionRange(el.value.length, el.value.length)
    })
  }

  const pick = (q: string) => {
    setChosen(undefined)
    setDraft(q)
    requestAnimationFrame(() => inputRef.current?.focus())
  }

  const streamTurns = useMemo(() => (turns ?? []).map(turn => {
    const view = toStreamTurn(turn)
    return trashed && view.canCorrectDefinition ? { ...view, canCorrectDefinition: false } : view
  }), [turns, trashed])
  const lastId = turns?.[turns.length - 1]?.id
  // 上一轮以助手反问收尾：输入框提示回答它（N11）
  const lastTurn = turns?.[turns.length - 1]
  const answering = !!lastTurn?.asked && (lastTurn.phase === 'done' || lastTurn.phase === 'ready')
  useLazyHydrate(currentId, turns)

  // 三种「没有轮次」要分开画：还在取、取失败、真的是空的。以前三者都是「问点什么」，
  // 加载失败时用户一提问，历史在这次页面里就再也回不来了
  const hasPrefilledNewChat = !currentId && Boolean(initialQuery || prefilledQueryRef.current)
  const view: 'pending' | 'loading' | 'error' | 'hero' | 'stream' =
    hasPrefilledNewChat ? 'hero'
      : !currentId ? (listLoading || list.length ? 'pending' : 'hero')
        : loadState === 'error' && !turns?.length ? 'error'
          : (loadState === 'loading' || !loadState) && !turns?.length ? 'loading'
            : !turns?.length ? 'hero'
              : 'stream'

  // 库列表还在取、或者没取回来时也挂着：从上一问接过来的范围照样会发出去，得看得见。
  // 没东西可摆时它自己不画
  const scopePicker = usable.length > 0 || scope.length > 0 || sources.state !== 'ready'
    ? <ScopePicker sources={usable} scope={scope} onChange={pickScope}
                   unconfirmed={sources.state === 'loading' ? '正在确认' : sources.state === 'error' ? '状态获取失败' : undefined} />
    : null
  const picker = (
    <div className="flex min-w-0 flex-wrap items-center gap-1">
      <DepthPicker depth={depth} onChange={setDepth} />
      {scopePicker}
      <button type="button" disabled={!!busy || !!blocked} className="btn btn-xs" data-business-actions=""
        onClick={() => setTaskPrompt({text: draft.trim()})}>办业务</button>
      {taskPrompt && <ChatTasks prompt={taskPrompt} chosen={chosen} sources={definitionSources}
        close={() => setTaskPrompt(undefined)} ask={() => {
          setTaskPrompt(undefined)
          void send(taskPrompt.text, undefined, true)
        }} />}
      <DefinitionGuide sourceIds={definitionSources} onChoose={busy || blocked ? undefined : item => {
        setChosen(item)
        setDraft(text => text.trim() ? text : item.name)
        setTip(null)
        requestAnimationFrame(() => inputRef.current?.focus())
      }} />
      {chosen && (
        <div className="flex min-w-0 basis-full flex-wrap items-center gap-1 rounded bg-accent-soft px-2 py-1 text-xs" data-chosen-definition="">
          <span className="min-w-0 break-words">本次指定 · {chosen.name} · {definitionLabel(chosen)}</span>
          <button className="btn btn-xs" type="button" onClick={() => setChosen(undefined)}>取消选择</button>
        </div>
      )}
    </div>
  )

  const dock = (
    <div className="shrink-0 border-t px-4 pb-3 pt-2">
      <div className="mx-auto max-w-3xl">
        {elsewhere && !busy && (
          <div className="mb-1.5 flex items-center gap-1.5 text-2xs text-faint" role="status">
            <StatusBadge status="running" size={11} decorative />
            <span className="min-w-0 truncate">
              对话「{elsewhere.title}」正在运行，这里可以照常提问
            </span>
            <Link to={`/chat/${elsewhere.id}`} className="shrink-0 text-[var(--accent)] hover:underline">
              查看
            </Link>
          </div>
        )}
        {tip && !busy && <div className="mb-1.5 text-2xs text-faint">{tip}</div>}
        <PromptBox
          inputRef={inputRef}
          size="dock"
          value={draft}
          onChange={setDraft}
          onSubmit={() => void send()}
          busy={!!busy}
          onStop={() => currentId && stop(currentId)}
          stopLabel="停止这一轮"
          blocked={blocked}
          label="向数据提问"
          placeholder={answering ? CHAT_BLUEPRINT_TEXT.answerPlaceholder : '输入你的问题…'}
          leading={picker}
        />
      </div>
    </div>
  )

  let body: ReactNode
  if (view === 'hero') {
    body = (
      <ChatHero
        sources={sources}
        usable={usable}
        scope={scope}
        onScope={pickScope}
        picker={picker}
        inputRef={inputRef}
        draft={draft}
        setDraft={setDraft}
        tip={tip}
        onSend={() => void send()}
        onPick={pick}
        blocked={blocked}
      />
    )
  } else if (view === 'pending' || view === 'loading') {
    body = (
      <>
        <TurnSkeleton />
        {dock}
      </>
    )
  } else if (view === 'error') {
    body = (
      <>
        <LoadFailed error={loadError} onRetry={() => currentId && void load(currentId, { force: true })} />
        {dock}
      </>
    )
  } else {
    body = (
      <AssistantStream
        turns={streamTurns}
        approvalsFor={(t) => <TurnExtras turnId={t.id} readOnly={!!trashed} />}
        detailsFor={t => {
          const turn = turns?.find(x => x.id === t.id)
          if (!currentId || !turn || !showAnswerFirst(turn)) return
          return (content, action) => (
            <AnswerDetails conversationId={currentId} turn={turn} action={action}>
              {content}
            </AnswerDetails>
          )
        }}
        renderTurnActions={(t) => {
          const turn = turns?.find((x) => x.id === t.id)
          if (!currentId || !turn) return null
          const offer = turn.meta?.answerAction
          if (!trashed && offer && turns?.some(x => x.serverId === offer.turnId && x.run?.id === offer.runId)) {
            if (offer.kind === 'watch') return <WatchQuestionAction turnId={offer.turnId}/>
            if (offer.kind === 'correct') return <AnswerDefinitionAction turnId={offer.turnId} runId={offer.runId} standalone/>
            if (offer.kind === 'diagnose') return (
              <button type="button" className="btn btn-xs" onClick={() => {
                const next = new URLSearchParams(searchParams)
                next.set('turn', offer.turnId)
                next.set('focus', 'attribution')
                setSearchParams(next, { replace: true })
              }}>回到原结果核对归因范围</button>
            )
          }
          const asked = turn.meta?.asked
          const options = asked && asked !== true && Array.isArray(asked.options)
            ? asked.options.filter((x) => typeof x === 'string' && x.trim()) : []
          if (turn.asked && t.id === lastId && !trashed && options.length) {
            const changed = (turn.scope ?? []).map((x) => x.id).sort().join() !== scope.map((x) => x.id).sort().join()
            if (!changed && asked && asked !== true && asked.compareDefinitions && turn.serverId) {
              return (
                <DefinitionChoices key={JSON.stringify([turn.serverId, options])} turnId={turn.serverId}
                  options={options} disabled={!!busy || !!blocked || !!draft.trim() || !!chosen}
                  choose={label => void send(label, turn.serverId ?? undefined, true)} />
              )
            }
            return (
              <div role="group" aria-label="确认统计条件" className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                {changed ? <span className="text-dim">数据范围已改变，请在新范围内重新提问。</span> : (
                  <>
                    {options.map((option) => (
                      <button type="button" key={option}
                        className="max-w-full break-words rounded-md border px-3 py-1.5 text-left hover:bg-soft disabled:opacity-50"
                        disabled={!!busy || !!blocked || !!draft.trim() || !!chosen} onClick={() => void send(option, undefined, true)}>
                        {option}
                      </button>
                    ))}
                    <span className="text-faint">也可以直接输入你的条件</span>
                  </>
                )}
              </div>
            )
          }
          // 轮次底部：口径账本的摘要和动作（交付了的轮次才有：封存后在后台比对，见 run/LedgerTurn），再是异动归因/事后核查与补救动作
          const doneWithRun = turn.phase === 'done' && !!turn.run?.id && !turn.asked
          const canAttr = doneWithRun && !!turn.serverId
          if (!doneWithRun && !hasRemedies(turn)) return null
          return (
            <>
              {doneWithRun && !showAnswerFirst(turn) && <AnswerScope turn={turn} />}
              {doneWithRun && t.id === lastId && !trashed && (turn.meta?.questionScope?.metric_name || turn.meta?.questionScope?.metrics?.length) && (
                <div role="group" aria-label="后续提问" className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-dim">
                  <span>可直接说要换的条件</span>
                  {turn.meta?.businessEdit?.canUndo && (
                    <button type="button" className="text-accent hover:underline disabled:opacity-50"
                      disabled={!!busy || !!blocked || !!draft.trim() || !!chosen}
                      onClick={() => void send('撤销上一次修改', undefined, true)}>撤销这次修改</button>
                  )}
                  <button type="button" className="hover:underline disabled:opacity-50"
                    disabled={!!busy || !!blocked || !!draft.trim() || !!chosen}
                    onClick={() => void send('重新开始', undefined, true)}>不再沿用条件</button>
                </div>
              )}
              {doneWithRun && <LedgerTurn runId={turn.run!.id} runClass={turn.run!.run_class} done readOnly={!!trashed} />}
              {doneWithRun && turn.serverId && !trashed && turn.meta?.questionScope?.metric_name && (
                <WatchQuestionAction turnId={turn.serverId} />
              )}
              {canAttr && (
                <ChatTurnAttributionBar
                  turnId={turn.serverId}
                  question={turn.question}
                  done
                  readOnly={!!trashed}
                  focusAttribution={focusMode === 'attribution' && !!focusTurnId && focusTurnId === turn.serverId}
                  onFocusedAttribution={() => {
                    const next = new URLSearchParams(searchParams)
                    next.delete('turn')
                    next.delete('focus')
                    setSearchParams(next, { replace: true })
                  }}
                />
              )}
              {hasRemedies(turn) && (
                <Remedies conversationId={currentId} turnId={t.id} last={t.id === lastId} onRephrase={rephrase}
                          readOnly={!!trashed} />
              )}
            </>
          )
        }}
        onFollowUp={(text) => {
          // 追问是从表格里派生的一句话，点了就问；这会儿发不出去就先放进输入框
          if (busy || blocked) pick(text)
          else void send(text)
        }}
        onOpenGraph={!builder || trashed ? undefined : async (graph, question, turnId) => {
          // 建成一张新工作流，走它自己的地址。以前是 setGraph(graph)：只换掉了画布
          // 上的节点，store 里的 workflow 还是上一次打开的那张图——于是 ⌘S 把那张图
          // 整张覆盖了（旧版本还在版本表里，界面上却没有入口找回）；没打开过图时
          // ⌘S 则什么都不做，也不说一声。
          // 画布上还有没保存的改动：先问要不要放弃，再建——建完才问，人说「取消」就留下一张孤儿工作流
          if (!(await canLeave('/studio/'))) return
          try {
            const name = `问数据：${(question ?? '').trim().slice(0, 24) || '未命名'}`
            // 新工作流记下出自哪次运行、哪段对话、哪一轮（服务端核对，同「提取成工作流」的来源）：沉淀和召回要找得到它。
            // 这一轮还没运行过（只建了图）的没有来源可记
            const turn = turns?.find((t) => t.id === turnId)
            const origin = turn?.run?.id
              ? { run_id: turn.run.id, ...(currentId ? { conversation_id: currentId } : {}),
                  ...(currentId && turn.serverId ? { turn_id: turn.serverId } : {}) }
              : undefined
            // 来源核对不过（运行刚被删）：来源只是留痕，不挡「在画布里打开」，不带来源照常新建
            const created = await (origin
              ? api.workflows.create({ name, graph, origin }).catch((e) => (
                e instanceof ApiError && e.code === 'workflow_origin_invalid'
                  ? api.workflows.create({ name, graph }) : Promise.reject(e)))
              : api.workflows.create({ name, graph }))
            void refreshCatalog()
            navigate(`/studio/${created.id}`, leavePass())
            toast.ok('已在画布中新建工作流，原有工作流不受影响')
          } catch (e) {
            toast.error(e)
          }
        }}
        footer={dock}
      />
    )
  }

  return (
    // relative：窄屏上会话列表是浮在正文上面的抽屉，按这一层定位
    <div className="relative flex h-full">
      <ConversationList />
      <div className="flex min-w-0 flex-1 flex-col">
        <PageHeader icon={<MessageSquare size={14} />} title="问数据"
                    subtitle="描述需求，助手会自动连接数据源、搭建工作流并给出结论" />
        {trashed && (
          // 输入框那里也写着为什么发不出去；这里给出路，免得人再回左栏的回收站里找它
          <div data-trash-banner="" role="status"
               className="flex shrink-0 items-center gap-2 border-b bg-elev px-4 py-1.5 text-xs">
            <Trash2 size={13} className="shrink-0 text-faint" aria-hidden />
            <span className="min-w-0 flex-1 text-dim">该对话在回收站中，可以查看，恢复后才能继续提问。</span>
            <button className="btn btn-xs btn-primary" onClick={() => void restoreConversation(trashed, navigate)}>
              恢复
            </button>
            <button className="btn btn-xs btn-ghost text-[var(--err)]"
                    disabled={trashBusy} title={trashBusy ? RUNNING_NO_DELETE : undefined}
                    onClick={() => void purgeConversation(trashed, navigate)}>
              彻底删除
            </button>
          </div>
        )}
        {/* min-h-0 是关键：AssistantStream 的根是 h-full，内容一长，flex 子项的
            min-height:auto 就不让它收缩，再加上面 48px 的页头，输入框和发送键
            被推出视口，整页还能多滚一截 */}
        <div className="flex min-h-0 flex-1 flex-col">{body}</div>
      </div>
    </div>
  )
}

/**
 * 一轮对话 → 一条助手流。
 *
 * 建图和跑图是两套完全独立的协议（SSE 操作流 vs 事件 WebSocket，不共享
 * seq 和 node_id），但对用户是同一件事的两半：先想清楚怎么做，再去做。
 * 拼成一条步骤序列，看到的才是一个连续的过程。
 *
 * 按轮次对象缓存：store 只替换变了的那一轮，其余轮次引用不变，于是一条事件
 * 只重解码它自己那一轮，而不是整个会话的每一轮。
 */
interface TurnStreamMemo {
  ops: ChatTurn['ops']
  events: ChatTurn['events']
  visible: boolean
  finalStatus?: string
  finalPending?: boolean
  graph: ChatTurn['graph']
  steps: Step[]
  catalogPatches: ReturnType<typeof catalogPatchesOf>
  status: StreamTurn['status']
  phase: ChatTurn['phase']
  rejected: ChatTurn['rejected']
  asked: ChatTurn['asked']
  thinking: ChatTurn['thinking']
  output: ChatTurn['output']
  failure: ChatTurn['failure']
  errorText: ChatTurn['error']
  queries: number | undefined
  serverId: ChatTurn['serverId']
  runId: string | undefined
  runClass: NonNullable<ChatTurn['run']>['run_class'] | undefined
  explanation: ChatTurn['explanation']
  noQuery: ChatTurn['noQuery']
  review: ChatTurn['review']
  rawOutput: ChatTurn['rawOutput']
  startedAt: ChatTurn['startedAt']
  endedAt: ChatTurn['endedAt']
  metaMs: number | undefined
  usage: ReturnType<typeof usageOfTurn>
  streamTurn: StreamTurn
}

const streamCache = new WeakMap<ChatTurn, StreamTurn>()
const opsDecodeCache = new WeakMap<ChatTurn['ops'], {
  copilotSteps: Step[]
  catalogPatches: ReturnType<typeof catalogPatchesOf>
}>()
const eventsMemoCache = new WeakMap<ChatTurn['events'], TurnStreamMemo>()
const turnDecoders = new Map<string, {
  graph: ChatTurn['graph']
  exitLabelOf?: ExitLabelOf
  decoder: RunDecoder
}>()
const MAX_TURN_DECODERS = 64

function decoderForTurn(turn: ChatTurn): RunDecoder {
  const cur = turnDecoders.get(turn.id)
  if (cur && cur.graph === turn.graph) return cur.decoder
  const exitLabelOf = turn.graph?.nodes?.length
    ? exitLabels(turn.graph.nodes.map((n) => ({ id: n.id, type: n.type, config: n.data?.config })), sourceHandles)
    : undefined
  const decoder = createRunDecoder({ exitLabelOf })
  if (!cur && turnDecoders.size >= MAX_TURN_DECODERS) {
    const oldest = turnDecoders.keys().next().value
    if (oldest !== undefined) turnDecoders.delete(oldest)
  }
  turnDecoders.set(turn.id, { graph: turn.graph, exitLabelOf, decoder })
  return decoder
}

function toStreamTurn(turn: ChatTurn): StreamTurn {
  const directHit = streamCache.get(turn)
  if (directHit) return directHit

  const live = turn.phase === 'planning' || turn.phase === 'building' || turn.phase === 'running'
  const status = live ? liveLine(turn)
    : turn.asked && (turn.phase === 'done' || turn.phase === 'ready') ? CHAT_BLUEPRINT_TEXT.asked
    : turn.phase === 'checking' || turn.phase === 'suspended' || turn.phase === 'ready' || turn.phase === 'unknown'
      ? turn.status
      : undefined
  // 折回历史过程后保留已取到的复核提示和失败摘要，详细轨迹由 AnswerDetails 控制。
  const visible = stepsVisible(turn) || (showAnswerFirst(turn) && turn.events.length > 0)
  const finalStatus = turn.final?.status
  const finalPending = turn.final?.pending
  const usage = usageOfTurn(turn)

  // 流式阶段 patchTurn 每秒多次克隆外层 ChatTurn（writing / status 跳动），但 turn.ops 和 turn.events 引用未变：
  // 按 ops / events 引用命中缓存，避免每次 token 增量把整轮轨迹从头重算
  const prevMemo = eventsMemoCache.get(turn.events)
  const traceUnchanged = !!prevMemo
    && prevMemo.ops === turn.ops
    && prevMemo.events === turn.events
    && prevMemo.visible === visible
    && prevMemo.finalStatus === finalStatus
    && prevMemo.finalPending === finalPending
    && prevMemo.graph === turn.graph

  if (
    traceUnchanged
    && prevMemo.status === status
    && prevMemo.phase === turn.phase
    && prevMemo.rejected === turn.rejected
    && prevMemo.asked === turn.asked
    && prevMemo.thinking === turn.thinking
    && prevMemo.output === turn.output
    && prevMemo.failure === turn.failure
    && prevMemo.errorText === turn.error
    && prevMemo.queries === turn.meta?.queries
    && prevMemo.streamTurn.canCorrectDefinition === !!(turn.meta?.questionScope?.metric_name || turn.meta?.questionScope?.metrics?.length)
    && prevMemo.streamTurn.feedback === turn.meta?.feedback
    && prevMemo.serverId === turn.serverId
    && prevMemo.runId === turn.run?.id
    && prevMemo.runClass === turn.run?.run_class
    && prevMemo.explanation === turn.explanation
    && prevMemo.noQuery === turn.noQuery
    && prevMemo.review === turn.review
    && prevMemo.rawOutput === turn.rawOutput
    && prevMemo.startedAt === turn.startedAt
    && prevMemo.endedAt === turn.endedAt
    && prevMemo.metaMs === turn.meta?.ms
    && prevMemo.usage === usage
  ) {
    streamCache.set(turn, prevMemo.streamTurn)
    return prevMemo.streamTurn
  }

  let opsDecoded = opsDecodeCache.get(turn.ops)
  if (!opsDecoded) {
    opsDecoded = {
      copilotSteps: decodeCopilot(turn.ops),
      catalogPatches: catalogPatchesOf(turn.ops),
    }
    opsDecodeCache.set(turn.ops, opsDecoded)
  }

  // 从库里恢复且还没点开「执行过程」时没有事件，不重建运行步骤。
  const steps = traceUnchanged
    ? prevMemo.steps
    : visible
      ? [...opsDecoded.copilotSteps, ...decoderForTurn(turn).decode(turn.events, turn.final)]
      : []

  const f = turn.failure
  const out: StreamTurn = {
    id: turn.id,
    serverTurnId: turn.serverId ?? undefined,
    canCorrectDefinition: !!(turn.meta?.questionScope?.metric_name || turn.meta?.questionScope?.metrics?.length),
    feedback: turn.meta?.feedback,
    question: turn.question,
    // 取消、中断在流里按「结束了」画：它们不是故障，不该出红框；头部的徽标和
    // 状态词由 statusCode 说清，要做什么由下面的补救动作说清
    phase: turn.phase === 'waiting' ? 'waiting'
      : turn.phase === 'error' ? 'error'
      : live || turn.phase === 'checking' ? 'running' : 'done',
    // 没核对上的不知道结局，用「未运行」那个空心点，不画成完成也不画成失败
    // 被人驳回的（turn.rejected，服务端 end_reason=rejected）照 lib/status 写「被驳回」，不写「已取消」
    statusCode: turn.phase === 'cancelled' ? (turn.rejected ? 'rejected' : 'cancelled')
      : turn.phase === 'suspended' ? 'suspended'
      // 助手反问：这一轮结束了，在等用户回答
      : turn.asked && turn.phase === 'done' ? 'waiting'
      : turn.phase === 'ready' || turn.phase === 'unknown' ? 'idle'
      : undefined,
    tone: turn.phase === 'suspended' || turn.phase === 'unknown' ? 'warn' : undefined,
    // 进行中的写此刻在做什么；结束了的用全站统一的状态词
    status,
    steps,
    thinking: turn.thinking,
    output: turn.output,
    error: turn.phase === 'error' && f ? streamError(turn, f) : turn.error || undefined,
    // 事件没取回来时头部的「N 次查询」靠落库的次数
    queries: turn.meta?.queries,
    runId: turn.run?.id,
    runClass: turn.run?.run_class,
    graph: turn.graph,
    graphNote: turn.explanation,
    // 助手提出的数据目录修改：每条一张卡片，人点保存才写入。不随「执行过程」收起——要人拿主意的事不能藏着
    catalogPatches: opsDecoded.catalogPatches,
    noQuery: turn.noQuery,
    review: turn.review,
    rawOutput: turn.rawOutput,
    // 不在跑的一律明说「没有实时计时」（null）：正在核对的历史轮次，流结束到对账完成之间
    // 可能先到一两条事件，流会拿第一步的起点顶上，计时器从提问那天跑起
    startedAt: live ? turn.startedAt : null,
    elapsedMs: !live && turn.endedAt ? turn.endedAt - turn.startedAt : turn.meta?.ms ?? undefined,
    cost: costOf(turn),
  }

  streamCache.set(turn, out)
  eventsMemoCache.set(turn.events, {
    ops: turn.ops,
    events: turn.events,
    visible,
    finalStatus,
    finalPending,
    graph: turn.graph,
    steps,
    catalogPatches: opsDecoded.catalogPatches,
    status,
    phase: turn.phase,
    rejected: turn.rejected,
    asked: turn.asked,
    thinking: turn.thinking,
    output: turn.output,
    failure: turn.failure,
    errorText: turn.error,
    queries: turn.meta?.queries,
    serverId: turn.serverId,
    runId: turn.run?.id,
    runClass: turn.run?.run_class,
    explanation: turn.explanation,
    noQuery: turn.noQuery,
    review: turn.review,
    rawOutput: turn.rawOutput,
    startedAt: turn.startedAt,
    endedAt: turn.endedAt,
    metaMs: turn.meta?.ms,
    usage,
    streamTurn: out,
  })
  return out
}

/**
 * 这一轮的花费（助手建图 + 运行 + 复核，store 的 usageOfTurn）：没花钱、也没有估不出的（演示模型、老轮次）不写。
 * 悬停写各部分，估不出的照实说金额只是下限
 */
function costOf(turn: ChatTurn): StreamTurn['cost'] {
  const usage = usageOfTurn(turn)
  const total = turnCost(usage)
  if (!usage || !total || (!total.usd && !total.unpriced)) return undefined
  const text = runCostText(total.usd, total.unpriced)
  if (!text) return undefined
  const part = (label: string, u: { cost_usd?: number | null; unpriced_calls?: number } | undefined) =>
    `${label} ${runCostText(u?.cost_usd ?? 0, u?.unpriced_calls ?? 0) ?? '—'}`
  const run = turnCost({ earlier: usage.earlier, run: usage.run })
  const parts = [
    part(TURN_COST_TEXT.copilot, usage.copilot),
    part(TURN_COST_TEXT.run, run ? { cost_usd: run.usd, unpriced_calls: run.unpriced } : undefined),
    part(TURN_COST_TEXT.review, usage.review),
  ].join(' · ')
  return {
    text: total.unpriced && !total.usd ? '模型调用费用未知' : `模型调用费用 ${text}`,
    title: [TURN_COST_TEXT.title(parts), total.unpriced ? TURN_COST_TEXT.unpriced(total.unpriced) : '']
      .filter(Boolean).join('\n'),
  }
}

/**
 * 交给流里报错块的那份：store 已经拆好的标题、原因、怎么办，照原样画。运行的失败在
 * store 里就按 lib/explain 讲过了（和记录页同一套说法），再把原话交过去会被翻第二遍；
 * 拼成一行「标题：原因」交出去，又会被当成一句原话，整句成了粗体标题。
 * 直达入口（去模型接入、去工具库）跟着 fix 走：新写的失败 store 记着；库里恢复的老失败
 * 没记，拿原话认一下该去哪儿，只取 fix
 */
function streamError(turn: ChatTurn, f: Failure): TurnFailure {
  const { fix, fixTo, fixFirst } = failureFix(turn, f)
  return {
    title: f.title, reason: f.reason, hint: f.hint, detail: f.detail,
    ...(fix ? { fix } : {}), ...(fixTo ? { fixTo } : {}), ...(fixFirst ? { fixFirst } : {}),
  }
}

/** 该去哪儿改：store 记着就用它的，库里恢复的老失败拿原话再认一次 */
function failureFix(turn: ChatTurn, f: Failure): Pick<TurnFailure, 'fix' | 'fixTo' | 'fixFirst'> {
  if (f.fix) return { fix: f.fix, fixTo: f.fixTo, fixFirst: f.fixFirst }
  if (!f.source || !turn.run?.id) return {}
  const x = explainRunError(f.source, f.detail)
  return { fix: x.fix, fixTo: x.fixTo, fixFirst: x.fixFirst }
}

/**
 * 进行中的那一句。模型出字时说写了多少，只在想时说想到哪了——一次模型调用
 * 常常要几十秒，以前这几十秒里只有一行不动的「正在分析…」，分不清是在写还是卡住。
 * 答案原文不在这里露：它要等复核完才摆出来
 */
function liveLine(turn: ChatTurn): string {
  const w = turn.phase === 'running' ? turn.writing : null
  if (w?.chars) return `正在撰写 · 已生成 ${formatNumber(w.chars)} 字`
  const thought = w?.thought ? lastSentence(w.thought) : ''
  return thought ? `正在思考：${thought}` : turn.status
}

/**
 * 思考流里最后一句完整的话。还在写的半句一般不用：字一个个往外蹦，读不成句；
 * 只有一句都还没写完、而这半句已经够长时才先拿它顶上
 */
function lastSentence(text: string): string {
  const parts = text.split(/(?<=[。！？!?；;\n]|\.\s)/)
  const closed = /[。！？!?；;\n]$|\.\s$/.test(text) ? parts : parts.slice(0, -1)
  const pick = [...closed].reverse().find((p) => p.trim())
    ?? (parts.length === 1 && text.trim().length >= 12 ? text : '')
  return pick.trim().replace(/[。！？!?；;.]$/, '').slice(0, 120)
}

/**
 * 挂在一轮里面的东西：待办的审批、「跑一下」、历史轮次的「执行过程」开关。
 *
 * 从库里恢复的轮次没有事件流——一次会话几十轮，把每轮的事件都预加载回来
 * 是几十个请求换一堆没人看的步骤。所以默认只显示问题和答案，想看过程再取。
 */
/**
 * 回答上的「做成应用」：带着这次运行建一个运行起点的蓝图（服务端按 from-run 提取，
 * 只保留实际执行的步骤），直接进蓝图页——整理成卡片、用真数试一次、确认发布，不再跳画布的发布弹窗。搭建者建共享蓝图；
 * 使用者在管理员开了个人应用时建个人蓝图。「在画布里打开」照旧在回答的流程图上
 */
function MakeAppButton({ runId, scope }: { runId: string; scope: BlueprintScope }) {
  const navigate = useNavigate()
  const [busy, setBusy] = useState(false)
  return (
    <button className="btn btn-xs btn-ghost" disabled={busy} data-make-app={scope}
            title={scope === 'personal' ? CHAT_BLUEPRINT_TEXT.makeAppHintPersonal : CHAT_BLUEPRINT_TEXT.makeAppHint}
            onClick={async () => {
              setBusy(true)
              try {
                const bp = await api.blueprints.create({ source: { kind: 'run', id: runId }, scope })
                useBlueprint.getState().adopt(bp)
                navigate(blueprintPath(bp.id))
              } catch (e) {
                toast.error(e)
                setBusy(false)
              }
            }}>
      {busy ? <Spinner size={11} /> : <LayoutGrid size={11} aria-hidden />}{' '}
      {busy ? CHAT_BLUEPRINT_TEXT.makeAppBusy : CHAT_BLUEPRINT_TEXT.makeApp}
    </button>
  )
}

function PinToAppButton({ turnId, runId, question, scope }: {
  turnId: string
  runId: string
  question: string
  scope: BlueprintScope
}) {
  const navigate = useNavigate()
  const [open, setOpen] = useState(false)
  const [loading, setLoading] = useState(false)
  const [pinningId, setPinningId] = useState<string | null>(null)
  const [apps, setApps] = useState<{ id: string; name: string }[]>([])
  const wrapRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const toggle = async () => {
    const next = !open
    setOpen(next)
    if (!next) return
    setLoading(true)
    try {
      const res = await api.apps.list()
      const editable = (res.items ?? [])
        .filter((a) => a.my_role === 'manage' && a.status !== 'archived')
        .map((a) => ({ id: a.id, name: a.name }))
      setApps(editable)
    } catch {
      setApps([])
    } finally {
      setLoading(false)
    }
  }

  const pinExisting = async (app: { id: string; name: string }) => {
    if (pinningId) return
    setPinningId(app.id)
    try {
      await api.chatTurns.pinToApp(turnId, {
        app_id: app.id,
        title: question.trim().slice(0, 60) || '问数卡片',
        run_id: runId,
      })
      setOpen(false)
      toast.ok(`已固定到「${app.name}」`, {
        action: { label: '去查看', onClick: () => navigate(`/apps/${encodeURIComponent(app.id)}`) },
      })
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        setOpen(false)
        navigate(`/apps/${encodeURIComponent(app.id)}/edit`)
        toast.info(`已打开「${app.name}」编辑器，可将该轮运行添加为视图卡片`)
      } else {
        toast.error(e)
      }
    } finally {
      setPinningId(null)
    }
  }

  const pinNew = async () => {
    if (pinningId) return
    setPinningId('__new__')
    try {
      const bp = await api.blueprints.create({ source: { kind: 'run', id: runId }, scope })
      useBlueprint.getState().adopt(bp)
      setOpen(false)
      navigate(blueprintPath(bp.id))
    } catch (e) {
      toast.error(e)
    } finally {
      setPinningId(null)
    }
  }

  return (
    <div ref={wrapRef} className="relative inline-flex" data-pin-to-app="">
      <button type="button" className="btn btn-xs btn-ghost" aria-expanded={open}
              title="将本轮分析结果与图表固定到已有应用看板，或新建看板"
              onClick={() => void toggle()} data-pin-to-app-trigger="">
        <Pin size={11} aria-hidden /> 固定到应用
      </button>
      {open && (
        <div className="absolute bottom-full left-0 z-30 mb-1.5 w-60 rounded-lg border bg-panel p-1.5 shadow-lg"
             style={{ borderColor: 'var(--border)', boxShadow: 'var(--elev-2)' }}
             role="menu" aria-label="选择要固定的应用看板" data-pin-to-app-menu="">
          <div className="px-2 py-1 text-2xs font-medium text-faint">选择目标应用看板</div>
          {loading ? (
            <div className="flex items-center gap-1.5 px-2 py-2 text-xs text-dim">
              <Spinner size={11} /> 正在加载应用列表…
            </div>
          ) : apps.length > 0 ? (
            <div className="max-h-44 overflow-y-auto py-0.5">
              {apps.map((app) => (
                <button key={app.id} type="button" role="menuitem" disabled={!!pinningId}
                        onClick={() => void pinExisting(app)}
                        className="flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-xs hover:bg-hover disabled:opacity-50"
                        data-pin-app-target={app.id}>
                  <span className="min-w-0 truncate">{app.name}</span>
                  {pinningId === app.id ? <Spinner size={11} /> : <ArrowRight size={11} className="shrink-0 text-faint" aria-hidden />}
                </button>
              ))}
            </div>
          ) : (
            <div className="px-2 py-1.5 text-2xs text-faint">暂无可编辑的应用看板</div>
          )}
          <div className="mt-1 border-t border-hairline pt-1">
            <button type="button" role="menuitem" disabled={!!pinningId}
                    onClick={() => void pinNew()}
                    className="flex w-full items-center gap-1.5 rounded px-2 py-1.5 text-left text-xs text-[var(--accent)] hover:bg-hover disabled:opacity-50"
                    data-pin-app-new="">
              {pinningId === '__new__' ? <Spinner size={11} /> : <Plus size={11} aria-hidden />}
              <span>新建应用看板并固定</span>
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

function showAnswerFirst(turn: ChatTurn): boolean {
  return turn.phase === 'done' && !turn.asked && !!turn.output
}

function AnswerScope({ turn }: { turn: ChatTurn }) {
  const evidence = turn.meta?.assessment
  const applied = turn.meta?.questionScope
  const selected = turn.meta?.chosenDefinition
  const grouping = applied?.grain && ({
    total: '整个区间合计', hour: '按小时', day: '按天', week: '按周（周一开始）',
    month: '按月', quarter: '按季度', year: '按年',
  })[applied.grain]
  if (!turn.run?.id || !turn.meta?.queries || (!selected && !applied && !evidence)) return null
  return (
    <div aria-label="本次统计条件" data-answer-scope="" className="mt-3 flex flex-wrap gap-x-3 gap-y-1 rounded-md bg-bg px-3 py-2 text-xs leading-5 text-dim [overflow-wrap:anywhere]">
      <span className="font-medium text-fg">本次计算</span>
      {turn.meta?.businessEdit && (
        <span data-business-edit="" className="font-medium text-fg">
          {turn.meta.businessEdit.restored ? '已恢复上次条件' :
            turn.meta.businessEdit.changes?.length ? '本次调整了' + turn.meta.businessEdit.changes.join('、') : '沿用上次条件'}
        </span>
      )}
      {selected ? (
        <span data-answer-metric="">
          {selected.name} · {definitionLabel(selected)}
          {[selected.calculation, selected.inclusion].filter(Boolean).map(s => <span key={s}> · {s}</span>)}
        </span>
      ) : applied?.metric_name && (
        <span data-answer-metric="">
          独立指标「{applied.metric_name}」{applied.metric_version != null && ` · 版本 ${applied.metric_version}`}
          {applied.unit && ` · 单位 ${applied.unit}`}
        </span>
      )}
      {applied?.metrics?.map((m, i) =>
        <span data-answer-metric="" key={i}>{m.metric_name} · 版本 {m.metric_version}{m.unit && ` · 单位 ${m.unit}`}</span>
      )}
      {!!applied?.objects?.length && <span data-answer-objects="">{applied.objects.join('、')}</span>}
      {applied?.start && applied.end && !applied.comparison && <span>{applied.start === applied.end ? applied.start : `${applied.start} 至 ${applied.end}`}</span>}
      {applied?.undated ? <span>未限定日期</span> : applied?.group_label
        ? <span>按{applied.group_label}分组</span>
        : applied?.comparison
          ? <span>{applied.comparison.target} 对比 {applied.comparison.base}</span>
          : grouping && <span>{grouping}</span>}
      {evidence && <span data-evidence-assessment={evidence.status}
        className={evidence.may_observe ? 'basis-full text-dim' : 'basis-full text-warn'}>
        <strong>{evidence.label}</strong>
        {evidence.snapshots > 0 && ` · ${evidence.snapshots} 份查询快照`}
        {evidence.has_report_references && ' · 附报告引用'}
        {!evidence.may_observe ? ' · 请先核对异常与业务条件' :
          !evidence.independently_verified && ' · 结果尚未与独立台账核对'}
      </span>}
    </div>
  )
}

/** 历史轮点开才取事件。当前轮保留本地轨迹，不重新查询或执行。 */
function AnswerDetails({ turn, conversationId, children, action }: {
  turn: ChatTurn; conversationId: string; children: ReactNode; action?: ReactNode
}) {
  const [open, setOpen] = useState(false)
  const [failed, setFailed] = useState(false)
  const history = !!turn.restored && !!turn.run?.id && (!turn.events.length || !!turn.steps)
  const visible = history ? stepsVisible(turn) : open
  const loading = history && turn.steps === 'loading'
  const canExpand = turn.run?.id || turn.events.length || turn.ops.length || turn.graph?.nodes?.length || turn.grounding || costOf(turn)
  async function toggle() {
    if (!history) return setOpen(v => !v)
    setFailed(false)
    await useChat.getState().toggleSteps(conversationId, turn.id)
    const updated = useChat.getState().byConversation[conversationId]?.find(t => t.id === turn.id)
    if (updated?.steps === 'idle') setFailed(true)
  }
  return <>
    <AnswerScope turn={turn} />
    {canExpand ? <div data-answer-details="" className="mt-2 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-1">
        <button type="button" className="flex items-center gap-1 py-1 text-dim hover:text-fg"
                aria-expanded={visible} disabled={!!loading}
                onClick={() => void toggle()}>
          {loading ? <Spinner size={12} /> : visible ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          {loading ? '正在加载执行过程…' : visible ? '收起执行过程' : '查看执行过程'}
        </button>
        {action}
      </div>
      {failed && <div role="alert" className="text-warn">未能读取执行过程，请重试。答案仍可查看。</div>}
      {visible && (
        <div data-answer-trace="" className="mt-1 rounded-md border px-2.5 pb-2.5">
          {turn.grounding && <GroundingStrip grounding={turn.grounding} depth={turn.depth} />}
          {children}
        </div>
      )}
    </div> : null}
  </>
}

function TurnExtras({ turnId, readOnly }: {
  turnId: string
  /** 会话在回收站里：只能看，不发起运行，审批也等恢复之后再处理 */
  readOnly: boolean
}) {
  const conversationId = useConversations((s) => s.currentId)
  const turns = useChat((s) => (conversationId ? s.byConversation[conversationId] : undefined))
  const turn = turns?.find((t) => t.id === turnId)
  const isLast = turns?.[turns.length - 1]?.id === turnId
  const approvals = useCatalog((s) => s.approvals)
  const { reattach, runNow, toggleSteps, retryTurn, ask } = useChat.getState()
  const busy = useChat((s) => (conversationId ? isBusy(s.byConversation[conversationId]) : false))
  // 做成应用进蓝图：搭建者建共享的；使用者在管理员开了个人应用时建个人的，都不是就没有这个按钮
  const makeScope = useCreateScope()
  if (!turn || !conversationId) return null
  const runId = turn.run?.id
  const pending = runId ? approvals.filter((a) => a.run_id === runId && a.status === 'pending') : []
  const canSteps = !!turn.restored && !!runId && !BUSY.has(turn.phase) && !showAnswerFirst(turn)
  const scoped = !!turn.scope?.length
  const hasGrounding = !showAnswerFirst(turn) && !!turn.grounding && (
    (turn.grounding.metrics?.length ?? 0) > 0
    || (turn.grounding.entities?.length ?? 0) > 0
    || (turn.grounding.tables?.length ?? 0) > 0
    || (turn.grounding.guardrails?.length ?? 0) > 0
  )
  // 回答成功、有运行的轮次可以做成应用：带着这次运行进蓝图
  const canApp = !!runId && turn.phase === 'done' && !readOnly && !!makeScope
  // 快速直查完成的轮次支持一键升级为深度分析（搭建多步工作流 + 撰写报告 + 复核）
  const canUpgradeDeep = turn.phase === 'done' && turn.depth === 'fast' && !turn.asked && !readOnly

  if (!pending.length && !turn.pendingRun && !canSteps && !scoped && !hasGrounding && !canApp && !canUpgradeDeep) return null
  return (
    <>
      {hasGrounding && <GroundingStrip grounding={turn.grounding!} depth={turn.depth} />}
      {/* 和「没查库」一样，写在结论前面：这个答案只看了这几个库 */}
      {scoped && (
        <div className="mt-2 flex items-center gap-1 text-2xs text-faint" data-turn-scope="">
          <Database size={11} className="shrink-0" aria-hidden />
          <span className="min-w-0 truncate">本轮只查 {turn.scope!.map((s) => s.name).join('、')}</span>
        </div>
      )}
      {(turn.pendingRun || canSteps || canApp || canUpgradeDeep) && (
        <div className="mt-2 flex flex-wrap items-center gap-1.5">
          {turn.pendingRun && (
            <button className="btn btn-xs btn-primary" disabled={busy || readOnly}
                    title={readOnly ? IN_TRASH : busy ? '本对话仍有一轮在运行' : '按已搭建的工作流运行一次'}
                    onClick={() => runNow(conversationId, turn.id)}>
              <Play size={11} /> 运行
            </button>
          )}
          {canSteps && (
            <button className="btn btn-xs btn-ghost" aria-expanded={stepsVisible(turn)}
                    disabled={turn.steps === 'loading'}
                    onClick={() => void toggleSteps(conversationId, turn.id)}>
              {turn.steps === 'loading' ? <Spinner size={11} /> : <ListTree size={11} />}
              {turn.steps === 'loading' ? '正在加载执行过程…' : stepsVisible(turn) ? '收起执行过程' : '查看执行过程'}
            </button>
          )}
          {canUpgradeDeep && (
            <button className="btn btn-xs btn-ghost" disabled={busy} data-turn-switch-deep=""
                    title={busy ? '本对话仍有一轮在运行' : '切换为深度分析模式：搭建多步分析工作流、撰写证据报告并进行结果复核'}
                    onClick={() => {
                      if (isLast) {
                        retryTurn(conversationId, turn.id, { depth: 'deep' })
                      } else if (ask(conversationId, turn.question, { scope: turn.scope, depth: 'deep' })) {
                        toast.info('已在对话末尾按深度分析模式重新提问')
                      }
                    }}>
              <Layers size={11} aria-hidden /> 切换深度分析
            </button>
          )}
          {canApp && <MakeAppButton runId={runId!} scope={makeScope!} />}
          {canApp && (
            <PinToAppButton
              turnId={turn.serverId ?? turn.id}
              runId={runId!}
              question={turn.question}
              scope={makeScope!}
            />
          )}
        </div>
      )}
      {/* 通过了运行就接着跑：回收站里的会话左栏找不到，跑起来没人看着 */}
      {!!pending.length && readOnly && (
        <div className="mt-2 flex items-center gap-1.5 text-2xs text-faint" data-pending-approval="">
          <StatusBadge status="waiting" size={11} decorative />
          <span className="min-w-0 flex-1">本轮正在等待审批。恢复对话后可在此处理，也可以在「记录」的「待办」中处理。</span>
          <Link to="/runs?tab=approvals" className="shrink-0 text-[var(--accent)] hover:underline">去审批</Link>
        </div>
      )}
      {!!pending.length && !readOnly && (
        <div className="mt-2 overflow-hidden rounded border" style={{ borderColor: 'var(--st-waiting)' }}>
          {pending.map((a) => (
            <ApprovalCard key={a.id} approval={a}
                          onResolved={() => void reattach(conversationId, turn.id)} />
          ))}
        </div>
      )}
    </>
  )
}

const BUSY = new Set(['planning', 'building', 'running', 'checking'])

const IN_TRASH = '该对话在回收站中，恢复后才能运行'

/**
 * 补救动作，排在这一轮的卡片下面。
 *
 * 失败、结论不可用、被打断的轮次，以前只剩一行红字——人只好自己再打一句「重试」
 * 「重来」「步数调大点」，每一句都另起一轮，会话被这些噪音塞满，
 * 失败原因也读不全。这里把能做的事直接摆出来：
 *
 * - 接着跑：只给失败的、和被服务重启打断的。已取消的续不上（后端回 409）；缺输入、
 *   人驳回、工具没绑这类原样接着跑还会再失败一次的也不给（lib/explain 的 continuable）。
 * - 重试这一轮：带着上一次的原因重来，上一次折叠留档，不覆盖。
 * - 重跑这一轮：取消了、中断了、发起时没到后端的，流程本身没问题，原样再跑。
 * - 不限数据源重试：限定的库都不在了，带着原范围重试只会再被拒一次。
 * - 放宽步数重跑：复核说步数用满了才出现，目标值写在按钮上。
 * - 换个说法：原问题填回输入框。
 * - 重新核对：核对撞上后端出错，不知道它现在怎样。只给这一个——另起一次运行的按钮
 *   在旧运行可能还活着的时候不能给。
 *
 * 出了什么错、为什么、怎么办由流里的报错块说（卡片顶上），这里不再重复。
 */
function Remedies({ conversationId, turnId, last, onRephrase, readOnly }: {
  conversationId: string
  turnId: string
  /** 只有最后一轮能原地重来；更早的轮次后面已经接着问过了，原地改答案会让后面的问答失去依据 */
  last: boolean
  onRephrase: (question: string) => void
  /**
   * 会话在回收站里。会另起（或接着）一次运行的按钮都关掉：跑起来左栏找不到、没人看着，
   * 却照样计费。按钮留着不藏，恢复之后能做什么一眼看得到；核对、换个说法不发起运行，照常
   */
  readOnly: boolean
}) {
  const turn = useChat((s) => s.byConversation[conversationId]?.find((t) => t.id === turnId))
  const busy = useChat((s) => isBusy(s.byConversation[conversationId]))
  const { retryTurn, continueTurn, ask, recheck, setScope } = useChat.getState()
  const { cap, fallback } = useStepCap()
  const [resuming, setResuming] = useState(false)
  // 继续运行只给搭建者及以上：使用者（user 角色）续不了运行（服务端照 POST /api/runs/{id}/continue 的老规矩回 403），
  // 摆着只会点一下报一次错；重试本轮、重新运行本轮另起一次问数据运行，照常给
  const builder = useAtLeast('builder')
  if (!turn) return null

  const kind = remedyOf(turn)
  const graphful = (turn.graph?.nodes?.length ?? 0) > 0
  // 只有「步数用满」放宽步数才对症：因为停滞、预算、上下文收的尾，加步数只会原样再撞一次
  const stepSignal = turn.review?.signals.some((s) => (s.kind === 'step_limit' || s.kind === 'step_limit_settled')
    && (!s.reason || s.reason === 'steps'))
  const current = fallback ? agentSteps(turn.graph, fallback) : null
  const target = current && cap ? Math.min(cap, Math.max(current * 2, current + 8)) : null
  const canContinue = builder && !!turn.run?.id && (kind === 'suspended'
    || (kind === 'failed' && turn.runStatus === 'failed' && turn.failure?.continuable !== false))
  const offNote = readOnly ? IN_TRASH : busy ? '本对话仍有一轮在运行，请等待其结束' : undefined
  const off = busy || readOnly
  // 异常态醒目、正常态安静：失败、中断、不可用的第一个动作是实心的
  const alarm = kind === 'failed' || kind === 'suspended' || kind === 'unusable'
  // 要改的东西不在这一轮的流程里（工具库里的参数定义）：先去改，主按钮给它；「接着跑」
  // 照样给，改好之后原样接着跑就能过
  const fx = kind === 'failed' && turn.failure ? failureFix(turn, turn.failure) : {}
  const fixFirst = !!fx.fixFirst && (fx.fix === 'tools' || fx.fix === 'settings')

  const resume = async () => {
    setResuming(true)
    try {
      await continueTurn(conversationId, turn.id)
    } catch (e) {
      // 后端的 409 已经是人话：「这次运行已取消，不能接着跑。要继续，请重新发起一次运行。」
      toast.error(e)
    } finally {
      setResuming(false)
    }
  }
  const again = (opts?: { maxSteps?: number; rerun?: boolean; escalate?: boolean; scope?: ScopeSource[] }) => {
    if (last) retryTurn(conversationId, turn.id, opts)
    else if (ask(conversationId, turn.question, opts?.scope ? { scope: opts.scope } : undefined)) {
      toast.info('已在对话末尾用同一问题重新提问')
    }
  }
  const escalation = turn.phase === 'done'
    ? (() => {
      const esc = (turn.review ?? turn.reviewRaw)?.anomaly_escalation
      return esc?.available && !esc.auto_escalate ? esc : null
    })()
    : null

  const buttons: ReactNode[] = []
  if (escalation) {
    buttons.push(
      <button key="escalate" data-remedy-escalate=""
              className={clsx('btn btn-xs', !canContinue && !fixFirst && 'btn-primary')}
              disabled={off}
              title={offNote ?? (escalation.reason || '沿已确认的指标本体关系核查关联数据源健康状态与对账差异')}
              onClick={() => {
                if (last) {
                  retryTurn(conversationId, turn.id, { escalate: true })
                  return
                }
                const nextQuestion = escalation.follow_up_instruction
                  ? `${turn.question}\n${escalation.follow_up_instruction}`
                  : `${turn.question}（请沿指标本体排查关联数据源与健康状态）`
                if (ask(conversationId, nextQuestion, turn.scope ? { scope: turn.scope } : undefined)) {
                  toast.info('已在对话末尾发起跨源本体排查')
                }
              }}>
        <ArrowRight size={11} /> {escalation.button_label || '指标触发异常，沿本体排查关联数据源'}
      </button>,
    )
  }
  if (kind === 'unknown') {
    buttons.push(
      <button key="recheck" className="btn btn-xs" onClick={() => void recheck(conversationId, turn.id)}
              title="重新查询本轮运行的当前状态">
        <RotateCw size={11} /> 重新核对
      </button>,
    )
  }
  if (fixFirst) {
    buttons.push(fx.fix === 'tools'
      ? (
        <Link key="fix" className="btn btn-xs btn-primary" to={fx.fixTo ?? '/tools'} data-remedy-fix="tools"
              title={fx.fixTo ? '打开需要修改的工具的编辑框；修改并保存后返回继续运行' : '到工具库修改该工具，保存后返回继续运行'}>
          <Wrench size={11} /> 去改参数定义
        </Link>
      )
      : (
        <Link key="fix" className="btn btn-xs btn-primary" to={fx.fixTo ?? '/settings/providers'} data-remedy-fix="settings">
          <Settings2 size={11} /> 去模型接入
        </Link>
      ))
  }
  if (canContinue) {
    buttons.push(
      <button key="continue" className={clsx('btn btn-xs', !fixFirst && 'btn-primary')} disabled={off || resuming}
              title={offNote ?? '从断点继续运行，已完成的步骤不会重新执行。如需修改配置，请在画布中修改'}
              onClick={() => void resume()}>
        {resuming ? <Spinner size={11} /> : <StepForward size={11} />} 继续运行
      </button>,
    )
  }
  if (kind && kind !== 'unknown') {
    const scopeGone = !!turn.failure?.scopeGone
    const plain = (kind === 'cancelled' || kind === 'suspended' || !!turn.failure?.rerun) && graphful
    const label = scopeGone ? '不限数据源重试' : !last ? '重新问一次' : plain ? '重新运行本轮' : '重试本轮'
    buttons.push(
      <button key="retry" className={clsx('btn btn-xs', alarm && !canContinue && !fixFirst && !escalation && 'btn-primary')}
              disabled={off}
              title={offNote ?? (scopeGone ? '取消数据源限定，由助手自动选择数据库后重新提问'
                : !last ? '在对话末尾用同一问题重新提问'
                : plain ? '按原工作流从头重新运行，上一次的结果会保留以供对照'
                : '结合上一次的失败原因重试，助手会先调整工作流；上一次的结果会保留以供对照')}
              onClick={() => {
                if (!scopeGone) return again(plain ? { rerun: true } : undefined)
                // 输入框左边的范围也一起放开，不然下一问又撞上同一个 400
                setScope(conversationId, [])
                again({ scope: [] })
              }}>
        <RotateCw size={11} /> {label}
      </button>,
    )
  }
  if (stepSignal && last && graphful && current && target && target > current) {
    buttons.push(
      <button key="steps" className="btn btn-xs" disabled={off}
              title={offNote ?? `将 Agent 的步数上限从 ${current} 调整为 ${target}（全局上限 ${cap} 步，可在设置中修改），工作流不变，重新运行一次`}
              onClick={() => again({ maxSteps: target })}>
        <ArrowRight size={11} /> 放宽步数后重新运行（{current} → {target} 步）
      </button>,
    )
  }
  if (kind && kind !== 'unknown') {
    buttons.push(
      <button key="rephrase" className="btn btn-xs btn-ghost" onClick={() => onRephrase(turn.question)}
              title="将该问题填回输入框，修改后重新提问">
        <PenLine size={11} /> 换个说法
      </button>,
    )
  }

  // 中断、取消、没核对上在流里不出红框（它们不是故障），为什么停、停了意味着什么在这里说
  const note = kind === 'suspended' && !builder && turn.failure ? { ...turn.failure, hint: CHAT_TURN_TEXT.suspendedHintForUser }
    : kind === 'suspended' || kind === 'unknown' ? turn.failure
    : kind === 'cancelled' && turn.rejected ? { title: '', reason: REJECTED_TEXT.chatReason, hint: turn.rejected.sub }
    : kind === 'cancelled' ? { title: '', reason: turn.run ? '你已停止本轮，对应的运行也已一并取消。' : '你在搭建工作流时停止了本轮。' }
    : null

  return (
    <div className="w-full" data-remedy={kind ?? (escalation ? 'escalation' : turn.clipped ? 'clipped' : 'attempts')}>
      {escalation?.reason && (
        <div className="mb-1.5 text-xs leading-relaxed text-dim" data-remedy-escalation-reason="">
          {escalation.reason}
        </div>
      )}
      {turn.clipped && (
        <div className="mb-1.5 rounded border px-2 py-1.5 text-2xs leading-relaxed text-dim"
             style={{ borderColor: 'color-mix(in srgb, var(--st-waiting) 40%, var(--border))' }} role="note">
          {turn.clipped === 'lost'
            ? '该答案保存时被截断为 2000 字，且对应的运行记录已删除，无法恢复完整内容。'
            : '答案较长，此处仅显示前一部分；完整内容保存在运行记录中，刷新后将自动补全。'}
        </div>
      )}
      {note && (note.reason || note.hint) && (
        <div className="mb-1.5 text-xs leading-relaxed">
          {note.reason && <span className="text-dim">{note.reason}</span>}
          {note.hint && <span className="text-faint"> {note.hint}</span>}
          {kind === 'unknown' && turn.failure?.detail && <TechDetails raw={turn.failure.detail} className="mt-1" />}
        </div>
      )}
      {!!buttons.length && <div className="flex flex-wrap items-center gap-1.5">{buttons}</div>}
      {!!turn.attempts?.length && <AttemptHistory attempts={turn.attempts} />}
    </div>
  )
}

/** 这一轮下面有没有东西要摆：没有就不占位 */
function hasRemedies(t: ChatTurn): boolean {
  const esc = t.phase === 'done' ? (t.review ?? t.reviewRaw)?.anomaly_escalation : null
  return !!remedyOf(t) || !!t.clipped || !!t.attempts?.length || Boolean(esc?.available && !esc.auto_escalate)
}

/**
 * 老轮次滚进视口时才去运行记录补档位和运行类别：几十轮的会话不必一进来就发
 * 几十个请求。认的是流里每一轮根元素上的 data-turn
 */
function useLazyHydrate(conversationId: string | null, turns: ChatTurn[] | undefined) {
  useEffect(() => {
    if (!conversationId || !turns?.length || typeof IntersectionObserver === 'undefined') return
    const want = new Set(turns
      .filter((t) => t.restored && t.run?.id && !t.hydrated && t.phase === 'done' && !t.meta)
      .map((t) => t.id))
    if (!want.size) return
    const io = new IntersectionObserver((entries) => {
      for (const e of entries) {
        const id = (e.target as HTMLElement).dataset.turn
        if (!e.isIntersecting || !id || !want.has(id)) continue
        want.delete(id)
        io.unobserve(e.target)
        void useChat.getState().hydrate(conversationId, id)
      }
    }, { rootMargin: '200px' })
    document.querySelectorAll<HTMLElement>('[data-turn]').forEach((el) => {
      if (want.has(el.dataset.turn ?? '')) io.observe(el)
    })
    return () => io.disconnect()
  }, [conversationId, turns])
}

type Remedy = 'failed' | 'suspended' | 'cancelled' | 'unusable' | 'partial' | 'unknown'

function remedyOf(t: ChatTurn): Remedy | null {
  if (t.phase === 'error') return 'failed'
  if (t.phase === 'suspended') return 'suspended'
  if (t.phase === 'cancelled') return 'cancelled'
  if (t.phase === 'unknown') return 'unknown'
  if (t.phase === 'done' && t.review?.severity === 'broken') return 'unusable'
  if (t.phase === 'done' && t.review?.severity === 'degraded') return 'partial'
  return null
}

const OUTCOME: Record<Attempt['outcome'], string> = {
  failed: 'failed', cancelled: 'cancelled', rejected: 'rejected', suspended: 'suspended',
  unusable: 'failed', partial: 'waiting', done: 'succeeded',
}

/** 之前的尝试：每一次折成一行「第 1 次尝试 · 失败原因」，点开看那次的答案和原文 */
function AttemptHistory({ attempts }: { attempts: Attempt[] }) {
  return (
    <div className="mt-2 space-y-1" aria-label="之前的尝试">
      {attempts.map((a) => (
        <details key={a.n} className="group rounded-md border bg-bg px-2 py-1 text-2xs">
          <summary className="flex cursor-pointer select-none items-center gap-1.5 text-faint hover:text-dim">
            <ChevronRight size={10} className="shrink-0 transition-transform group-open:rotate-90" aria-hidden />
            <StatusBadge status={OUTCOME[a.outcome]} size={11} animate={false} decorative />
            <span className="shrink-0 text-dim">第 {a.n} 次尝试</span>
            <span className="min-w-0 flex-1 truncate">· {a.summary}</span>
            <span className="tnum shrink-0">{formatTime(a.at)}</span>
          </summary>
          <div className="mt-1.5 space-y-1.5 pb-1 pl-4 leading-relaxed text-dim">
            <div className="whitespace-pre-wrap">{a.summary}</div>
            {a.answer && (
              <div className="max-h-48 overflow-auto whitespace-pre-wrap rounded border bg-panel p-2 text-2xs">
                {a.answer}
              </div>
            )}
            {a.detail && <TechDetails raw={a.detail} className="mt-1.5" />}
            {a.runId && (
              <Link to={`/runs/${a.runId}`} className="mono inline-block text-[var(--accent)] hover:underline">
                运行 #{a.runId.slice(0, 6)}
              </Link>
            )}
          </div>
        </details>
      ))}
    </div>
  )
}

/**
 * 设置里 agent 步数的全局上限（「放宽步数」不能许一个后端会截掉的数），和没配步数的节点
 * 跟随的默认值（运行默认值里的「默认最大步数」；老后端没有这一项，按以前的 12）
 */
type StepLimits = { cap: number | null; fallback: number | null }
let stepCapCache: Promise<StepLimits> | null = null
function useStepCap(): StepLimits {
  const [limits, setLimits] = useState<StepLimits>({ cap: null, fallback: null })
  useEffect(() => {
    stepCapCache ??= api.settings.get()
      .then((s) => ({
        cap: Number(s?.limits?.max_agent_steps) || null,
        fallback: Number(s?.run?.agent_max_steps) || 12,
      }))
      .catch(() => { stepCapCache = null; return { cap: null, fallback: null } })
    let alive = true
    void stepCapCache.then((v) => { if (alive) setLimits(v) })
    return () => { alive = false }
  }, [])
  return limits
}

// -------------------------------------------------------------------------

/**
 * 历史没取回来。说清是「这个对话的历史」没回来，而不是一句笼统的错误——左栏
 * 明明写着这个对话有几轮，主区却一片空白，人会以为历史丢了
 */
function LoadFailed({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const h = humanizeError(error)
  const Icon = h.kind === 'network' ? CloudOff : AlertCircle
  return (
    <div className="flex min-h-0 flex-1 items-center justify-center overflow-y-auto px-6">
      <div role="alert" className="max-w-md text-center">
        <Icon size={22} className="mx-auto text-[var(--st-failed)]" aria-hidden />
        <div className="mt-2 text-sm font-medium">对话历史加载失败</div>
        <div className="mt-1 text-xs leading-relaxed text-dim">{h.reason ? `${h.title}：${h.reason}` : h.title}</div>
        <div className="mt-1 text-xs leading-relaxed text-faint">
          加载完成前暂时不能在此提问，以免新问题覆盖历史记录。已输入的内容会保留。
        </div>
        <button className="btn btn-sm mt-3" onClick={onRetry}><RotateCw size={12} /> 重试</button>
        {h.raw && h.raw !== h.title && <div className="mt-2 text-left"><TechDetails raw={h.raw} /></div>}
      </div>
    </div>
  )
}

/** 取回历史时的占位：按真实轮次的样子画，数据回来时不跳 */
function TurnSkeleton() {
  return (
    <div className="min-h-0 flex-1 overflow-hidden px-4 py-4" aria-busy="true">
      <div className="mx-auto max-w-3xl space-y-5">
        {[0, 1].map((i) => (
          <div key={i} className="space-y-2">
            <div className="flex justify-end">
              <Skeleton rows={1} height={28} className="w-2/5" style={{ minWidth: 160 }} />
            </div>
            <div className="rounded-lg border bg-panel p-3">
              <Skeleton rows={i ? 3 : 5} height={11} gap={9} />
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}

/**
 * 空会话的首屏：输入框是主角。
 *
 * 以前是一个小图标加一句话，输入框贴在页面底部；而画布的 Copilot 早就有居中
 * 大输入框的 hero 态，默认落地页反而更简陋。第一印象该是「它懂我的业务」：
 * 能接到哪些库、有没有知识库和工具摆在输入框下面，例句用的是这些库自己的词。
 */
function ChatHero({ sources, usable, scope, onScope, picker, inputRef, draft, setDraft, tip, onSend, onPick, blocked }: {
  sources: SourcesState
  /** 能限定的库（启用着的） */
  usable: Source[]
  scope: ScopeSource[]
  onScope: (scope: ScopeSource[]) => void
  picker?: ReactNode
  inputRef: RefObject<HTMLTextAreaElement | null>
  draft: string
  setDraft: (v: string) => void
  tip?: string | null
  onSend: () => void
  onPick: (q: string) => void
  blocked: string | null
}) {
  const collections = useCatalog((s) => s.collections)
  const tools = useCatalog((s) => s.tools)
  const collectionsState = useCatalogListState('collections')
  const toolsState = useCatalogListState('tools')
  const byConversation = useChat((s) => s.byConversation)
  const depth = useChat((s) => s.depth)
  const list = sources.list
  // 停用的库 Copilot 看不见，拿它造句等于教人问一个答不了的问题
  const suggestions = useMemo(() => suggestFrom(usable), [usable])
  const recent = useMemo(() => recentQuestions(byConversation), [byConversation])
  const none = sources.state === 'ready' && !list.length
  useLayoutEffect(() => { focusOnArrival(inputRef.current) }, [inputRef])

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
      <div className="m-auto w-full max-w-2xl px-6 py-10">
        <div className="mb-5 text-center">
          <div className="breathe mx-auto mb-3 flex h-11 w-11 items-center justify-center rounded-2xl"
               style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }} aria-hidden>
            <Database size={20} />
          </div>
          <h2 className="text-xl font-semibold">问你的数据</h2>
          <p className="mt-1 text-xs text-faint">
            {depth === 'auto' ? '直接提问，复杂的分析会自动使用深度模式。也可以核对指标或安排监控。'
              : depth === 'fast' ? '本次优先直接取数。需要进一步分析时，可以从答案切换到深度分析。'
                : '复核分析步骤与数据证据，可能需要更多时间和模型调用。'}
          </p>
        </div>

        {tip && (
          <div
            className="mb-2 rounded-md border px-3 py-1.5 text-center text-2xs text-dim"
            style={{ background: 'var(--st-running-soft)', borderColor: 'color-mix(in srgb, var(--accent) 35%, var(--border))' }}
            data-chat-prefill-tip=""
          >
            {tip}
          </div>
        )}
        <PromptBox
          inputRef={inputRef}
          size="hero"
          rows={3}
          value={draft}
          onChange={setDraft}
          onSubmit={onSend}
          blocked={blocked}
          label="向数据提问"
          placeholder="输入你的问题…"
          leading={picker}
        />

        <div className="mt-3 flex flex-wrap items-center justify-center gap-1.5 text-2xs">
          <Capability to="/data" icon={<Database size={11} />}
            text={sources.state === 'loading' ? '数据源 —'
              : sources.state === 'error' ? '数据源加载失败'
              : list.length ? `${list.length} 个数据源`
              : '暂无数据源'} />
          <Capability to="/knowledge" icon={<BookOpen size={11} />}
            text={countLine('知识库', collections.length, collectionsState)} />
          <Capability to="/tools" icon={<Wrench size={11} />} text={countLine('工具', tools.length, toolsState)} />
        </div>

        {/* 库名本身就是开关：点一下这一问只查它。以前它只是一行说明文字，想换个库问
            只能在问题里写「查 xx 库」，Copilot 还未必照办 */}
        {usable.length > 0 && (
          <div className="mt-2 flex flex-wrap items-center justify-center gap-1.5 text-2xs"
               role="group" aria-label="限定只查哪些数据源">
            <span className="text-faint">{scope.length ? '只查' : '点击可限定只查该数据源'}</span>
            {usable.slice(0, HERO_CHIPS).map((s) => {
              const on = scope.some((x) => x.id === s.id)
              return (
                <button key={s.id} type="button" data-scope-chip={s.id} aria-pressed={on}
                        title={on ? `只查 ${s.name}，再次点击可取消` : `本轮只查 ${s.name}`}
                        className={clsx('inline-flex items-center gap-1 rounded-full border px-2 py-0.5 transition-colors',
                          on ? 'border-[var(--accent)] bg-accent-soft text-[var(--accent)]'
                            : 'text-dim hover:border-[var(--border-strong)] hover:text-fg')}
                        onClick={() => onScope(on ? scope.filter((x) => x.id !== s.id)
                          : [...scope, { id: s.id, name: s.name }])}>
                  {on ? <Check size={10} aria-hidden /> : <Database size={10} aria-hidden />}
                  {s.name}
                </button>
              )
            })}
            {usable.length > HERO_CHIPS && (
              <span className="text-faint">其余 {usable.length - HERO_CHIPS} 个可在输入框左侧选择</span>
            )}
          </div>
        )}

        {none && (
          <div className="mt-6 rounded-lg border bg-panel px-4 py-3 text-center text-xs leading-relaxed text-dim">
            尚未接入数据源。接入数据库或上传表格后，即可直接提问。
            <div className="mt-2">
              <Link to="/data" className="btn btn-sm btn-primary">
                <Database size={12} /> 接入数据源
              </Link>
            </div>
          </div>
        )}

        {!!suggestions.length && (
          <SuggestionGroup title="示例问题" items={suggestions} onPick={onPick} offset={0} />
        )}
        {!!recent.length && (
          <SuggestionGroup title="最近的问题" icon={<History size={11} />} items={recent}
                           onPick={onPick} offset={suggestions.length} />
        )}
      </div>
    </div>
  )
}

const NO_SCOPE: ScopeSource[] = []

/** 首屏直接摆出来当开关的库。再多就挤成好几行，剩下的去输入框左边的范围里选 */
const HERO_CHIPS = 6

const scopeText = (scope: ScopeSource[]) => !scope.length ? '全部数据源'
  : scope.length <= 2 ? `只查 ${scope.map((s) => s.name).join('、')}`
  : `只查 ${scope.length} 个库`

type Preference = ChatDepth | 'auto'
function DepthPicker({ depth, onChange }: { depth: Preference; onChange: (depth: Preference) => void }) {
  return <label className="inline-flex items-center gap-1 rounded-md border bg-panel px-2 py-1 text-2xs text-dim">
    <Settings2 size={12} aria-hidden/>
    <select className="bg-panel text-fg" aria-label="问数模式" data-chat-depth={depth}
      value={depth} onChange={event => onChange(event.currentTarget.value as Preference)}>
      <option value="auto">自动判断</option>
      <option value="fast">快速直查</option>
      <option value="deep">深度分析</option>
    </select>
  </label>
}

function GroundingStrip({ grounding, depth }: { grounding: GroundingSummary; depth?: ChatDepth }) {
  const metrics = grounding.metrics ?? []
  const entities = grounding.entities ?? []
  const tables = grounding.tables ?? []
  const guardrails = grounding.guardrails ?? []
  const msText = typeof grounding.elapsed_ms === 'number'
    ? `${Math.max(1, Math.round(grounding.elapsed_ms))} ms`
    : null
  if (!metrics.length && !entities.length && !tables.length && !guardrails.length) return null
  const guardrailNotes = guardrails.map((g) => g.note || g.filter || g.column || g.kind).filter(Boolean).join('\n')

  return (
    <div className="mt-2 flex flex-wrap items-center gap-1.5 rounded-md border bg-bg px-2.5 py-1.5 text-2xs"
         data-turn-grounding="">
      <span className="inline-flex items-center gap-1 font-medium text-dim">
        <Zap size={11} className="text-[var(--accent)]" aria-hidden />
        {depth === 'deep' ? '深度分析候选' : '问数候选'} · 不代表实际采用
        {msText && <span className="mono text-faint">· {msText}</span>}
      </span>
      {metrics.map((m) => (
        <span key={m.id || m.key} data-grounding-metric={m.key}
              title={m.sql_expression ? `${m.name}（${m.key}）：${m.sql_expression}` : `${m.name}（${m.key}）`}
              className="inline-flex items-center gap-1 rounded border border-[var(--accent)]/30 bg-accent-soft px-1.5 py-0.5 text-[var(--accent)]">
          <Tag size={10} aria-hidden />
          指标：{m.name}{m.unit ? `（${m.unit}）` : ''}
        </span>
      ))}
      {entities.map((e) => {
        const memberLabel = e.matched_member?.canonical_label || e.matched_member?.canonical_value
        const codePairs = e.matched_member?.target_codes
          ? Object.entries(e.matched_member.target_codes).map(([src, codes]) => `${src} → ${codes.join(' / ')}`).join('；')
          : ''
        return (
          <span key={e.entity_id || e.entity_key} data-grounding-entity={e.entity_key}
                title={codePairs ? `标准业务实体编码对齐：${codePairs}` : e.label}
                className="inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 text-dim">
            业务实体：{memberLabel ? `${e.label} · ${memberLabel}` : e.label}
          </span>
        )
      })}
      {tables.slice(0, 4).map((t) => (
        <span key={`${t.datasource_id}:${t.table_name}`} data-grounding-table={t.table_name}
              title={[
                `${t.datasource_name}.${t.table_name}`,
                t.grain ? `粒度：${t.grain}` : '',
                t.business_date ? `业务时间列：${t.business_date}` : '',
                t.valid_filter ? `有效过滤：${t.valid_filter}` : '',
              ].filter(Boolean).join(' · ')}
              className="inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 text-faint">
          <Database size={10} aria-hidden />
          {t.label ? `${t.table_name}（${t.label}）` : t.table_name}
        </span>
      ))}
      {tables.length > 4 && <span className="text-faint">等 {tables.length} 张目录表</span>}
      {guardrails.length > 0 && (
        <span title={guardrailNotes} data-grounding-guardrails={guardrails.length}
              className="inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 text-dim">
          <ShieldCheck size={10} className="text-[var(--st-done)]" aria-hidden />
          目录防错 {guardrails.length} 项
        </span>
      )}
    </div>
  )
}

/**
 * 这一问查哪些库，挂在输入框左边。默认不限：它自己挑。限定之后 Copilot 只拿得到这几个
 * 库的工具，搭出来的流程要是查到别的库，自查就不让它跑。
 *
 * 按会话记，写在输入框旁边而不是藏在设置里：追问时沿用上一问的范围是暗中发生的，
 * 得一直看得见、一下就能改
 */
function ScopePicker({ sources, scope, onChange, unconfirmed }: {
  sources: Source[]
  scope: ScopeSource[]
  onChange: (scope: ScopeSource[]) => void
  /** 库列表还没取回来（或取失败了）时，范围里那几个库旁边注一句 */
  unconfirmed?: string
}) {
  const [open, setOpen] = useState(false)
  const wrap = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const picked = new Set(scope.map((s) => s.id))
  const text = scopeText(scope)
  // 范围里有、列表里没有的库：列表还没取回来。照样列出来才取消得掉；打开期间取消勾选的
  // 留在原处，不然一点就从眼前消失
  const known = new Set(sources.map((s) => s.id))
  const [held, setHeld] = useState<ScopeSource[]>([])
  const stray = [...held, ...scope.filter((s) => !held.some((h) => h.id === s.id))].filter((s) => !known.has(s.id))

  useEffect(() => {
    if (!open) return
    const away = (e: PointerEvent) => { if (!wrap.current?.contains(e.target as Node)) setOpen(false) }
    document.addEventListener('pointerdown', away)
    return () => document.removeEventListener('pointerdown', away)
  }, [open])

  const close = () => {
    setOpen(false)
    button.current?.focus()
  }
  const toggle = (s: ScopeSource) =>
    onChange(picked.has(s.id) ? scope.filter((x) => x.id !== s.id) : [...scope, { id: s.id, name: s.name }])

  // 没有库可选、也没限定：什么都不画。开着的时候不收——刚取消勾选的那一项还得留在原处
  if (!open && !sources.length && !scope.length) return null

  return (
    <div ref={wrap} className="relative min-w-0"
         onKeyDown={(e) => {
           if (e.key !== 'Escape' || !open || isComposing(e)) return
           e.stopPropagation()
           close()
         }}>
      <button ref={button} type="button" aria-haspopup="dialog" aria-expanded={open}
              aria-label={`数据源范围：${text}`} title="限定本轮只查哪些数据源"
              className={clsx('flex min-w-0 max-w-[16rem] items-center gap-1 rounded-md px-1.5 py-1 text-2xs transition-colors hover:bg-hover',
                scope.length ? 'text-[var(--accent)]' : 'text-faint hover:text-dim')}
              onClick={() => {
                if (!open) setHeld(scope.filter((s) => !known.has(s.id)))
                setOpen(!open)
              }}>
        <Database size={11} className="shrink-0" aria-hidden />
        <span className="min-w-0 truncate">{text}</span>
        <ChevronDown size={10} aria-hidden className={clsx('shrink-0 transition-transform', open && 'rotate-180')} />
      </button>
      {open && (
        // 输入框贴着页面底部，往上弹
        <div role="dialog" aria-label="数据源范围"
             className="fade-up absolute bottom-full left-0 z-20 mb-1.5 w-64 rounded-lg border bg-panel p-1.5 shadow-elev-2">
          <div className="px-1.5 pb-1 pt-0.5 text-2xs leading-relaxed text-faint">
            本轮只查勾选的库；不勾选则由助手自动选择
          </div>
          <div className="max-h-56 overflow-y-auto">
            {sources.map((s, i) => (
              <label key={s.id}
                     className="flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 text-xs hover:bg-hover">
                <input type="checkbox" checked={picked.has(s.id)} onChange={() => toggle(s)} autoFocus={i === 0} />
                <span className="min-w-0 flex-1 truncate">{s.name}</span>
                {s.kind && <span className="shrink-0 text-2xs text-faint" aria-hidden>{s.kind}</span>}
              </label>
            ))}
            {stray.map((s, i) => (
              <label key={s.id} data-scope-stray=""
                     className="flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 text-xs hover:bg-hover">
                <input type="checkbox" checked={picked.has(s.id)} onChange={() => toggle(s)}
                       autoFocus={!sources.length && i === 0} />
                <span className="min-w-0 flex-1 truncate">{s.name}</span>
                {unconfirmed && <span className="shrink-0 text-2xs text-faint">{unconfirmed}</span>}
              </label>
            ))}
          </div>
          <div className="mt-1 flex items-center gap-1 border-t px-0.5 pt-1.5">
            <button type="button" className="btn btn-xs btn-ghost" disabled={!scope.length} onClick={() => onChange([])}>
              不限，全部数据源
            </button>
            <span className="flex-1" />
            <button type="button" className="btn btn-xs" onClick={close}>完成</button>
          </div>
        </div>
      )}
    </div>
  )
}

/**
 * 能力条上的「知识库 N 个」。没取回来（后端断着、请求出错）时手上的空列表不是「0 个」，
 * 和数据源那一项一样说没取回来；还在路上写「—」
 */
function countLine(what: string, n: number, state: CatalogListState): string {
  if (state === 'ok') return `${what} ${n} 个`
  return state === 'loading' ? `${what} —` : `${what}加载失败`
}

function Capability({ to, icon, text }: { to: string; icon: ReactNode; text: string }) {
  return (
    <Link to={to} className="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-faint transition-colors hover:border-[var(--border-strong)] hover:text-dim">
      <span aria-hidden>{icon}</span>{text}
    </Link>
  )
}

function SuggestionGroup({ title, icon, items, onPick, offset }: {
  title: string; icon?: ReactNode; items: string[]; onPick: (q: string) => void; offset: number
}) {
  return (
    <div className="mt-6">
      <div className="mb-1.5 flex items-center gap-1 text-2xs text-faint">{icon}{title}</div>
      <div className="grid gap-1.5 sm:grid-cols-2">
        {items.map((q, i) => (
          <button key={q}
            className="rise-in rounded-lg border bg-panel px-3 py-2 text-left text-xs leading-relaxed text-dim transition-colors hover:border-[var(--accent)] hover:text-fg"
            style={{ '--i': offset + i + 1 } as CSSProperties}
            title="填入输入框，修改后发送"
            onClick={() => onPick(q)}>
            {q}
          </button>
        ))}
      </div>
    </div>
  )
}

// -------------------------------------------------------------------------
// 例句
// -------------------------------------------------------------------------

/**
 * 系统表：迁移记录、测试、临时、审计、日志、备份、缓存……以前例句取的是字母序
 * 前三张表，于是第一句建议是「__prisma_migrations 有多少条记录？」——真有人点了，
 * 而且直接失败了。
 */
function isSystemTable(full: string): boolean {
  const name = full.split('.').pop() ?? full
  if (/^_/.test(name)) return true
  if (/(Log|Logs|History|Queue|Job)$/.test(name)) return true   // 驼峰命名的日志、队列表
  const low = name.toLowerCase()
  return /migration|flyway|liquibase|alembic|schema_version|etl|audit|cache|session|cron|backup|snapshot|^sys_|^django_/.test(low)
    || /(^|_)(log|logs|history|tmp|temp|test|bak|job|jobs|queue|seq|lock)(_|\d|$)/.test(low)
}

/** 只使用可见的来源和表名，避免推断指标、日期或业务维度。 */
function suggestFrom(sources: Source[]): string[] {
  const perSource = sources.map((s) => {
    const table = s.tables?.find((t) => !isSystemTable(t))
    if (!table) return [`${s.name}：有哪些可用的业务数据？`]
    return [
      `${s.name}：${table} 表一共有多少条记录？`,
      `${s.name}：${table} 表有哪些适合分组统计的字段？`,
    ]
  })
  // 各个库轮流取，别让第一个库把四个位置占满
  const out: string[] = []
  for (let i = 0; out.length < 4 && perSource.some((q) => q[i]); i++) {
    for (const q of perSource) if (q[i] && out.length < 4) out.push(q[i])
  }
  return out
}

/** 这次打开页面以来答得好好的问题：没查库的、复核说不可用的都不算 */
function recentQuestions(byConversation: Record<string, ChatTurn[]>): string[] {
  const done = Object.values(byConversation).flat()
    .filter((t) => t.phase === 'done' && !t.noQuery && t.review?.severity !== 'broken' && !!t.run)
    .sort((a, b) => b.startedAt - a.startedAt)
  return [...new Set(done.map((t) => t.question.trim()))].filter(Boolean).slice(0, 2)
}

interface Source { id: string; name: string; kind?: string; enabled?: boolean; description?: string; tables?: string[] }
interface SourcesState { state: 'loading' | 'ready' | 'error'; list: Source[] }

/**
 * 数据源列表读 catalog 里那一份：编排页挑工具、助手栏读的也是它，数据页增删改了会 reload，
 * 这里的范围选择跟着变。表名只用来为有权限的用户生成例句，按列表里的库各取一次，取不到也无所谓
 */
function useDataSources(): SourcesState {
  // 列表是全站共用的那份；旧了（半分钟以上）进页面时后台重取，别的标签页、别人刚加的库
  // 不用整页刷新就能出现在范围、例句里
  const { key: routeKey } = useLocation()
  const { list, state: listState } = useDatasources({ refreshKey: routeKey })
  const [tables, setTables] = useState<Record<string, string[]>>({})
  // 开了登录的使用者（D-c）只拿得到数据源的名字和说明，表结构接口只给搭建者：例句只使用数据源名称，不去取表名
  const builder = useAtLeast('builder')
  useEffect(() => {
    if (!builder) return
    const todo = list.filter((r) => !(r.id in tables))
    if (!todo.length) return
    let alive = true
    void Promise.all(todo.map(async (r) => {
      try {
        return [r.id, (await api.datasources.schema(r.id)).tables ?? []] as const
      } catch { return [r.id, []] as const }
    })).then((pairs) => { if (alive) setTables((t) => ({ ...t, ...Object.fromEntries(pairs) })) })
    return () => { alive = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [list, builder])
  return useMemo<SourcesState>(() => ({
    // 取失败和「没有数据源」是两回事：前者不能劝人去新建。取回来过一次就按手上的列表算
    state: listState === 'ok' ? 'ready' : listState === 'loading' ? 'loading' : list.length ? 'ready' : 'error',
    list: list.map((r) => (tables[r.id] ? { ...r, tables: tables[r.id] } : r)),
  }), [list, listState, tables])
}

