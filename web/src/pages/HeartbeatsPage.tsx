import { useEffect, useMemo, useState } from 'react'
import { Activity, Clock, Play, Power, RefreshCw } from 'lucide-react'
import {
  ApiError,
  apiClient,
  type Heartbeat,
  type HeartbeatTrigger,
  type OfficeDesk,
  type OfficeHandoff,
  type OfficeRelayStatus,
} from '../api/client'
import {
  formatRelativeSeconds,
  friendlyAgentName,
  humanizeSummary,
} from '../office/humanize'

const triggerLabel: Record<HeartbeatTrigger, string> = {
  interval: 'Intervalo',
  new_task: 'Nova tarefa',
  mention: 'Menção',
  manual: 'Manual',
  approval_decision: 'Após sua aprovação',
}

function errorText(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return `Não autorizado (${err.code}): token local ausente ou expirado.`
    if (err.status === 409) return `Não foi possível disparar (${err.code}): ${err.message}`
    return `${err.message} (${err.code})`
  }
  return err instanceof Error ? err.message : 'Erro desconhecido.'
}

function mapAgentAlias(raw: string): string {
  const lower = raw.trim().toLowerCase()
  if (lower === 'triage') return 'triagem'
  if (lower === 'reviewer') return 'revisor'
  if (lower === 'research') return 'pesquisador'
  return lower
}

function formatSchedule(raw: string): string {
  const m = /^(\d+)s$/i.exec(raw.trim())
  if (!m) return raw
  const sec = Number(m[1])
  if (sec >= 86400 && sec % 86400 === 0) return `A cada ${sec / 86400} dia(s)`
  if (sec >= 3600 && sec % 3600 === 0) return `A cada ${sec / 3600}h`
  if (sec >= 60 && sec % 60 === 0) return `A cada ${sec / 60} min`
  return `A cada ${sec}s`
}

function formatClock(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('pt-BR', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

export function HeartbeatsPage() {
  const [items, setItems] = useState<Heartbeat[]>([])
  const [desks, setDesks] = useState<OfficeDesk[]>([])
  const [handoffs, setHandoffs] = useState<OfficeHandoff[]>([])
  const [relay, setRelay] = useState<OfficeRelayStatus | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    setError(null)
    try {
      const [hbRes, activeRes] = await Promise.all([
        apiClient.getHeartbeats(),
        apiClient.getActiveAgents(),
      ])
      setItems(hbRes.heartbeats)
      setDesks(activeRes.desks ?? [])
      setHandoffs(activeRes.handoffs ?? [])
      setRelay(activeRes.relay ?? null)
    } catch (err) {
      setError(errorText(err))
    }
  }

  useEffect(() => {
    void load()
  }, [])

  const trigger = async (name: string) => {
    setBusy(name)
    setError(null)
    setMessage(null)
    try {
      const res = await apiClient.triggerHeartbeat(name)
      setMessage(`Rotina "${res.name}" disparada (${res.status}) em ${formatClock(res.triggeredAt)}.`)
      window.setTimeout(() => void load(), 600)
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(null)
    }
  }

  const toggleEnabled = async (hb: Heartbeat) => {
    setBusy(hb.name)
    setError(null)
    setMessage(null)
    try {
      const updated = await apiClient.updateHeartbeat(hb.name, { enabled: !hb.enabled })
      setMessage(`Rotina "${updated.name}" ${updated.enabled ? 'ligada' : 'desligada'}.`)
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(null)
    }
  }

  const latestOfficeIso = useMemo(() => {
    const candidates: Array<{ iso: string; ms: number }> = []
    const push = (iso: string | null | undefined) => {
      if (!iso) return
      const ms = Date.parse(iso)
      if (Number.isFinite(ms)) candidates.push({ iso, ms })
    }
    push(handoffs[0]?.createdAt)
    push(relay?.updatedAt)
    for (const d of desks) push(d.updatedAt)
    candidates.sort((a, b) => b.ms - a.ms)
    return candidates[0]?.iso ?? null
  }, [handoffs, relay, desks])

  const latestHandoff = handoffs[0] ?? null

  const formatRunStatus = (raw: string | null | undefined): string => {
    switch ((raw || '').toLowerCase()) {
      case 'completed':
        return 'Concluída'
      case 'queued':
        return 'Em execução'
      case 'failed':
        return 'Falhou'
      case 'paused':
        return 'Pausada'
      default:
        return raw || 'Executada pelo painel'
    }
  }

  const resolveRealRun = (hb: Heartbeat): { label: string; time: string; live: boolean } => {
    if (hb.lastRunAt) {
      return {
        label: formatRunStatus(hb.lastStatus),
        time: formatClock(hb.lastRunAt),
        live: hb.lastStatus !== 'failed',
      }
    }
    const alias = mapAgentAlias(hb.agentName)
    if (alias === 'scheduler' && latestOfficeIso) {
      return {
        label: 'Ativo via ciclo automático',
        time: `${formatRelativeSeconds(latestOfficeIso)} (${formatClock(latestOfficeIso)})`,
        live: true,
      }
    }
    const desk = desks.find((d) => d.agentName.toLowerCase() === alias)
    const handoff = handoffs.find(
      (h) => h.fromAgent.toLowerCase() === alias || h.toAgent.toLowerCase() === alias,
    )
    const realIso = desk?.updatedAt || handoff?.createdAt || null
    if (realIso) {
      return {
        label: 'Ativo no Escritório',
        time: `${formatRelativeSeconds(realIso)} (${formatClock(realIso)})`,
        live: true,
      }
    }
    if (hb.trigger === 'manual') {
      return { label: 'Sob demanda (manual)', time: 'Aguardando disparo', live: false }
    }
    return { label: 'Aguardando primeira execução', time: '', live: false }
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Rotinas Automáticas (Heartbeats)</h1>
          <p className="text-sm text-[#667085]">
            Gatilhos de fundo definidos em <code>config/heartbeats.yaml</code>.
          </p>
        </div>
        <button
          onClick={() => void load()}
          className="flex items-center gap-2 px-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm hover:bg-[#1e2d3d] cursor-pointer"
        >
          <RefreshCw className="w-4 h-4" /> Atualizar
        </button>
      </div>

      {/* Última execução real do Escritório */}
      <section className="p-4 rounded-xl bg-[#182230] border border-[#344054] flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-start gap-3 min-w-0">
          <div className="p-2 rounded-lg bg-[#00FFA7]/15 border border-[#00FFA7]/30 text-[#00FFA7] shrink-0">
            <Activity className="w-5 h-5" />
          </div>
          <div className="min-w-0 space-y-1">
            <div className="text-xs uppercase tracking-wider text-[#667085] font-semibold">
              Última execução real do Escritório
            </div>
            {latestOfficeIso ? (
              <>
                <div className="text-sm font-semibold text-[#F9FAFB]">
                  Ativo {formatRelativeSeconds(latestOfficeIso)}{' '}
                  <span className="text-xs font-mono text-[#667085]">({formatClock(latestOfficeIso)})</span>
                </div>
                {latestHandoff && (
                  <div className="text-xs text-[#D0D5DD] truncate">
                    {friendlyAgentName(latestHandoff.fromAgent)} → {friendlyAgentName(latestHandoff.toAgent)}:{' '}
                    {humanizeSummary(latestHandoff.summary, latestHandoff.stage)}
                  </div>
                )}
              </>
            ) : (
              <div className="text-sm text-[#D0D5DD]">
                Nenhuma rodada registrada ainda no Escritório.
              </div>
            )}
          </div>
        </div>

        <div className="flex items-center gap-4 text-xs">
          <div className="px-3 py-1.5 rounded-lg bg-[#0C111D] border border-[#344054]">
            <span className="text-[#667085]">Rodadas concluídas: </span>
            <strong className="font-mono text-[#00FFA7]">{relay?.cyclesCompleted ?? 0}</strong>
          </div>
          <div className="px-3 py-1.5 rounded-lg bg-[#0C111D] border border-[#344054] inline-flex items-center gap-1.5">
            <Clock className="w-3.5 h-3.5 text-[#667085]" />
            <span className="text-[#D0D5DD]">
              {relay && relay.cooldownRemainingSeconds > 0
                ? `Próxima em ${relay.cooldownRemainingSeconds}s`
                : 'Pronto'}
            </span>
          </div>
        </div>
      </section>

      {error && (
        <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">{error}</div>
      )}
      {message && (
        <div className="p-3 rounded-lg bg-[#00FFA7]/10 border border-[#00FFA7]/40 text-[#00FFA7] text-sm">
          {message}
        </div>
      )}

      <section className="rounded-xl bg-[#182230] border border-[#344054] overflow-hidden">
        {items.length === 0 ? (
          <div className="p-6 text-sm text-[#667085] text-center">Nenhum heartbeat configurado.</div>
        ) : (
          <div className="w-full overflow-x-auto">
            <table className="w-full text-sm table-auto">
              <thead className="bg-[#0a0f1a] text-[#667085] text-xs uppercase">
                <tr>
                  <th className="px-4 py-2.5 text-left whitespace-nowrap">Rotina</th>
                  <th className="px-3 py-2.5 text-left whitespace-nowrap">Gatilho</th>
                  <th className="px-3 py-2.5 text-left whitespace-nowrap">Frequência</th>
                  <th className="px-3 py-2.5 text-left whitespace-nowrap">Responsável</th>
                  <th className="px-3 py-2.5 text-left whitespace-nowrap">Limites</th>
                  <th className="px-3 py-2.5 text-left whitespace-nowrap">Última execução</th>
                  <th className="px-4 py-2.5 text-right whitespace-nowrap">Ação</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#344054]">
                {items.map((hb) => {
                  const realRun = resolveRealRun(hb)
                  return (
                    <tr key={hb.name} className="hover:bg-[#1e2d3d]">
                      <td className="px-4 py-2.5 min-w-[140px]">
                        <div className="font-mono text-xs text-[#F9FAFB] break-words">{hb.name}</div>
                        {!hb.enabled && (
                          <span className="text-[11px] text-slate-400">desabilitado</span>
                        )}
                      </td>
                      <td className="px-3 py-2.5 whitespace-nowrap text-xs text-[#D0D5DD]">
                        {triggerLabel[hb.trigger] ?? hb.trigger}
                      </td>
                      <td className="px-3 py-2.5 text-xs text-[#D0D5DD]">
                        {formatSchedule(hb.schedule)}
                      </td>
                      <td className="px-3 py-2.5 text-xs text-[#F9FAFB] whitespace-nowrap">
                        {friendlyAgentName(mapAgentAlias(hb.agentName))}
                      </td>
                      <td className="px-3 py-2.5 text-xs text-[#667085] whitespace-nowrap font-mono">
                        {hb.maxTurns}t • {hb.timeoutSeconds}s
                      </td>
                      <td className="px-3 py-2.5 text-xs min-w-[170px]">
                        <div className={realRun.live ? 'text-[#00FFA7] font-medium' : 'text-[#D0D5DD]'}>
                          {realRun.label}
                        </div>
                        {realRun.time && (
                          <div className="text-[11px] text-[#667085]">{realRun.time}</div>
                        )}
                      </td>
                      <td className="px-4 py-2.5 text-right whitespace-nowrap">
                        <div className="inline-flex items-center gap-2">
                          <button
                            type="button"
                            disabled={busy === hb.name}
                            onClick={() => void toggleEnabled(hb)}
                            className={`inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-xs font-medium cursor-pointer disabled:opacity-40 ${
                              hb.enabled
                                ? 'bg-emerald-500/10 border-emerald-500/40 text-emerald-300 hover:bg-emerald-500/20'
                                : 'bg-[#0C111D] border-[#344054] text-[#98A2B3] hover:bg-[#1e2d3d]'
                            }`}
                          >
                            <Power className="w-3.5 h-3.5" />
                            {hb.enabled ? 'Ligada' : 'Desligada'}
                          </button>
                          <button
                            type="button"
                            disabled={!hb.enabled || busy === hb.name}
                            onClick={() => void trigger(hb.name)}
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#00FFA7] text-[#0C111D] text-xs font-semibold disabled:opacity-40 cursor-pointer"
                          >
                            <Play className="w-3.5 h-3.5" /> Disparar agora
                          </button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  )
}
