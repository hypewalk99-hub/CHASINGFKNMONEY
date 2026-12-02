import { useEffect, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Search } from 'lucide-react'
import { apiClient, type MemoryDetail, type MemoryEntrySummary } from '../api/client'

export function MemoryPage() {
  const [query, setQuery] = useState('')
  const [agentFilter, setAgentFilter] = useState('')
  const [entries, setEntries] = useState<MemoryEntrySummary[]>([])
  const [selected, setSelected] = useState<MemoryDetail | null>(null)
  const [error, setError] = useState<string | null>(null)

  const search = async (q: string, agent: string) => {
    setError(null)
    try {
      if (agent.trim()) {
        const res = await apiClient.getMemoryByAgent(agent.trim())
        setEntries(res.entries)
      } else {
        const res = await apiClient.getMemory(q.trim() || undefined, 50)
        setEntries(res.entries)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao consultar memória.')
    }
  }

  useEffect(() => {
    void search('', '')
  }, [])

  const openEntry = async (filepath: string) => {
    setError(null)
    try {
      const detail = await apiClient.getMemoryFile(filepath)
      setSelected(detail)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao ler entrada de memória.')
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold">Memória</h1>
        <p className="text-sm text-[#667085]">
          Busca híbrida em SQLite WAL + FTS5 / <code>sqlite-vec</code> e filtro por agente.
        </p>
      </div>

      <form
        onSubmit={(e) => {
          e.preventDefault()
          void search(query, agentFilter)
        }}
        className="flex flex-wrap gap-3"
      >
        <div className="relative flex-1 min-w-[220px]">
          <Search className="w-4 h-4 text-[#667085] absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Buscar na memória (q)..."
            className="w-full pl-9 pr-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm text-[#F9FAFB] focus:outline-none focus:border-[#00FFA7]"
          />
        </div>
        <input
          value={agentFilter}
          onChange={(e) => setAgentFilter(e.target.value)}
          placeholder="Filtrar por agente (opcional)"
          className="w-56 px-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm text-[#F9FAFB] focus:outline-none focus:border-[#00FFA7]"
        />
        <button
          type="submit"
          className="px-4 py-2 rounded-lg bg-[#00FFA7] text-[#0C111D] font-semibold text-sm cursor-pointer hover:opacity-90"
        >
          Buscar
        </button>
      </form>

      {error && (
        <div className="p-4 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-1 space-y-2 max-h-[70vh] overflow-y-auto pr-1">
          {entries.length === 0 ? (
            <div className="p-4 rounded-xl bg-[#182230] border border-[#344054] text-sm text-[#667085]">
              Nenhuma entrada encontrada.
            </div>
          ) : (
            entries.map((entry) => (
              <button
                key={entry.id || entry.filepath}
                onClick={() => void openEntry(entry.filepath)}
                className={`w-full text-left p-3.5 rounded-xl border transition-colors cursor-pointer ${
                  selected?.filepath === entry.filepath
                    ? 'bg-[#1a2744] border-[#00FFA7]/50'
                    : 'bg-[#182230] border-[#344054] hover:bg-[#1e2d3d]'
                }`}
              >
                <div className="font-mono text-xs text-[#00FFA7] truncate">{entry.filepath}</div>
                <div className="text-xs text-[#D0D5DD] mt-1 line-clamp-2">{entry.summary}</div>
                <div className="text-[11px] text-[#667085] mt-1">
                  {entry.agentName} • {entry.updatedAt}
                </div>
              </button>
            ))
          )}
        </div>

        <div className="lg:col-span-2">
          {selected ? (
            <div className="p-5 rounded-xl bg-[#182230] border border-[#344054] space-y-3">
              <div className="border-b border-[#344054] pb-3 flex items-center justify-between">
                <div>
                  <div className="font-mono text-sm text-[#00FFA7]">{selected.filepath}</div>
                  <div className="text-xs text-[#667085]">
                    Agente: {selected.agentName} • Atualizado: {selected.updatedAt}
                  </div>
                </div>
              </div>
              <div className="markdown-content text-sm max-h-[65vh] overflow-y-auto pr-2">
                <Markdown remarkPlugins={[remarkGfm]}>{selected.content}</Markdown>
              </div>
            </div>
          ) : (
            <div className="p-8 rounded-xl bg-[#182230] border border-[#344054] text-center text-sm text-[#667085]">
              Selecione uma entrada de memória para leitura.
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
