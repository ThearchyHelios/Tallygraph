import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import clsx from 'clsx'
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Clock,
  Database,
  Download,
  FileText,
  FolderOpen,
  GitBranch,
  GitCompare,
  HelpCircle,
  History,
  Layers,
  Network,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Upload,
  Wrench,
} from 'lucide-react'
import { modelingApi } from '../../api/modeling'
import type {
  MetricTarget,
  ModelingCandidate,
  ModelingSourceOption,
  ModelingDocumentChangeImpact,
  ModelingImpactPreview,
  ModelingMaintenanceScanResult,
  ModelingQuestion,
  ModelingV2DiffResult,
  ModelingWorkspaceDetail,
  ModelingWorkspaceSummary,
} from '../../api/modeling'
import type { MonitoringTargetConfig } from '../../api/monitoring'
import { Spinner, toast } from '../../components/ui'
import { formatDateTime } from '../../lib/format'
import { atLeast, usePrincipal } from '../../store/auth'
import { BusinessScopePicker } from '../monitoring/BusinessScopePicker'
import {
  BuilderFieldMappingCard,
  BusinessCalendarSettingsCard,
  DocumentChangeImpactBanner,
  GuidedOnboardingBanner,
  InlineDataSetupPanel,
  SamplePacksDrawer,
  WorkspaceHubList,
} from './ModelingOnboardingPanel'
import { ModelingRelationshipGraphView } from './ModelingRelationshipGraph'
import { draftRule, initialRule, ModelingWatchRule } from './ModelingWatchRule'

type TabKey = 'import' | 'questions' | 'graph' | 'verify' | 'maintenance'

const TABS: Array<{ key: TabKey; label: string; icon: typeof Upload }> = [
  { key: 'import', label: '1. 资料导入', icon: Upload },
  { key: 'questions', label: '2. 待我确认', icon: HelpCircle },
  { key: 'graph', label: '3. 业务关系图', icon: Network },
  { key: 'verify', label: '4. 试算与发布', icon: ShieldCheck },
  { key: 'maintenance', label: '5. 日常维护', icon: GitCompare },
]

const DOC_ROLE_LABEL: Record<string, string> = {
  business_spec: '业务规范文档',
  reference_answer: '参考答案 / 报表样本',
  data_dictionary: '数据字段字典',
  supplement: '业务补充说明',
}

const CAND_KIND_LABEL: Record<string, string> = {
  metric: '业务指标',
  entity: '业务对象',
  factor_link: '构成因子关系',
  upstream_driver: '上游关联指标',
  entity_relation: '对象层级关系',
  event_binding: '关联异常事件流',
  business_rule: '业务核算规则',
  unknown_code: '新增未知编码',
}

const ROLE_BADGE: Record<string, string> = {
  business_user: '业务人员（确认业务规则与核对结果）',
  domain_owner: '领域负责人（跨团队核对与口径审阅）',
  builder: '搭建者 / 管理员（可审批发布与版本回退）',
}

const DEFAULT_TARGET: MonitoringTargetConfig = {
  mode: 'overall',
  split_by: [],
  include_parent_dims: true,
  new_object_policy: 'auto_include_authorized',
}

export function ModelingWorkspacePage() {
  const {workspaceId} = useParams()
  const [params] = useSearchParams()
  const metric = params.get('metric')
  const version = params.get('version')
  const target = useMemo(() => metric === null && version === null ? undefined
    : {metric: metric ?? '', version: version ?? ''}, [metric, version])
  // Moving between two cards in one workspace must not carry over draft edits or selections.
  return <WorkspaceScreen key={target && JSON.stringify([workspaceId || params.get('ws'), target])} target={target} />
}

function WorkspaceScreen({target}: {target?: MetricTarget}) {
  const { workspaceId: routeWsId } = useParams()
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()

  const activeTab = target ? (searchParams.get('tab') === 'verify' ? 'verify' : 'maintenance') : (['import', 'questions', 'graph', 'verify', 'maintenance'].includes(
    searchParams.get('tab') || '',
  )
    ? searchParams.get('tab')
    : 'import') as TabKey
  const activeWsId = routeWsId || searchParams.get('ws') || ''

  const [workspaces, setWorkspaces] = useState<ModelingWorkspaceSummary[]>([])
  const [callerMeta, setCallerMeta] = useState<{
    caller_role: 'business_user' | 'domain_owner' | 'builder'
    can_publish: boolean
    can_view_technical: boolean
  }>({ caller_role: 'business_user', can_publish: false, can_view_technical: false })
  const [detail, setDetail] = useState<ModelingWorkspaceDetail | null>(null)
  const principal = usePrincipal()
  const builder = !!principal && (principal.mode === 'off' || (principal.verified && atLeast(principal, 'builder')))
  const [datasources, setDatasources] = useState<ModelingSourceOption[] | null>(null)
  const documentHeading = useRef<HTMLHeadingElement>(null)
  const sourceRefresh = useRef(0)
  const [loadingList, setLoadingList] = useState(true)
  const [loadingDetail, setLoadingDetail] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const [showSamples, setShowSamples] = useState(false)
  const [lastDocImpact, setLastDocImpact] = useState<ModelingDocumentChangeImpact | null>(null)

  // New workspace creator
  const [showCreateWs, setShowCreateWs] = useState(false)
  const [newWsName, setNewWsName] = useState('')
  const [newWsDomain, setNewWsDomain] = useState('')
  const [newWsDesc, setNewWsDesc] = useState('')
  const [newWsSources, setNewWsSources] = useState<string[]>([])

  // Document ingestion form
  const [docTitle, setDocTitle] = useState('')
  const [docRole, setDocRole] = useState<'business_spec' | 'reference_answer' | 'data_dictionary' | 'supplement'>('business_spec')
  const [docVersion, setDocVersion] = useState('v1')
  const [docText, setDocText] = useState('')

  // Question interactions
  const [qFilter, setQFilter] = useState<'open' | 'all' | 'delegated' | 'answered'>('open')
  const [qChoice, setQChoice] = useState<Record<string, string>>({})
  const qChoiceDirtyRef = useRef<Record<string, boolean>>({})
  const qChoiceRevRef = useRef<Record<string, number>>({})
  const [qCustom, setQCustom] = useState<Record<string, string>>({})
  const [qReason, setQReason] = useState<Record<string, string>>({})

  const syncQuestionChoices = useCallback((questions: ModelingQuestion[], resetAll = false) => {
    if (resetAll) {
      qChoiceDirtyRef.current = {}
      qChoiceRevRef.current = {}
    }
    setQChoice((prev) => {
      const next: Record<string, string> = resetAll ? {} : { ...prev }
      for (const q of questions) {
        const serverChoice = q.selected_option || q.recommended_option || q.options[0]?.key || ''
        const revChanged = qChoiceRevRef.current[q.id] !== undefined && qChoiceRevRef.current[q.id] !== q.revision
        const keepUserPick =
          !resetAll &&
          q.status === 'open' &&
          Boolean(qChoiceDirtyRef.current[q.id]) &&
          !revChanged &&
          Boolean(prev[q.id])
        if (!keepUserPick) {
          next[q.id] = serverChoice
          qChoiceDirtyRef.current[q.id] = false
        }
        qChoiceRevRef.current[q.id] = q.revision
      }
      return next
    })
  }, [])

  // Verification & Publish states
  const [tolerancePp, setTolerancePp] = useState('0.05')
  const [selectedPublishKeys, setSelectedPublishKeys] = useState<string[]>([])
  const [impactPreview, setImpactPreview] = useState<ModelingImpactPreview | null>(null)
  const [watchMigrationMode, setWatchMigrationMode] = useState<'keep_old_pinned' | 'versioned_coexist' | 'migrate_selected'>('keep_old_pinned')
  const [selectedMigrateWatchIds, setSelectedMigrateWatchIds] = useState<string[]>([])
  const [publishReason, setPublishReason] = useState('')
  const [isolateLegacyConflicts, setIsolateLegacyConflicts] = useState(false)

  // Draft watch creator from verified metric
  const [watchCandKey, setWatchCandKey] = useState('')
  const [watchName, setWatchName] = useState('')
  const [watchScope, setWatchScope] = useState<Record<string, unknown>>({})
  const [watchExplicitAll, setWatchExplicitAll] = useState(false)
  const [watchTarget, setWatchTarget] = useState<MonitoringTargetConfig>(DEFAULT_TARGET)
  const [watchScopeError, setWatchScopeError] = useState<string | null>(null)
  const [watchRule, setWatchRule] = useState(() => initialRule(''))
  const [createdWatchId, setCreatedWatchId] = useState<string | null>(null)

  // Daily maintenance: v2 spec diff & new objects/codes scan
  const [v2Title, setV2Title] = useState('')
  const [v2Version, setV2Version] = useState('v2')
  const [v2CandKey, setV2CandKey] = useState('')
  const [v2Text, setV2Text] = useState('')
  const [v2Diff, setV2Diff] = useState<ModelingV2DiffResult | null>(null)
  const [v2AcceptMap, setV2AcceptMap] = useState<Record<string, boolean>>({})
  const [scanResult, setScanResult] = useState<ModelingMaintenanceScanResult | null>(null)
  const [rollbackReason, setRollbackReason] = useState('')

  const setTab = useCallback(
    (tab: TabKey) => {
      const next = new URLSearchParams(searchParams)
      next.set('tab', tab)
      if (activeWsId) next.set('ws', activeWsId)
      setSearchParams(next, { replace: true })
    },
    [activeWsId, searchParams, setSearchParams],
  )

  const selectWorkspace = useCallback(
    (wsId: string, tab?: TabKey) => {
      const next = new URLSearchParams(searchParams)
      next.delete('metric')
      next.delete('version')
      if (!wsId) {
        next.delete('ws')
        next.delete('tab')
        setDetail(null)
        setLastDocImpact(null)
      } else {
        next.set('ws', wsId)
        if (tab) next.set('tab', tab)
      }
      setImpactPreview(null)
      setV2Diff(null)
      setScanResult(null)
      setCreatedWatchId(null)
      if (routeWsId) {
        const qs = next.toString()
        navigate(qs ? `/modeling?${qs}` : '/modeling', { replace: true })
      } else {
        setSearchParams(next, { replace: true })
      }
    },
    [navigate, routeWsId, searchParams, setSearchParams],
  )

  const loadWorkspaces = useCallback(async (refreshId?: string) => {
    // 接入数据后仅刷新当前空间和列表，保留正在编辑的连接草稿和展开的表结构。
    const requestId = ++sourceRefresh.current
    if (!refreshId) setLoadingList(true)
    try {
      const [list, ws] = await Promise.all([
        modelingApi.listWorkspaces(),
        refreshId ? modelingApi.getWorkspace(refreshId) : null,
      ])
      if (requestId !== sourceRefresh.current) return
      // 以本次返回的权限为准。权限尚未确认或已收回时，不能沿用上一次的搭建者权限。
      const canRead = builder && list.can_view_technical && (!ws || ws.can_view_technical)
      const sources = canRead ? await modelingApi.listDatasources().catch((error) => {
        if (requestId === sourceRefresh.current) toast.error(error)
        return null
      }) : null
      if (requestId !== sourceRefresh.current) return
      if (ws) setDetail(current => current?.id === ws.id && current.revision <= ws.revision ? ws : current)
      setWorkspaces(list.items)
      setCallerMeta({
        caller_role: list.caller_role,
        can_publish: builder && list.can_publish,
        can_view_technical: canRead,
      })
      setDatasources(sources)
      setNewWsSources(selected => selected.filter(id => sources?.some(ds => ds.id === id && ds.enabled)))
    } catch (error) {
      if (requestId !== sourceRefresh.current) return
      setDatasources(null)
      setNewWsSources([])
      toast.error(error)
    } finally {
      if (requestId === sourceRefresh.current) setLoadingList(false)
    }
  }, [builder])
  const refreshSources = useCallback(() => loadWorkspaces(activeWsId), [activeWsId, loadWorkspaces])
  const canSelectSource = builder && callerMeta.can_view_technical && !loadingList && !!datasources

  const loadDetail = useCallback(async (wsId: string) => {
    if (!wsId) {
      setDetail(null)
      return
    }
    setLoadingDetail(true)
    try {
      const res = await modelingApi.getWorkspace(wsId, target)
      if (target && (!res.can_publish || !res.target_candidate ||
          !res.candidates.some(c => c.kind === 'metric' && c.candidate_key === res.target_candidate &&
            c.target_ref === target.metric))) {
        throw new Error('请回到指标卡片重新选择当前版本')
      }
      setDetail((prevDetail) => {
        const switched = prevDetail?.id !== res.id
        if (switched) {
          setCreatedWatchId(null)
          setImpactPreview(null)
          setV2Diff(null)
          setScanResult(null)
        }
        const firstMetric = res.candidates.find(c =>
          c.kind === 'metric' && (!target || c.candidate_key === res.target_candidate))
        if (firstMetric) {
          setWatchCandKey((prev) => (switched || !prev ? firstMetric.candidate_key : prev))
          setV2CandKey((prev) => (switched || !prev ? firstMetric.candidate_key : prev))
        } else if (switched) {
          setWatchCandKey('')
          setV2CandKey('')
          setWatchName('')
        }
        return res
      })
      // Pre-select publishable candidates cleanly (include verified/restricted factors & non-blocked entities/events)
      const publishable = res.candidates
        .filter(
          (c) =>
            (!target || c.candidate_key === res.target_candidate) &&
            c.status !== 'rejected' &&
            c.status !== 'deferred' &&
            (!c.blocks_formal_alert || c.verification_status === 'verified_restricted'),
        )
        .map((c) => c.candidate_key)
      setSelectedPublishKeys(publishable)
      setLastDocImpact(res.onboarding_state?.last_document_change_impact ?? null)
      // Sync question defaults from server without clobbering active explicit user picks on the same revision
      syncQuestionChoices(res.questions, false)
    } catch (e) {
      if (target) setDetail(null)
      toast.error(e)
    } finally {
      setLoadingDetail(false)
    }
  }, [syncQuestionChoices, target])

  useEffect(() => {
    void loadWorkspaces()
    return () => { sourceRefresh.current++ }
  }, [loadWorkspaces])

  useEffect(() => {
    if (activeWsId) void loadDetail(activeWsId)
    else setDetail(null)
  }, [activeWsId, loadDetail])

  const metricCandidates = useMemo(
    () => (detail?.candidates ?? []).filter(c =>
      c.kind === 'metric' && (!target || c.candidate_key === detail?.target_candidate)),
    [detail, target],
  )
  const publishedOrVerifiedMetric = useMemo(() => {
    const chosen = metricCandidates.find((c) => c.candidate_key === watchCandKey)
    return chosen ?? metricCandidates[0] ?? null
  }, [metricCandidates, watchCandKey])
  const watchUnit = String(publishedOrVerifiedMetric?.payload.unit ?? '')
  const watchGrain = String(publishedOrVerifiedMetric?.payload.default_time_grain || 'day')
  const comparison = draftRule(watchRule, watchUnit, watchGrain)
  const guidance = detail?.onboarding_state?.domain_options?.guidance
  const watchBlock = !publishedOrVerifiedMetric?.target_ref ? '发布指标后可生成监控草稿'
    : comparison.error || watchScopeError || (!watchExplicitAll && !Object.keys(watchScope).length ? '请选择业务对象或确认全量范围'
      : watchTarget.mode !== 'overall' && !watchTarget.split_by.length ? '请选择逐个跟踪的对象维度' : '')

  useEffect(() => {
    setWatchName(publishedOrVerifiedMetric ? `${publishedOrVerifiedMetric.label}持续监控` : '')
    setWatchScope({})
    setWatchExplicitAll(false)
    setWatchTarget(DEFAULT_TARGET)
    setWatchScopeError(null)
    setWatchRule(initialRule(watchUnit))
    setCreatedWatchId(null)
  }, [detail?.id, publishedOrVerifiedMetric?.candidate_key, publishedOrVerifiedMetric?.label, watchUnit])

  const filteredQuestions = useMemo(() => {
    const qs = detail?.questions ?? []
    if (qFilter === 'all') return qs
    if (qFilter === 'open') return qs.filter((q) => q.status === 'open')
    if (qFilter === 'delegated') return qs.filter((q) => q.status === 'delegated')
    return qs.filter((q) => q.status === 'answered' || q.status === 'deferred' || q.status === 'rejected')
  }, [detail, qFilter])

  const handleSeedDemo = async () => {
    setBusy('seed')
    try {
      const res = await modelingApi.seedDemoWorkspaces()
      toast.ok(res.message)
      await loadWorkspaces()
      selectWorkspace(res.teep_workspace_id, 'import')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleCreateWorkspace = async () => {
    if (!newWsName.trim()) {
      toast.warn('请填写业务建模空间名称')
      return
    }
    setBusy('create-ws')
    try {
      const created = await modelingApi.createWorkspace({
        name: newWsName.trim(),
        domain_label: newWsDomain.trim(),
        description: newWsDesc.trim(),
        source_ids: canSelectSource ? newWsSources : [],
      })
      toast.ok(`已创建业务建模空间「${created.name}」`)
      setShowCreateWs(false)
      setNewWsName('')
      setNewWsDomain('')
      setNewWsDesc('')
      setNewWsSources([])
      await loadWorkspaces()
      selectWorkspace(created.id, 'import')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleUploadFile = async (file: File) => {
    if (!detail) return
    setBusy('upload')
    try {
      const res = await modelingApi.uploadDocument(detail.id, file, {
        title: docTitle.trim() || file.name,
        doc_role: docRole,
        version_label: docVersion.trim() || 'v1',
      })
      if (res.change_impact) setLastDocImpact(res.change_impact)
      toast.ok(res.deduplicated ? `文件「${file.name}」内容完全一致，已自动去重` : `已解析并导入资料「${res.document.title}」`)
      setDocTitle('')
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handlePasteDoc = async () => {
    if (!detail || !docTitle.trim() || !docText.trim()) {
      toast.warn('请填写资料标题和正文内容')
      return
    }
    setBusy('paste-doc')
    try {
      const res = await modelingApi.addDocument(detail.id, {
        title: docTitle.trim(),
        doc_role: docRole,
        version_label: docVersion.trim() || 'v1',
        raw_text: docText.trim(),
      })
      if (res.change_impact) setLastDocImpact(res.change_impact)
      toast.ok(res.deduplicated ? '相同资料已存在，已自动幂等去重' : `已导入资料「${res.document.title}」`)
      setDocTitle('')
      setDocText('')
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleSaveAndExit = async (note: string) => {
    if (!detail) return
    setBusy('save-exit')
    try {
      await modelingApi.patchWorkspace(detail.id, {
        draft_checkpoint: {
          last_active_tab: activeTab,
          draft_note: note.trim(),
        },
      })
      toast.ok('已保存当前建模进度与草稿备忘，下次可从空间列表原位继续')
      await loadWorkspaces()
      selectWorkspace('')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleAnalyze = async () => {
    if (!detail) return
    setBusy('analyze')
    try {
      const next = await modelingApi.analyzeWorkspace(detail.id)
      setDetail(next)
      syncQuestionChoices(next.questions, true)
      toast.ok(`联合分析完成：生成 ${next.candidates.length} 项候选配置，识别 ${next.open_question_count} 项业务待确认事项`)
      if (next.open_question_count > 0) setTab('questions')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleResolveQuestion = async (
    q: ModelingQuestion,
    action: 'answer' | 'defer' | 'delegate' | 'reject' | 'withdraw',
  ) => {
    if (!detail) return
    const custom = (qCustom[q.id] || '').trim()
    const selected = qChoice[q.id] || q.recommended_option || q.options[0]?.key
    const reason = (qReason[q.id] || '').trim()
    if (action === 'reject' && !reason) {
      toast.warn('驳回/不采纳时请填写简要原因，系统将记住以避免重复打扰')
      return
    }
    setBusy(`q-${q.id}`)
    try {
      const res = await modelingApi.resolveQuestion(detail.id, q.id, {
        expected_revision: q.revision,
        action,
        selected_option: action === 'answer' && !custom ? selected : undefined,
        custom_answer: action === 'answer' && custom ? custom : undefined,
        reason,
      })
      if (res.verification_notice) {
        toast.warn(res.verification_notice)
      } else if (res.delegated_to_tech) {
        toast.info(res.delegated_note || '已安全转交技术搭建人员核对映射实现')
      } else if (action === 'withdraw') {
        toast.ok('已撤回确认，问题重新回到「待我确认」')
      } else if (action === 'answer') {
        toast.ok(
          res.reverified_candidates.length > 0
            ? `已确认并完成 ${res.reverified_candidates.length} 项受影响候选指标局部重算`
            : '已保存业务确认决议',
        )
      } else {
        toast.ok('已更新确认状态')
      }
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleVerify = async () => {
    if (!detail) return
    const rawTol = tolerancePp.normalize('NFKC').trim()
    const tolVal = rawTol === '' ? 0.05 : Number(rawTol)
    if (!Number.isFinite(tolVal) || tolVal < 0 || tolVal > 100) {
      toast.warn('核对容差须为 0 ~ 100 之间的有效数字（0 表示严格零容差）')
      return
    }
    setBusy('verify')
    try {
      await modelingApi.verifyWorkspace(detail.id, {
        tolerance_pp: tolVal,
        candidate_keys: target && detail.target_candidate ? [detail.target_candidate] : undefined,
      }, target)
      toast.ok('候选指标试算已完成，请检查核对结果和适用的边界条件')
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handlePreviewImpact = async (overrideIsolateLegacy?: boolean) => {
    if (!detail) return
    setBusy('impact')
    try {
      const useIsolate = overrideIsolateLegacy ?? isolateLegacyConflicts
      const res = await modelingApi.previewImpact(detail.id, selectedPublishKeys, {
        isolate_legacy_conflicts: useIsolate,
      }, target)
      setImpactPreview(res)
      if (!res.can_publish && res.blockers.length > 0) {
        toast.warn(`检测到 ${res.blockers.length} 项发布阻断，请先完成必要确认或核验`)
      } else {
        toast.ok('影响范围评估完成，确认无误后可执行原子发布')
      }
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handlePublish = async () => {
    if (!detail) return
    setBusy('publish')
    try {
      const reqId = `pub_${detail.id}_${detail.revision}_${Date.now()}`
      const res = await modelingApi.publishWorkspace(detail.id, {
        expected_revision: detail.revision,
        selected_candidate_keys: selectedPublishKeys,
        request_id: reqId,
        watch_migration_mode: watchMigrationMode,
        selected_watch_ids: selectedMigrateWatchIds,
        isolate_legacy_conflicts: isolateLegacyConflicts,
        reason: publishReason.trim() || '经业务确认与独立对账核验后发布',
      }, target)
      toast.ok(`原子发布成功（快照 v${String(res.snapshot_version ?? '')}），已支持一键安全回退`)
      setImpactPreview(null)
      setIsolateLegacyConflicts(false)
      if (target) navigate('/ledger/calibers', { replace: true })
      else await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleCreateWatchDraft = async () => {
    if (!detail || !publishedOrVerifiedMetric) return
    if (watchBlock) {
      toast.warn(watchBlock)
      return
    }
    setBusy('watch-draft')
    try {
      const res = await modelingApi.createWatchDraft(detail.id, {
        candidate_key: publishedOrVerifiedMetric.candidate_key,
        name: watchName.trim() || `${publishedOrVerifiedMetric.label}持续监控`,
        scope: watchScope,
        explicit_all_scope: watchExplicitAll,
        monitoring_target: watchTarget,
        baseline: comparison.baseline,
        rule: comparison.rule,
      }, target)
      setCreatedWatchId(res.watch.id)
      toast.ok('已生成静默观察监控草稿（未自动启用生产调度或通知），可前往历史回放验证')
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleReimportV2 = async () => {
    if (!detail || !v2Title.trim() || !v2Text.trim()) {
      toast.warn('请填写新版规范标题与文档正文')
      return
    }
    setBusy('v2-diff')
    try {
      const res = await modelingApi.reimportV2(detail.id, {
        title: v2Title.trim(),
        version_label: v2Version.trim() || 'v2',
        raw_text: v2Text.trim(),
        candidate_key: v2CandKey || undefined,
      }, target)
      setV2Diff(res)
      const defaults: Record<string, boolean> = {}
      for (const item of res.diff_items) {
        for (const f of item.fields) {
          // By default auto-select clean updates, keep local overrides protected (unchecked)
          defaults[`${item.candidate_key}::${f.field}`] = f.auto_acceptable
        }
      }
      setV2AcceptMap(defaults)
      toast.ok('已完成新版规范三路（B/L/R）差异对比与影响评估；线上口径保持原状')
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleApplyV2Item = async (candidateKey: string, fields: ModelingV2DiffResult['diff_items'][number]['fields']) => {
    if (!detail) return
    const acceptFields: string[] = []
    const rejectFields: string[] = []
    for (const f of fields) {
      if (f.state === 'unchanged') continue
      if (v2AcceptMap[`${candidateKey}::${f.field}`]) acceptFields.push(f.field)
      else rejectFields.push(f.field)
    }
    setBusy(`v2-apply-${candidateKey}`)
    try {
      await modelingApi.applyV2Diff(detail.id, {
        candidate_key: candidateKey,
        accept_fields: acceptFields,
        reject_fields: rejectFields,
      }, target)
      toast.ok(`已应用差异决议（采纳 ${acceptFields.length} 项，保留本地 ${rejectFields.length} 项），受影响指标已重置待复核试算`)
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleScanMaintenance = async () => {
    if (!detail) return
    setBusy('scan')
    try {
      const res = await modelingApi.scanMaintenance(detail.id, [])
      setScanResult(res)
      toast.ok(`扫描完成：发现 ${res.new_objects.length} 个新业务对象、${res.unknown_codes.length} 类未知事件编码`)
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  const handleRollback = async (targetVersion: number) => {
    if (!detail) return
    setBusy(`rollback-${targetVersion}`)
    try {
      await modelingApi.rollbackSnapshot(detail.id, {
        expected_revision: detail.revision,
        target_snapshot_version: targetVersion,
        reason: rollbackReason.trim() || `业务要求回退至快照 v${targetVersion}`,
      })
      toast.ok(`已安全回退至快照 v${targetVersion}，既有历史封存证据保持不变`)
      await loadDetail(detail.id)
    } catch (e) {
      toast.error(e)
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="flex h-full flex-col overflow-hidden bg-bg">
      {/* Header */}
      <header className="shrink-0 border-b bg-panel">
        <div className="mx-auto flex max-w-[1360px] flex-wrap items-center justify-between gap-3 px-5 py-3">
          <div className="flex min-w-0 items-center gap-3">
            <div
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg"
              style={{
                background: 'color-mix(in srgb, var(--accent) 16%, transparent)',
                color: 'var(--accent)',
              }}
            >
              <Network size={17} />
            </div>
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="truncate text-base font-semibold tracking-tight text-fg">
                  AI 业务建模与日常维护中心
                </h1>
                <span className="rounded-md border bg-elev px-2 py-0.5 text-2xs text-dim">
                  {ROLE_BADGE[detail?.caller_role ?? callerMeta.caller_role]}
                </span>
              </div>
              <p className="truncate text-xs text-dim">
                {target ? '从指标卡片核对本次变更' : '上传业务规范与报表 → AI 联合数据结构自动建模 → 业务确认与并排对账 → 发布生效与版本化维护'}
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {target ? <>
              <Link className="btn btn-sm" to="/ledger/calibers">返回指标卡片</Link>
              {detail && <Link className="btn btn-sm" to={'/modeling?ws=' + encodeURIComponent(detail.id)}>打开整个空间</Link>}
            </> : <>
            {/* Workspace Selector (Formal vs Rehearsal separated) */}
            {workspaces.length > 0 && (
              <select
                aria-label="选择业务建模空间"
                className="field h-8 text-xs max-w-[260px]"
                value={activeWsId}
                onChange={(e) => selectWorkspace(e.target.value)}
              >
                <option value="">— 空间总览（正式 / 演练分离） —</option>
                <optgroup label="正式业务建模空间">
                  {workspaces
                    .filter((w) => !w.name.startsWith('[合成演示]') && !w.name.includes('[演练]'))
                    .map((w) => (
                      <option key={w.id} value={w.id}>
                        {w.name} {w.domain_label ? `(${w.domain_label})` : ''}
                      </option>
                    ))}
                </optgroup>
                {workspaces.some((w) => w.name.startsWith('[合成演示]') || w.name.includes('[演练]')) && (
                  <optgroup label="隔离演练空间（纯合成数据）">
                    {workspaces
                      .filter((w) => w.name.startsWith('[合成演示]') || w.name.includes('[演练]'))
                      .map((w) => (
                        <option key={w.id} value={w.id}>
                          {w.name}
                        </option>
                      ))}
                  </optgroup>
                )}
              </select>
            )}
            {detail && (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => selectWorkspace('')}
              >
                <FolderOpen size={13} />
                空间列表
              </button>
            )}
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setShowSamples((v) => !v)}
            >
              <Download size={13} />
              样例与空白说明
            </button>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={() => setShowCreateWs((v) => !v)}
            >
              <Plus size={13} />
              新建建模空间
            </button>
            </>}
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => {
                void loadWorkspaces()
                if (activeWsId) void loadDetail(activeWsId)
              }}
            >
              <RefreshCw size={13} />
              刷新
            </button>
          </div>
        </div>

        {/* Sub-navigation Tabs (only when inside a workspace) */}
        {detail && (
          <div className="mx-auto flex max-w-[1360px] flex-wrap items-center justify-between gap-2 px-5">
            <nav aria-label="业务建模工作流步骤" className="flex flex-wrap items-center gap-1">
              {TABS.filter(t => !target || t.key === 'maintenance' || t.key === 'verify').map((t) => {
                const Icon = t.icon
                const active = activeTab === t.key
                const badge = t.key === 'questions' ? detail.open_question_count ?? 0 : 0
                return (
                  <button
                    key={t.key}
                    type="button"
                    onClick={() => setTab(t.key)}
                    className={clsx(
                      'inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap border-b-2 px-3 py-2 text-xs font-medium transition-colors',
                      active
                        ? 'border-[var(--accent)] text-fg'
                        : 'border-transparent text-dim hover:text-fg',
                    )}
                  >
                    <Icon size={13} className={active ? 'text-accent' : undefined} />
                    <span>{target ? (t.key === 'maintenance' ? '修改规范' : '试算与发布') : t.label}</span>
                    {badge > 0 && (
                      <span className="rounded-full bg-[var(--warn)] px-1.5 py-0.5 text-[10px] font-semibold text-white tnum">
                        {badge}
                      </span>
                    )}
                  </button>
                )
              })}
            </nav>

            {/* Reuse deep links to existing AgentLab capabilities */}
            <div className="flex items-center gap-3 py-1 text-2xs text-dim">
              <Link to="/monitoring" className="hover:text-accent hover:underline">
                智能监控工作台 →
              </Link>
              {callerMeta.can_view_technical && (
                <>
                  <Link to="/ledger/calibers" className="hover:text-accent hover:underline">
                    口径账本 →
                  </Link>
                  <Link to="/data/ontology" className="hover:text-accent hover:underline">
                    业务本体与实体 →
                  </Link>
                </>
              )}
            </div>
          </div>
        )}
      </header>

      {/* Main Content */}
      <main className="flex-1 overflow-y-auto">
        <div className="mx-auto flex max-w-[1360px] flex-col gap-5 p-5">
          {/* Draft Isolation Notice */}
          <div
            className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-4 py-2.5 text-xs"
            style={{
              background: 'color-mix(in srgb, var(--accent) 6%, var(--bg-panel))',
              borderColor: 'color-mix(in srgb, var(--accent) 24%, var(--border))',
            }}
          >
            <div className="flex items-center gap-2 text-fg">
              <ShieldCheck size={15} className="shrink-0 text-accent" />
              <span>
                <b>草稿隔离保护</b>：本中心中的所有解析、业务确认与试算结果均与线上运行配置严格隔离，未经确认对账与授权发布不会影响任何线上查询或监控任务。
              </span>
            </div>
            {detail && (
              <span className="text-2xs text-dim tnum mono">
                空间 ID: {detail.id} · r{detail.revision} · 已发布快照 v{detail.active_snapshot_version}
              </span>
            )}
          </div>

          {/* Downloadable Pure Synthetic Sample Packs & Blank-Input Guide */}
          <SamplePacksDrawer open={showSamples} onClose={() => setShowSamples(false)} />

          {/* Inline Create Workspace Drawer */}
          {showCreateWs && (
            <section className="rounded-xl border bg-panel p-5 flex flex-col gap-3">
              <div className="flex items-center justify-between">
                <h2 className="text-sm font-semibold text-fg">新建正式业务建模空间（空白起点）</h2>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setShowCreateWs(false)}>
                  收起
                </button>
              </div>
              <div className="grid grid-cols-1 gap-3 md:grid-cols-3 text-xs">
                <div>
                  <label className="mb-1 block text-2xs text-dim">业务空间名称 *</label>
                  <input
                    className="field"
                    value={newWsName}
                    onChange={(e) => setNewWsName(e.target.value)}
                    data-testid="workspace-name"
                    placeholder="如 经营分析"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">所属业务领域</label>
                  <input
                    className="field"
                    value={newWsDomain}
                    onChange={(e) => setNewWsDomain(e.target.value)}
                    data-testid="workspace-domain"
                    placeholder="填写所属部门或业务领域"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-2xs text-dim">业务说明</label>
                  <input
                    className="field"
                    value={newWsDesc}
                    onChange={(e) => setNewWsDesc(e.target.value)}
                    placeholder="简述需要梳理的业务指标与对象范围"
                  />
                </div>
              </div>
              <div className="text-xs">
                {canSelectSource && <div className="mb-1.5 text-2xs text-dim">关联已授权数据源（可选）</div>}
                <div className="flex flex-wrap gap-2">
                  {loadingList ? (
                    <span className="text-2xs text-dim">正在确认空间权限…</span>
                  ) : !builder || !callerMeta.can_view_technical ? (
                    <span className="text-2xs text-dim">可先创建空白空间并上传业务规范，再请搭建人员关联数据源。</span>
                  ) : !datasources ? (
                    <span className="text-2xs text-dim">数据源列表加载失败，请刷新后重试。</span>
                  ) : datasources.length === 0 ? (
                    <span className="text-2xs text-faint">暂无已保存的数据源。创建空白空间后，可导入表格或配置只读连接。</span>
                  ) : (
                    datasources.map((ds) => {
                      const checked = newWsSources.includes(ds.id)
                      return (
                        <label
                          key={ds.id}
                          className={clsx(
                            'inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1 text-2xs',
                            checked ? 'border-[var(--accent)] bg-accent/10 text-fg' : 'bg-elev/40 text-dim',
                          )}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            disabled={!ds.enabled}
                            onChange={() =>
                              setNewWsSources((prev) =>
                                checked ? prev.filter((x) => x !== ds.id) : [...prev, ds.id],
                              )
                            }
                          />
                          <Database size={11} />
                          <span>{ds.name} · {ds.kind === 'oracle' ? 'Oracle' : ds.kind}{!ds.enabled && ' · 已停用'}</span>
                        </label>
                      )
                    })
                  )}
                </div>
              </div>
              <div className="flex justify-end gap-2">
                <button type="button" className="btn btn-sm btn-ghost" onClick={() => setShowCreateWs(false)}>
                  取消
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={busy === 'create-ws' || loadingList}
                  onClick={() => void handleCreateWorkspace()}
                >
                  {busy === 'create-ws' ? '创建中…' : '创建空白建模空间'}
                </button>
              </div>
            </section>
          )}

          {/* Loading or Hub View (Blank Empty State / Formal vs Rehearsal Separation) */}
          {loadingList || loadingDetail ? (
            <div className="flex h-56 items-center justify-center gap-2 text-sm text-dim">
              <Spinner />
              正在加载业务建模空间…
            </div>
          ) : target && (!detail || !builder) ? (
            <p role="alert" className="rounded-xl border bg-panel p-5 text-sm">
              无法继续维护该指标。请确认有构建权限，并从指标卡片重新选择当前版本。
            </p>
          ) : !detail ? (
            <WorkspaceHubList
              workspaces={workspaces}
              onSelect={(wsId, tab) => selectWorkspace(wsId, tab)}
              onCreateNew={() => setShowCreateWs(true)}
              onOpenSamples={() => setShowSamples(true)}
              canPublish={callerMeta.can_publish}
              onSeedDemo={handleSeedDemo}
              busy={busy}
            />
          ) : (
            <>
              {target ? (
                <section className="rounded-xl border bg-panel p-4 text-sm">
                  <h2 className="font-semibold">{metricCandidates[0]?.label} · 版本 {target.version}</h2>
                  <p className="mt-1 text-xs text-dim">本次仅维护这项指标。调整共享规则、关联指标或回退整个版本时，请打开整个空间。</p>
                </section>
              ) : <GuidedOnboardingBanner
                detail={detail}
                activeTab={activeTab}
                onJumpTab={setTab}
                onSaveAndExit={handleSaveAndExit}
                onRetryVerify={handleVerify}
                busy={busy}
              />}

              {/* ============================================================= */}
              {/* TAB 1: Data Connection, Multi-Doc Import & Joint Discovery    */}
              {/* ============================================================= */}
              {activeTab === 'import' && (
                <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
                  {/* Left 2 cols: Inline Data Source Setup + Upload / Paste & Document List */}
                  <div className="lg:col-span-2 flex flex-col gap-5">
                    <InlineDataSetupPanel
                      key={detail.id}
                      detail={detail}
                      datasources={datasources ?? []}
                      onDataUpdated={refreshSources}
                      onContinue={() => {
                        documentHeading.current?.focus({ preventScroll: true })
                        documentHeading.current?.scrollIntoView({ block: 'center' })
                      }}
                    />

                    <DocumentChangeImpactBanner
                      impact={lastDocImpact ?? detail.onboarding_state?.last_document_change_impact}
                    />

                    <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <h2 ref={documentHeading} tabIndex={-1} className="text-sm font-semibold text-fg">第二步：导入业务规范与独立参考核对表</h2>
                          <p className="text-2xs text-dim">
                            支持同时导入 Word/Markdown 口径规范、Excel/CSV 独立参考答案与数据字典；相同内容重复上传会自动幂等去重。
                          </p>
                        </div>
                        <button
                          type="button"
                          className="btn btn-primary btn-sm"
                          disabled={busy === 'analyze'}
                          onClick={() => void handleAnalyze()}
                        >
                          <Sparkles size={13} />
                          {busy === 'analyze' ? '正在联合探查分析…' : '执行 AI 文档与数据联合分析'}
                        </button>
                      </div>

                      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3 text-xs">
                        <div>
                          <label className="mb-1 block text-2xs text-dim">资料名称</label>
                          <input
                            className="field"
                            value={docTitle}
                            onChange={(e) => setDocTitle(e.target.value)}
                            placeholder="如：业务口径规范 v1 / 历史对账样本"
                          />
                        </div>
                        <div>
                          <label className="mb-1 block text-2xs text-dim">资料角色</label>
                          <select
                            className="field"
                            value={docRole}
                            onChange={(e) => setDocRole(e.target.value as typeof docRole)}
                          >
                            <option value="business_spec">业务规范文档（口径与规则）</option>
                            <option value="reference_answer">独立参考答案 / 历史报表</option>
                            <option value="data_dictionary">数据字段说明 / 字典</option>
                            <option value="supplement">补充业务约定</option>
                          </select>
                        </div>
                        <div>
                          <label className="mb-1 block text-2xs text-dim">版本标签</label>
                          <input
                            className="field mono"
                            value={docVersion}
                            onChange={(e) => setDocVersion(e.target.value)}
                            placeholder="v1"
                          />
                        </div>
                      </div>

                      {/* File Upload */}
                      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-dashed bg-elev/40 px-4 py-3 text-xs">
                        <div className="flex items-center gap-2 text-dim">
                          <Upload size={15} className="text-accent" />
                          <span>选择本地文档上传（支持 Markdown、TXT、CSV、Excel、Word、PDF）</span>
                        </div>
                        <label className="btn btn-sm cursor-pointer">
                          <span>{busy === 'upload' ? '解析中…' : '选择文件上传'}</span>
                          <input
                            type="file"
                            data-testid="upload-modeling-doc"
                            className="hidden"
                            accept=".md,.txt,.csv,.xlsx,.xls,.docx,.pdf,.json"
                            disabled={busy === 'upload'}
                            onChange={(e) => {
                              const f = e.target.files?.[0]
                              if (f) void handleUploadFile(f)
                              e.target.value = ''
                            }}
                          />
                        </label>
                      </div>

                      {/* Quick Paste */}
                      <div className="flex flex-col gap-2 text-xs">
                        <label className="text-2xs text-dim">或直接粘贴业务口径、报表表头或跨部门规则片段</label>
                        <textarea
                          className="field min-h-[96px] text-xs"
                          value={docText}
                          onChange={(e) => setDocText(e.target.value)}
                          placeholder={guidance?.spec_example || '请说明要分析什么、如何计算、按哪个日期统计，以及哪些记录需要排除。'}
                        />
                        <div className="flex justify-end">
                          <button
                            type="button"
                            className="btn btn-sm"
                            disabled={busy === 'paste-doc' || !docTitle.trim() || !docText.trim()}
                            onClick={() => void handlePasteDoc()}
                          >
                            <FileText size={13} />
                            {busy === 'paste-doc' ? '保存中…' : '添加文本资料'}
                          </button>
                        </div>
                      </div>
                    </section>

                    {/* Imported Docs Table */}
                    <section className="rounded-xl border bg-panel p-5">
                      <h3 className="text-sm font-semibold text-fg mb-3">
                        已导入业务资料 ({detail.documents.length})
                      </h3>
                      {detail.documents.length === 0 ? (
                        <p className="py-6 text-center text-xs text-dim">
                          尚未导入任何业务文档。请上传 Word/Markdown 口径规范与独立参考核对表，或点击右上角「样例与空白说明」下载纯合成演练包。
                        </p>
                      ) : (
                        <div className="space-y-2.5">
                          {detail.documents.map((doc) => (
                            <div key={doc.id} className="rounded-lg border bg-elev/40 p-3 text-xs">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex flex-wrap items-center gap-2">
                                  <FileText size={14} className="text-accent" />
                                  <span className="font-semibold text-fg">{doc.title}</span>
                                  <span className="rounded-full border bg-panel px-2 py-0.5 text-[11px] text-dim whitespace-nowrap">
                                    {DOC_ROLE_LABEL[doc.doc_role] ?? doc.doc_role}
                                  </span>
                                  <span className="mono rounded bg-panel px-1.5 py-0.5 text-[11px] text-dim">
                                    {doc.version_label}
                                  </span>
                                </div>
                                <span className="text-2xs text-faint">
                                  {doc.created_by} · {formatDateTime(doc.created_at)}
                                </span>
                              </div>
                              {doc.excerpt && (
                                <p className="mt-1.5 line-clamp-2 text-2xs text-dim">{doc.excerpt}</p>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </section>
                  </div>

                  {/* Right Col: Analysis Progress & Mode Disclosure */}
                  <div className="flex flex-col gap-5">
                    <section className="rounded-xl border bg-panel p-5 flex flex-col gap-3">
                      <h3 className="text-sm font-semibold text-fg">联合分析步骤与状态</h3>
                      {(() => {
                        const summary = detail.last_analysis_summary || {}
                        const aiAudit = summary.ai_audit as Record<string, unknown> | undefined
                        const aiStatus = String(aiAudit?.status ?? summary.ai_status ?? '')
                        const noticeText = String(summary.ai_notice ?? summary.llm_notice ?? '')
                        if (!aiStatus && !noticeText) return null
                        const badgeColor =
                          aiStatus === 'llm_validated'
                            ? 'var(--ok)'
                            : aiStatus === 'llm_failed_fallback'
                              ? 'var(--warn)'
                              : 'var(--text-dim)'
                        const badgeLabel =
                          aiStatus === 'llm_validated'
                            ? `AI 已校验 (${String(aiAudit?.model || 'LLM')})`
                            : aiStatus === 'llm_failed_fallback'
                              ? `模型降级 (${String(aiAudit?.fallback_reason || 'fallback')})`
                              : '离线确定性规则'
                        return (
                          <div
                            className="rounded-lg border px-3 py-2 text-2xs space-y-1"
                            style={{
                              background: `color-mix(in srgb, ${badgeColor} 10%, transparent)`,
                              borderColor: `color-mix(in srgb, ${badgeColor} 32%, var(--border))`,
                            }}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <span className="font-semibold" style={{ color: badgeColor }}>
                                {badgeLabel}
                              </span>
                              {aiAudit && (
                                <span className="mono text-[10px] text-dim">
                                  {aiAudit.called ? '已调用模型' : '未调用外部模型'}
                                  {aiAudit.latency_ms ? ` · ${String(aiAudit.latency_ms)}ms` : ''}
                                </span>
                              )}
                            </div>
                            {noticeText && <div className="text-fg/90">{noticeText}</div>}
                          </div>
                        )
                      })()}

                      <div className="space-y-2 text-xs">
                        {(detail.progress_steps || []).length === 0 ? (
                          <p className="text-2xs text-dim">点击「执行 AI 文档与数据联合分析」开始多文档冲突识别与数据结构探查。</p>
                        ) : (
                          detail.progress_steps.map((st) => (
                            <div key={st.key} className="flex items-start gap-2.5 rounded-lg border bg-elev/40 p-2.5">
                              {st.status === 'done' || st.status === 'completed' ? (
                                <CheckCircle2 size={14} className="mt-0.5 shrink-0 text-[var(--ok)]" />
                              ) : st.status === 'failed' ? (
                                <AlertTriangle size={14} className="mt-0.5 shrink-0 text-[var(--err)]" />
                              ) : (
                                <Clock size={14} className="mt-0.5 shrink-0 text-dim" />
                              )}
                              <div className="min-w-0">
                                <div className="font-medium text-fg">{st.label}</div>
                                <div className="text-2xs text-dim">{st.detail || st.error || st.status}</div>
                              </div>
                            </div>
                          ))
                        )}
                      </div>

                      <div className="mt-2 grid grid-cols-2 gap-2 border-t pt-3 text-center text-xs tnum">
                        <div className="rounded-lg bg-elev/50 p-2.5">
                          <div className="text-lg font-bold text-fg">{detail.candidates.length}</div>
                          <div className="text-2xs text-dim">候选业务配置</div>
                        </div>
                        <div className="rounded-lg bg-elev/50 p-2.5">
                          <div className="text-lg font-bold text-[var(--warn)]">{detail.open_question_count}</div>
                          <div className="text-2xs text-dim">待业务确认问题</div>
                        </div>
                      </div>

                      {detail.open_question_count > 0 && (
                        <button
                          type="button"
                          className="btn btn-sm btn-primary justify-center"
                          onClick={() => setTab('questions')}
                        >
                          前往「待我确认」({detail.open_question_count})
                          <ArrowRight size={13} />
                        </button>
                      )}
                    </section>
                  </div>
                </div>
              )}

              {/* ============================================================= */}
              {/* TAB 2: Business Calendar, Field Mapping & Confirmation Queue  */}
              {/* ============================================================= */}
              {activeTab === 'questions' && (
                <div className="flex flex-col gap-4">
                  <BusinessCalendarSettingsCard
                    detail={detail}
                    onSaved={(next) => {
                      setDetail(next)
                      syncQuestionChoices(next.questions, false)
                    }}
                  />

                  <BuilderFieldMappingCard
                    detail={detail}
                    onMapped={(next) => {
                      setDetail(next)
                      void loadDetail(next.id)
                    }}
                  />

                  <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
                    <div>
                      <h2 className="text-sm font-semibold text-fg">业务待确认事项中心</h2>
                      <p className="text-2xs text-dim">
                        AI 已把文档间冲突、跨期统计边界与新增编码转化为纯业务问题；您无需理解 SQL，逐项确认即可驱动局部重算，误选可随时一键撤回。
                      </p>
                    </div>
                    <div className="flex items-center gap-1 rounded-lg border bg-panel p-0.5 text-2xs">
                      {[
                        { key: 'open', label: `待我确认 (${detail.open_question_count})` },
                        { key: 'delegated', label: '已转技术核对' },
                        { key: 'answered', label: '已处理' },
                        { key: 'all', label: `全部 (${detail.questions.length})` },
                      ].map((f) => (
                        <button
                          key={f.key}
                          type="button"
                          onClick={() => setQFilter(f.key as typeof qFilter)}
                          className={clsx(
                            'rounded-md px-2.5 py-1 whitespace-nowrap',
                            qFilter === f.key ? 'bg-accent text-white font-medium' : 'text-dim hover:text-fg',
                          )}
                        >
                          {f.label}
                        </button>
                      ))}
                    </div>
                  </div>

                  {/* Quick withdraw strip so mistaken answers can be undone immediately even on default filter */}
                  {qFilter === 'open' &&
                    detail.questions.some((q) => q.status !== 'open' && q.can_withdraw) && (
                      <section className="rounded-xl border bg-elev/30 px-4 py-3 text-2xs space-y-2">
                        <div className="font-semibold text-fg">
                          已确认业务决议（如发现误选或对账偏差，可一键撤回重选）
                        </div>
                        <div className="flex flex-wrap gap-2">
                          {detail.questions
                            .filter((q) => q.status !== 'open' && q.can_withdraw)
                            .map((q) => (
                              <div
                                key={q.id}
                                className="inline-flex items-center gap-2 rounded-lg border bg-panel px-2.5 py-1.5"
                              >
                                <span className="text-fg font-medium">{q.title}</span>
                                {q.selected_option && (
                                  <span className="mono text-accent">[{q.selected_option}]</span>
                                )}
                                <button
                                  type="button"
                                  className="btn btn-xs btn-ghost px-1.5"
                                  disabled={busy === `q-${q.id}`}
                                  onClick={() => void handleResolveQuestion(q, 'withdraw')}
                                >
                                  <RotateCcw size={11} />
                                  撤回误选
                                </button>
                              </div>
                            ))}
                        </div>
                      </section>
                    )}

                  {filteredQuestions.length === 0 ? (
                    <section className="rounded-xl border bg-panel p-8 text-center text-xs text-dim">
                      <CheckCircle2 size={22} className="mx-auto mb-2 text-[var(--ok)]" />
                      当前筛选下没有待确认事项。可前往「试算对账与发布」查看候选指标与参考答案的并排对比结果。
                    </section>
                  ) : (
                    <div className="flex flex-col gap-4">
                      {filteredQuestions.map((q) => {
                        const isOpen = q.status === 'open'
                        const selectedOpt = qChoice[q.id] || q.selected_option || q.recommended_option || ''
                        return (
                          <section key={q.id} className="rounded-xl border bg-panel p-5 flex flex-col gap-3.5 text-xs">
                            <div className="flex flex-wrap items-start justify-between gap-2">
                              <div className="space-y-1">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span
                                    className="rounded-full px-2 py-0.5 text-[11px] font-semibold whitespace-nowrap"
                                    style={{
                                      background:
                                        q.priority === 'high'
                                          ? 'color-mix(in srgb, var(--err) 14%, transparent)'
                                          : 'color-mix(in srgb, var(--warn) 14%, transparent)',
                                      color: q.priority === 'high' ? 'var(--err)' : 'var(--warn)',
                                    }}
                                  >
                                    {q.priority === 'high' ? '关键冲突 · 阻断正式发布' : '待确认业务项'}
                                  </span>
                                  <span className="rounded-full border bg-elev px-2 py-0.5 text-[11px] text-dim whitespace-nowrap">
                                    状态：{q.status === 'open' ? '待确认' : q.status === 'answered' ? '已确认' : q.status === 'delegated' ? '已转技术核对' : q.status === 'deferred' ? '已暂缓' : '已驳回'}
                                  </span>
                                  <span className="rounded-full border bg-elev px-2 py-0.5 text-[11px] text-dim whitespace-nowrap">
                                    责任角色：{q.assigned_role === 'tech_builder' ? '技术搭建人员' : q.assigned_role === 'domain_owner' ? '领域负责人' : '业务负责人'}
                                  </span>
                                </div>
                                <h3 className="text-sm font-semibold text-fg">{q.title}</h3>
                              </div>
                              {!isOpen && q.can_withdraw && (
                                <button
                                  type="button"
                                  className="btn btn-xs btn-ghost"
                                  disabled={busy === `q-${q.id}`}
                                  onClick={() => void handleResolveQuestion(q, 'withdraw')}
                                >
                                  <RotateCcw size={12} />
                                  撤回本次确认
                                </button>
                              )}
                            </div>

                            <p className="text-fg leading-relaxed">{q.business_context}</p>

                            {/* Provenance Excerpts */}
                            {q.provenance.length > 0 && (
                              <div className="rounded-lg border bg-elev/35 p-3 space-y-1.5">
                                <div className="text-2xs font-semibold text-dim">原文出处与冲突依据（精确可追溯）</div>
                                {q.provenance.map((p, idx) => (
                                  <div key={idx} className="text-2xs text-fg">
                                    <span className="font-medium text-accent">
                                      《{p.doc_title}》({p.version_label} · {p.location})：
                                    </span>
                                    <span className="text-dim">「{p.excerpt}」</span>
                                  </div>
                                ))}
                              </div>
                            )}

                            {/* Sample Comparison */}
                            {q.sample_comparison && Object.keys(q.sample_comparison).length > 0 && (
                              <div className="rounded-lg border bg-elev/25 px-3 py-2 text-2xs">
                                <span className="font-semibold text-fg">样本影响对比：</span>
                                <span className="ml-1.5 text-dim">
                                  {Object.entries(q.sample_comparison)
                                    .map(([k, v]) => `${k}: ${typeof v === 'object' ? JSON.stringify(v) : String(v)}`)
                                    .join(' ｜ ')}
                                </span>
                              </div>
                            )}

                            {/* Structured Options */}
                            {isOpen ? (
                              <div className="space-y-2.5">
                                <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                                  {q.options.map((opt) => {
                                    const checked = selectedOpt === opt.key
                                    return (
                                      <label
                                        key={opt.key}
                                        className={clsx(
                                          'flex cursor-pointer items-start gap-2.5 rounded-lg border p-3 transition-colors',
                                          checked ? 'border-[var(--accent)] bg-accent/8' : 'bg-elev/30 hover:bg-hover/40',
                                        )}
                                      >
                                        <input
                                          type="radio"
                                          name={`q-${q.id}`}
                                          checked={checked}
                                          onChange={() => {
                                            qChoiceDirtyRef.current[q.id] = true
                                            qChoiceRevRef.current[q.id] = q.revision
                                            setQChoice((prev) => ({ ...prev, [q.id]: opt.key }))
                                          }}
                                          className="mt-0.5"
                                        />
                                        <div className="min-w-0">
                                          <div className="flex flex-wrap items-center gap-1.5 font-medium text-fg">
                                            <span>{opt.label}</span>
                                            {q.recommended_option === opt.key && (
                                              <span className="rounded bg-[var(--ok)]/15 px-1.5 py-0.5 text-[10px] text-[var(--ok)]">
                                                AI 建议
                                              </span>
                                            )}
                                          </div>
                                          <p className="mt-0.5 text-2xs text-dim">{opt.business_effect}</p>
                                          {opt.sample_value && (
                                            <p className="mt-0.5 text-2xs font-medium text-accent tnum">
                                              试算示例：{opt.sample_value}
                                            </p>
                                          )}
                                        </div>
                                      </label>
                                    )
                                  })}
                                </div>

                                <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                                  <div>
                                    <label className="mb-1 block text-2xs text-dim">
                                      或填写补充业务说明（若超出以上选项，将安全转交技术核对，绝不直接作为 SQL 执行）
                                    </label>
                                    <input
                                      className="field text-xs"
                                      value={qCustom[q.id] || ''}
                                      onChange={(e) => setQCustom((prev) => ({ ...prev, [q.id]: e.target.value }))}
                                      placeholder="留空则按上方勾选方案生效"
                                    />
                                  </div>
                                  <div>
                                    <label className="mb-1 block text-2xs text-dim">确认依据 / 驳回原因（留痕可审计）</label>
                                    <input
                                      className="field text-xs"
                                      value={qReason[q.id] || ''}
                                      onChange={(e) => setQReason((prev) => ({ ...prev, [q.id]: e.target.value }))}
                                      placeholder="请填写确认依据或不采纳的理由"
                                    />
                                  </div>
                                </div>

                                <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
                                  <button
                                    type="button"
                                    className="btn btn-xs btn-ghost"
                                    disabled={busy === `q-${q.id}`}
                                    onClick={() => void handleResolveQuestion(q, 'defer')}
                                  >
                                    暂缓
                                  </button>
                                  <button
                                    type="button"
                                    className="btn btn-xs"
                                    disabled={busy === `q-${q.id}`}
                                    onClick={() => void handleResolveQuestion(q, 'delegate')}
                                  >
                                    <Wrench size={12} />
                                    转交技术核对
                                  </button>
                                  <button
                                    type="button"
                                    className="btn btn-xs"
                                    disabled={busy === `q-${q.id}`}
                                    onClick={() => void handleResolveQuestion(q, 'reject')}
                                  >
                                    驳回 / 不采纳
                                  </button>
                                  <button
                                    type="button"
                                    className="btn btn-sm btn-primary"
                                    disabled={busy === `q-${q.id}`}
                                    onClick={() => void handleResolveQuestion(q, 'answer')}
                                  >
                                    <CheckCircle2 size={13} />
                                    {busy === `q-${q.id}` ? '处理中…' : '确认并局部重算'}
                                  </button>
                                </div>
                              </div>
                            ) : (
                              <div className="rounded-lg border bg-elev/40 px-3 py-2 text-2xs text-dim">
                                <span className="font-medium text-fg">已记录决议：</span>
                                {q.selected_option && <span>选项「{q.selected_option}」</span>}
                                {q.custom_answer && <span>自定义说明：「{q.custom_answer}」（已转技术映射核对）</span>}
                                {q.answer_reason && <span className="ml-2">原因：{q.answer_reason}</span>}
                                {q.answered_by && (
                                  <span className="ml-2 text-faint">
                                    · {q.answered_by} · {formatDateTime(q.answered_at)}
                                  </span>
                                )}
                              </div>
                            )}
                          </section>
                        )
                      })}
                    </div>
                  )}
                </div>
              )}

              {/* ============================================================= */}
              {/* TAB 3: Interactive Relationship Graph & Candidates            */}
              {/* ============================================================= */}
              {activeTab === 'graph' && (
                <div className="flex flex-col gap-5">
                  <ModelingRelationshipGraphView
                    graph={detail.relationship_graph}
                    candidates={detail.candidates}
                    canViewTechnical={detail.can_view_technical}
                  />

                  {/* Candidate Business Cards */}
                  <section className="rounded-xl border bg-panel p-5">
                    <h3 className="mb-3 text-sm font-semibold text-fg">
                      全部业务候选配置清单 ({detail.candidates.length})
                    </h3>
                    <div className="overflow-x-auto">
                      <table className="w-full text-left text-xs">
                        <thead>
                          <tr className="border-b text-2xs text-dim">
                            <th className="py-2 pr-3">类型</th>
                            <th className="py-2 pr-3">业务名称</th>
                            <th className="py-2 pr-3">业务说明</th>
                            <th className="py-2 pr-3">核验状态</th>
                            <th className="py-2 pr-3">流转状态</th>
                            <th className="py-2">来源数</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y">
                          {detail.candidates.map((c: ModelingCandidate) => (
                            <tr key={c.id} className="hover:bg-hover/30">
                              <td className="py-2.5 pr-3 whitespace-nowrap text-2xs text-dim">
                                {CAND_KIND_LABEL[c.kind] ?? c.kind}
                              </td>
                              <td className="py-2.5 pr-3 font-medium text-fg">
                                {c.label}
                                {c.has_local_overrides && (
                                  <span className="ml-1.5 rounded bg-accent/15 px-1.5 py-0.5 text-[10px] text-accent">
                                    含本地已确认覆盖
                                  </span>
                                )}
                              </td>
                                <td className="py-2.5 pr-3 text-dim max-w-md">
                                  <div>{String(c.payload.business_summary ?? '—')}</div>
                                  {c.kind === 'event_binding' && (() => {
                                    const tech = (c.payload.technical as Record<string, unknown> | undefined) ?? {}
                                    const rawP = tech.parent_scope_columns ?? tech.scope_columns
                                    const pCols = Array.isArray(rawP)
                                      ? (rawP as string[])
                                      : rawP && typeof rawP === 'object'
                                        ? Object.entries(rawP as Record<string, unknown>).map(([k, v]) => (k === String(v) ? k : `${k}→${String(v)}`))
                                        : []
                                    const eCol = String(tech.entity_column ?? '')
                                    const lag = tech.event_window_lag_periods
                                    const lagTxt =
                                      lag === 0
                                        ? '严格当期 (lag=0)'
                                        : typeof lag === 'number'
                                          ? `当期及前 ${lag} 期 (lag=${lag})`
                                          : '时间窗待确认（默认保守当期）'
                                    return (
                                      <div className="mt-1 flex flex-wrap gap-1.5 text-[10px]">
                                        <span className="rounded border bg-elev px-1.5 py-0.5 text-fg">
                                          对象键：{[...pCols, eCol].filter(Boolean).join(' + ') || '未映射'}
                                        </span>
                                        <span className="rounded border bg-elev px-1.5 py-0.5 text-accent">
                                          事件窗口：{lagTxt}
                                        </span>
                                      </div>
                                    )
                                  })()}
                                  {Boolean(c.applicable_scope?.scope_restriction) && (
                                    <div className="mt-1 text-[10px] text-[var(--warn)]">
                                      适用范围限制：{String(c.applicable_scope.scope_restriction)}
                                    </div>
                                  )}
                                </td>
                                <td className="py-2.5 pr-3 whitespace-nowrap">
                                  <span
                                    className="rounded-full border px-2 py-0.5 text-[11px]"
                                    style={{
                                      color:
                                        c.verification_status === 'verified'
                                          ? 'var(--ok)'
                                          : c.verification_status === 'failed'
                                            ? 'var(--err)'
                                            : 'var(--warn)',
                                    }}
                                  >
                                    {c.verification_status === 'verified'
                                      ? '独立核验通过'
                                      : c.verification_status === 'verified_restricted'
                                        ? '受限范围核验通过'
                                        : c.verification_status === 'failed'
                                          ? '核验未通过'
                                          : '待核验'}
                                  </span>
                                </td>
                              <td className="py-2.5 pr-3 whitespace-nowrap text-2xs text-dim">
                                {c.status}
                              </td>
                              <td className="py-2.5 tnum text-2xs text-dim">{c.provenance.length}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>
                </div>
              )}

              {/* ============================================================= */}
              {/* TAB 4: Trial Verification, Role-Gated Publish & Draft Watch   */}
              {/* ============================================================= */}
              {activeTab === 'verify' && (
                <div className="flex flex-col gap-5">
                  {/* Side-by-Side Trial Reconciliation */}
                  <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4">
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div>
                        <h2 className="text-sm font-semibold text-fg">
                          新旧口径并排试算与独立参考答案核对
                        </h2>
                        <p className="text-2xs text-dim">
                          系统使用单独上传的参考报表或独立复算结果，逐项核对候选指标并检查边界情况。
                        </p>
                      </div>
                      <div className="flex items-center gap-2 text-xs">
                        <label className="text-2xs text-dim">容差 (±)</label>
                        <input
                          className="field mono w-20 h-8 text-xs"
                          value={tolerancePp}
                          onChange={(e) => setTolerancePp(e.target.value)}
                        />
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={busy === 'verify'}
                          onClick={() => void handleVerify()}
                        >
                          <Play size={13} />
                          {busy === 'verify' ? '试算核对中…' : target ? '试算并核对该指标' : '执行全量试算与对账'}
                        </button>
                      </div>
                    </div>

                    {metricCandidates.some((mc) => mc.verification_status === 'failed') && (
                      <div
                        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3.5 py-2.5 text-2xs"
                        style={{
                          borderColor: 'color-mix(in srgb, var(--err) 45%, var(--border))',
                          background: 'color-mix(in srgb, var(--err) 7%, var(--bg-panel))',
                        }}
                      >
                        <div className="text-fg space-y-0.5">
                          <div className="font-semibold text-[var(--err)]">
                            对账未通过 · 已自动阻止发布（可一键纠错并重试）
                          </div>
                          <div className="text-dim">
                            请检查下方超差/缺失明细；常见原因为口径选项误选或字段角色映射不匹配，可返回第 2 步撤回误选或调整映射后重新试算。
                          </div>
                        </div>
                        <div className="flex items-center gap-2 shrink-0">
                          {target ? <Link className="btn btn-xs" to={'/modeling?tab=questions&ws=' + encodeURIComponent(detail.id)}>
                            回到工作区调整规则
                          </Link> : <button type="button" className="btn btn-xs" onClick={() => setTab('questions')}>
                            <RotateCcw size={11} />
                            返回调整规则 / 撤回误选
                          </button>}
                          <button
                            type="button"
                            className="btn btn-xs btn-primary"
                            disabled={busy === 'verify'}
                            onClick={() => void handleVerify()}
                          >
                            <RefreshCw size={11} />
                            重试试算与对账
                          </button>
                        </div>
                      </div>
                    )}

                    {metricCandidates.map((mc) => {
                      const vr = mc.verification_report || {}
                      const comps = vr.comparisons || []
                      const edges = vr.edge_checks || []
                      const drillRows = vr.drilldown?.rows || []
                      return (
                        <div key={mc.id} className="rounded-xl border bg-elev/30 p-4 space-y-3 text-xs">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="text-sm font-semibold text-fg">{mc.label}</span>
                              <span
                                className="rounded-full px-2 py-0.5 text-[11px] font-medium"
                                style={{
                                  background:
                                    mc.verification_status === 'verified'
                                      ? 'color-mix(in srgb, var(--ok) 15%, transparent)'
                                      : mc.verification_status === 'failed'
                                        ? 'color-mix(in srgb, var(--err) 15%, transparent)'
                                        : 'color-mix(in srgb, var(--warn) 15%, transparent)',
                                  color:
                                    mc.verification_status === 'verified'
                                      ? 'var(--ok)'
                                      : mc.verification_status === 'failed'
                                        ? 'var(--err)'
                                        : 'var(--warn)',
                                }}
                              >
                                {mc.verification_status === 'verified'
                                  ? '独立对账通过'
                                  : mc.verification_status === 'verified_restricted'
                                    ? '受限范围核验通过（局部对象不适用）'
                                    : mc.verification_status === 'failed'
                                      ? '对账未通过 · 阻断正式监控'
                                      : '尚未完成独立对账'}
                              </span>
                            </div>
                            {vr.verified_at && (
                              <span className="text-2xs text-faint">核验时间：{formatDateTime(vr.verified_at)}</span>
                            )}
                          </div>

                          {Boolean(mc.applicable_scope?.scope_restriction) && (
                            <p className="rounded border border-[var(--warn)]/40 bg-panel px-3 py-1.5 text-2xs text-[var(--warn)]">
                              适用范围说明：{String(mc.applicable_scope.scope_restriction)}
                            </p>
                          )}

                          {vr.self_verification_forbidden_note && (
                            <p className="rounded border border-[var(--warn)]/40 bg-panel px-3 py-1.5 text-2xs text-[var(--warn)]">
                              {vr.self_verification_forbidden_note}
                            </p>
                          )}

                          {Array.isArray(mc.payload.unmapped_rules) && mc.payload.unmapped_rules.length > 0 && (
                            <div className="rounded border border-[var(--warn)]/40 bg-panel px-3 py-2 text-2xs text-[var(--warn)] space-y-1">
                              <div className="font-semibold">存在待技术人员补充映射的业务规则：</div>
                              {(mc.payload.unmapped_rules as string[]).map((ur, i) => (
                                <div key={i}>• {ur}</div>
                              ))}
                            </div>
                          )}

                          {vr.coverage && vr.coverage.required_count > 0 && (
                            <div className="flex flex-wrap items-center gap-2 text-2xs text-dim tnum">
                              <span className="rounded bg-panel border px-2 py-0.5">
                                独立参考行：{vr.coverage.required_count}
                              </span>
                              <span className="rounded bg-panel border px-2 py-0.5 text-[var(--ok)]">
                                通过：{vr.coverage.verified_count} ({vr.coverage.coverage_pct.toFixed(0)}%)
                              </span>
                              {vr.coverage.failed_count > 0 && (
                                <span className="rounded bg-panel border px-2 py-0.5 text-[var(--err)]">
                                  超差：{vr.coverage.failed_count}
                                </span>
                              )}
                              {vr.coverage.conflict_count > 0 && (
                                <span className="rounded bg-panel border px-2 py-0.5 text-[var(--err)]">
                                  冲突：{vr.coverage.conflict_count}
                                </span>
                              )}
                              {vr.coverage.missing_count > 0 && (
                                <span className="rounded bg-panel border px-2 py-0.5 text-[var(--err)]">
                                  缺失：{vr.coverage.missing_count}
                                </span>
                              )}
                            </div>
                          )}

                          {comps.length > 0 ? (
                            <div className="overflow-x-auto">
                              <table className="w-full text-left text-xs tnum">
                                <thead>
                                  <tr className="border-b text-2xs text-dim">
                                    <th className="py-1.5 pr-3">统计日期</th>
                                    <th className="py-1.5 pr-3">核对对象 / 范围</th>
                                    <th className="py-1.5 pr-3">线上旧口径</th>
                                    <th className="py-1.5 pr-3">候选新口径</th>
                                    <th className="py-1.5 pr-3">独立参考 / 独立复算</th>
                                    <th className="py-1.5 pr-3">偏差</th>
                                    <th className="py-1.5">核验结论</th>
                                  </tr>
                                </thead>
                                <tbody className="divide-y">
                                  {comps.map((row, idx) => (
                                    <tr key={idx}>
                                      <td className="py-2 pr-3 mono whitespace-nowrap">{row.period}</td>
                                      <td className="py-2 pr-3 text-2xs text-fg whitespace-nowrap">
                                        {row.scope_label || (Object.keys(row.scope || {}).length > 0 ? Object.entries(row.scope).map(([k, v]) => `${k}=${String(v)}`).join(' · ') : '全量汇总')}
                                        {row.location && (
                                          <span className="ml-1.5 mono text-[10px] text-faint">[{row.location}]</span>
                                        )}
                                      </td>
                                      <td className="py-2 pr-3 text-dim">
                                        {row.live_value != null ? row.live_value.toFixed(2) : '无旧口径'}
                                      </td>
                                      <td className="py-2 pr-3 font-semibold text-fg">
                                        {row.candidate_value != null ? row.candidate_value.toFixed(2) : '—'}
                                      </td>
                                      <td className="py-2 pr-3 text-accent">
                                        {row.reference_value != null
                                          ? `${row.reference_value.toFixed(2)} (${row.reference_source})`
                                          : '无独立参考'}
                                      </td>
                                      <td className="py-2 pr-3">
                                        {row.diff_vs_reference != null
                                          ? `${row.diff_vs_reference > 0 ? '+' : ''}${row.diff_vs_reference.toFixed(2)}`
                                          : '—'}
                                      </td>
                                      <td className="py-2">
                                        <span
                                          className="font-medium"
                                          title={row.message || ''}
                                          style={{
                                            color:
                                              row.status === 'verified'
                                                ? 'var(--ok)'
                                                : row.status === 'failed' || row.status === 'conflict' || row.status === 'missing_data'
                                                  ? 'var(--err)'
                                                  : 'var(--warn)',
                                          }}
                                        >
                                          {row.status === 'verified'
                                            ? '通过'
                                            : row.status === 'conflict'
                                              ? '重复冲突阻断'
                                              : row.status === 'missing_data'
                                                ? '缺失数据阻断'
                                                : row.status === 'failed'
                                                  ? '超差阻断'
                                                  : '未验证'}
                                        </span>
                                        {row.message && row.status !== 'verified' && (
                                          <div className="mt-0.5 max-w-xs text-[10px] text-[var(--err)]">{row.message}</div>
                                        )}
                                      </td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          ) : (
                            <p className="text-2xs text-dim">点击右上角「执行全量试算与对账」运行并排验证。</p>
                          )}

                          {/* Applicable validation checks */}
                          {edges.length > 0 && (
                            <div className="flex flex-wrap gap-1.5 pt-1">
                              {edges.map((ec) => (
                                <span
                                  key={ec.code}
                                  title={ec.detail}
                                  className="inline-flex items-center gap-1 rounded-md border bg-panel px-2 py-0.5 text-[11px]"
                                  style={{
                                    borderColor:
                                      ec.status === 'failed'
                                        ? 'var(--err)'
                                        : ec.status === 'warning'
                                          ? 'var(--warn)'
                                          : 'var(--border)',
                                    color:
                                      ec.status === 'failed'
                                        ? 'var(--err)'
                                        : ec.status === 'warning'
                                          ? 'var(--warn)'
                                          : 'var(--text-dim)',
                                  }}
                                >
                                  {ec.status === 'passed' ? '✓' : ec.status === 'warning' ? '!' : ec.status === 'not_applicable' ? '·' : '✕'} {ec.label}
                                </span>
                              ))}
                            </div>
                          )}

                          {/* Drilldown Table */}
                          {drillRows.length > 0 && (
                            <details className="rounded-lg border bg-panel p-2.5 text-2xs">
                              <summary className="cursor-pointer font-medium text-fg">
                                展开各对象核对明细（共 {drillRows.length} 行）
                              </summary>
                              <div className="mt-2 overflow-x-auto">
                                <table className="w-full text-left tnum">
                                  <thead>
                                    <tr className="border-b text-faint">
                                      {Object.keys(drillRows[0]).map((k) => (
                                        <th key={k} className="py-1 pr-3">{k}</th>
                                      ))}
                                    </tr>
                                  </thead>
                                  <tbody className="divide-y">
                                    {drillRows.slice(0, 12).map((r, i) => (
                                      <tr key={i}>
                                        {Object.values(r).map((v, j) => (
                                          <td key={j} className="py-1 pr-3">{String(v ?? '—')}</td>
                                        ))}
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            </details>
                          )}
                        </div>
                      )
                    })}

                    {/* Factor Links & Event Bindings Verification Coverage Summary */}
                    {detail.candidates.some((c) => c.kind === 'factor_link' || c.kind === 'event_binding') && (
                      <div className="rounded-xl border bg-elev/25 p-4 space-y-2.5 text-xs">
                        <h3 className="text-xs font-semibold text-fg">
                          构成因子适用范围与事件取证规则核验摘要
                        </h3>
                        <div className="space-y-2">
                          {detail.candidates
                            .filter((c) => c.kind === 'factor_link' || c.kind === 'event_binding')
                            .map((c) => {
                              const appScope = (c.applicable_scope || {}) as Record<string, unknown>
                              const excluded = Array.isArray(appScope.excluded_scopes)
                                ? (appScope.excluded_scopes as Array<Record<string, unknown>>)
                                : []
                              const verifiedScopes = Array.isArray(appScope.verified_scopes)
                                ? (appScope.verified_scopes as Array<Record<string, unknown>>)
                                : []
                              const subFails = Array.isArray(appScope.sub_grain_failures)
                                ? (appScope.sub_grain_failures as Array<Record<string, unknown>>)
                                : []
                              const tech = (c.payload.technical as Record<string, unknown> | undefined) ?? {}
                              const lagVal = tech.event_window_lag_periods
                              const rawP = tech.parent_scope_columns ?? tech.scope_columns
                              const parentCols = Array.isArray(rawP)
                                ? (rawP as string[])
                                : rawP && typeof rawP === 'object'
                                  ? Object.entries(rawP as Record<string, unknown>).map(([k, v]) => (k === String(v) ? k : `${k}→${String(v)}`))
                                  : []
                              return (
                                <div key={c.id} className="rounded-lg border bg-panel px-3 py-2.5 text-2xs space-y-1">
                                  <div className="flex flex-wrap items-center justify-between gap-2">
                                    <span className="font-semibold text-fg">
                                      [{CAND_KIND_LABEL[c.kind] ?? c.kind}] {c.label}
                                    </span>
                                    <span
                                      className="rounded-full border px-2 py-0.5 text-[10px] font-medium"
                                      style={{
                                        color:
                                          c.verification_status === 'verified'
                                            ? 'var(--ok)'
                                            : c.verification_status === 'failed'
                                              ? 'var(--err)'
                                              : 'var(--warn)',
                                      }}
                                    >
                                      {c.verification_status === 'verified'
                                        ? '全量范围闭合通过'
                                        : c.verification_status === 'verified_restricted'
                                          ? '受限范围通过（已隔离不适用对象）'
                                          : c.verification_status === 'failed'
                                            ? '核验未通过'
                                            : '已确认规则'}
                                    </span>
                                  </div>
                                  {c.kind === 'factor_link' && (
                                    <div className="space-y-1 text-dim">
                                      <div>
                                        适用范围：已验证对象 <b className="text-[var(--ok)]">{verifiedScopes.length}</b> 个
                                        {excluded.length > 0 && (
                                          <>
                                            {' · '}不适用/已排除对象 <b className="text-[var(--warn)]">{excluded.length}</b> 个（
                                            {excluded.map((e) => String(e.scope_label || JSON.stringify(e.scope))).join('、')}）
                                          </>
                                        )}
                                        {subFails.length > 0 && (
                                          <>
                                            {' · '}子粒度不闭合 <b className="text-[var(--warn)]">{subFails.length}</b> 项
                                          </>
                                        )}
                                        {' · '}汇总层闭合：{appScope.rollup_closure_verified === false ? '未通过' : '已验证'}
                                      </div>
                                      {Boolean(appScope.scope_restriction) && (
                                        <div className="text-[var(--warn)]">{String(appScope.scope_restriction)}</div>
                                      )}
                                    </div>
                                  )}
                                  {c.kind === 'event_binding' && (
                                    <div className="flex flex-wrap gap-2 text-dim">
                                      <span>
                                        对象归属键：<b className="mono text-fg">{[...parentCols, String(tech.entity_column || '')].filter(Boolean).join(' + ') || '未映射'}</b>
                                      </span>
                                      <span>
                                        时间窗口规则：
                                        <b className="text-accent">
                                          {lagVal === 0
                                            ? '严格当期（lag=0，不跨期回溯）'
                                            : typeof lagVal === 'number'
                                              ? `当期及前 ${lagVal} 期（lag=${lagVal}）`
                                              : '未确认（运行时默认保守当期 lag=0）'}
                                        </b>
                                      </span>
                                      {Boolean(tech.rule_source) && (
                                        <span>来源：{String(tech.rule_source)}</span>
                                      )}
                                    </div>
                                  )}
                                </div>
                              )
                            })}
                        </div>
                      </div>
                    )}
                  </section>

                  {/* Role-Gated Impact Preview & Atomic Publish */}
                  <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <h2 className="text-sm font-semibold text-fg">影响范围预览与原子发布</h2>
                        <p className="text-2xs text-dim">
                          仅发布勾选且已确认核验的候选配置；发布前强制评估受影响监控任务，默认保护既有监控继续按原已确认口径运行。
                        </p>
                      </div>
                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          className="btn btn-sm"
                          disabled={busy === 'impact' || selectedPublishKeys.length === 0}
                          onClick={() => void handlePreviewImpact()}
                        >
                          {busy === 'impact' ? '评估中…' : `预览发布影响 (${selectedPublishKeys.length})`}
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={!detail.can_publish || busy === 'publish' || selectedPublishKeys.length === 0}
                          onClick={() => void handlePublish()}
                        >
                          <Layers size={13} />
                          {busy === 'publish' ? '原子发布中…' : '确认并发布到线上'}
                        </button>
                      </div>
                    </div>

                    {!detail.can_publish && (
                      <div className="flex items-center gap-2 rounded-lg border border-[var(--warn)]/40 bg-elev/40 px-3 py-2 text-2xs text-[var(--warn)]">
                        <ShieldAlert size={14} />
                        当前账号为业务人员，可完成文档确认与独立对账试算；正式发布到线上及版本回退需由授权搭建者或管理员执行。
                      </div>
                    )}

                    {/* Candidate Checklist */}
                    <div className="flex flex-wrap gap-2">
                      {(target ? metricCandidates : detail.candidates).map((c) => {
                        const checked = selectedPublishKeys.includes(c.candidate_key)
                        const blocked =
                          (c.blocks_formal_alert && c.verification_status !== 'verified_restricted') ||
                          c.status === 'rejected'
                        return (
                          <label
                            key={c.id}
                            className={clsx(
                              'inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-2xs',
                              blocked
                                ? 'border-[var(--err)]/40 bg-elev/20 text-faint'
                                : checked
                                  ? 'border-[var(--accent)] bg-accent/10 text-fg'
                                  : 'bg-elev/40 text-dim',
                            )}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              disabled={blocked}
                              onChange={() =>
                                setSelectedPublishKeys((prev) =>
                                  checked
                                    ? prev.filter((k) => k !== c.candidate_key)
                                    : [...prev, c.candidate_key],
                                )
                              }
                            />
                            <span>{c.label}</span>
                            <span className="text-[10px] text-faint">({CAND_KIND_LABEL[c.kind] ?? c.kind})</span>
                          </label>
                        )
                      })}
                    </div>

                    {/* Migration Policy */}
                    <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                      <div>
                        <label className="mb-1 block text-2xs text-dim">已有运行中监控任务处理策略</label>
                        <select
                          className="field text-xs"
                          value={watchMigrationMode}
                          onChange={(e) => setWatchMigrationMode(e.target.value as typeof watchMigrationMode)}
                        >
                          <option value="keep_old_pinned">保留已有监控继续按原确认口径运行（推荐，零打扰）</option>
                          <option value="versioned_coexist">新旧口径并行共存（生成新版独立指标）</option>
                          <option value="migrate_selected">仅将勾选的既有监控升级到新版本</option>
                        </select>
                      </div>
                      <div>
                        <label className="mb-1 block text-2xs text-dim">本次发布备注（写入发布快照审计）</label>
                        <input
                          className="field text-xs"
                          value={publishReason}
                          onChange={(e) => setPublishReason(e.target.value)}
                          placeholder="如：完成口径冲突确认与独立对账通过，正式发布 v1"
                        />
                      </div>
                    </div>

                    {/* Impact Preview Result */}
                    {impactPreview && (
                      <div className="rounded-lg border bg-elev/40 p-3.5 space-y-2 text-2xs">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="font-semibold text-fg">
                            影响范围评估结果 · {impactPreview.can_publish ? '允许发布' : `存在 ${impactPreview.blockers.length} 项阻断`}
                          </span>
                          <span className="text-dim">
                            涉及指标 {impactPreview.affected_metrics.length} 个 · 关联监控 {impactPreview.affected_watches.length} 个 · 历史异常 {impactPreview.affected_incidents_count} 条
                          </span>
                        </div>
                        {impactPreview.blockers.length > 0 && (
                          <ul className="space-y-1 text-[var(--err)]">
                            {impactPreview.blockers.map((b, i) => (
                              <li key={i}>• [{b.code}] {b.message}</li>
                            ))}
                          </ul>
                        )}
                        {impactPreview.blockers.some((b) => b.code === 'ambiguous_target_ownership') && (
                          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--warn)]/45 bg-panel px-3 py-2 text-2xs">
                            <span className="text-fg">
                              检测到归属不明的存量线上对象。为防止误覆盖旧业务，可切换为按本工作区生成独立新标识隔离发布。
                            </span>
                            <button
                              type="button"
                              className="btn btn-xs btn-primary shrink-0"
                              onClick={() => {
                                setIsolateLegacyConflicts(true)
                                void handlePreviewImpact(true)
                              }}
                            >
                              按本空间独立标识隔离发布
                            </button>
                          </div>
                        )}
                        {(impactPreview.warnings?.length ?? 0) > 0 && (
                          <div className="rounded-lg border border-[var(--warn)]/35 bg-panel px-3 py-2 space-y-1 text-[var(--warn)]">
                            <div className="font-semibold">跨空间隔离与归属提示：</div>
                            {impactPreview.warnings!.map((w, i) => (
                              <div key={i}>• {w}</div>
                            ))}
                          </div>
                        )}
                        {impactPreview.planned_targets?.metrics &&
                          Object.keys(impactPreview.planned_targets.metrics).length > 0 && (
                            <div className="flex flex-wrap gap-1.5 pt-0.5">
                              {Object.entries(impactPreview.planned_targets.metrics).map(([ck, plan]) => (
                                <span key={ck} className="rounded border bg-panel px-2 py-0.5 mono text-[10px] text-dim">
                                  {plan.target_key} ({plan.action === 'create_isolated' ? '独立隔离新建' : plan.action === 'update_own' ? '更新本空间' : plan.action === 'update_shared' ? '显式共享升级' : '新建'})
                                </span>
                              ))}
                            </div>
                          )}
                        {!target && !impactPreview.can_publish &&
                          impactPreview.can_publish_primary_without_factors &&
                          (impactPreview.suggested_candidate_keys_without_failed_factors?.length ?? 0) > 0 && (
                            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--warn)]/45 bg-panel px-3 py-2 text-2xs">
                              <span className="text-fg">
                                主指标核验已通过，仅部分构成因子关系未通过或待修正；您可以先单独发布主指标并立即开启监控。
                              </span>
                              <button
                                type="button"
                                className="btn btn-xs btn-primary shrink-0"
                                onClick={() => {
                                  const nextKeys = impactPreview.suggested_candidate_keys_without_failed_factors ?? []
                                  setSelectedPublishKeys(nextKeys)
                                  setImpactPreview(null)
                                  toast.info('已切换为仅勾选可发布主指标与通过项，请再次点击预览或确认发布')
                                }}
                              >
                                仅勾选主指标（跳过受限/失败因子）
                              </button>
                            </div>
                          )}
                        {impactPreview.affected_watches.length > 0 && (
                          <div className="space-y-1 pt-1">
                            <div className="font-medium text-fg">受影响监控任务清单：</div>
                            {impactPreview.affected_watches.map((w) => (
                              <label key={w.watch_id} className="flex items-center gap-2 text-dim">
                                {watchMigrationMode === 'migrate_selected' && (
                                  <input
                                    type="checkbox"
                                    checked={selectedMigrateWatchIds.includes(w.watch_id)}
                                    onChange={(e) =>
                                      setSelectedMigrateWatchIds((prev) =>
                                        e.target.checked
                                          ? [...prev, w.watch_id]
                                          : prev.filter((id) => id !== w.watch_id),
                                      )
                                    }
                                  />
                                )}
                                <span className="font-medium text-fg">{w.name}</span>
                                <span>({w.state}) — {w.protection_note}</span>
                              </label>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </section>

                  {/* Generate Per-Object Watch Draft Directly */}
                  {publishedOrVerifiedMetric && (
                    <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4 text-xs">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <h2 className="text-sm font-semibold text-fg">
                            从已核验业务模型一键生成监控草稿（静默观察）
                          </h2>
                          <p className="text-2xs text-dim">
                            直接按「单对象 / 逐对象独立跟踪 / 汇总+逐对象」创建持续监控草稿，不自动开启生产调度或外部通知，方便先执行历史回放检验。
                            {detail.onboarding_state?.business_settings && (
                              <span className="ml-1.5 text-accent">
                                （自动继承本空间配置：{detail.onboarding_state.business_settings.timezone} ·{' '}
                                {detail.onboarding_state.domain_options?.calendars[detail.onboarding_state.business_settings.calendar_ref] ?? detail.onboarding_state.business_settings.calendar_ref} · 切日{' '}
                                {String(detail.onboarding_state.business_settings.business_day_cutoff_hour ?? 0).padStart(2, '0')}:00）
                              </span>
                            )}
                          </p>
                        </div>
                        <div className="flex flex-wrap items-center gap-2">
                          {publishedOrVerifiedMetric.target_ref && (
                            <Link
                              to={`/monitoring/attribution?metric=${encodeURIComponent(publishedOrVerifiedMetric.target_ref)}`}
                              className="btn btn-sm"
                            >
                              发起指标检查与归因单 →
                            </Link>
                          )}
                          {createdWatchId && (
                            <Link
                              to={`/monitoring/watches/${createdWatchId}/replay`}
                              className="btn btn-sm btn-primary"
                            >
                              前往历史回放验证 →
                            </Link>
                          )}
                        </div>
                      </div>

                      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                        <div>
                          <label className="mb-1 block text-2xs text-dim" htmlFor="watch-metric">选择业务指标</label>
                          <select
                            className="field"
                            id="watch-metric"
                            value={publishedOrVerifiedMetric.candidate_key}
                            onChange={(e) => setWatchCandKey(e.target.value)}
                          >
                            {metricCandidates.map((m) => (
                              <option key={m.candidate_key} value={m.candidate_key}>
                                {m.label}{m.target_ref ? ` (${m.target_ref})` : ''}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div>
                          <label className="mb-1 block text-2xs text-dim">监控任务名称</label>
                          <input
                            className="field"
                            value={watchName}
                            onChange={(e) => setWatchName(e.target.value)}
                          />
                        </div>
                      </div>

                      <ModelingWatchRule value={watchRule} onChange={setWatchRule}
                        unit={watchUnit} label={comparison.label} grain={watchGrain} />

                      <BusinessScopePicker
                        key={publishedOrVerifiedMetric.candidate_key}
                        metricKey={publishedOrVerifiedMetric.target_ref}
                        scope={watchScope}
                        explicitAllScope={watchExplicitAll}
                        monitoringTarget={watchTarget}
                        showTargetMode={true}
                        allowAdvancedJson={detail.can_view_technical}
                        onChange={({ scope, explicitAllScope, monitoringTarget, scopeError }) => {
                          setWatchScope(scope)
                          setWatchExplicitAll(explicitAllScope)
                          setWatchTarget(monitoringTarget)
                          setWatchScopeError(scopeError)
                        }}
                      />

                      <div className="flex items-center justify-end gap-2">
                        {watchBlock && <span className="text-2xs text-dim">{watchBlock}</span>}
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={busy === 'watch-draft' || Boolean(watchBlock)}
                          onClick={() => void handleCreateWatchDraft()}
                        >
                          <GitBranch size={13} />
                          {busy === 'watch-draft' ? '正在生成监控草稿…' : '生成静默观察监控草稿'}
                        </button>
                      </div>
                    </section>
                  )}
                </div>
              )}

              {/* ============================================================= */}
              {/* TAB 5: Continuous Daily Maintenance (v2 Diff, Drift, Rollback) */}
              {/* ============================================================= */}
              {activeTab === 'maintenance' && (
                <div className="flex flex-col gap-5">
                  <DocumentChangeImpactBanner
                    impact={lastDocImpact ?? detail.onboarding_state?.last_document_change_impact}
                  />
                  {/* A. V2 Revised Spec Incremental Import */}
                  <section className="rounded-xl border bg-panel p-5 flex flex-col gap-4 text-xs">
                    <div>
                      <h2 className="text-sm font-semibold text-fg">
                        新版规范文档增量导入（三路 B / L / R 差异对比）
                      </h2>
                      <p className="text-2xs text-dim">
                        比较原版（B）、本地已确认的规则（L）和新版文档（R）。系统保留本地已确认的规则，当前监控继续使用已发布版本。
                      </p>
                    </div>

                    <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                      <div>
                        <label className="mb-1 block text-2xs text-dim">新版文档名称</label>
                        <input
                          className="field"
                          value={v2Title}
                          onChange={(e) => setV2Title(e.target.value)}
                          placeholder="如：指标统计规范 v2（修订版）"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-2xs text-dim">版本标签</label>
                        <input
                          className="field mono"
                          value={v2Version}
                          onChange={(e) => setV2Version(e.target.value)}
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-2xs text-dim" htmlFor="revision-metric">对比目标指标</label>
                        <select
                          className="field"
                          id="revision-metric"
                          value={v2CandKey}
                          onChange={(e) => setV2CandKey(e.target.value)}
                        >
                          {metricCandidates.map((m) => (
                            <option key={m.candidate_key} value={m.candidate_key}>
                              {m.label}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>

                    <textarea
                      className="field min-h-[84px] text-xs"
                      value={v2Text}
                      onChange={(e) => setV2Text(e.target.value)}
                      placeholder={guidance?.revision_example || '粘贴新版业务规范，说明涉及的指标、修改内容及适用范围。'}
                    />

                    <div className="flex justify-end">
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        disabled={busy === 'v2-diff' || !v2Title.trim() || !v2Text.trim()}
                        onClick={() => void handleReimportV2()}
                      >
                        <GitCompare size={13} />
                        {busy === 'v2-diff' ? '对比分析中…' : '导入新版并执行三路差异分析'}
                      </button>
                    </div>

                    {v2Diff && (
                      <div className="space-y-3 rounded-xl border bg-elev/30 p-4">
                        <div className="rounded-lg border border-[var(--ok)]/40 bg-panel px-3 py-2 text-2xs text-[var(--ok)]">
                          {v2Diff.live_unchanged_notice}
                        </div>

                        {v2Diff.diff_items.map((item) => (
                          <div key={item.candidate_key} className="rounded-lg border bg-panel p-3 space-y-2">
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="font-semibold text-fg">
                                {item.label}（本地保护冲突 {item.conflict_count} 项 · 可更新 {item.update_count} 项）
                              </span>
                              <button
                                type="button"
                                className="btn btn-xs btn-primary"
                                disabled={busy === `v2-apply-${item.candidate_key}`}
                                onClick={() => void handleApplyV2Item(item.candidate_key, item.fields)}
                              >
                                应用勾选差异到候选草稿
                              </button>
                            </div>
                            <div className="overflow-x-auto">
                              <table className="w-full text-left text-2xs">
                                <thead>
                                  <tr className="border-b text-faint">
                                    <th className="py-1 pr-2">采纳新版</th>
                                    <th className="py-1 pr-3">业务项</th>
                                    <th className="py-1 pr-3">差异状态</th>
                                    <th className="py-1 pr-3">原基线 (B)</th>
                                    <th className="py-1 pr-3">客户本地确认 (L)</th>
                                    <th className="py-1">新版建议 (R)</th>
                                  </tr>
                                </thead>
                                <tbody className="divide-y">
                                  {item.fields
                                    .filter((f) => f.state !== 'unchanged')
                                    .map((f) => {
                                      const k = `${item.candidate_key}::${f.field}`
                                      return (
                                        <tr key={f.field}>
                                          <td className="py-2 pr-2">
                                            <input
                                              type="checkbox"
                                              checked={Boolean(v2AcceptMap[k])}
                                              onChange={(e) =>
                                                setV2AcceptMap((prev) => ({ ...prev, [k]: e.target.checked }))
                                              }
                                            />
                                          </td>
                                          <td className="py-2 pr-3 font-medium text-fg">{f.label}</td>
                                          <td className="py-2 pr-3 whitespace-nowrap">
                                            <span
                                              className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                                              style={{
                                                background: f.is_local_override_protected
                                                  ? 'color-mix(in srgb, var(--err) 14%, transparent)'
                                                  : 'color-mix(in srgb, var(--accent) 14%, transparent)',
                                                color: f.is_local_override_protected ? 'var(--err)' : 'var(--accent)',
                                              }}
                                            >
                                              {f.is_local_override_protected ? '本地覆盖受保护（冲突）' : f.state}
                                            </span>
                                          </td>
                                          <td className="py-2 pr-3 text-dim">{String(f.baseline_b ?? '—')}</td>
                                          <td className="py-2 pr-3 font-medium text-fg">{String(f.local_l ?? '—')}</td>
                                          <td className="py-2 text-accent">{String(f.revised_r ?? '—')}</td>
                                        </tr>
                                      )
                                    })}
                                </tbody>
                              </table>
                            </div>
                          </div>
                        ))}

                        <div className="text-2xs text-dim">
                          受影响视图与监控：
                          {v2Diff.impact_analysis.affected_watches.length > 0
                            ? v2Diff.impact_analysis.affected_watches
                                .map((w) => `${w.name}（继续按原口径运行）`)
                                .join('、')
                            : '当前无运行中监控受影响'}
                        </div>
                      </div>
                    )}
                  </section>

                  {!target && <>
                  <section className="rounded-xl border bg-panel p-5 flex flex-col gap-3 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <h2 className="text-sm font-semibold text-fg">
                          新增业务对象与未知事件编码持续发现
                        </h2>
                        <p className="text-2xs text-dim">
                          自动识别新增业务对象和日志中首次出现的事件编码。已明确驳回的编码不会再次提示。
                        </p>
                      </div>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={busy === 'scan'}
                        onClick={() => void handleScanMaintenance()}
                      >
                        <RefreshCw size={13} />
                        {busy === 'scan' ? '扫描最新数据…' : '立即扫描数据变化'}
                      </button>
                    </div>

                    {scanResult && (
                      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                        <div className="rounded-lg border bg-elev/35 p-3">
                          <div className="font-semibold text-fg">
                            发现新增业务对象 ({scanResult.new_objects.length})
                          </div>
                          {scanResult.new_objects.length === 0 ? (
                            <p className="mt-1 text-2xs text-dim">未检测到未登记的新业务对象。</p>
                          ) : (
                            <ul className="mt-1.5 space-y-1 text-2xs text-dim">
                              {scanResult.new_objects.map((o) => (
                                <li key={o.candidate_key}>
                                  • {o.entity_label}：<b className="mono text-fg">{o.code}</b>（已自动进入「待我确认」）
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>
                        <div className="rounded-lg border bg-elev/35 p-3">
                          <div className="font-semibold text-fg">
                            发现新增未知事件编码 ({scanResult.unknown_codes.length})
                          </div>
                          {scanResult.unknown_codes.length === 0 ? (
                            <p className="mt-1 text-2xs text-dim">未检测到未分类的新事件编码。</p>
                          ) : (
                            <ul className="mt-1.5 space-y-1 text-2xs text-dim">
                              {scanResult.unknown_codes.map((c) => (
                                <li key={c.candidate_key}>
                                  • <b className="mono text-fg">{c.code}</b>（近期 {c.count} 次，建议归类：{c.suggested_category}）
                                </li>
                              ))}
                            </ul>
                          )}
                        </div>
                      </div>
                    )}
                  </section>

                  {/* C. Publish Snapshots & Safe Rollback */}
                  <section className="rounded-xl border bg-panel p-5 flex flex-col gap-3 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h2 className="flex items-center gap-1.5 text-sm font-semibold text-fg">
                        <History size={15} className="text-accent" />
                        发布版本快照与一键安全回退 ({detail.snapshots.length})
                      </h2>
                      <input
                        className="field w-72 h-8 text-xs"
                        value={rollbackReason}
                        onChange={(e) => setRollbackReason(e.target.value)}
                        placeholder="填写回退原因（可选，记入审计快照）"
                      />
                    </div>
                    {detail.snapshots.length === 0 ? (
                      <p className="text-2xs text-dim">尚未执行过正式发布；完成首次发布后将在此生成可一键回退的版本快照。</p>
                    ) : (
                      <div className="space-y-2">
                        {detail.snapshots.map((snap) => (
                          <div
                            key={snap.id}
                            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-elev/35 px-3 py-2.5"
                          >
                            <div className="space-y-0.5">
                              <div className="flex items-center gap-2 font-medium text-fg">
                                <span className="mono rounded bg-panel px-1.5 py-0.5 text-[11px]">
                                  v{snap.snapshot_version}
                                </span>
                                <span>{snap.action === 'rollback' ? '版本回退快照' : '原子发布快照'}</span>
                                <span
                                  className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                                  style={{
                                    color:
                                      snap.status === 'committed'
                                        ? 'var(--ok)'
                                        : snap.status === 'migration_incomplete'
                                          ? 'var(--err)'
                                          : 'var(--warn)',
                                    background: 'var(--bg-panel)',
                                  }}
                                >
                                  {snap.status === 'migration_incomplete' ? '迁移未完成（待恢复）' : snap.status}
                                </span>
                                <span className="text-2xs text-dim">
                                  · {snap.actor} · {formatDateTime(snap.created_at)}
                                </span>
                              </div>
                              {snap.reason && <p className="text-2xs text-dim">{snap.reason}</p>}
                              {snap.applied_summary &&
                                typeof snap.applied_summary === 'object' &&
                                Boolean(snap.applied_summary.versioned_metrics_map) &&
                                Object.keys(snap.applied_summary.versioned_metrics_map as Record<string, string>).length > 0 && (
                                  <p className="text-[11px] text-accent">
                                    版本并行共存：
                                    {Object.entries(snap.applied_summary.versioned_metrics_map as Record<string, string>)
                                      .map(([oldK, newK]) => `${oldK} (保留旧版) → ${newK} (新版并行)`)
                                      .join('；')}
                                  </p>
                                )}
                            </div>
                            {detail.can_publish && snap.action === 'publish' && (
                              <button
                                type="button"
                                className="btn btn-xs"
                                disabled={busy === `rollback-${snap.snapshot_version}`}
                                onClick={() => void handleRollback(snap.snapshot_version)}
                              >
                                <RotateCcw size={12} />
                                回退至 v{snap.snapshot_version} 前状态
                              </button>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </section>
                  </>}
                </div>
              )}
            </>
          )}
        </div>
      </main>
    </div>
  )
}
