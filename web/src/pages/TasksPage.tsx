import { useEffect, useState } from 'react'
import { Lock, Plus, RefreshCw } from 'lucide-react'
import {
  ApiError,
  apiClient,
  type AgentSummary,
  type Task,
  type TaskPriority,
  type TaskStatus,
} from '../api/client'

const STATUSES: Array<{ value: TaskStatus; label: string }> = [
  { value: 'todo', label: 'A fazer' },
  { value: 'in_progress', label: 'Em andamento' },
  { value: 'blocked', label: 'Bloqueada' },
  { value: 'done', label: 'Concluída' },
]
const PRIORITIES: Array<{ value: TaskPriority; label: string }> = [
  { value: 'low', label: 'Baixa' },
  { value: 'medium', label: 'Média' },
  { value: 'high', label: 'Alta' },
]

const priorityCls: Record<TaskPriority, string> = {
  low: 'text-slate-300 border-slate-500/40 bg-slate-500/10',
  medium: 'text-sky-300 border-sky-500/40 bg-sky-500/10',
  high: 'text-red-300 border-red-500/40 bg-red-500/10',
}

function errorText(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return `Não autorizado (${err.code}): token local ausente ou expirado.`
    if (err.status === 409) return `Conflito (${err.code}): ${err.message}`
    return `${err.message} (${err.code})`
  }
  return err instanceof Error ? err.message : 'Erro desconhecido.'
}

export function TasksPage() {
  const [tasks, setTasks] = useState<Task[]>([])
  const [filter, setFilter] = useState<TaskStatus | 'all'>('all')
  const [selected, setSelected] = useState<Task | null>(null)
  const [agents, setAgents] = useState<AgentSummary[]>([])
  const [title, setTitle] = useState('')
  const [description, setDescription] = useState('')
  const [priority, setPriority] = useState<TaskPriority>('medium')
  const [assignedAgent, setAssignedAgent] = useState('')
  const [error, setError] = useState<string | null>(null)

  const load = async (f: TaskStatus | 'all' = filter) => {
    setError(null)
    try {
      const res = await apiClient.getTasks(f === 'all' ? undefined : f)
      setTasks(res.tasks)
      setSelected((cur) => (cur ? (res.tasks.find((t) => t.id === cur.id) ?? cur) : null))
    } catch (err) {
      setError(errorText(err))
    }
  }

  useEffect(() => {
    void load(filter)
  }, [filter])

  useEffect(() => {
    apiClient
      .getAgents()
      .then((r) => setAgents(r.agents))
      .catch(() => setAgents([]))
  }, [])

  const create = async () => {
    if (!title.trim()) return
    setError(null)
    try {
      const created = await apiClient.createTask({
        title: title.trim(),
        description: description.trim() || undefined,
        priority,
        assignedAgent: assignedAgent || undefined,
      })
      setTitle('')
      setDescription('')
      setSelected(created)
      await load()
    } catch (err) {
      setError(errorText(err))
    }
  }

  const patch = async (id: string, change: Parameters<typeof apiClient.updateTask>[1]) => {
    setError(null)
    try {
      const updated = await apiClient.updateTask(id, change)
      setSelected(updated)
      await load()
    } catch (err) {
      setError(errorText(err))
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold">Tarefas</h1>
          <p className="text-sm text-[#667085]">Tickets da fábrica com trava de execução por agente.</p>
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

      <form
        onSubmit={(e) => {
          e.preventDefault()
          void create()
        }}
        className="p-4 rounded-xl bg-[#182230] border border-[#344054] grid grid-cols-1 md:grid-cols-12 gap-3"
      >
        <input
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="Título da tarefa"
          className="md:col-span-4 px-3 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-sm focus:outline-none focus:border-[#00FFA7]"
        />
        <input
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="Descrição (opcional)"
          className="md:col-span-3 px-3 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-sm focus:outline-none focus:border-[#00FFA7]"
        />
        <select
          value={priority}
          onChange={(e) => setPriority(e.target.value as TaskPriority)}
          className="md:col-span-1 px-2 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-sm"
        >
          {PRIORITIES.map((p) => (
            <option key={p.value} value={p.value}>
              {p.label}
            </option>
          ))}
        </select>
        <select
          value={assignedAgent}
          onChange={(e) => setAssignedAgent(e.target.value)}
          className="md:col-span-2 px-2 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-sm"
        >
          <option value="">Sem agente</option>
          {agents.map((a) => (
            <option key={a.name} value={a.name}>
              {a.name}
            </option>
          ))}
        </select>
        <button
          type="submit"
          disabled={!title.trim()}
          className="md:col-span-2 flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg bg-[#00FFA7] text-[#0C111D] text-sm font-semibold disabled:opacity-50 cursor-pointer"
        >
          <Plus className="w-4 h-4" /> Criar
        </button>
      </form>

      <div className="flex flex-wrap gap-1.5 bg-[#182230] p-1 rounded-lg border border-[#344054] w-fit">
        {[{ value: 'all' as const, label: 'Todas' }, ...STATUSES].map((s) => (
          <button
            key={s.value}
            onClick={() => setFilter(s.value)}
            className={`px-3 py-1.5 rounded-md text-xs font-medium cursor-pointer ${
              filter === s.value ? 'bg-[#1a2744] text-[#00FFA7]' : 'text-[#D0D5DD] hover:text-[#F9FAFB]'
            }`}
          >
            {s.label}
          </button>
        ))}
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-2 space-y-2">
          {tasks.length === 0 ? (
            <div className="p-6 rounded-xl bg-[#182230] border border-[#344054] text-sm text-[#667085] text-center">
              Nenhuma tarefa encontrada.
            </div>
          ) : (
            tasks.map((t) => (
              <button
                key={t.id}
                onClick={() => setSelected(t)}
                className={`w-full text-left p-3.5 rounded-xl border cursor-pointer transition-colors ${
                  selected?.id === t.id
                    ? 'bg-[#1a2744] border-[#00FFA7]/50'
                    : 'bg-[#182230] border-[#344054] hover:bg-[#1e2d3d]'
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="font-semibold text-sm truncate">{t.title}</div>
                  <div className="flex items-center gap-2 shrink-0">
                    {t.lockedBy && <Lock className="w-3.5 h-3.5 text-amber-400" />}
                    <span className={`px-2 py-0.5 text-[11px] rounded-full border ${priorityCls[t.priority]}`}>
                      {PRIORITIES.find((p) => p.value === t.priority)?.label}
                    </span>
                    <span className="px-2 py-0.5 text-[11px] rounded-full bg-[#0C111D] border border-[#344054]">
                      {STATUSES.find((s) => s.value === t.status)?.label}
                    </span>
                  </div>
                </div>
                <div className="text-xs text-[#667085] mt-1 font-mono">
                  {t.id} • {t.assignedAgent ?? 'sem agente'}
                </div>
              </button>
            ))
          )}
        </div>

        <div className="lg:col-span-1">
          {selected ? (
            <div className="p-5 rounded-xl bg-[#182230] border border-[#344054] space-y-4">
              <div>
                <h2 className="text-lg font-bold">{selected.title}</h2>
                <div className="text-xs font-mono text-[#667085]">{selected.id}</div>
              </div>
              {selected.description && <p className="text-sm text-[#D0D5DD]">{selected.description}</p>}

              <div className="space-y-2">
                <label className="text-xs text-[#667085]">Status</label>
                <select
                  value={selected.status}
                  onChange={(e) => void patch(selected.id, { status: e.target.value as TaskStatus })}
                  className="w-full px-3 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-sm"
                >
                  {STATUSES.map((s) => (
                    <option key={s.value} value={s.value}>
                      {s.label}
                    </option>
                  ))}
                </select>
                <label className="text-xs text-[#667085]">Prioridade</label>
                <select
                  value={selected.priority}
                  onChange={(e) => void patch(selected.id, { priority: e.target.value as TaskPriority })}
                  className="w-full px-3 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-sm"
                >
                  {PRIORITIES.map((p) => (
                    <option key={p.value} value={p.value}>
                      {p.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] text-xs space-y-1">
                <div className="flex items-center gap-1.5 text-[#D0D5DD] font-semibold">
                  <Lock className="w-3.5 h-3.5" /> Trava de execução
                </div>
                {selected.lockedBy ? (
                  <>
                    <div>Travada por: <span className="font-mono text-amber-300">{selected.lockedBy}</span></div>
                    <div className="text-[#667085]">Desde: {selected.lockedAt ?? '—'}</div>
                  </>
                ) : (
                  <div className="text-[#667085]">Livre.</div>
                )}
              </div>

              <div className="text-[11px] text-[#667085]">
                Criada: {selected.createdAt} • Atualizada: {selected.updatedAt}
              </div>
            </div>
          ) : (
            <div className="p-8 rounded-xl bg-[#182230] border border-[#344054] text-center text-sm text-[#667085]">
              Selecione uma tarefa para ver detalhes.
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
