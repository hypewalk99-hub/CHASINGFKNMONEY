import { useEffect, useState } from 'react'
import { Bot, RefreshCw } from 'lucide-react'
import {
  apiClient,
  type ActiveAgentSession,
  type AgentDetail,
  type AgentSummary,
} from '../api/client'

export function AgentsPage() {
  const [agents, setAgents] = useState<AgentSummary[]>([])
  const [active, setActive] = useState<ActiveAgentSession[]>([])
  const [selected, setSelected] = useState<AgentDetail | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    setLoading(true)
    setError(null)
    try {
      const [listRes, activeRes] = await Promise.all([
        apiClient.getAgents(),
        apiClient.getActiveAgents(),
      ])
      setAgents(listRes.agents)
      setActive(activeRes.active)
      if (listRes.agents.length > 0 && !selected) {
        const detail = await apiClient.getAgentDetail(listRes.agents[0].name)
        setSelected(detail)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao carregar agentes.')
    } finally {
      setLoading(false)
    }
  }

  const selectAgent = async (name: string) => {
    try {
      const detail = await apiClient.getAgentDetail(name)
      setSelected(detail)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao carregar detalhes do agente.')
    }
  }

  useEffect(() => {
    void load()
  }, [])

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold">Agentes</h1>
          <p className="text-sm text-[#667085]">
            Execuções ativas (incluindo pausas RequestInput) e catálogo de agentes da fábrica.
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

      <section className="rounded-xl bg-[#182230] border border-[#344054] p-4 space-y-3">
        <h2 className="text-sm font-semibold text-[#D0D5DD]">Sessões Ativas ({active.length})</h2>
        {active.length === 0 ? (
          <div className="text-sm text-[#667085]">Nenhum agente em execução ou aguardando entrada no momento.</div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {active.map((item) => (
              <div
                key={item.sessionId}
                className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] flex items-center justify-between"
              >
                <div>
                  <div className="font-semibold text-sm">{item.agentName}</div>
                  <div className="text-xs font-mono text-[#667085]">{item.sessionId}</div>
                </div>
                <div className="text-right">
                  <span className="px-2 py-0.5 text-xs rounded-full bg-[#00FFA7]/15 text-[#00FFA7] border border-[#00FFA7]/40">
                    {item.waitingForInput ? 'Aguardando Aprovação' : item.status}
                  </span>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-1 space-y-2">
          <h2 className="text-sm font-semibold text-[#D0D5DD]">Catálogo ({agents.length})</h2>
          {agents.map((ag) => (
            <button
              key={ag.name}
              onClick={() => void selectAgent(ag.name)}
              className={`w-full text-left p-3.5 rounded-xl border transition-colors cursor-pointer ${
                selected?.name === ag.name
                  ? 'bg-[#1a2744] border-[#00FFA7]/50'
                  : 'bg-[#182230] border-[#344054] hover:bg-[#1e2d3d]'
              }`}
            >
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2 font-semibold text-sm">
                  <Bot className="w-4 h-4 text-[#00FFA7]" />
                  <span>{ag.name}</span>
                </div>
                <span className="text-xs text-[#667085]">{ag.status}</span>
              </div>
              <div className="text-xs text-[#D0D5DD] mt-1">{ag.role}</div>
              <div className="text-[11px] font-mono text-[#667085] mt-1">
                {ag.modelAlias} • {ag.skillsCount} skills
              </div>
            </button>
          ))}
        </div>

        <div className="lg:col-span-2">
          {selected ? (
            <div className="p-5 rounded-xl bg-[#182230] border border-[#344054] space-y-4">
              <div className="flex items-center justify-between border-b border-[#344054] pb-3">
                <div>
                  <h3 className="text-lg font-bold">{selected.name}</h3>
                  <p className="text-sm text-[#D0D5DD]">{selected.role}</p>
                </div>
                <span className="px-2.5 py-1 text-xs rounded-full bg-[#0C111D] border border-[#344054]">
                  {selected.status}
                </span>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-sm">
                <div>
                  <div className="text-xs text-[#667085] mb-1">Alias Principal</div>
                  <div className="font-mono text-[#00FFA7]">{selected.modelAlias}</div>
                </div>
                <div>
                  <div className="text-xs text-[#667085] mb-1">Fallbacks</div>
                  <div className="flex flex-wrap gap-1">
                    {selected.fallbackAliases.length > 0 ? (
                      selected.fallbackAliases.map((fb) => (
                        <span
                          key={fb}
                          className="px-2 py-0.5 text-xs font-mono rounded bg-[#0C111D] border border-[#344054]"
                        >
                          {fb}
                        </span>
                      ))
                    ) : (
                      <span className="text-[#667085]">—</span>
                    )}
                  </div>
                </div>
              </div>

              <div>
                <div className="text-xs text-[#667085] mb-1.5">Skills Associadas</div>
                <div className="flex flex-wrap gap-1.5">
                  {selected.skills.length > 0 ? (
                    selected.skills.map((sk) => (
                      <span
                        key={sk}
                        className="px-2.5 py-1 text-xs rounded-md bg-[#0C111D] border border-[#344054] text-[#D0D5DD]"
                      >
                        {sk}
                      </span>
                    ))
                  ) : (
                    <span className="text-xs text-[#667085]">Nenhuma skill vinculada.</span>
                  )}
                </div>
              </div>

              <div>
                <div className="text-xs text-[#667085] mb-1.5">Execuções Recentes</div>
                {selected.recentRuns.length === 0 ? (
                  <div className="text-xs text-[#667085]">Sem execuções recentes registradas.</div>
                ) : (
                  <div className="space-y-1.5">
                    {selected.recentRuns.map((run, idx) => (
                      <div
                        key={run.sessionId ?? idx}
                        className="p-2.5 rounded bg-[#0C111D] border border-[#344054] text-xs flex justify-between"
                      >
                        <span className="font-mono">{run.sessionId ?? `run-${idx}`}</span>
                        <span className="text-[#D0D5DD]">{run.status ?? '—'}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          ) : (
            <div className="p-8 rounded-xl bg-[#182230] border border-[#344054] text-center text-sm text-[#667085]">
              Selecione um agente para visualizar os detalhes.
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
