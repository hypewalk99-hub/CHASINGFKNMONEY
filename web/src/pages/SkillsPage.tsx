import { useEffect, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { BookOpen } from 'lucide-react'
import { apiClient, type SkillDetail, type SkillSummary } from '../api/client'

export function SkillsPage() {
  const [sourceFilter, setSourceFilter] = useState<'all' | 'factory' | 'agents'>('all')
  const [skills, setSkills] = useState<SkillSummary[]>([])
  const [selected, setSelected] = useState<SkillDetail | null>(null)
  const [error, setError] = useState<string | null>(null)

  const loadSkills = async (filter: 'all' | 'factory' | 'agents') => {
    setError(null)
    try {
      const res = await apiClient.getSkills(filter === 'all' ? undefined : filter)
      setSkills(res.skills)
      if (res.skills.length > 0) {
        const detail = await apiClient.getSkillDetail(res.skills[0].name)
        setSelected(detail)
      } else {
        setSelected(null)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao carregar skills.')
    }
  }

  useEffect(() => {
    void loadSkills(sourceFilter)
  }, [sourceFilter])

  const openSkill = async (name: string) => {
    try {
      const detail = await apiClient.getSkillDetail(name)
      setSelected(detail)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao ler skill.')
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Skills</h1>
          <p className="text-sm text-[#667085]">
            Catálogo unificado de <code>src/factory/skills/</code> e <code>.agents/skills/</code>.
          </p>
        </div>

        <div className="flex items-center gap-1.5 bg-[#182230] p-1 rounded-lg border border-[#344054]">
          {(['all', 'factory', 'agents'] as const).map((tab) => (
            <button
              key={tab}
              onClick={() => setSourceFilter(tab)}
              className={`px-3 py-1.5 rounded-md text-xs font-medium cursor-pointer ${
                sourceFilter === tab
                  ? 'bg-[#1a2744] text-[#00FFA7]'
                  : 'text-[#D0D5DD] hover:text-[#F9FAFB]'
              }`}
            >
              {tab === 'all' ? 'Todas' : tab === 'factory' ? 'Fábrica' : 'Agentes'}
            </button>
          ))}
        </div>
      </div>

      {error && (
        <div className="p-4 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-1 space-y-2 max-h-[75vh] overflow-y-auto pr-1">
          {skills.map((sk) => (
            <button
              key={`${sk.source}:${sk.name}`}
              onClick={() => void openSkill(sk.name)}
              className={`w-full text-left p-3.5 rounded-xl border transition-colors cursor-pointer ${
                selected?.name === sk.name
                  ? 'bg-[#1a2744] border-[#00FFA7]/50'
                  : 'bg-[#182230] border-[#344054] hover:bg-[#1e2d3d]'
              }`}
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 font-semibold text-sm truncate">
                  <BookOpen className="w-4 h-4 text-[#00FFA7] shrink-0" />
                  <span className="truncate">{sk.name}</span>
                </div>
                <span className="px-2 py-0.5 text-[10px] rounded bg-[#0C111D] border border-[#344054] uppercase">
                  {sk.source}
                </span>
              </div>
              <div className="text-xs text-[#D0D5DD] mt-1 line-clamp-2">{sk.description}</div>
            </button>
          ))}
        </div>

        <div className="lg:col-span-2">
          {selected ? (
            <div className="p-5 rounded-xl bg-[#182230] border border-[#344054] space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#344054] pb-3">
                <div>
                  <h2 className="text-lg font-bold">{selected.name}</h2>
                  <div className="text-xs font-mono text-[#667085]">{selected.path}</div>
                </div>
                <div className="flex flex-wrap gap-1">
                  {selected.files.map((f) => (
                    <span
                      key={f}
                      className="px-2 py-0.5 text-xs font-mono rounded bg-[#0C111D] border border-[#344054]"
                    >
                      {f}
                    </span>
                  ))}
                </div>
              </div>

              <div className="markdown-content text-sm max-h-[65vh] overflow-y-auto pr-2">
                <Markdown remarkPlugins={[remarkGfm]}>{selected.content}</Markdown>
              </div>
            </div>
          ) : (
            <div className="p-8 rounded-xl bg-[#182230] border border-[#344054] text-center text-sm text-[#667085]">
              Selecione uma skill para ler seu conteúdo.
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
