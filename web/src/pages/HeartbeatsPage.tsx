import { useEffect, useState } from 'react'
import { Play, RefreshCw } from 'lucide-react'
import { ApiError, apiClient, type Heartbeat, type HeartbeatTrigger } from '../api/client'

const triggerLabel: Record<HeartbeatTrigger, string> = {
  interval: 'Intervalo',
  new_task: 'Nova tarefa',
  mention: 'Menção',
  manual: 'Manual',
  approval_decision: 'Decisão de aprovação',
}

function errorText(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return `Não autorizado (${err.code}): token local ausente ou expirado.`
    if (err.status === 409) return `Não foi possível disparar (${err.code}): ${err.message}`
    return `${err.message} (${err.code})`
  }
  return err instanceof Error ? err.message : 'Erro desconhecido.'
}

export function HeartbeatsPage() {
  const [items, setItems] = useState<Heartbeat[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    setError(null)
    try {
      const res = await apiClient.getHeartbeats()
      setItems(res.heartbeats)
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
      setMessage(`Heartbeat "${res.name}" disparado (${res.status}) em ${res.triggeredAt}.`)
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold">Heartbeats</h1>
          <p className="text-sm text-[#667085]">
            Rotinas e gatilhos definidos em <code>config/heartbeats.yaml</code>.
          </p>
        </div>
        <button
          onClick={() => void load()}
          className="flex items-center gap-2 px-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm hover:bg-[#1e2d3d] cursor-pointer"
        >
          <RefreshCw className="w-4 h-4" /> Atualizar
        </button>
      </div>

      {error && (
        <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">{error}</div>
      )}
      {message && (
        <div className="p-3 rounded-lg bg-[#00FFA7]/10 border border-[#00FFA7]/40 text-[#00FFA7] text-sm">
          {message}
        </div>
      )}

      <section className="rounded-xl bg-[#182230] border border-[#344054] overflow-x-auto">
        {items.length === 0 ? (
          <div className="p-6 text-sm text-[#667085] text-center">Nenhum heartbeat configurado.</div>
        ) : (
          <table className="w-full text-sm">
            <thead className="bg-[#0a0f1a] text-[#667085] text-xs uppercase">
              <tr>
                <th className="px-4 py-2.5 text-left">Nome</th>
                <th className="px-4 py-2.5 text-left">Gatilho</th>
                <th className="px-4 py-2.5 text-left">Agenda</th>
                <th className="px-4 py-2.5 text-left">Agente</th>
                <th className="px-4 py-2.5 text-right">maxTurns</th>
                <th className="px-4 py-2.5 text-right">timeout (s)</th>
                <th className="px-4 py-2.5 text-left">Último status</th>
                <th className="px-4 py-2.5 text-right">Ação</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#344054]">
              {items.map((hb) => (
                <tr key={hb.name} className="hover:bg-[#1e2d3d]">
                  <td className="px-4 py-2.5">
                    <div className="font-mono text-xs">{hb.name}</div>
                    {!hb.enabled && (
                      <span className="text-[11px] text-slate-400">desabilitado</span>
                    )}
                  </td>
                  <td className="px-4 py-2.5">{triggerLabel[hb.trigger] ?? hb.trigger}</td>
                  <td className="px-4 py-2.5 text-xs text-[#D0D5DD]">{hb.schedule}</td>
                  <td className="px-4 py-2.5">{hb.agentName}</td>
                  <td className="px-4 py-2.5 text-right">{hb.maxTurns}</td>
                  <td className="px-4 py-2.5 text-right">{hb.timeoutSeconds}</td>
                  <td className="px-4 py-2.5 text-xs">
                    <div>{hb.lastStatus ?? 'nunca executado'}</div>
                    <div className="text-[#667085]">{hb.lastRunAt ?? ''}</div>
                  </td>
                  <td className="px-4 py-2.5 text-right">
                    <button
                      disabled={!hb.enabled || busy === hb.name}
                      onClick={() => void trigger(hb.name)}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#00FFA7] text-[#0C111D] text-xs font-semibold disabled:opacity-40 cursor-pointer"
                    >
                      <Play className="w-3.5 h-3.5" /> Disparar agora
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  )
}
