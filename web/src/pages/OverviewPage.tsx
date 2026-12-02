import { useEffect, useState } from 'react'
import { RefreshCw, Server } from 'lucide-react'
import { apiClient, type OverviewResponse, type ServiceStatus } from '../api/client'

function statusBadge(status: ServiceStatus | 'ok' | 'degraded') {
  const map: Record<string, { label: string; cls: string }> = {
    ok: { label: 'Operacional', cls: 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/40' },
    degraded: { label: 'Degradado', cls: 'bg-amber-500/15 text-amber-400 border-amber-500/40' },
    offline: { label: 'Offline', cls: 'bg-red-500/15 text-red-400 border-red-500/40' },
    disabled: { label: 'Desabilitado', cls: 'bg-slate-500/15 text-slate-400 border-slate-500/40' },
  }
  const item = map[status] ?? map.offline
  return (
    <span className={`px-2.5 py-0.5 text-xs font-medium rounded-full border ${item.cls}`}>
      {item.label}
    </span>
  )
}

function formatUptime(seconds: number): string {
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  const s = seconds % 60
  return `${h}h ${m}m ${s}s`
}

export function OverviewPage() {
  const [data, setData] = useState<OverviewResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await apiClient.getOverview()
      setData(res)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao carregar visão geral.')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold">Visão Geral</h1>
          <p className="text-sm text-[#667085]">
            Saúde operacional da fábrica local, serviços dependentes e sessões recentes.
          </p>
        </div>
        <button
          onClick={() => void load()}
          className="flex items-center gap-2 px-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm hover:bg-[#1e2d3d] cursor-pointer"
        >
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} />
          Atualizar
        </button>
      </div>

      {error && (
        <div className="p-4 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">
          {error}
        </div>
      )}

      {data && (
        <>
          <div className="flex flex-wrap items-center gap-4 p-4 rounded-xl bg-[#182230] border border-[#344054]">
            <div className="flex items-center gap-2">
              <span className="text-sm text-[#D0D5DD]">Status Global:</span>
              {statusBadge(data.status)}
            </div>
            <div className="text-sm text-[#D0D5DD]">
              Tempo ativo: <span className="font-mono text-[#F9FAFB]">{formatUptime(data.uptimeSeconds)}</span>
            </div>
          </div>

          <section className="space-y-3">
            <h2 className="text-base font-semibold text-[#D0D5DD]">Serviços Supervisionados</h2>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <div className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-2">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2 font-semibold">
                    <Server className="w-4 h-4 text-[#00FFA7]" />
                    <span>LiteLLM Proxy (:4000)</span>
                  </div>
                  {statusBadge(data.services.litellm.status)}
                </div>
                <div className="text-xs text-[#667085]">
                  URL: {data.services.litellm.url ?? '—'}
                </div>
                <div className="text-xs text-[#D0D5DD]">
                  Latência:{' '}
                  {data.services.litellm.latencyMs !== null
                    ? `${data.services.litellm.latencyMs} ms`
                    : '—'}
                </div>
              </div>

              <div className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-2">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2 font-semibold">
                    <Server className="w-4 h-4 text-[#00FFA7]" />
                    <span>Ollama Local</span>
                  </div>
                  {statusBadge(data.services.ollama.status)}
                </div>
                <div className="text-xs text-[#667085]">
                  URL: {data.services.ollama.url ?? '—'}
                </div>
                <div className="text-xs text-[#D0D5DD]">
                  Latência:{' '}
                  {data.services.ollama.latencyMs !== null
                    ? `${data.services.ollama.latencyMs} ms`
                    : '—'}
                </div>
                <div className="flex flex-wrap gap-1 pt-1">
                  {(data.services.ollama.models ?? []).length > 0 ? (
                    data.services.ollama.models?.map((m) => (
                      <span
                        key={m}
                        className="px-2 py-0.5 text-[11px] rounded bg-[#0C111D] border border-[#344054] text-[#D0D5DD]"
                      >
                        {m}
                      </span>
                    ))
                  ) : (
                    <span className="text-xs text-[#667085]">Nenhum modelo listado</span>
                  )}
                </div>
              </div>

              <div className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-2">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2 font-semibold">
                    <Server className="w-4 h-4 text-[#00FFA7]" />
                    <span>Arize Phoenix (OTLP)</span>
                  </div>
                  {statusBadge(data.services.phoenix.status)}
                </div>
                <div className="text-xs text-[#667085]">
                  URL: {data.services.phoenix.url ?? 'Desabilitado'}
                </div>
                <div className="text-xs text-[#D0D5DD]">
                  Latência:{' '}
                  {data.services.phoenix.latencyMs !== null
                    ? `${data.services.phoenix.latencyMs} ms`
                    : '—'}
                </div>
              </div>
            </div>
          </section>

          <section className="grid grid-cols-2 md:grid-cols-5 gap-4">
            {[
              { label: 'Agentes Ativos', value: data.metrics.activeAgents },
              { label: 'Aprovações Pendentes', value: data.metrics.pendingApprovals },
              { label: 'Skills Totais', value: data.metrics.totalSkills },
              { label: 'Entradas de Memória', value: data.metrics.memoryEntries },
              { label: 'Custo Hoje (USD)', value: `$${data.metrics.todayCostUsd.toFixed(4)}` },
            ].map((card) => (
              <div
                key={card.label}
                className="p-4 rounded-xl bg-[#182230] border border-[#344054] space-y-1"
              >
                <div className="text-xs text-[#667085]">{card.label}</div>
                <div className="text-2xl font-bold text-[#F9FAFB]">{card.value}</div>
              </div>
            ))}
          </section>

          <section className="rounded-xl bg-[#182230] border border-[#344054] overflow-hidden">
            <div className="px-4 py-3 border-b border-[#344054] font-semibold text-sm">
              Sessões Recentes
            </div>
            {data.recentSessions.length === 0 ? (
              <div className="p-4 text-sm text-[#667085]">Nenhuma sessão registrada ainda.</div>
            ) : (
              <table className="w-full text-sm">
                <thead className="bg-[#0a0f1a] text-[#667085] text-xs uppercase">
                  <tr>
                    <th className="px-4 py-2.5 text-left">Sessão</th>
                    <th className="px-4 py-2.5 text-left">Usuário</th>
                    <th className="px-4 py-2.5 text-left">Status</th>
                    <th className="px-4 py-2.5 text-left">Atualizado em</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#344054]">
                  {data.recentSessions.map((s) => (
                    <tr key={s.sessionId} className="hover:bg-[#1e2d3d]">
                      <td className="px-4 py-2.5 font-mono text-xs">{s.sessionId}</td>
                      <td className="px-4 py-2.5 text-[#D0D5DD]">{s.userId}</td>
                      <td className="px-4 py-2.5">{s.status}</td>
                      <td className="px-4 py-2.5 text-xs text-[#667085]">{s.updatedAt}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
        </>
      )}
    </div>
  )
}
