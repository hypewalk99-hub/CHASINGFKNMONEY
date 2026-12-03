import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Bell,
  BellOff,
  BrainCircuit,
  Building2,
  CheckCircle2,
  Clock,
  Code2,
  ExternalLink,
  Eye,
  Flame,
  Gauge,
  GitPullRequest,
  Lightbulb,
  List,
  Lock,
  Map as MapIcon,
  MessagesSquare,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Send,
  ShieldAlert,
  ShieldBan,
  ShieldCheck,
  Sparkles,
  Unlock,
  Users,
  Volume2,
  VolumeX,
  Wrench,
  X,
} from 'lucide-react'
import {
  apiClient,
  subscribeOfficeStream,
  type Approval,
  type CapabilityRunResult,
  type OfficeActiveTicket,
  type OfficeCadenceMode,
  type OfficeControlResponse,
  type OfficeDesk,
  type OfficeDeskStatus,
  type OfficeFocusMode,
  type OfficeHallResponse,
  type OfficeHandoff,
  type OfficeIdea,
  type OfficeMetrics,
  type OfficeRelayStatus,
  type OfficeRoom,
  type OfficeRoomMode,
  type OfficeWorkProduct,
  type PromotedCapability,
  type SecurityPosture,
  type ServiceStatus,
  type Task,
} from '../api/client'
import { ApprovalCard } from '../components/ApprovalCard'
import { AgentInspector } from '../office/AgentInspector'
import { CHARACTER_PRESETS, OFFICE_PIPELINE_DESKS } from '../office/factoryBridge'
import {
  buildRealDeliveries,
  CEO_CARD_KINDS,
  detectFalseLoop,
  formatRelativeSeconds,
  friendlyAgentName,
  humanizeDeskStatus,
  humanizeIdeaCategory,
  humanizeStage,
  humanizeSummary,
  isNoGainRejection,
  stripTechnicalIds,
} from '../office/humanize'
import { OfficeCanvas2D } from '../office/OfficeCanvas2D'
import type { DaylightMode } from '../office/world'

const DESK_PIPELINE_ORDER = [
  'estudioso',
  'triagem',
  'pesquisador',
  'coder',
  'evolution',
  'revisor',
]

const STANDBY_MISSION_HINT: Record<string, string> = {
  estudioso: 'Radar de novidades e oportunidades para sugerir melhorias ao time.',
  triagem: 'Organizar encomendas, filtrar duplicatas e priorizar a fila.',
  pesquisador: 'Aprofundar achados com fontes e provas antes do código.',
  coder: 'Implementar ferramentas e pedidos aprovados com testes em sandbox.',
  evolution: 'Otimizar habilidades abaixo de 97% em laboratório isolado.',
  revisor: 'Auditar segurança, código e entregas antes da sua aprovação.',
}

function liveCardBadge(status: OfficeDeskStatus, hasPendingApproval: boolean) {
  if (hasPendingApproval || status === 'aguardando_aprovacao') {
    return {
      label: 'Esperando seu OK',
      cls: 'bg-purple-500/15 text-purple-300 border-purple-500/40',
      pulse: false,
    }
  }
  if (status === 'trabalhando') {
    return {
      label: 'Trabalhando agora',
      cls: 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/50',
      pulse: true,
    }
  }
  if (status === 'aguardando_revisao' || status === 'devolvido') {
    return {
      label: 'Em revisão',
      cls: 'bg-sky-500/15 text-sky-300 border-sky-500/40',
      pulse: false,
    }
  }
  return {
    label: 'Pronto para próxima',
    cls: 'bg-slate-500/15 text-slate-300 border-slate-500/40',
    pulse: false,
  }
}

function officeStatusBadge(status: OfficeDeskStatus) {
  const styles: Record<OfficeDeskStatus, string> = {
    trabalhando: 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/50',
    aguardando_revisao: 'bg-sky-500/15 text-sky-300 border-sky-500/40',
    devolvido: 'bg-amber-500/15 text-amber-300 border-amber-500/50',
    aguardando_aprovacao: 'bg-purple-500/15 text-purple-300 border-purple-500/40',
    livre: 'bg-slate-500/15 text-slate-300 border-slate-500/40',
  }
  const cls = styles[status] ?? styles.livre
  return (
    <span className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-medium rounded-full border ${cls}`}>
      {status === 'trabalhando' && (
        <span className="w-1.5 h-1.5 rounded-full bg-[#00FFA7] animate-pulse" />
      )}
      {humanizeDeskStatus(status)}
    </span>
  )
}

function formatTime(iso: string | null): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleTimeString('pt-BR', { hour12: false })
}

function formatWaitDuration(ms: number | undefined): string {
  if (!ms || ms < 1000) return '0 min'
  if (ms < 60_000) return `${Math.floor(ms / 1000)} s`
  const min = Math.floor(ms / 60_000)
  if (min < 60) return `${min} min`
  const hr = Math.floor(min / 60)
  const rem = min % 60
  return rem > 0 ? `${hr}h ${rem}m` : `${hr}h`
}

const LAST_VISIT_KEY = 'habblaud.office.lastVisitAt'
const DELIVERIES_SEEN_KEY = 'habblaud.office.deliveriesSeenAt'
const SNOOZED_IDEAS_KEY = 'habblaud.office.snoozedIdeas'
const SNOOZED_APPROVALS_KEY = 'habblaud.office.snoozedApprovals'
const SNOOZE_TTL_MS = 4 * 60 * 60 * 1000

function readSnoozedMap(storageKey: string): Record<string, number> {
  try {
    const raw = window.localStorage.getItem(storageKey)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as Record<string, unknown>
    const now = Date.now()
    const active: Record<string, number> = {}
    for (const [k, v] of Object.entries(parsed)) {
      if (typeof v === 'number' && Number.isFinite(v) && v > now) {
        active[k] = v
      }
    }
    return active
  } catch {
    return {}
  }
}

function addSnoozedItem(storageKey: string, itemKey: string): Record<string, number> {
  const next = { ...readSnoozedMap(storageKey), [itemKey]: Date.now() + SNOOZE_TTL_MS }
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(next))
  } catch {
    // ignore storage quota errors
  }
  return next
}

function clearSnoozedMap(storageKey: string): Record<string, number> {
  try {
    window.localStorage.removeItem(storageKey)
  } catch {
    // ignore
  }
  return {}
}
const AWAY_MIN_MS = 10 * 60 * 1000

function readStoredTs(key: string): number {
  try {
    return Number(localStorage.getItem(key)) || 0
  } catch {
    return 0
  }
}

function writeStoredTs(key: string, ts: number): void {
  try {
    localStorage.setItem(key, String(ts))
  } catch {
    // ignora restrição de storage
  }
}

function isSameLocalDay(iso: string | null | undefined, now: Date): boolean {
  if (!iso) return false
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return false
  return (
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  )
}

const FOCUS_OPTIONS: Array<{ value: OfficeFocusMode; label: string; hint: string }> = [
  { value: 'balanced', label: 'Equilibrado', hint: 'Encomendas + evolução + ferramentas' },
  { value: 'evolution', label: 'Auto-Evolução', hint: 'Prioriza melhorar habilidades' },
  { value: 'tools', label: 'Ferramentas Internas', hint: 'Prioriza utilitários e especialistas' },
  { value: 'manual_only', label: 'Só Minhas Encomendas', hint: 'Executa apenas pedidos seus' },
]

const CADENCE_OPTIONS: Array<{ value: OfficeCadenceMode; label: string; seconds: string }> = [
  { value: 'economico', label: 'Econômico', seconds: '60s' },
  { value: 'normal', label: 'Normal', seconds: '30s' },
  { value: 'turbo', label: 'Turbo', seconds: '10s' },
]

const CAPABILITY_KIND_LABEL: Record<string, string> = {
  tool: 'Tool 0-LLM',
  skill: 'Skill',
  agent: 'Especialista',
  evolution: 'Evolução',
}

function powerBadgeStyle(status: string): string {
  switch (status) {
    case 'A todo vapor':
      return 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/50'
    case 'Ritmo normal':
      return 'bg-sky-500/15 text-sky-300 border-sky-500/40'
    case 'Devagar':
      return 'bg-amber-500/15 text-amber-300 border-amber-500/40'
    case 'Pausada':
      return 'bg-amber-500/15 text-amber-300 border-amber-500/40'
    default:
      return 'bg-slate-500/15 text-slate-300 border-slate-500/40'
  }
}

const TASK_STATUS_LABEL: Record<Task['status'], { label: string; cls: string }> = {
  todo: { label: 'Na fila', cls: 'bg-slate-500/15 text-slate-300 border-slate-500/40' },
  in_progress: { label: 'Em execução', cls: 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/40' },
  blocked: { label: 'Bloqueada', cls: 'bg-red-500/15 text-red-300 border-red-500/40' },
  done: { label: 'Concluída', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40' },
}

export function OfficePage() {
  const [searchParams, setSearchParams] = useSearchParams()
  const [desks, setDesks] = useState<OfficeDesk[]>([])
  const [handoffs, setHandoffs] = useState<OfficeHandoff[]>([])
  const [activeTicket, setActiveTicket] = useState<OfficeActiveTicket | null>(null)
  const [activeTickets, setActiveTickets] = useState<OfficeActiveTicket[]>([])
  const [relay, setRelay] = useState<OfficeRelayStatus | null>(null)
  const [metrics, setMetrics] = useState<OfficeMetrics | null>(null)
  const [allApprovals, setAllApprovals] = useState<Approval[]>([])
  const [control, setControl] = useState<OfficeControlResponse | null>(null)
  const [recentTasks, setRecentTasks] = useState<Task[]>([])
  const [capabilities, setCapabilities] = useState<PromotedCapability[]>([])
  const [rooms, setRooms] = useState<OfficeRoom[]>([])
  const [ideas, setIdeas] = useState<OfficeIdea[]>([])
  const [workProducts, setWorkProducts] = useState<OfficeWorkProduct[]>([])
  const [hallData, setHallData] = useState<OfficeHallResponse | null>(null)
  const [hallOpen, setHallOpen] = useState(true)
  const [ideaBusyId, setIdeaBusyId] = useState<number | null>(null)
  const [snoozedIdeas, setSnoozedIdeas] = useState<Record<string, number>>(() => readSnoozedMap(SNOOZED_IDEAS_KEY))
  const [snoozedApprovals, setSnoozedApprovals] = useState<Record<string, number>>(() =>
    readSnoozedMap(SNOOZED_APPROVALS_KEY),
  )
  const [securityPosture, setSecurityPosture] = useState<SecurityPosture | null>(null)
  const [roomBusyId, setRoomBusyId] = useState<string | null>(null)
  const [capBusyId, setCapBusyId] = useState<number | null>(null)
  const [capReport, setCapReport] = useState<CapabilityRunResult | null>(null)
  const [orderText, setOrderText] = useState('')
  const [controlBusy, setControlBusy] = useState(false)
  const [orderBusy, setOrderBusy] = useState(false)
  const [showApprovalsQueue, setShowApprovalsQueue] = useState(() => searchParams.get('approvals') === 'open')
  const [litellmStatus, setLitellmStatus] = useState<ServiceStatus>('offline')
  const [streamConnected, setStreamConnected] = useState(false)
  const [loading, setLoading] = useState(true)
  const [triggerBusy, setTriggerBusy] = useState(false)
  const [feedback, setFeedback] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [nowMs, setNowMs] = useState(() => Date.now())

  const navigate = useNavigate()
  const [viewMode, setViewMode] = useState<'2d' | 'classic'>('2d')
  const [selectedAgent, setSelectedAgent] = useState<string | null>(null)
  const [inspectorTab, setInspectorTab] = useState<'activity' | 'brain'>('activity')
  const [soundEnabled, setSoundEnabled] = useState(false)
  const [notificationsEnabled, setNotificationsEnabled] = useState(false)
  const [daylightMode, setDaylightMode] = useState<DaylightMode>('auto')
  const [showTechnicalDetails, setShowTechnicalDetails] = useState(false)
  const [awaySinceMs, setAwaySinceMs] = useState<number | null>(() => {
    const prev = readStoredTs(LAST_VISIT_KEY)
    const now = Date.now()
    if (prev > 0 && now - prev > AWAY_MIN_MS) return prev
    writeStoredTs(LAST_VISIT_KEY, now)
    return null
  })
  const [deliveriesSeenAt, setDeliveriesSeenAt] = useState<number>(() => {
    const seen = readStoredTs(DELIVERIES_SEEN_KEY)
    if (seen > 0) return seen
    const prevVisit = readStoredTs(LAST_VISIT_KEY)
    return prevVisit > 0 ? prevVisit : Date.now()
  })

  useEffect(() => {
    const markDeparture = () => {
      if (awaySinceMs === null) writeStoredTs(LAST_VISIT_KEY, Date.now())
    }
    window.addEventListener('beforeunload', markDeparture)
    return () => window.removeEventListener('beforeunload', markDeparture)
  }, [awaySinceMs])

  const refreshApprovalsAndHealth = useCallback(async () => {
    try {
      const [approvalsRes, overviewRes, controlRes, tasksRes, capsRes, roomsRes, ideasRes, wpRes, hallRes] = await Promise.all([
        apiClient.getApprovals('all'),
        apiClient.getOverview(),
        apiClient.getOfficeControl(),
        apiClient.getTasks(),
        apiClient.getCapabilities(),
        apiClient.getOfficeRooms(),
        apiClient.getOfficeIdeas('pending'),
        apiClient.getWorkProducts(12).catch(() => ({ workProducts: [] })),
        apiClient.getOfficeHall(undefined, 30).catch(() => null),
      ])
      setAllApprovals(approvalsRes.approvals)
      setLitellmStatus(overviewRes.services.litellm.status)
      setControl(controlRes)
      setRecentTasks(tasksRes.tasks.slice(0, 4))
      setCapabilities(capsRes.capabilities)
      setRooms(roomsRes.rooms)
      setSecurityPosture(roomsRes.securityPosture)
      setIdeas(ideasRes.ideas)
      setWorkProducts(wpRes.workProducts ?? [])
      if (hallRes) setHallData(hallRes)
    } catch {
      // mantém estado atual em falha pontual de polling
    }
  }, [])

  const refreshAll = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [activeRes, approvalsRes, overviewRes, controlRes, tasksRes, capsRes, roomsRes, ideasRes, wpRes, hallRes] = await Promise.all([
        apiClient.getActiveAgents(),
        apiClient.getApprovals('all'),
        apiClient.getOverview(),
        apiClient.getOfficeControl(),
        apiClient.getTasks(),
        apiClient.getCapabilities(),
        apiClient.getOfficeRooms(),
        apiClient.getOfficeIdeas('pending'),
        apiClient.getWorkProducts(12).catch(() => ({ workProducts: [] })),
        apiClient.getOfficeHall(undefined, 30).catch(() => null),
      ])
      setDesks(activeRes.desks ?? [])
      setHandoffs(activeRes.handoffs ?? [])
      setActiveTicket(activeRes.activeTicket ?? null)
      setActiveTickets(activeRes.activeTickets ?? (activeRes.activeTicket ? [activeRes.activeTicket] : []))
      setRelay(activeRes.relay ?? null)
      setMetrics(activeRes.metrics ?? null)
      setAllApprovals(approvalsRes.approvals)
      setLitellmStatus(overviewRes.services.litellm.status)
      setControl(controlRes)
      setRecentTasks(tasksRes.tasks.slice(0, 4))
      setCapabilities(capsRes.capabilities)
      setRooms(roomsRes.rooms)
      setSecurityPosture(roomsRes.securityPosture)
      setIdeas(ideasRes.ideas)
      setWorkProducts(wpRes.workProducts ?? [])
      if (hallRes) setHallData(hallRes)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao carregar estado do Escritório.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void refreshAll()
    const unsubscribe = subscribeOfficeStream(
      (snapshot) => {
        if (snapshot.desks) setDesks(snapshot.desks)
        if (snapshot.handoffs) setHandoffs(snapshot.handoffs)
        if ('activeTicket' in snapshot) setActiveTicket(snapshot.activeTicket ?? null)
        if (snapshot.activeTickets) {
          setActiveTickets(snapshot.activeTickets)
        } else if ('activeTicket' in snapshot) {
          setActiveTickets(snapshot.activeTicket ? [snapshot.activeTicket] : [])
        }
        if (snapshot.relay) setRelay(snapshot.relay)
        if (snapshot.metrics) setMetrics(snapshot.metrics)
        setLoading(false)
        void refreshApprovalsAndHealth()
      },
      (connected) => {
        setStreamConnected(connected)
      },
    )
    const fallbackTimer = window.setInterval(() => {
      void refreshAll()
    }, 8000)
    const clockTimer = window.setInterval(() => {
      setNowMs(Date.now())
    }, 1000)
    return () => {
      unsubscribe()
      window.clearInterval(fallbackTimer)
      window.clearInterval(clockTimer)
    }
  }, [refreshAll, refreshApprovalsAndHealth])

  const triggerCycle = async () => {
    setTriggerBusy(true)
    setError(null)
    setFeedback(null)
    try {
      const res = await apiClient.triggerOfficeCycle(true)
      setFeedback(
        res.status === 'paused'
          ? 'A fábrica está pausada. Clique em "Retomar Fábrica" para iniciar rodadas.'
          : res.triggered
            ? 'Nova rodada da equipe iniciada em segundo plano.'
            : 'A equipe já está trabalhando em uma tarefa neste momento.',
      )
      window.setTimeout(() => void refreshAll(), 600)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Não foi possível iniciar uma rodada.')
    } finally {
      setTriggerBusy(false)
    }
  }

  const togglePause = async () => {
    if (controlBusy) return
    const nextPaused = !(control?.paused ?? false)
    setControlBusy(true)
    setError(null)
    setFeedback(null)
    try {
      const updated = await apiClient.updateOfficeControl({
        paused: nextPaused,
        pauseReason: nextPaused ? 'Pausada manualmente pelo CEO no Escritório.' : '',
      })
      setControl(updated)
      setFeedback(
        nextPaused
          ? 'Fábrica pausada. Nenhuma nova rodada automática será iniciada até você retomar.'
          : 'Fábrica retomada! A equipe voltou a operar normalmente.',
      )
      void refreshApprovalsAndHealth()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao alternar pausa da fábrica.')
    } finally {
      setControlBusy(false)
    }
  }

  const toggleRoomMode = async (room: OfficeRoom, nextMode: OfficeRoomMode) => {
    if (roomBusyId) return
    setRoomBusyId(room.id)
    setError(null)
    setFeedback(null)
    try {
      const res = await apiClient.setOfficeRoomMode(room.id, nextMode)
      setRooms(res.rooms)
      setSecurityPosture(res.securityPosture)
      setFeedback(
        `Sala ${res.room.name} atualizada para ${
          nextMode === 'self_build' ? 'Operação Liberada' : nextMode === 'observacao' ? 'Observação (Somente Leitura)' : 'Pausada'
        }.`,
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao atualizar modo da sala.')
    } finally {
      setRoomBusyId(null)
    }
  }

  const changeFocusMode = async (focusMode: OfficeFocusMode) => {
    if (controlBusy) return
    setControlBusy(true)
    setError(null)
    setFeedback(null)
    try {
      const updated = await apiClient.updateOfficeControl({ focusMode })
      setControl(updated)
      const opt = FOCUS_OPTIONS.find((o) => o.value === focusMode)
      setFeedback(`Foco da equipe atualizado para "${opt?.label ?? focusMode}".`)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao atualizar foco da equipe.')
    } finally {
      setControlBusy(false)
    }
  }

  const changeCadenceMode = async (cadenceMode: OfficeCadenceMode) => {
    if (controlBusy) return
    setControlBusy(true)
    setError(null)
    setFeedback(null)
    try {
      const updated = await apiClient.updateOfficeControl({ cadenceMode })
      setControl(updated)
      const opt = CADENCE_OPTIONS.find((o) => o.value === cadenceMode)
      setFeedback(`Marcha ajustada para ${opt?.label ?? cadenceMode} (${opt?.seconds ?? '30s'} entre rodadas).`)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao ajustar marcha da fábrica.')
    } finally {
      setControlBusy(false)
    }
  }

  const changeParallelTickets = async (maxParallelTickets: 1 | 2 | 3) => {
    if (controlBusy) return
    setControlBusy(true)
    setError(null)
    setFeedback(null)
    try {
      const updated = await apiClient.updateOfficeControl({ maxParallelTickets })
      setControl(updated)
      setFeedback(
        maxParallelTickets === 1
          ? 'Paralelismo ajustado para 1 tarefa por vez (modo seguro).'
          : `Paralelismo ajustado para até ${maxParallelTickets} tarefas simultâneas na equipe!`,
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao ajustar paralelismo da fábrica.')
    } finally {
      setControlBusy(false)
    }
  }

  const toggleLivingTeamMode = async () => {
    if (controlBusy) return
    const nextEnabled = !(control?.livingTeamMode ?? false)
    setControlBusy(true)
    setError(null)
    setFeedback(null)
    try {
      const updated = await apiClient.updateOfficeControl({ livingTeamMode: nextEnabled })
      setControl(updated)
      setFeedback(
        nextEnabled
          ? 'Modo Equipe Viva ativado! As 6 mesas agora operam em paralelo com freio automático de cota.'
          : 'Modo Equipe Viva desligado (apenas fila principal de encomendas e esteira).',
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao alternar Modo Equipe Viva.')
    } finally {
      setControlBusy(false)
    }
  }

  const handleApproveIdea = async (idea: OfficeIdea) => {
    if (ideaBusyId !== null) return
    setIdeaBusyId(idea.id)
    setError(null)
    try {
      await apiClient.approveOfficeIdea(idea.id)
      setFeedback(`Ideia "${idea.title}" aprovada e enviada como encomenda imediata!`)
      await refreshApprovalsAndHealth()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao aprovar ideia.')
    } finally {
      setIdeaBusyId(null)
    }
  }

  const handleDismissIdea = async (idea: OfficeIdea) => {
    if (ideaBusyId !== null) return
    setIdeaBusyId(idea.id)
    setError(null)
    try {
      await apiClient.dismissOfficeIdea(idea.id, 'Descartada pelo CEO no painel.')
      setFeedback(`Ideia "${idea.title}" descartada e registrada para evitar repetição.`)
      await refreshApprovalsAndHealth()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao descartar ideia.')
    } finally {
      setIdeaBusyId(null)
    }
  }

  const handleDeferIdea = (idea: OfficeIdea) => {
    setSnoozedIdeas(addSnoozedItem(SNOOZED_IDEAS_KEY, String(idea.id)))
    setFeedback(`Ideia "${idea.title}" guardada para você decidir depois.`)
  }

  const handleDeferApproval = (approvalId: string) => {
    setSnoozedApprovals(addSnoozedItem(SNOOZED_APPROVALS_KEY, approvalId))
    setFeedback('Entrega guardada para você decidir depois.')
  }

  const runPromotedCapability = async (cap: PromotedCapability) => {
    if (capBusyId !== null) return
    setCapBusyId(cap.id)
    setError(null)
    try {
      const result = await apiClient.runCapability(cap.id)
      setCapReport(result)
      setFeedback(`Ferramenta "${cap.name}" executada: ${result.summary}`)
    } catch (err) {
      setError(err instanceof Error ? err.message : `Falha ao executar "${cap.name}".`)
    } finally {
      setCapBusyId(null)
    }
  }

  const publishPromotedPr = async (cap: PromotedCapability) => {
    if (capBusyId !== null) return
    setCapBusyId(cap.id)
    setError(null)
    try {
      const res = await apiClient.publishCapabilityPr(cap.id)
      setFeedback(`PR publicado para ${res.branch}: ${res.prUrl}`)
      await refreshAll()
    } catch (err) {
      setError(err instanceof Error ? err.message : `Falha ao publicar PR para "${cap.name}".`)
    } finally {
      setCapBusyId(null)
    }
  }

  const submitOrder = async () => {
    const title = orderText.trim()
    if (!title || orderBusy) return
    setOrderBusy(true)
    setError(null)
    setFeedback(null)
    try {
      await apiClient.createTask({
        title: title.slice(0, 140),
        description: title,
        priority: 'high',
      })
      setOrderText('')
      if (!control?.paused && activeTicket === null) {
        await apiClient.triggerOfficeCycle(true)
        setFeedback('Encomenda registrada e enviada para a equipe iniciar agora!')
      } else if (control?.paused) {
        setFeedback('Encomenda salva na fila. Retome a fábrica quando quiser executá-la.')
      } else {
        setFeedback('Encomenda salva com prioridade alta na fila da equipe.')
      }
      window.setTimeout(() => void refreshAll(), 500)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Não foi possível enviar a encomenda.')
    } finally {
      setOrderBusy(false)
    }
  }

  const quarantineLoopTarget = async (targetLabel: string) => {
    setControlBusy(true)
    setError(null)
    try {
      await apiClient.quarantineTarget({
        targetKey: targetLabel,
        targetLabel,
        hours: 24,
        reason: 'Quarentena de 24h aplicada pelo CEO após alerta de loop sem avanço.',
      })
      setFeedback(`"${targetLabel}" colocado em quarentena por 24h.`)
      await refreshAll()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao colocar alvo em quarentena.')
    } finally {
      setControlBusy(false)
    }
  }

  const releaseTarget = async (targetKey: string) => {
    setControlBusy(true)
    setError(null)
    try {
      await apiClient.releaseQuarantine(targetKey)
      setFeedback(`Alvo "${targetKey}" liberado da quarentena.`)
      await refreshAll()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao liberar quarentena.')
    } finally {
      setControlBusy(false)
    }
  }

  const toggleNotifications = async () => {
    if (notificationsEnabled) {
      setNotificationsEnabled(false)
      return
    }
    if (typeof Notification === 'undefined') {
      setFeedback('Notificações do navegador não são suportadas neste ambiente.')
      return
    }
    if (Notification.permission === 'granted') {
      setNotificationsEnabled(true)
      return
    }
    if (Notification.permission === 'denied') {
      setFeedback('Permissão de notificações bloqueada no navegador.')
      return
    }
    try {
      const perm = await Notification.requestPermission()
      setNotificationsEnabled(perm === 'granted')
      if (perm !== 'granted') {
        setFeedback('Permissão de notificações não concedida.')
      }
    } catch {
      setNotificationsEnabled(false)
    }
  }

  const pendingApprovals = useMemo(
    () => allApprovals.filter((a) => a.status === 'pending'),
    [allApprovals],
  )

  useEffect(() => {
    if (searchParams.get('approvals') === 'open') {
      setShowApprovalsQueue(true)
    }
  }, [searchParams])

  const orderedDesks = useMemo(
    () =>
      [...desks].sort((a, b) => {
        const idxA = DESK_PIPELINE_ORDER.indexOf(a.agentName)
        const idxB = DESK_PIPELINE_ORDER.indexOf(b.agentName)
        return (idxA === -1 ? 999 : idxA) - (idxB === -1 ? 999 : idxB)
      }),
    [desks],
  )

  // Última atividade real (timestamp mais recente)
  const lastActivityMs = useMemo(() => {
    const candidates: number[] = []
    const pushIso = (iso: string | null | undefined) => {
      if (!iso) return
      const ms = Date.parse(iso)
      if (Number.isFinite(ms)) candidates.push(ms)
    }
    pushIso(handoffs[0]?.createdAt)
    pushIso(relay?.updatedAt)
    pushIso(activeTicket?.updatedAt)
    for (const d of desks) pushIso(d.updatedAt)
    return candidates.length > 0 ? Math.max(...candidates) : null
  }, [handoffs, relay, activeTicket, desks])

  // Placar real (Hoje / Total)
  const scoreboard = useMemo(() => {
    const now = new Date(nowMs)
    const approvedApprovals = allApprovals.filter((a) => a.status === 'approved')
    const rejectedApprovals = allApprovals.filter((a) => a.status === 'rejected')

    const seenCompletedTickets = new Set<string>()
    let extraCompletedTotal = 0
    let extraCompletedToday = 0

    const seenRejectedTickets = new Set<string>()
    let noGainTotal = rejectedApprovals.length
    let noGainToday = rejectedApprovals.filter((a) =>
      isSameLocalDay(a.decidedAt || a.createdAt, now),
    ).length

    for (const h of handoffs) {
      if (isNoGainRejection(h) && !seenRejectedTickets.has(h.ticketId)) {
        seenRejectedTickets.add(h.ticketId)
        noGainTotal += 1
        if (isSameLocalDay(h.createdAt, now)) noGainToday += 1
      } else if (
        h.toAgent === 'arquivo' &&
        !isNoGainRejection(h) &&
        h.stage !== 'erro_controlado' &&
        h.stage !== 'triagem_pular' &&
        !seenCompletedTickets.has(h.ticketId)
      ) {
        seenCompletedTickets.add(h.ticketId)
        extraCompletedTotal += 1
        if (isSameLocalDay(h.createdAt, now)) extraCompletedToday += 1
      }
    }

    const approvedTotal = approvedApprovals.length + extraCompletedTotal
    const approvedToday =
      approvedApprovals.filter((a) => isSameLocalDay(a.decidedAt || a.createdAt, now)).length +
      extraCompletedToday

    const waitingOk = Math.max(
      pendingApprovals.length,
      desks.filter((d) => d.status === 'aguardando_aprovacao').length,
    )

    return {
      approvedToday,
      approvedTotal,
      noGainToday,
      noGainTotal,
      waitingOk,
    }
  }, [allApprovals, handoffs, desks, pendingApprovals.length, nowMs])

  const loopWarning = useMemo(() => detectFalseLoop(handoffs), [handoffs])
  const realDeliveries = useMemo(
    () => buildRealDeliveries(allApprovals, handoffs, 6, workProducts),
    [allApprovals, handoffs, workProducts],
  )
  const unseenDeliveriesCount = useMemo(
    () => realDeliveries.filter((d) => Date.parse(d.atIso) > deliveriesSeenAt).length,
    [realDeliveries, deliveriesSeenAt],
  )
  const awayNewIdeasCount = useMemo(() => {
    if (awaySinceMs === null) return 0
    return ideas.filter((i) => Date.parse(i.createdAt) > awaySinceMs).length
  }, [ideas, awaySinceMs])
  const showAwayCard =
    awaySinceMs !== null &&
    (unseenDeliveriesCount > 0 || awayNewIdeasCount > 0 || pendingApprovals.length > 0)

  const acknowledgeAwayAndDeliveries = () => {
    const now = Date.now()
    writeStoredTs(LAST_VISIT_KEY, now)
    writeStoredTs(DELIVERIES_SEEN_KEY, now)
    setAwaySinceMs(null)
    setDeliveriesSeenAt(now)
  }

  const firstWaitingAgent =
    desks.find((d) => d.status === 'aguardando_aprovacao')?.agentName ??
    pendingApprovals[0]?.agentName ??
    null

  const selectedDesk = selectedAgent
    ? desks.find((d) => d.agentName === selectedAgent) ?? null
    : null

  const factoryOn = streamConnected && !error
  const litellmOn = litellmStatus === 'ok'
  const litellmDegraded = litellmStatus === 'degraded'
  const recentHandoffs = handoffs.slice(0, 5)
  const latestHandoff = handoffs[0] ?? null

  return (
    <div className="space-y-4">
      {/* Barra de Saúde em 1 segundo + Placar Real */}
      <section className="p-3.5 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          {/* Semáforo de saúde instantânea */}
          <div className="flex flex-wrap items-center gap-2.5">
            <div className="flex items-center gap-2 mr-1">
              <Building2 className="w-5 h-5 text-[#00FFA7]" />
              <h1 className="text-lg font-bold text-[#F9FAFB]">Escritório Vivo</h1>
            </div>

            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-semibold rounded-full border ${
                control?.paused
                  ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
                  : factoryOn
                    ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40'
                    : 'bg-red-500/15 text-red-300 border-red-500/40'
              }`}
            >
              <span
                className={`w-2 h-2 rounded-full ${
                  control?.paused
                    ? 'bg-amber-400'
                    : factoryOn
                      ? 'bg-emerald-400 animate-pulse'
                      : 'bg-red-400'
                }`}
              />
              {control?.paused ? 'Fábrica PAUSADA' : `Fábrica ${factoryOn ? 'ON' : 'OFF'}`}
            </span>

            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-semibold rounded-full border ${
                litellmOn
                  ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40'
                  : litellmDegraded
                    ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
                    : 'bg-red-500/15 text-red-300 border-red-500/40'
              }`}
            >
              <span
                className={`w-2 h-2 rounded-full ${
                  litellmOn ? 'bg-emerald-400' : litellmDegraded ? 'bg-amber-400' : 'bg-red-400'
                }`}
              />
              LiteLLM :4000 {litellmOn ? 'ON' : litellmDegraded ? 'INSTÁVEL' : 'OFF'}
            </span>

            <span className="inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs rounded-full bg-[#0C111D] border border-[#344054] text-[#D0D5DD]">
              <Clock className="w-3 h-3 text-[#00FFA7]" />
              Última atividade {formatRelativeSeconds(lastActivityMs, nowMs)}
            </span>

            {metrics?.stalledRuns && (
              <span
                title={
                  metrics.stalledRuns.healedTodayCount > 0
                    ? `${metrics.stalledRuns.healedTodayCount} trava(s) liberada(s) hoje pela auto-cura`
                    : 'Monitorando travamentos por idade de evidência e trava'
                }
                className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-medium rounded-full border ${
                  metrics.stalledRuns.stalledCount > 0
                    ? 'bg-red-500/15 text-red-300 border-red-500/40'
                    : 'bg-[#0C111D] text-[#D0D5DD] border-[#344054]'
                }`}
              >
                <Activity className="w-3 h-3 text-[#00FFA7]" />
                Travados: {metrics.stalledRuns.stalledCount}
                {metrics.stalledRuns.healedTodayCount > 0
                  ? ` · Curados: ${metrics.stalledRuns.healedTodayCount}`
                  : ''}
              </span>
            )}

            {typeof metrics?.securityPostureScore === 'number' && (
              <span
                className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-medium rounded-full border ${
                  metrics.securityPostureScore >= 85
                    ? 'bg-emerald-500/10 text-emerald-300 border-emerald-500/35'
                    : metrics.securityPostureScore >= 60
                      ? 'bg-amber-500/10 text-amber-300 border-amber-500/35'
                      : 'bg-red-500/10 text-red-300 border-red-500/35'
                }`}
              >
                <ShieldCheck className="w-3 h-3" />
                Postura: {metrics.securityPostureScore}/100
              </span>
            )}

            {metrics?.contextPressure?.alertActive && metrics.contextPressure.highestAgent && (
              <button
                type="button"
                onClick={() => setSelectedAgent(metrics.contextPressure?.highestAgent ?? null)}
                className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-semibold rounded-full border cursor-pointer ${
                  metrics.contextPressure.criticalCount > 0
                    ? 'bg-red-500/15 text-red-200 border-red-500/50'
                    : 'bg-amber-500/15 text-amber-200 border-amber-500/50'
                }`}
              >
                <AlertTriangle className="w-3 h-3" />
                Contexto alto: {friendlyAgentName(metrics.contextPressure.highestAgent)} (
                {metrics.contextPressure.highestPercent.toFixed(0)}%)
              </button>
            )}

            {securityPosture && (
              <span
                title={securityPosture.summary}
                className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-medium rounded-full border ${
                  securityPosture.montyAvailable
                    ? 'bg-emerald-500/10 text-emerald-300 border-emerald-500/35'
                    : 'bg-amber-500/10 text-amber-300 border-amber-500/35'
                }`}
              >
                <ShieldCheck className="w-3 h-3" />
                Blindagem: Monty {securityPosture.montyAvailable ? 'ON' : 'OFF'} ·{' '}
                {securityPosture.isolationMode === 'mxc_appcontainer' ? 'AppContainer mxc' : 'Pasta Isolada'} · Portão SAST
              </span>
            )}
          </div>

          {/* Controles rápidos */}
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => setShowTechnicalDetails((v) => !v)}
              className={`inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border text-xs cursor-pointer ${
                showTechnicalDetails
                  ? 'bg-[#1a2744] border-[#00FFA7]/40 text-[#00FFA7]'
                  : 'bg-[#0C111D] border-[#344054] text-[#667085] hover:text-[#D0D5DD]'
              }`}
            >
              <Code2 className="w-3.5 h-3.5" />
              Detalhes técnicos
            </button>

            <div className="inline-flex rounded-lg bg-[#0C111D] border border-[#344054] p-0.5">
              <button
                type="button"
                onClick={() => setViewMode('2d')}
                className={`flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-medium cursor-pointer transition-colors ${
                  viewMode === '2d'
                    ? 'bg-[#1a2744] text-[#00FFA7]'
                    : 'text-[#D0D5DD] hover:text-[#F9FAFB]'
                }`}
              >
                <MapIcon className="w-3.5 h-3.5" />
                Mapa 2D
              </button>
              <button
                type="button"
                onClick={() => setViewMode('classic')}
                className={`flex items-center gap-1.5 px-2.5 py-1 rounded-md text-xs font-medium cursor-pointer transition-colors ${
                  viewMode === 'classic'
                    ? 'bg-[#1a2744] text-[#00FFA7]'
                    : 'text-[#D0D5DD] hover:text-[#F9FAFB]'
                }`}
              >
                <List className="w-3.5 h-3.5" />
                Lista Clássica
              </button>
            </div>

            <button
              type="button"
              onClick={() => setSoundEnabled((v) => !v)}
              title={soundEnabled ? 'Silenciar sons' : 'Ativar sons do escritório'}
              className={`p-2 rounded-lg border text-xs cursor-pointer ${
                soundEnabled
                  ? 'bg-[#00FFA7]/15 border-[#00FFA7]/40 text-[#00FFA7]'
                  : 'bg-[#0C111D] border-[#344054] text-[#667085] hover:text-[#D0D5DD]'
              }`}
            >
              {soundEnabled ? <Volume2 className="w-4 h-4" /> : <VolumeX className="w-4 h-4" />}
            </button>

            <button
              type="button"
              onClick={() => void toggleNotifications()}
              title={notificationsEnabled ? 'Desativar avisos do navegador' : 'Ativar avisos de aprovação'}
              className={`p-2 rounded-lg border text-xs cursor-pointer ${
                notificationsEnabled
                  ? 'bg-[#00FFA7]/15 border-[#00FFA7]/40 text-[#00FFA7]'
                  : 'bg-[#0C111D] border-[#344054] text-[#667085] hover:text-[#D0D5DD]'
              }`}
            >
              {notificationsEnabled ? <Bell className="w-4 h-4" /> : <BellOff className="w-4 h-4" />}
            </button>

            <button
              type="button"
              onClick={() => void togglePause()}
              disabled={controlBusy}
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg border font-semibold text-xs cursor-pointer disabled:opacity-40 ${
                control?.paused
                  ? 'bg-emerald-500/15 border-emerald-400/50 text-emerald-200 hover:bg-emerald-500/25'
                  : 'bg-amber-500/15 border-amber-400/50 text-amber-200 hover:bg-amber-500/25'
              }`}
            >
              {control?.paused ? <Play className="w-3.5 h-3.5" /> : <Pause className="w-3.5 h-3.5" />}
              {control?.paused ? 'Retomar Fábrica' : 'Pausar Fábrica'}
            </button>

            <button
              type="button"
              onClick={() => void triggerCycle()}
              disabled={
                triggerBusy ||
                activeTickets.length >= (control?.maxParallelTickets ?? 1) ||
                Boolean(control?.paused)
              }
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#00FFA7] text-[#0C111D] font-semibold text-xs hover:opacity-90 disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
            >
              <Play className="w-3.5 h-3.5" />
              {triggerBusy ? 'Iniciando...' : 'Nova Rodada'}
            </button>

            <button
              type="button"
              onClick={() => void refreshAll()}
              title="Atualizar estado"
              className="p-2 rounded-lg bg-[#0C111D] border border-[#344054] text-[#D0D5DD] hover:bg-[#1e2d3d] cursor-pointer"
            >
              <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
            </button>
          </div>
        </div>

        {/* Placar Real (Hoje / Total) */}
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5 pt-2 border-t border-[#344054]/70">
          <div className="px-3 py-2 rounded-lg bg-emerald-500/10 border border-emerald-500/35 flex items-center justify-between">
            <div>
              <div className="text-[11px] uppercase tracking-wider text-emerald-300 font-semibold">
                Evoluções aprovadas
              </div>
              <div className="text-xs text-emerald-200/80">Hoje / Total</div>
            </div>
            <div className="text-lg font-bold font-mono text-emerald-300">
              {scoreboard.approvedToday} <span className="text-xs font-normal opacity-75">/ {scoreboard.approvedTotal}</span>
            </div>
          </div>

          <div className="px-3 py-2 rounded-lg bg-amber-500/10 border border-amber-500/35 flex items-center justify-between">
            <div>
              <div className="text-[11px] uppercase tracking-wider text-amber-300 font-semibold">
                Reprovadas sem ganho
              </div>
              <div className="text-xs text-amber-200/80">Hoje / Total recente</div>
            </div>
            <div className="text-lg font-bold font-mono text-amber-300">
              {scoreboard.noGainToday} <span className="text-xs font-normal opacity-75">/ {scoreboard.noGainTotal}</span>
            </div>
          </div>

          <button
            type="button"
            onClick={() => {
              setShowApprovalsQueue(true)
              if (firstWaitingAgent) {
                setViewMode('2d')
                setSelectedAgent(firstWaitingAgent)
              }
            }}
            disabled={scoreboard.waitingOk === 0}
            className={`px-3 py-2 rounded-lg border flex items-center justify-between text-left transition-colors ${
              scoreboard.waitingOk > 0
                ? 'bg-purple-500/20 border-purple-400/70 text-purple-200 hover:bg-purple-500/30 cursor-pointer animate-pulse'
                : 'bg-[#0C111D] border-[#344054] text-[#667085] cursor-default'
            }`}
          >
            <div>
              <div className="text-[11px] uppercase tracking-wider font-semibold">
                Esperando seu OK
              </div>
              <div className="text-xs opacity-80">
                {scoreboard.waitingOk > 0 ? 'Clique para decidir agora' : 'Nada pendente'}
              </div>
            </div>
            <div className="text-lg font-bold font-mono">{scoreboard.waitingOk}</div>
          </button>
        </div>

        {/* Salas da Holding (Multi-Salas) */}
        {rooms.length > 0 && (
          <div className="pt-2.5 border-t border-[#344054]/70 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Building2 className="w-4 h-4 text-[#00FFA7]" />
                <span className="text-xs uppercase tracking-wider font-semibold text-[#D0D5DD]">
                  Salas da Holding
                </span>
              </div>
              <span className="text-[11px] text-[#98A2B3]">
                Salas novas iniciam em observação até liberação explícita do CEO
              </span>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
              {rooms.map((room) => {
                const isOp = room.mode === 'self_build'
                const isObs = room.mode === 'observacao'
                return (
                  <div
                    key={room.id}
                    className={`px-3 py-2 rounded-lg border flex items-center justify-between gap-2 ${
                      isOp
                        ? 'bg-[#00FFA7]/5 border-[#00FFA7]/35'
                        : 'bg-[#0C111D] border-[#344054]'
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span className="text-xs font-semibold text-[#F9FAFB] truncate">{room.name}</span>
                        <span
                          className={`inline-flex items-center gap-1 px-1.5 py-0.5 text-[10px] font-semibold rounded-full border ${
                            isOp
                              ? 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/40'
                              : isObs
                                ? 'bg-sky-500/15 text-sky-300 border-sky-500/40'
                                : 'bg-amber-500/15 text-amber-300 border-amber-500/40'
                          }`}
                        >
                          {isObs && <Lock className="w-2.5 h-2.5" />}
                          {isOp ? 'Operação' : isObs ? 'Observação' : 'Pausada'}
                        </span>
                      </div>
                      <div className="text-[11px] text-[#98A2B3] truncate" title={room.description}>
                        {room.description}
                      </div>
                    </div>
                    <button
                      type="button"
                      disabled={roomBusyId === room.id}
                      onClick={() => void toggleRoomMode(room, isOp ? 'observacao' : 'self_build')}
                      className={`shrink-0 px-2.5 py-1 rounded-md border text-[11px] font-medium cursor-pointer disabled:opacity-50 ${
                        isOp
                          ? 'bg-[#0C111D] border-[#344054] text-[#D0D5DD] hover:text-amber-300'
                          : 'bg-[#00FFA7]/15 border-[#00FFA7]/40 text-[#00FFA7] hover:bg-[#00FFA7]/25'
                      }`}
                    >
                      {roomBusyId === room.id
                        ? '...'
                        : isOp
                          ? 'Colocar em Observação'
                          : 'Liberar Execução'}
                    </button>
                  </div>
                )
              })}
            </div>
          </div>
        )}

        {/* Faixa Potência da Fábrica */}
        {metrics && (
          <div className="pt-2.5 border-t border-[#344054]/70 space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Flame className="w-4 h-4 text-[#00FFA7]" />
                <span className="text-xs uppercase tracking-wider font-semibold text-[#D0D5DD]">
                  Potência da Fábrica
                </span>
                <span
                  className={`px-2 py-0.5 text-[11px] font-semibold rounded-full border ${powerBadgeStyle(
                    metrics.powerStatus,
                  )}`}
                >
                  {metrics.powerStatus}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-3 text-xs text-[#98A2B3]">
                <span>
                  Entregas úteis (24h):{' '}
                  <strong className="font-mono text-[#F9FAFB]">{metrics.usefulDeliveries24h}</strong>
                </span>
                <span>
                  Agentes hoje:{' '}
                  <strong className="font-mono text-[#F9FAFB]">
                    {metrics.activeAgentsToday}/{metrics.totalAgents}
                  </strong>
                </span>
                <span>
                  Skills/rotas hoje:{' '}
                  <strong className="font-mono text-[#F9FAFB]">
                    {metrics.activeSkillsToday}/{metrics.totalSkills || '—'}
                  </strong>
                </span>
                <span>
                  Esperando você hoje:{' '}
                  <strong className="font-mono text-purple-300">
                    {formatWaitDuration(metrics.waitWallMsToday)}
                  </strong>
                </span>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5 text-[11px]">
              {/* Cota LiteLLM :4000 */}
              <div className="p-2 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1">
                <div className="flex items-center justify-between text-[#D0D5DD]">
                  <span>Cota LiteLLM :4000</span>
                  <span className="font-mono text-[#00FFA7]">
                    {metrics.litellmQuota.healthyAliases}/{metrics.litellmQuota.totalAliases} livres •{' '}
                    {metrics.litellmQuota.requestsToday} req
                  </span>
                </div>
                <div className="h-1.5 w-full rounded-full bg-[#182230] overflow-hidden">
                  <div
                    className={`h-full rounded-full transition-all ${
                      metrics.litellmQuota.cooldownAliases.length > 0 ? 'bg-amber-400' : 'bg-[#00FFA7]'
                    }`}
                    style={{
                      width: `${Math.max(
                        6,
                        Math.round(
                          (metrics.litellmQuota.healthyAliases /
                            Math.max(1, metrics.litellmQuota.totalAliases)) *
                            100,
                        ),
                      )}%`,
                    }}
                  />
                </div>
              </div>

              {/* Aproveitamento da Equipe (1h) */}
              <div className="p-2 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1">
                <div className="flex items-center justify-between text-[#D0D5DD]">
                  <span>Ritmo da Equipe (1h)</span>
                  <span className="font-mono text-sky-300">{metrics.activePercentLastHour}% ativo</span>
                </div>
                <div className="h-1.5 w-full rounded-full bg-[#182230] overflow-hidden">
                  <div
                    className="h-full rounded-full bg-sky-400 transition-all"
                    style={{ width: `${Math.max(4, Math.min(100, metrics.activePercentLastHour))}%` }}
                  />
                </div>
              </div>

              {/* Etapa Gargalo */}
              <div className="p-2 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1">
                <div className="flex items-center justify-between text-[#D0D5DD]">
                  <span>Etapa Gargalo</span>
                  <span className="font-mono text-amber-300 truncate max-w-[160px]">
                    {metrics.bottleneckStage
                      ? `${humanizeStage(metrics.bottleneckStage.stage)} (${metrics.bottleneckStage.avgSeconds}s)`
                      : 'Sem gargalo medido'}
                  </span>
                </div>
                <div className="h-1.5 w-full rounded-full bg-[#182230] overflow-hidden">
                  <div
                    className="h-full rounded-full bg-amber-400 transition-all"
                    style={{
                      width: `${
                        metrics.bottleneckStage
                          ? Math.min(100, Math.max(12, Math.round((metrics.bottleneckStage.avgSeconds / 120) * 100)))
                          : 8
                      }%`,
                    }}
                  />
                </div>
              </div>
            </div>

            {/* Mini gráfico 24h (atividade vs espera pelo CEO) */}
            {metrics.hourlyActivity && metrics.hourlyActivity.length === 24 && (() => {
              const buckets = metrics.hourlyActivity
              const maxMin = Math.max(
                10,
                ...buckets.map((b) => b.activeMinutes + b.waitingMinutes),
              )
              return (
                <div className="p-2 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1.5">
                  <div className="flex items-center justify-between text-[11px] text-[#98A2B3]">
                    <span>Atividade por hora hoje (00h–23h)</span>
                    <div className="flex items-center gap-3">
                      <span className="inline-flex items-center gap-1">
                        <span className="w-2 h-2 rounded-sm bg-[#00FFA7]" /> Trabalho
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <span className="w-2 h-2 rounded-sm bg-purple-400" /> Esperando você
                      </span>
                    </div>
                  </div>
                  <div className="h-9 flex items-end gap-1" role="img" aria-label="Atividade por hora do dia">
                    {buckets.map((b) => {
                      const actH = Math.round((b.activeMinutes / maxMin) * 100)
                      const waitH = Math.round((b.waitingMinutes / maxMin) * 100)
                      const hh = String(b.hour).padStart(2, '0')
                      return (
                        <div
                          key={b.hour}
                          title={`${hh}h: ${b.activeMinutes} min ativos · ${b.waitingMinutes} min esperando você`}
                          className="flex-1 h-full flex flex-col justify-end rounded-sm bg-[#182230]/80 overflow-hidden"
                        >
                          {waitH > 0 && (
                            <div
                              className="w-full bg-purple-400/90"
                              style={{ height: `${Math.max(6, Math.min(100, waitH))}%` }}
                            />
                          )}
                          {actH > 0 && (
                            <div
                              className="w-full bg-[#00FFA7]/90"
                              style={{ height: `${Math.max(6, Math.min(100 - waitH, actH))}%` }}
                            />
                          )}
                        </div>
                      )
                    })}
                  </div>
                </div>
              )
            })()}
          </div>
        )}
      </section>

      {/* Card Enquanto você esteve fora */}
      {showAwayCard && awaySinceMs !== null && (
        <section className="p-3.5 rounded-xl bg-[#1a2744] border border-[#00FFA7]/40 flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-0.5">
            <div className="flex items-center gap-2 text-xs font-semibold text-[#00FFA7]">
              <Bell className="w-4 h-4" />
              <span>
                Enquanto você esteve fora (desde{' '}
                {new Date(awaySinceMs).toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' })})
              </span>
            </div>
            <div className="text-xs text-[#F9FAFB]">
              <strong>{unseenDeliveriesCount}</strong> entrega(s) concluída(s) ·{' '}
              <strong>{awayNewIdeasCount}</strong> ideia(s) nova(s) no Mural ·{' '}
              <strong>{pendingApprovals.length}</strong> aprovação(ões) esperando seu OK
            </div>
          </div>
          <button
            type="button"
            onClick={acknowledgeAwayAndDeliveries}
            className="px-3 py-1.5 rounded-lg bg-[#00FFA7] text-[#0C111D] text-xs font-semibold hover:opacity-90 cursor-pointer"
          >
            Ok, vi
          </button>
        </section>
      )}

      {/* Volante do CEO: Foco da equipe + Marcha + Nova Encomenda */}
      <section className="p-3.5 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
        <div className="flex flex-col xl:flex-row xl:items-end justify-between gap-3">
          <div className="flex flex-wrap items-start gap-4">
            <div className="space-y-1">
              <div className="text-[11px] uppercase tracking-wider text-[#667085] font-semibold">
                Foco da Equipe (Volante do CEO)
              </div>
              <div className="flex flex-wrap gap-1.5">
                {FOCUS_OPTIONS.map((opt) => {
                  const active = (control?.focusMode ?? 'balanced') === opt.value
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      disabled={controlBusy}
                      onClick={() => void changeFocusMode(opt.value)}
                      title={opt.hint}
                      className={`px-2.5 py-1 rounded-lg border text-xs font-medium transition-colors cursor-pointer disabled:opacity-50 ${
                        active
                          ? 'bg-[#1a2744] border-[#00FFA7]/60 text-[#00FFA7]'
                          : 'bg-[#0C111D] border-[#344054] text-[#D0D5DD] hover:bg-[#1e2d3d]'
                      }`}
                    >
                      {opt.label}
                    </button>
                  )
                })}
              </div>
            </div>

            <div className="space-y-1">
              <div className="text-[11px] uppercase tracking-wider text-[#667085] font-semibold inline-flex items-center gap-1">
                <Gauge className="w-3.5 h-3.5 text-[#00FFA7]" />
                Marcha da Fábrica
              </div>
              <div className="flex flex-wrap gap-1.5">
                {CADENCE_OPTIONS.map((opt) => {
                  const active = (control?.cadenceMode ?? 'normal') === opt.value
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      disabled={controlBusy}
                      onClick={() => void changeCadenceMode(opt.value)}
                      title={`Intervalo de ${opt.seconds} entre rodadas automáticas`}
                      className={`px-2.5 py-1 rounded-lg border text-xs font-medium transition-colors cursor-pointer disabled:opacity-50 ${
                        active
                          ? 'bg-[#1a2744] border-[#00FFA7]/60 text-[#00FFA7]'
                          : 'bg-[#0C111D] border-[#344054] text-[#D0D5DD] hover:bg-[#1e2d3d]'
                      }`}
                    >
                      {opt.label} <span className="opacity-70 font-mono text-[10px]">{opt.seconds}</span>
                    </button>
                  )
                })}
              </div>
            </div>

            <div className="space-y-1">
              <div className="text-[11px] uppercase tracking-wider text-[#667085] font-semibold">
                Paralelismo ({activeTickets.length}/{control?.maxParallelTickets ?? 1} ativas)
              </div>
              <div className="flex flex-wrap gap-1.5">
                {([1, 2, 3] as const).map((n) => {
                  const active = (control?.maxParallelTickets ?? 1) === n
                  return (
                    <button
                      key={n}
                      type="button"
                      disabled={controlBusy}
                      onClick={() => void changeParallelTickets(n)}
                      title={`Executar até ${n} tarefa(s) em paralelo`}
                      className={`px-2.5 py-1 rounded-lg border text-xs font-medium transition-colors cursor-pointer disabled:opacity-50 ${
                        active
                          ? 'bg-[#1a2744] border-[#00FFA7]/60 text-[#00FFA7]'
                          : 'bg-[#0C111D] border-[#344054] text-[#D0D5DD] hover:bg-[#1e2d3d]'
                      }`}
                    >
                      {n}x
                    </button>
                  )
                })}
              </div>
            </div>

            <div className="space-y-1">
              <div className="text-[11px] uppercase tracking-wider text-[#667085] font-semibold">
                Equipe Autônoma
              </div>
              <button
                type="button"
                disabled={controlBusy}
                onClick={() => void toggleLivingTeamMode()}
                className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-xs font-medium transition-colors cursor-pointer disabled:opacity-50 ${
                  control?.livingTeamMode
                    ? 'bg-[#00FFA7]/15 border-[#00FFA7]/60 text-[#00FFA7]'
                    : 'bg-[#0C111D] border-[#344054] text-[#D0D5DD] hover:bg-[#1e2d3d]'
                }`}
              >
                <Users className="w-3.5 h-3.5" />
                Modo Equipe Viva (6 mesas) {control?.livingTeamMode ? 'ON' : 'OFF'}
              </button>
            </div>
          </div>

          <form
            onSubmit={(e) => {
              e.preventDefault()
              void submitOrder()
            }}
            className="flex-1 xl:max-w-md flex items-center gap-2"
          >
            <input
              type="text"
              value={orderText}
              onChange={(e) => setOrderText(e.target.value)}
              placeholder="Nova encomenda para a equipe (ex.: criar ferramenta de resumo semanal)..."
              disabled={orderBusy}
              className="flex-1 px-3 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-xs text-[#F9FAFB] placeholder-[#667085] focus:outline-none focus:border-[#00FFA7]"
            />
            <button
              type="submit"
              disabled={!orderText.trim() || orderBusy}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg bg-[#00FFA7] text-[#0C111D] text-xs font-semibold hover:opacity-90 disabled:opacity-40 cursor-pointer shrink-0"
            >
              <Send className="w-3.5 h-3.5" />
              {orderBusy ? 'Enviando...' : 'Enviar p/ Equipe'}
            </button>
          </form>
        </div>

        {recentTasks.length > 0 && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2 pt-2 border-t border-[#344054]/60">
            {recentTasks.map((t) => {
              const st = TASK_STATUS_LABEL[t.status]
              return (
                <div
                  key={t.id}
                  className="px-3 py-1.5 rounded-lg bg-[#0C111D] border border-[#344054] flex items-center justify-between gap-2 text-xs"
                >
                  <div className="min-w-0 flex-1">
                    <div className="font-medium text-[#F9FAFB] truncate">{t.title}</div>
                    {t.resultSummary && (
                      <div className="text-[11px] text-[#98A2B3] truncate">{t.resultSummary}</div>
                    )}
                  </div>
                  <span className={`px-2 py-0.5 text-[10px] font-semibold rounded-full border shrink-0 ${st.cls}`}>
                    {st.label}
                  </span>
                </div>
              )
            })}
          </div>
        )}

        {/* Mural de Ideias da Equipe */}
        {(() => {
          const visibleIdeas = ideas.filter((idea) => !(snoozedIdeas[String(idea.id)] > nowMs))
          const hiddenIdeasCount = ideas.length - visibleIdeas.length
          return (
            <div className="pt-2 border-t border-[#344054]/60 space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[#D0D5DD]">
                  <Lightbulb className="w-3.5 h-3.5 text-amber-300" />
                  Mural de Ideias da Equipe ({visibleIdeas.length})
                  <span
                    title={CEO_CARD_KINDS.idea.hint}
                    className="px-2 py-0.5 text-[10px] font-bold normal-case tracking-normal rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/40"
                  >
                    {CEO_CARD_KINDS.idea.badge}
                  </span>
                </div>
                <div className="flex items-center gap-2 text-[11px] text-[#98A2B3]">
                  <span>{CEO_CARD_KINDS.idea.hint}</span>
                  {hiddenIdeasCount > 0 && (
                    <button
                      type="button"
                      onClick={() => setSnoozedIdeas(clearSnoozedMap(SNOOZED_IDEAS_KEY))}
                      className="text-amber-300 hover:underline cursor-pointer"
                    >
                      Ver {hiddenIdeasCount} adiada(s)
                    </button>
                  )}
                </div>
              </div>
              {visibleIdeas.length === 0 ? (
                <div className="px-3 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-xs text-[#98A2B3]">
                  {hiddenIdeasCount > 0
                    ? `Todas as ${hiddenIdeasCount} sugestão(ões) estão marcadas como "Depois".`
                    : 'Nenhuma sugestão pendente no momento.'}
                </div>
              ) : (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
                  {visibleIdeas.slice(0, 6).map((idea) => (
                    <div
                      key={idea.id}
                      className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] flex flex-col justify-between gap-2.5 text-xs"
                    >
                      <div className="space-y-1.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="px-2 py-0.5 text-[10px] font-bold rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/40">
                            {CEO_CARD_KINDS.idea.badge}
                          </span>
                          <span className="px-1.5 py-0.5 text-[10px] font-semibold rounded-full bg-[#182230] text-[#00FFA7] border border-[#00FFA7]/30">
                            {friendlyAgentName(idea.proposedBy)}
                          </span>
                          <span className="px-1.5 py-0.5 text-[10px] rounded-full bg-[#182230] text-[#D0D5DD] border border-[#344054]">
                            {humanizeIdeaCategory(idea.category)}
                          </span>
                          <span className="text-[10px] text-[#98A2B3]">esforço {idea.effort}</span>
                        </div>
                        <div className="text-[#F9FAFB] leading-snug">
                          <span className="text-[#98A2B3] font-medium">O que o agente quer fazer: </span>
                          <span className="font-semibold">{idea.title}</span>
                        </div>
                        <div className="text-[11px] text-[#D0D5DD] leading-snug">
                          <span className="text-[#98A2B3] font-medium">Por que ajuda a empresa: </span>
                          {idea.benefit}
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <button
                          type="button"
                          disabled={ideaBusyId === idea.id}
                          onClick={() => void handleApproveIdea(idea)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#00FFA7] text-[#0C111D] text-[11px] font-semibold hover:opacity-90 disabled:opacity-50 cursor-pointer"
                        >
                          <CheckCircle2 className="w-3 h-3" />
                          Manda ver
                        </button>
                        <button
                          type="button"
                          disabled={ideaBusyId === idea.id}
                          onClick={() => void handleDismissIdea(idea)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-red-500/10 border border-red-500/30 text-red-300 hover:bg-red-500/20 text-[11px] font-medium disabled:opacity-50 cursor-pointer"
                        >
                          <X className="w-3 h-3" />
                          Não quero
                        </button>
                        <button
                          type="button"
                          disabled={ideaBusyId === idea.id}
                          onClick={() => handleDeferIdea(idea)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#182230] border border-[#344054] text-[#D0D5DD] hover:text-[#F9FAFB] text-[11px] disabled:opacity-50 cursor-pointer"
                        >
                          <Clock className="w-3 h-3" />
                          Depois
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )
        })()}
      </section>

      {/* Detector de loop em falso */}
      {loopWarning && (
        <div className="p-3.5 rounded-xl bg-amber-100 border border-amber-300 text-amber-950 flex flex-wrap items-center justify-between gap-3 shadow-sm">
          <div className="flex items-start gap-2.5 text-sm">
            <AlertTriangle className="w-5 h-5 text-amber-700 shrink-0 mt-0.5" />
            <div>
              <span className="font-bold">Possível loop sem avanço detectado:</span>{' '}
              o alvo <strong>“{loopWarning.targetLabel}”</strong> foi reprovado{' '}
              <strong>{loopWarning.consecutiveRejections} vezes seguidas</strong> sem ganho real.
            </div>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={controlBusy}
              onClick={() => void quarantineLoopTarget(loopWarning.targetLabel)}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-amber-800 text-amber-50 text-xs font-semibold hover:bg-amber-900 cursor-pointer"
            >
              <ShieldBan className="w-3.5 h-3.5" /> Quarentena 24h
            </button>
            {!control?.paused && (
              <button
                type="button"
                disabled={controlBusy}
                onClick={() => void togglePause()}
                className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-amber-800/40 text-amber-950 text-xs font-semibold hover:bg-amber-200 cursor-pointer"
              >
                <Pause className="w-3.5 h-3.5" /> Pausar Fábrica
              </button>
            )}
          </div>
        </div>
      )}

      {/* Alvos em quarentena (24h) */}
      {control && control.quarantines.length > 0 && (
        <div className="p-3 rounded-xl bg-slate-900/80 border border-amber-500/40 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2 text-xs text-amber-200">
            <ShieldBan className="w-4 h-4 text-amber-400 shrink-0" />
            <span className="font-semibold">Em quarentena (24h):</span>
            <div className="flex flex-wrap gap-2">
              {control.quarantines.map((q) => (
                <span
                  key={q.targetKey}
                  className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-amber-500/15 border border-amber-500/40 text-amber-100"
                >
                  <span>{q.targetLabel}</span>
                  <button
                    type="button"
                    onClick={() => void releaseTarget(q.targetKey)}
                    className="inline-flex items-center gap-0.5 text-[11px] text-[#00FFA7] hover:underline cursor-pointer"
                    title="Liberar alvo da quarentena"
                  >
                    <Unlock className="w-3 h-3" /> Liberar
                  </button>
                </span>
              ))}
            </div>
          </div>
        </div>
      )}

      {error && (
        <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">
          {error}
        </div>
      )}

      {feedback && (
        <div className="p-3 rounded-lg bg-[#00FFA7]/10 border border-[#00FFA7]/30 text-[#00FFA7] text-sm">
          {feedback}
        </div>
      )}

      {viewMode === '2d' ? (
        <>
          {/* Chips rápidos dos 6 especialistas */}
          <div className="flex flex-wrap items-center gap-2">
            {OFFICE_PIPELINE_DESKS.map((id) => {
              const preset = CHARACTER_PRESETS[id]
              const desk = desks.find((d) => d.agentName === id)
              const st = desk?.status ?? 'livre'
              const isSel = selectedAgent === id
              const hasPending =
                st === 'aguardando_aprovacao' ||
                pendingApprovals.some((a) => a.agentName.toLowerCase() === id)
              return (
                <button
                  key={id}
                  type="button"
                  onClick={() => setSelectedAgent(isSel ? null : id)}
                  className={`flex items-center gap-2 px-2.5 py-1 rounded-lg border text-xs transition-colors cursor-pointer ${
                    isSel
                      ? 'bg-[#1a2744] border-[#00FFA7]/60 text-[#F9FAFB]'
                      : hasPending
                        ? 'bg-purple-500/15 border-purple-400/60 text-purple-200 hover:bg-purple-500/25'
                        : 'bg-[#182230] border-[#344054] text-[#D0D5DD] hover:bg-[#1e2d3d]'
                  }`}
                >
                  <span
                    className="w-2 h-2 rounded-full shrink-0"
                    style={{
                      backgroundColor:
                        st === 'trabalhando'
                          ? '#00FFA7'
                          : hasPending
                            ? '#c084fc'
                            : st === 'devolvido'
                              ? '#f59e0b'
                              : st === 'aguardando_revisao'
                                ? '#38bdf8'
                                : preset.color,
                    }}
                  />
                  <span className="font-medium">{preset.name}</span>
                  {st !== 'livre' && (
                    <span className="text-[10px] opacity-80">{humanizeDeskStatus(st)}</span>
                  )}
                </button>
              )
            })}
          </div>

          {/* Mapa 2D + Inspetor Lateral */}
          <div className="flex flex-col xl:flex-row gap-4 items-stretch">
            <div className="flex-1 min-w-0">
              <OfficeCanvas2D
                desks={desks}
                handoffs={handoffs}
                activeTicket={activeTicket}
                relay={relay}
                approvals={pendingApprovals}
                selectedAgent={selectedAgent}
                onSelectAgent={setSelectedAgent}
                soundEnabled={soundEnabled}
                notificationsEnabled={notificationsEnabled}
                streamError={error}
                daylightMode={daylightMode}
                onDaylightModeChange={setDaylightMode}
                paused={Boolean(control?.paused)}
              />
            </div>

            {selectedAgent && (
              <AgentInspector
                agentName={selectedAgent}
                desk={selectedDesk}
                activeTicket={activeTicket}
                handoffs={handoffs}
                approvals={pendingApprovals}
                relay={relay}
                showTechnicalDetails={showTechnicalDetails}
                onToggleTechnicalDetails={() => setShowTechnicalDetails((v) => !v)}
                onClose={() => setSelectedAgent(null)}
                onDecided={() => void refreshAll()}
                initialTab={inspectorTab}
              />
            )}
          </div>

          {/* Ao Vivo: O que cada um está fazendo agora (6 cartões fixos, zero LLM) */}
          <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Activity className="w-4 h-4 text-[#00FFA7]" />
                <h2 className="text-sm font-semibold text-[#F9FAFB]">
                  Ao Vivo: O que cada um está fazendo agora
                </h2>
              </div>
              <span className="text-[11px] text-[#98A2B3]">
                Atualização instantânea em tempo real (sem gasto de cota)
              </span>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
              {OFFICE_PIPELINE_DESKS.map((id) => {
                const preset = CHARACTER_PRESETS[id]
                const desk = desks.find((d) => d.agentName === id) ?? null
                const rawStatus: OfficeDeskStatus = desk?.status ?? 'livre'
                const hasPending =
                  rawStatus === 'aguardando_aprovacao' ||
                  pendingApprovals.some((a) => a.agentName.toLowerCase() === id)
                const badge = liveCardBadge(rawStatus, hasPending)
                const matchedTicket =
                  activeTickets.find((t) => t.currentAgent.toLowerCase() === id) ??
                  (activeTicket && activeTicket.currentAgent.toLowerCase() === id ? activeTicket : null)
                const cleanTitle = stripTechnicalIds(
                  desk?.ticketTitle || matchedTicket?.title || '',
                )
                const rawStage = desk?.stage || matchedTicket?.stage || ''
                const stageText = rawStage && rawStage !== 'livre' ? humanizeStage(rawStage) : ''
                const doingNow =
                  rawStatus === 'trabalhando'
                    ? [stageText, cleanTitle].filter(Boolean).join(': ') || 'Executando missão atual'
                    : hasPending
                      ? cleanTitle || 'Aguardando sua decisão no painel'
                      : rawStatus === 'aguardando_revisao' || rawStatus === 'devolvido'
                        ? [stageText, cleanTitle].filter(Boolean).join(': ') || 'Passando entrega pela revisão'
                        : STANDBY_MISSION_HINT[id] || preset.role

                const lastRelevantHandoff = handoffs.find(
                  (h) => h.fromAgent.toLowerCase() === id || h.toAgent.toLowerCase() === id,
                )
                const lastActionText = lastRelevantHandoff
                  ? humanizeSummary(lastRelevantHandoff.summary, lastRelevantHandoff.stage)
                  : desk?.lastHandoffSummary
                    ? humanizeSummary(desk.lastHandoffSummary, desk.stage)
                    : 'Nenhuma entrega registrada ainda nesta sessão.'
                const lastTimeIso = lastRelevantHandoff?.createdAt ?? desk?.updatedAt ?? null

                return (
                  <div
                    key={id}
                    className={`p-3 rounded-xl bg-[#0C111D] border flex flex-col justify-between gap-3 transition-colors ${
                      selectedAgent === id
                        ? 'border-[#00FFA7]/60'
                        : badge.pulse
                          ? 'border-[#00FFA7]/40'
                          : 'border-[#344054]'
                    }`}
                  >
                    <div className="space-y-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2 min-w-0">
                          <span
                            className="w-2.5 h-2.5 rounded-full shrink-0"
                            style={{ backgroundColor: preset.color }}
                          />
                          <span className="text-sm font-semibold text-[#F9FAFB] truncate">
                            {preset.name}
                          </span>
                        </div>
                        <span
                          className={`inline-flex items-center gap-1.5 px-2 py-0.5 text-[11px] font-medium rounded-full border shrink-0 ${badge.cls}`}
                        >
                          {badge.pulse && (
                            <span className="w-1.5 h-1.5 rounded-full bg-[#00FFA7] animate-pulse" />
                          )}
                          {badge.label}
                        </span>
                      </div>

                      <div className="space-y-1 text-xs">
                        <div className="text-[11px] uppercase tracking-wider text-[#667085] font-semibold">
                          Fazendo agora
                        </div>
                        <p className="text-[#F9FAFB] leading-snug line-clamp-2 min-h-[2.25rem]">
                          {doingNow}
                        </p>
                      </div>

                      <div className="space-y-0.5 text-xs pt-1.5 border-t border-[#344054]/60">
                        <div className="flex items-center justify-between gap-2 text-[11px] text-[#667085]">
                          <span className="uppercase tracking-wider font-semibold">Última entrega / ação</span>
                          <span className="font-mono text-[#98A2B3]">
                            {formatRelativeSeconds(lastTimeIso, nowMs)}
                          </span>
                        </div>
                        <p className="text-[#D0D5DD] truncate" title={lastActionText}>
                          {lastActionText}
                        </p>
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center gap-1.5 pt-2 border-t border-[#344054]/60">
                      <button
                        type="button"
                        onClick={() => {
                          setInspectorTab('activity')
                          setSelectedAgent(id)
                        }}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#182230] border border-[#344054] text-[11px] font-medium text-[#D0D5DD] hover:text-[#F9FAFB] hover:border-[#00FFA7]/40 cursor-pointer"
                      >
                        <Eye className="w-3 h-3" />
                        Inspecionar
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setInspectorTab('brain')
                          setSelectedAgent(id)
                        }}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#182230] border border-[#344054] text-[11px] font-medium text-[#D0D5DD] hover:text-[#00FFA7] hover:border-[#00FFA7]/40 cursor-pointer"
                      >
                        <BrainCircuit className="w-3 h-3" />
                        Cérebro
                      </button>
                      <button
                        type="button"
                        onClick={() => navigate(`/chat?agent=${encodeURIComponent(id)}`)}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#00FFA7]/10 border border-[#00FFA7]/35 text-[11px] font-medium text-[#00FFA7] hover:bg-[#00FFA7]/20 cursor-pointer"
                      >
                        <MessagesSquare className="w-3 h-3" />
                        Conversar
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          </section>

          {/* Aviso de aprovação pendente ou fila aberta */}
          {pendingApprovals.length > 0 && (showApprovalsQueue ? (
            <section className="p-4 rounded-xl bg-[#182230] border border-purple-400/50 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <ShieldCheck className="w-5 h-5 text-purple-300" />
                  <h2 className="text-sm font-semibold text-[#F9FAFB]">
                    Esperando seu OK ({pendingApprovals.length})
                  </h2>
                </div>
                <button
                  type="button"
                  onClick={() => {
                    setShowApprovalsQueue(false)
                    if (searchParams.has('approvals')) {
                      searchParams.delete('approvals')
                      setSearchParams(searchParams, { replace: true })
                    }
                  }}
                  className="text-xs text-[#98A2B3] hover:text-[#F9FAFB] cursor-pointer"
                >
                  Recolher
                </button>
              </div>
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                {pendingApprovals
                  .filter((item) => !(snoozedApprovals[item.id] > nowMs))
                  .map((item) => (
                    <ApprovalCard
                      key={item.id}
                      approval={item}
                      onDecided={() => void refreshAll()}
                      onDefer={() => handleDeferApproval(item.id)}
                    />
                  ))}
              </div>
              {pendingApprovals.some((item) => snoozedApprovals[item.id] > nowMs) && (
                <button
                  type="button"
                  onClick={() => setSnoozedApprovals(clearSnoozedMap(SNOOZED_APPROVALS_KEY))}
                  className="text-xs text-purple-300 hover:underline cursor-pointer"
                >
                  Mostrar entrega(s) guardada(s) para depois
                </button>
              )}
            </section>
          ) : !selectedAgent ? (
            <div className="p-3 rounded-xl bg-purple-500/15 border border-purple-400/50 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-sm text-purple-100">
                <ShieldAlert className="w-5 h-5 text-purple-300 shrink-0" />
                <span>
                  <strong>{pendingApprovals.length}</strong>{' '}
                  {pendingApprovals.length === 1 ? 'decisão esperando seu OK' : 'decisões esperando seu OK'} — clique no personagem ou abra a fila.
                </span>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setShowApprovalsQueue(true)}
                  className="px-3 py-1.5 rounded-lg bg-purple-400 text-[#0C111D] text-xs font-semibold hover:opacity-90 cursor-pointer"
                >
                  Decidir agora ({pendingApprovals.length})
                </button>
                {firstWaitingAgent && (
                  <button
                    type="button"
                    onClick={() => setSelectedAgent(firstWaitingAgent)}
                    className="px-3 py-1.5 rounded-lg border border-purple-400/50 text-purple-100 text-xs font-semibold hover:bg-purple-500/20 cursor-pointer"
                  >
                    Ver no mapa ({friendlyAgentName(firstWaitingAgent)})
                  </button>
                )}
              </div>
            </div>
          ) : null)}

          {/* Grid inferior: O que já entregaram de verdade + Resumo Recente */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Sparkles className="w-4 h-4 text-[#00FFA7]" />
                  <h2 className="text-xs uppercase tracking-wider font-semibold text-[#D0D5DD]">
                    O que já entregaram de verdade
                  </h2>
                  {unseenDeliveriesCount > 0 && (
                    <span className="px-2 py-0.5 text-[10px] font-semibold rounded-full bg-[#00FFA7]/15 text-[#00FFA7] border border-[#00FFA7]/40">
                      {unseenDeliveriesCount} nova(s)
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  {unseenDeliveriesCount > 0 && (
                    <button
                      type="button"
                      onClick={acknowledgeAwayAndDeliveries}
                      className="text-[11px] text-[#00FFA7] hover:underline cursor-pointer"
                    >
                      Ok, vi
                    </button>
                  )}
                  <span className="text-xs text-[#667085]">{realDeliveries.length} recente(s)</span>
                </div>
              </div>

              {realDeliveries.length === 0 ? (
                <div className="text-xs text-[#667085] p-3 rounded-lg bg-[#0C111D] border border-[#344054]">
                  Nenhuma entrega aprovada ou concluída ainda. Assim que você aprovar uma melhoria ou uma tarefa terminar, ela aparece aqui.
                </div>
              ) : (
                <div className="divide-y divide-[#344054]/60 rounded-lg bg-[#0C111D] border border-[#344054]">
                  {realDeliveries.map((item) => {
                    const isUnseen = Date.parse(item.atIso) > deliveriesSeenAt
                    return (
                      <div key={item.id} className="px-3 py-2 flex items-center justify-between gap-3 text-xs">
                        <div className="flex items-start gap-2 min-w-0 flex-1">
                          <CheckCircle2
                            className={`w-4 h-4 shrink-0 mt-0.5 ${
                              isUnseen ? 'text-[#00FFA7]' : 'text-emerald-400'
                            }`}
                          />
                          <div className="min-w-0 flex-1">
                            <div className="truncate flex items-center gap-1.5">
                              {item.typeLabel && (
                                <span className="px-1.5 py-0.5 rounded bg-[#182230] border border-[#344054] text-[10px] text-[#00FFA7] shrink-0">
                                  {item.typeLabel}
                                </span>
                              )}
                              {item.receiptVerified && (
                                <span
                                  title={item.payloadHash ? `SHA-256: ${item.payloadHash.slice(0, 12)}...` : 'Recibo criptográfico verificado'}
                                  className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-emerald-500/10 border border-emerald-500/35 text-[10px] font-semibold text-emerald-300 shrink-0"
                                >
                                  <ShieldCheck className="w-2.5 h-2.5" />
                                  Recibo verificado
                                </span>
                              )}
                              <span className="font-semibold text-[#F9FAFB] truncate">{item.title}</span>
                              <span className="text-[#667085] truncate">— {item.summary}</span>
                            </div>
                            {(item.workLine || item.branchOrUrl) && (
                              <div className="text-[11px] text-[#98A2B3] font-mono mt-0.5 truncate">
                                {[item.workLine, item.branchOrUrl].filter(Boolean).join(' · ')}
                              </div>
                            )}
                          </div>
                        </div>
                        <span className="font-mono text-[11px] text-[#667085] shrink-0">
                          {formatTime(item.atIso)}
                        </span>
                      </div>
                    )
                  })}
                </div>
              )}
            </section>

            {/* Bloco compacto "Último Ciclo / Resumo Recente" */}
            <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-xs uppercase tracking-wider font-semibold text-[#D0D5DD]">
                  Resumo Recente da Equipe
                </h2>
                {activeTicket ? (
                  <span className="px-2 py-0.5 text-[11px] rounded-full bg-[#00FFA7]/15 text-[#00FFA7] border border-[#00FFA7]/40 truncate max-w-xs">
                    Agora: {stripTechnicalIds(activeTicket.title)} ({friendlyAgentName(activeTicket.currentAgent)})
                  </span>
                ) : (
                  <span className="px-2 py-0.5 text-[11px] rounded-full bg-slate-500/15 text-slate-300 border border-slate-500/40">
                    {relay && relay.cooldownRemainingSeconds > 0
                      ? `Próxima rodada em ${relay.cooldownRemainingSeconds}s`
                      : 'Equipe pronta'}
                  </span>
                )}
              </div>

              {relay?.lastError && (
                <div className="text-xs text-red-300 bg-red-500/10 border border-red-500/30 rounded-lg px-3 py-2 break-words">
                  {showTechnicalDetails
                    ? relay.lastError
                    : humanizeSummary(relay.lastError, 'erro_controlado')}
                </div>
              )}

              {recentHandoffs.length === 0 ? (
                <div className="text-xs text-[#667085] p-3 rounded-lg bg-[#0C111D] border border-[#344054]">
                  Nenhuma movimentação registrada ainda.
                </div>
              ) : (
                <div className="divide-y divide-[#344054]/60 rounded-lg bg-[#0C111D] border border-[#344054]">
                  {recentHandoffs.map((item) => (
                    <div
                      key={item.id}
                      className="px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs"
                    >
                      <div className="flex flex-wrap items-center gap-1.5 min-w-0 flex-1">
                        <span className="font-medium text-[#D0D5DD]">{friendlyAgentName(item.fromAgent)}</span>
                        <ArrowRight className="w-3 h-3 text-[#00FFA7] shrink-0" />
                        <span className="font-medium text-[#00FFA7]">{friendlyAgentName(item.toAgent)}</span>
                        <span className="text-[#F9FAFB] truncate">
                          {showTechnicalDetails ? item.summary : humanizeSummary(item.summary, item.stage)}
                        </span>
                      </div>
                      <div className="font-mono text-[11px] text-[#667085] shrink-0">
                        {showTechnicalDetails ? `${item.stage} • ` : ''}
                        {formatTime(item.createdAt)}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>

          {/* Sala de Reunião (ao vivo) */}
          <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 flex-wrap">
                <MessagesSquare className="w-4 h-4 text-[#00FFA7]" />
                <h2 className="text-xs uppercase tracking-wider font-semibold text-[#D0D5DD]">
                  Sala de Reunião (ao vivo)
                </h2>
                {hallData && hallData.activeLocks.length > 0 && (
                  <span className="inline-flex items-center gap-1 px-2 py-0.5 text-[10px] font-semibold rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/40">
                    <Lock className="w-2.5 h-2.5" />
                    {hallData.activeLocks.length} card(s) em execução exclusiva
                  </span>
                )}
              </div>
              <button
                type="button"
                onClick={() => setHallOpen((v) => !v)}
                className="text-xs text-[#98A2B3] hover:text-[#F9FAFB] cursor-pointer"
              >
                {hallOpen ? 'Recolher gaveta' : 'Abrir reunião'}
              </button>
            </div>

            {hallOpen && (
              <div className="space-y-3">
                <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-[#98A2B3]">
                  <span className="text-[#667085]">Ordem de fala:</span>
                  {(hallData?.speakerOrder ?? ['estudioso', 'pesquisador', 'triagem', 'coder', 'revisor']).map(
                    (roleId, idx, arr) => (
                      <span key={roleId} className="inline-flex items-center gap-1">
                        <span className="px-2 py-0.5 rounded bg-[#0C111D] border border-[#344054] text-[#D0D5DD]">
                          {friendlyAgentName(roleId)}
                        </span>
                        {idx < arr.length - 1 && <ArrowRight className="w-3 h-3 text-[#667085]" />}
                      </span>
                    ),
                  )}
                </div>

                {hallData && hallData.cards.length > 0 && (
                  <div className="flex flex-wrap gap-2">
                    {hallData.cards.slice(0, 6).map((card) => (
                      <div
                        key={card.cardKey}
                        className="px-2.5 py-1.5 rounded-lg bg-[#0C111D] border border-[#344054] text-[11px] flex items-center gap-2"
                      >
                        <span className="font-medium text-[#F9FAFB] truncate max-w-[200px]">
                          {stripTechnicalIds(card.title)}
                        </span>
                        {card.lockedBy ? (
                          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/40">
                            <Lock className="w-2.5 h-2.5" />
                            {friendlyAgentName(card.lockedBy)}
                          </span>
                        ) : card.nextSpeaker ? (
                          <span className="text-[#00FFA7]">
                            Próximo: {friendlyAgentName(card.nextSpeaker)}
                          </span>
                        ) : null}
                      </div>
                    ))}
                  </div>
                )}

                {!hallData || hallData.messages.length === 0 ? (
                  <div className="text-xs text-[#667085] p-3 rounded-lg bg-[#0C111D] border border-[#344054]">
                    Nenhuma conversa de reunião registrada ainda. Assim que a equipe trocar entregas ou handoffs, o diálogo ao vivo aparece aqui.
                  </div>
                ) : (
                  <div className="divide-y divide-[#344054]/60 rounded-lg bg-[#0C111D] border border-[#344054] max-h-72 overflow-y-auto">
                    {hallData.messages.slice(0, 12).map((msg) => (
                      <div key={msg.id} className="p-3 space-y-1.5 text-xs">
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center gap-2 min-w-0">
                            <span className="font-semibold text-[#00FFA7]">
                              {friendlyAgentName(msg.agentName)}
                            </span>
                            <span className="px-1.5 py-0.5 text-[10px] rounded bg-[#182230] border border-[#344054] text-[#D0D5DD]">
                              {humanizeStage(msg.stage)}
                            </span>
                          </div>
                          <span className="font-mono text-[11px] text-[#667085] shrink-0">
                            {formatTime(msg.createdAt)}
                          </span>
                        </div>
                        <div className="text-[#F9FAFB] break-words">
                          {showTechnicalDetails ? msg.summary : stripTechnicalIds(msg.summary)}
                        </div>
                        {msg.handoff && (
                          <div className="grid grid-cols-1 md:grid-cols-2 gap-1.5 pt-1 text-[11px] text-[#98A2B3]">
                            {msg.handoff.goal && (
                              <div>
                                <span className="text-[#667085]">Meta:</span> {stripTechnicalIds(msg.handoff.goal)}
                              </div>
                            )}
                            {msg.handoff.currentResult && (
                              <div>
                                <span className="text-[#667085]">Resultado:</span>{' '}
                                {stripTechnicalIds(msg.handoff.currentResult)}
                              </div>
                            )}
                            {msg.handoff.doneWhen && (
                              <div>
                                <span className="text-[#667085]">Critério:</span>{' '}
                                {stripTechnicalIds(msg.handoff.doneWhen)}
                              </div>
                            )}
                            {msg.handoff.nextOwner && (
                              <div>
                                <span className="text-[#667085]">Próximo dono:</span>{' '}
                                <span className="text-[#00FFA7]">
                                  {friendlyAgentName(msg.handoff.nextOwner)}
                                </span>
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </section>

          {/* Vitrine de Capacidades Promovidas */}
          <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Wrench className="w-4 h-4 text-[#00FFA7]" />
                <h2 className="text-xs uppercase tracking-wider font-semibold text-[#D0D5DD]">
                  Vitrine de Capacidades Promovidas ({capabilities.length})
                </h2>
              </div>
              <span className="text-[11px] text-[#667085]">
                Tools 0-LLM executáveis e branches aprovadas prontas para PR
              </span>
            </div>

            {capabilities.length === 0 ? (
              <div className="text-xs text-[#667085] p-3 rounded-lg bg-[#0C111D] border border-[#344054]">
                Nenhuma capacidade promovida ainda. Assim que você aprovar uma tool, skill ou evolução, ela aparece aqui.
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
                {capabilities.slice(0, 8).map((cap) => (
                  <div
                    key={cap.id}
                    className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] flex flex-col justify-between gap-2.5 text-xs"
                  >
                    <div className="space-y-1">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-[#F9FAFB] truncate">{cap.name}</span>
                        <span className="px-2 py-0.5 text-[10px] font-semibold rounded-full bg-[#1a2744] text-[#00FFA7] border border-[#00FFA7]/30 shrink-0">
                          {CAPABILITY_KIND_LABEL[cap.kind] ?? cap.kind}
                        </span>
                      </div>
                      <div className="text-[#98A2B3] line-clamp-2">{stripTechnicalIds(cap.summary)}</div>
                      {showTechnicalDetails && cap.branchName && (
                        <div className="font-mono text-[11px] text-[#667085] truncate">{cap.branchName}</div>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      {cap.canRun && (
                        <button
                          type="button"
                          disabled={capBusyId === cap.id}
                          onClick={() => void runPromotedCapability(cap)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#00FFA7] text-[#0C111D] font-semibold text-[11px] hover:opacity-90 disabled:opacity-40 cursor-pointer"
                        >
                          <Play className="w-3 h-3" />
                          {capBusyId === cap.id ? 'Executando...' : 'Executar agora'}
                        </button>
                      )}
                      {cap.prUrl ? (
                        <a
                          href={cap.prUrl}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-emerald-500/15 border border-emerald-500/40 text-emerald-300 text-[11px] hover:bg-emerald-500/25"
                        >
                          <ExternalLink className="w-3 h-3" /> PR aberto
                        </a>
                      ) : cap.canPublishPr ? (
                        <button
                          type="button"
                          disabled={capBusyId === cap.id}
                          onClick={() => void publishPromotedPr(cap)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#182230] border border-[#344054] text-[#D0D5DD] text-[11px] hover:bg-[#1e2d3d] disabled:opacity-40 cursor-pointer"
                        >
                          <GitPullRequest className="w-3 h-3 text-[#00FFA7]" />
                          Publicar PR no GitHub
                        </button>
                      ) : null}
                    </div>
                  </div>
                ))}
              </div>
            )}

            {capReport && (
              <div className="p-3 rounded-lg bg-[#0C111D] border border-[#00FFA7]/40 space-y-2 text-xs">
                <div className="flex items-center justify-between gap-2">
                  <div className="font-semibold text-[#00FFA7]">
                    Relatório de {capReport.name}: {capReport.summary}
                  </div>
                  <button
                    type="button"
                    onClick={() => setCapReport(null)}
                    className="text-[11px] text-[#98A2B3] hover:text-[#F9FAFB] cursor-pointer"
                  >
                    Fechar
                  </button>
                </div>
                <pre className="p-2 rounded bg-[#182230] border border-[#344054] overflow-x-auto max-h-48 text-[11px] text-[#D0D5DD]">
                  {JSON.stringify(capReport.report, null, 2)}
                </pre>
              </div>
            )}
          </section>
        </>
      ) : (
        /* Modo fallback: Lista Clássica humanizada */
        <>
          <section className="grid grid-cols-1 lg:grid-cols-3 gap-4">
            <div className="lg:col-span-2 p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
              <div className="flex items-center justify-between">
                <span className="text-xs uppercase tracking-wider text-[#667085]">
                  Tarefa em Andamento
                </span>
                {activeTicket ? (
                  <span className="px-2 py-0.5 text-xs rounded-full bg-[#00FFA7]/15 text-[#00FFA7] border border-[#00FFA7]/40">
                    Com: {friendlyAgentName(activeTicket.currentAgent)}
                  </span>
                ) : (
                  <span className="px-2 py-0.5 text-xs rounded-full bg-slate-500/15 text-slate-300 border border-slate-500/40">
                    Fila livre
                  </span>
                )}
              </div>

              {activeTicket ? (
                <div className="space-y-2">
                  <div className="text-base font-semibold text-[#F9FAFB]">
                    {showTechnicalDetails ? activeTicket.title : stripTechnicalIds(activeTicket.title)}
                  </div>
                  <div className="flex flex-wrap items-center gap-3 text-xs text-[#D0D5DD]">
                    {showTechnicalDetails && (
                      <span className="font-mono text-[#667085]">{activeTicket.id}</span>
                    )}
                    <span>Etapa: <strong className="text-[#F9FAFB]">{humanizeStage(activeTicket.stage)}</strong></span>
                    <span className="inline-flex items-center gap-1">
                      <RotateCcw className="w-3 h-3 text-amber-400" />
                      Ajustes: {activeTicket.reviewReturns}/2
                    </span>
                  </div>
                </div>
              ) : (
                <div className="text-sm text-[#D0D5DD]">
                  Nenhuma tarefa em execução neste instante.
                  {relay && relay.cooldownRemainingSeconds > 0
                    ? ` Próxima rodada automática em ~${relay.cooldownRemainingSeconds}s para preservar limites.`
                    : ' A próxima oportunidade entra automaticamente ou clique em "Nova Rodada".'}
                </div>
              )}
            </div>

            <div className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-2">
              <div className="text-xs uppercase tracking-wider text-[#667085]">Ritmo da Equipe</div>
              <div className="flex items-baseline justify-between">
                <span className="text-sm text-[#D0D5DD]">Rodadas finalizadas</span>
                <span className="text-2xl font-bold font-mono text-[#F9FAFB]">
                  {relay?.cyclesCompleted ?? 0}
                </span>
              </div>
              <div className="flex items-center justify-between text-xs text-[#D0D5DD]">
                <span className="inline-flex items-center gap-1">
                  <Clock className="w-3.5 h-3.5 text-[#667085]" /> Pausa entre rodadas
                </span>
                <span className="font-mono">
                  {relay && relay.cooldownRemainingSeconds > 0 ? `${relay.cooldownRemainingSeconds}s` : 'Pronta'}
                </span>
              </div>
              {relay?.lastError && (
                <div className="text-xs text-red-300 bg-red-500/10 border border-red-500/30 rounded p-2 break-words">
                  {showTechnicalDetails
                    ? relay.lastError
                    : humanizeSummary(relay.lastError, 'erro_controlado')}
                </div>
              )}
            </div>
          </section>

          <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-2">
            <div className="text-xs uppercase tracking-wider text-[#667085]">Última Movimentação</div>
            {latestHandoff ? (
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2 text-sm font-semibold">
                    <span className="text-[#D0D5DD]">{friendlyAgentName(latestHandoff.fromAgent)}</span>
                    <ArrowRight className="w-4 h-4 text-[#00FFA7]" />
                    <span className="text-[#00FFA7]">{friendlyAgentName(latestHandoff.toAgent)}</span>
                    {officeStatusBadge(latestHandoff.status)}
                  </div>
                  <div className="text-sm text-[#F9FAFB]">
                    {showTechnicalDetails
                      ? latestHandoff.summary
                      : humanizeSummary(latestHandoff.summary, latestHandoff.stage)}
                  </div>
                  <div className="text-xs text-[#667085]">
                    {stripTechnicalIds(latestHandoff.ticketTitle)}
                    {showTechnicalDetails ? ` (${latestHandoff.ticketId}) • ${latestHandoff.stage}` : ''}
                  </div>
                </div>
                <div className="text-xs font-mono text-[#667085]">{formatTime(latestHandoff.createdAt)}</div>
              </div>
            ) : (
              <div className="text-sm text-[#667085]">Nenhuma movimentação registrada ainda.</div>
            )}
          </section>

          <section className="space-y-3">
            <h2 className="text-base font-semibold text-[#D0D5DD]">
              Mesas da Equipe ({orderedDesks.length})
            </h2>
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
              {orderedDesks.map((desk) => {
                const isWorking = desk.status === 'trabalhando'
                const isReturned = desk.status === 'devolvido'
                return (
                  <div
                    key={desk.agentName}
                    className={`p-4 rounded-xl bg-[#182230] border transition-colors space-y-3 ${
                      isWorking
                        ? 'border-[#00FFA7]/60 shadow-[0_0_0_1px_rgba(0,255,167,0.15)]'
                        : isReturned
                          ? 'border-amber-500/50'
                          : 'border-[#344054]'
                    }`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <div className="font-semibold text-[#F9FAFB]">{friendlyAgentName(desk.agentName)}</div>
                        <div className="text-xs text-[#667085]">{desk.role}</div>
                      </div>
                      {officeStatusBadge(desk.status)}
                    </div>

                    {showTechnicalDetails && (
                      <div className="text-xs font-mono text-[#00FFA7]/90">
                        {desk.modelAlias || 'modelo dinâmico'}
                      </div>
                    )}

                    <div className="p-2.5 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1 min-h-[74px]">
                      {desk.ticketTitle ? (
                        <div className="text-xs font-medium text-[#F9FAFB] truncate" title={desk.ticketTitle}>
                          {showTechnicalDetails ? desk.ticketTitle : stripTechnicalIds(desk.ticketTitle)}
                        </div>
                      ) : (
                        <div className="text-xs text-[#667085]">Sem tarefa atribuída</div>
                      )}
                      <div className="text-xs text-[#D0D5DD] line-clamp-2">
                        {showTechnicalDetails
                          ? desk.lastHandoffSummary || 'Aguardando próxima tarefa.'
                          : humanizeSummary(desk.lastHandoffSummary, desk.stage)}
                      </div>
                    </div>

                    <div className="flex items-center justify-between text-[11px] text-[#667085]">
                      <span>{showTechnicalDetails ? desk.stage || 'livre' : humanizeStage(desk.stage)}</span>
                      <span className="font-mono">{formatTime(desk.updatedAt)}</span>
                    </div>
                  </div>
                )
              })}
            </div>
          </section>

          {pendingApprovals.length > 0 && (
            <section className="space-y-3">
              <div className="flex items-center gap-2">
                <ShieldCheck className="w-5 h-5 text-purple-400" />
                <h2 className="text-base font-semibold text-[#D0D5DD]">
                  Esperando seu OK ({pendingApprovals.length})
                </h2>
              </div>
              <div className="space-y-3">
                {pendingApprovals
                  .filter((item) => !(snoozedApprovals[item.id] > nowMs))
                  .map((item) => (
                    <ApprovalCard
                      key={item.id}
                      approval={item}
                      onDecided={() => void refreshAll()}
                      onDefer={() => handleDeferApproval(item.id)}
                    />
                  ))}
              </div>
            </section>
          )}
        </>
      )}
    </div>
  )
}
