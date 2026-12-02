import { useCallback, useEffect, useState } from 'react'
import {
  ArrowRight,
  Building2,
  Clock,
  Play,
  Radio,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
} from 'lucide-react'
import {
  apiClient,
  subscribeOfficeStream,
  type Approval,
  type OfficeActiveTicket,
  type OfficeDesk,
  type OfficeDeskStatus,
  type OfficeHandoff,
  type OfficeRelayStatus,
} from '../api/client'
import { ApprovalCard } from '../components/ApprovalCard'

const DESK_LABELS: Record<string, string> = {
  estudioso: 'Estudioso',
  triagem: 'Triagem (scout)',
  pesquisador: 'Pesquisador',
  coder: 'Coder',
  evolution: 'Evolution',
  revisor: 'Revisor',
  painel: 'Aprovações Pendentes',
  arquivo: 'Concluído',
}

const DESK_PIPELINE_ORDER = [
  'estudioso',
  'triagem',
  'pesquisador',
  'coder',
  'evolution',
  'revisor',
]

function officeStatusBadge(status: OfficeDeskStatus) {
  const styles: Record<OfficeDeskStatus, { label: string; cls: string }> = {
    trabalhando: {
      label: 'Trabalhando',
      cls: 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/50',
    },
    aguardando_revisao: {
      label: 'Aguardando Revisão',
      cls: 'bg-sky-500/15 text-sky-300 border-sky-500/40',
    },
    devolvido: {
      label: 'Devolvido',
      cls: 'bg-amber-500/15 text-amber-300 border-amber-500/50',
    },
    aguardando_aprovacao: {
      label: 'Aguardando Aprovação',
      cls: 'bg-purple-500/15 text-purple-300 border-purple-500/40',
    },
    livre: {
      label: 'Livre',
      cls: 'bg-slate-500/15 text-slate-300 border-slate-500/40',
    },
  }
  const item = styles[status] ?? styles.livre
  return (
    <span className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-medium rounded-full border ${item.cls}`}>
      {status === 'trabalhando' && (
        <span className="w-1.5 h-1.5 rounded-full bg-[#00FFA7] animate-pulse" />
      )}
      {item.label}
    </span>
  )
}

function formatTime(iso: string | null): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleTimeString('pt-BR', { hour12: false })
}

function deskLabel(name: string): string {
  return DESK_LABELS[name] ?? name
}

export function OfficePage() {
  const [desks, setDesks] = useState<OfficeDesk[]>([])
  const [handoffs, setHandoffs] = useState<OfficeHandoff[]>([])
  const [activeTicket, setActiveTicket] = useState<OfficeActiveTicket | null>(null)
  const [relay, setRelay] = useState<OfficeRelayStatus | null>(null)
  const [approvals, setApprovals] = useState<Approval[]>([])
  const [streamConnected, setStreamConnected] = useState(false)
  const [loading, setLoading] = useState(true)
  const [triggerBusy, setTriggerBusy] = useState(false)
  const [feedback, setFeedback] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const refreshApprovals = useCallback(async () => {
    try {
      const res = await apiClient.getApprovals('pending')
      setApprovals(res.approvals)
    } catch {
      // mantém estado atual em falha pontual de polling
    }
  }, [])

  const refreshAll = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [activeRes, approvalsRes] = await Promise.all([
        apiClient.getActiveAgents(),
        apiClient.getApprovals('pending'),
      ])
      setDesks(activeRes.desks ?? [])
      setHandoffs(activeRes.handoffs ?? [])
      setActiveTicket(activeRes.activeTicket ?? null)
      setRelay(activeRes.relay ?? null)
      setApprovals(approvalsRes.approvals)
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
        if (snapshot.relay) setRelay(snapshot.relay)
        setLoading(false)
        void refreshApprovals()
      },
      (connected) => {
        setStreamConnected(connected)
      },
    )
    const fallbackTimer = window.setInterval(() => {
      void refreshAll()
    }, 8000)
    return () => {
      unsubscribe()
      window.clearInterval(fallbackTimer)
    }
  }, [refreshAll, refreshApprovals])

  const triggerCycle = async () => {
    setTriggerBusy(true)
    setError(null)
    setFeedback(null)
    try {
      const res = await apiClient.triggerOfficeCycle(true)
      setFeedback(
        res.triggered
          ? 'Ciclo de revezamento disparado em segundo plano.'
          : 'Já existe um ticket ativo na esteira neste momento.',
      )
      window.setTimeout(() => void refreshAll(), 600)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Não foi possível disparar um ciclo.')
    } finally {
      setTriggerBusy(false)
    }
  }

  const latestHandoff = handoffs[0] ?? null
  const orderedDesks = [...desks].sort((a, b) => {
    const idxA = DESK_PIPELINE_ORDER.indexOf(a.agentName)
    const idxB = DESK_PIPELINE_ORDER.indexOf(b.agentName)
    const rankA = idxA === -1 ? 999 : idxA
    const rankB = idxB === -1 ? 999 : idxB
    return rankA - rankB
  })

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-2.5">
            <Building2 className="w-6 h-6 text-[#00FFA7]" />
            <h1 className="text-2xl font-bold">Escritório Vivo</h1>
            <span
              className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs rounded-full border ${
                streamConnected
                  ? 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/40'
                  : 'bg-amber-500/15 text-amber-300 border-amber-500/40'
              }`}
            >
              <Radio className="w-3 h-3" />
              {streamConnected ? 'SSE ao vivo' : 'Reconectando'}
            </span>
          </div>
          <p className="text-sm text-[#667085] mt-1">
            Esteira contínua de revezamento (1 ticket ativo por vez) com passagem de bastão no SQLite WAL.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <button
            onClick={() => void triggerCycle()}
            disabled={triggerBusy || activeTicket !== null}
            className="flex items-center gap-2 px-3.5 py-2 rounded-lg bg-[#00FFA7] text-[#0C111D] font-semibold text-sm hover:opacity-90 disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
          >
            <Play className="w-4 h-4" />
            {triggerBusy ? 'Disparando...' : 'Disparar Ciclo'}
          </button>
          <button
            onClick={() => void refreshAll()}
            className="flex items-center gap-2 px-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm hover:bg-[#1e2d3d] cursor-pointer"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
            Atualizar
          </button>
        </div>
      </div>

      {error && (
        <div className="p-4 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">
          {error}
        </div>
      )}

      {feedback && (
        <div className="p-3 rounded-lg bg-[#00FFA7]/10 border border-[#00FFA7]/30 text-[#00FFA7] text-sm">
          {feedback}
        </div>
      )}

      {/* Faixa de status da esteira e ticket ativo */}
      <section className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="lg:col-span-2 p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
          <div className="flex items-center justify-between">
            <span className="text-xs uppercase tracking-wider text-[#667085]">
              Ticket Ativo na Esteira
            </span>
            {activeTicket ? (
              <span className="px-2 py-0.5 text-xs rounded-full bg-[#00FFA7]/15 text-[#00FFA7] border border-[#00FFA7]/40">
                Em execução: {deskLabel(activeTicket.currentAgent)}
              </span>
            ) : (
              <span className="px-2 py-0.5 text-xs rounded-full bg-slate-500/15 text-slate-300 border border-slate-500/40">
                Fila livre
              </span>
            )}
          </div>

          {activeTicket ? (
            <div className="space-y-2">
              <div className="text-base font-semibold text-[#F9FAFB]">{activeTicket.title}</div>
              <div className="flex flex-wrap items-center gap-3 text-xs text-[#D0D5DD]">
                <span className="font-mono text-[#667085]">{activeTicket.id}</span>
                <span>Etapa: <strong className="text-[#F9FAFB]">{activeTicket.stage || '—'}</strong></span>
                {activeTicket.track && (
                  <span>Trilha: <strong className="text-[#00FFA7]">{activeTicket.track}</strong></span>
                )}
                <span className="inline-flex items-center gap-1">
                  <RotateCcw className="w-3 h-3 text-amber-400" />
                  Devoluções: {activeTicket.reviewReturns}/2
                </span>
              </div>
            </div>
          ) : (
            <div className="text-sm text-[#D0D5DD]">
              Nenhum ticket bloqueado neste instante.
              {relay && relay.cooldownRemainingSeconds > 0
                ? ` Próximo ciclo automático em ~${relay.cooldownRemainingSeconds}s para preservar cotas LiteLLM.`
                : ' O scheduler iniciará a próxima oportunidade automaticamente ou clique em "Disparar Ciclo".'}
            </div>
          )}
        </div>

        <div className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-2">
          <div className="text-xs uppercase tracking-wider text-[#667085]">Cadência & Cotas</div>
          <div className="flex items-baseline justify-between">
            <span className="text-sm text-[#D0D5DD]">Ciclos concluídos</span>
            <span className="text-2xl font-bold font-mono text-[#F9FAFB]">
              {relay?.cyclesCompleted ?? 0}
            </span>
          </div>
          <div className="flex items-center justify-between text-xs text-[#D0D5DD]">
            <span>Último status</span>
            <span className="font-mono">{relay?.lastStatus ?? 'idle'}</span>
          </div>
          <div className="flex items-center justify-between text-xs text-[#D0D5DD]">
            <span className="inline-flex items-center gap-1">
              <Clock className="w-3.5 h-3.5 text-[#667085]" /> Cooldown
            </span>
            <span className="font-mono">
              {relay && relay.cooldownRemainingSeconds > 0 ? `${relay.cooldownRemainingSeconds}s` : 'Pronto'}
            </span>
          </div>
          {relay?.lastError && (
            <div className="text-xs text-red-300 bg-red-500/10 border border-red-500/30 rounded p-2 break-words">
              {relay.lastError}
            </div>
          )}
        </div>
      </section>

      {/* Destaque da última passagem de bastão */}
      <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-2">
        <div className="text-xs uppercase tracking-wider text-[#667085]">Última Passagem de Bastão</div>
        {latestHandoff ? (
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="space-y-1">
              <div className="flex flex-wrap items-center gap-2 text-sm font-semibold">
                <span className="text-[#D0D5DD]">{deskLabel(latestHandoff.fromAgent)}</span>
                <ArrowRight className="w-4 h-4 text-[#00FFA7]" />
                <span className="text-[#00FFA7]">{deskLabel(latestHandoff.toAgent)}</span>
                {officeStatusBadge(latestHandoff.status)}
                {latestHandoff.attempt > 0 && (
                  <span className="text-xs text-amber-300 font-mono">
                    tentativa #{latestHandoff.attempt}
                  </span>
                )}
              </div>
              <div className="text-sm text-[#F9FAFB]">{latestHandoff.summary}</div>
              <div className="text-xs font-mono text-[#667085]">
                {latestHandoff.ticketTitle} ({latestHandoff.ticketId}) • etapa {latestHandoff.stage}
              </div>
            </div>
            <div className="text-xs font-mono text-[#667085]">{formatTime(latestHandoff.createdAt)}</div>
          </div>
        ) : (
          <div className="text-sm text-[#667085]">
            Nenhuma passagem de bastão registrada ainda.
          </div>
        )}
      </section>

      {/* Mesas do Escritório */}
      <section className="space-y-3">
        <h2 className="text-base font-semibold text-[#D0D5DD]">
          Mesas dos Agentes ({orderedDesks.length})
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
                    <div className="font-semibold text-[#F9FAFB]">{deskLabel(desk.agentName)}</div>
                    <div className="text-xs text-[#667085]">{desk.role}</div>
                  </div>
                  {officeStatusBadge(desk.status)}
                </div>

                <div className="text-xs font-mono text-[#00FFA7]/90">
                  {desk.modelAlias || 'modelo dinâmico'}
                </div>

                <div className="p-2.5 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1 min-h-[74px]">
                  {desk.ticketTitle ? (
                    <div className="text-xs font-medium text-[#F9FAFB] truncate" title={desk.ticketTitle}>
                      {desk.ticketTitle}
                    </div>
                  ) : (
                    <div className="text-xs text-[#667085]">Sem ticket atribuído</div>
                  )}
                  <div className="text-xs text-[#D0D5DD] line-clamp-2">
                    {desk.lastHandoffSummary || 'Aguardando próximo bastão na fila.'}
                  </div>
                </div>

                <div className="flex items-center justify-between text-[11px] font-mono text-[#667085]">
                  <span>{desk.stage || 'livre'}</span>
                  <span>{formatTime(desk.updatedAt)}</span>
                </div>
              </div>
            )
          })}
        </div>
      </section>

      {/* Aprovações Pendentes */}
      {approvals.length > 0 && (
        <section className="space-y-3">
          <div className="flex items-center gap-2">
            <ShieldCheck className="w-5 h-5 text-amber-400" />
            <h2 className="text-base font-semibold text-[#D0D5DD]">
              Aprovações Pendentes ({approvals.length})
            </h2>
          </div>
          <div className="space-y-3">
            {approvals.map((item) => (
              <ApprovalCard
                key={item.id}
                approval={item}
                onDecided={() => void refreshAll()}
              />
            ))}
          </div>
        </section>
      )}

      {/* Feed recente de passagens de bastão */}
      <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
        <div className="flex items-center justify-between">
          <h2 className="text-sm font-semibold text-[#D0D5DD]">
            Histórico Recente de Bastões ({handoffs.length})
          </h2>
        </div>
        {handoffs.length === 0 ? (
          <div className="text-sm text-[#667085]">Sem eventos registrados.</div>
        ) : (
          <div className="space-y-2 max-h-96 overflow-y-auto pr-1">
            {handoffs.map((item) => (
              <div
                key={item.id}
                className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] flex flex-wrap items-start justify-between gap-3"
              >
                <div className="space-y-1 min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2 text-xs font-medium">
                    <span className="text-[#D0D5DD]">{deskLabel(item.fromAgent)}</span>
                    <ArrowRight className="w-3.5 h-3.5 text-[#00FFA7]" />
                    <span className="text-[#00FFA7]">{deskLabel(item.toAgent)}</span>
                    {officeStatusBadge(item.status)}
                    <span className="font-mono text-[#667085]">{item.stage}</span>
                  </div>
                  <div className="text-sm text-[#F9FAFB] break-words">{item.summary}</div>
                  <div className="text-[11px] font-mono text-[#667085]">
                    {item.ticketTitle} • {item.ticketId}
                  </div>
                </div>
                <div className="text-xs font-mono text-[#667085] shrink-0">
                  {formatTime(item.createdAt)}
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  )
}
