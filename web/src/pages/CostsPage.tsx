import { useEffect, useState } from 'react'
import { RefreshCw } from 'lucide-react'
import {
  apiClient,
  type CostsSummaryResponse,
  type DailyCostsResponse,
  type ImageCostsResponse,
} from '../api/client'

export function CostsPage() {
  const [summary, setSummary] = useState<CostsSummaryResponse | null>(null)
  const [daily, setDaily] = useState<DailyCostsResponse | null>(null)
  const [imageCosts, setImageCosts] = useState<ImageCostsResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    setLoading(true)
    setError(null)
    try {
      const [c, d, img] = await Promise.all([
        apiClient.getCosts(30),
        apiClient.getDailyCosts(14),
        apiClient.getImageCosts(),
      ])
      setSummary(c)
      setDaily(d)
      setImageCosts(img)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao carregar custos e cotas.')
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
          <h1 className="text-2xl font-bold">Custos & Cotas</h1>
          <p className="text-sm text-[#667085]">
            Consumo de tokens, chamadas por alias LiteLLM e rotinas de mídia.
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

      {summary && (
        <>
          <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
            <div className="p-4 rounded-xl bg-[#182230] border border-[#344054]">
              <div className="text-xs text-[#667085]">Custo ({summary.periodDays}d)</div>
              <div className="text-2xl font-bold text-[#00FFA7]">
                ${summary.totalCostUsd.toFixed(4)}
              </div>
            </div>
            <div className="p-4 rounded-xl bg-[#182230] border border-[#344054]">
              <div className="text-xs text-[#667085]">Tokens Totais</div>
              <div className="text-2xl font-bold">{summary.totalTokens.toLocaleString('pt-BR')}</div>
            </div>
            <div className="p-4 rounded-xl bg-[#182230] border border-[#344054]">
              <div className="text-xs text-[#667085]">Requisições</div>
              <div className="text-2xl font-bold">{summary.totalRequests.toLocaleString('pt-BR')}</div>
            </div>
            <div className="p-4 rounded-xl bg-[#182230] border border-[#344054]">
              <div className="text-xs text-[#667085]">Chamadas de Mídia</div>
              <div className="text-2xl font-bold">{imageCosts?.totalCalls ?? 0}</div>
            </div>
          </div>

          <section className="rounded-xl bg-[#182230] border border-[#344054] overflow-hidden">
            <div className="px-4 py-3 border-b border-[#344054] font-semibold text-sm">
              Consumo por Alias LiteLLM
            </div>
            <table className="w-full text-sm">
              <thead className="bg-[#0a0f1a] text-[#667085] text-xs uppercase">
                <tr>
                  <th className="px-4 py-2.5 text-left">Alias</th>
                  <th className="px-4 py-2.5 text-right">Req.</th>
                  <th className="px-4 py-2.5 text-right">Input</th>
                  <th className="px-4 py-2.5 text-right">Output</th>
                  <th className="px-4 py-2.5 text-right">Custo (USD)</th>
                  <th className="px-4 py-2.5 text-center">Cooldown</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#344054]">
                {summary.byAlias.map((row) => (
                  <tr key={row.alias} className="hover:bg-[#1e2d3d]">
                    <td className="px-4 py-2.5 font-mono text-xs">{row.alias}</td>
                    <td className="px-4 py-2.5 text-right">{row.requests}</td>
                    <td className="px-4 py-2.5 text-right">{row.inputTokens.toLocaleString('pt-BR')}</td>
                    <td className="px-4 py-2.5 text-right">{row.outputTokens.toLocaleString('pt-BR')}</td>
                    <td className="px-4 py-2.5 text-right">${row.costUsd.toFixed(4)}</td>
                    <td className="px-4 py-2.5 text-center">
                      {row.cooldownActive ? (
                        <span className="px-2 py-0.5 text-xs rounded-full bg-amber-500/15 text-amber-400 border border-amber-500/40">
                          Em Cooldown
                        </span>
                      ) : (
                        <span className="px-2 py-0.5 text-xs rounded-full bg-[#00FFA7]/15 text-[#00FFA7] border border-[#00FFA7]/40">
                          Ativo
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        </>
      )}

      {daily && (
        <section className="rounded-xl bg-[#182230] border border-[#344054] overflow-hidden">
          <div className="px-4 py-3 border-b border-[#344054] font-semibold text-sm">
            Histórico Diário (14 dias)
          </div>
          {daily.days.length === 0 ? (
            <div className="p-4 text-sm text-[#667085]">Sem dados diários registrados.</div>
          ) : (
            <table className="w-full text-sm">
              <thead className="bg-[#0a0f1a] text-[#667085] text-xs uppercase">
                <tr>
                  <th className="px-4 py-2.5 text-left">Data</th>
                  <th className="px-4 py-2.5 text-right">Requisições</th>
                  <th className="px-4 py-2.5 text-right">Input</th>
                  <th className="px-4 py-2.5 text-right">Output</th>
                  <th className="px-4 py-2.5 text-right">Custo (USD)</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#344054]">
                {daily.days.map((d) => (
                  <tr key={d.date} className="hover:bg-[#1e2d3d]">
                    <td className="px-4 py-2.5 font-mono text-xs">{d.date}</td>
                    <td className="px-4 py-2.5 text-right">{d.requests}</td>
                    <td className="px-4 py-2.5 text-right">{d.inputTokens.toLocaleString('pt-BR')}</td>
                    <td className="px-4 py-2.5 text-right">{d.outputTokens.toLocaleString('pt-BR')}</td>
                    <td className="px-4 py-2.5 text-right">${d.costUsd.toFixed(4)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>
      )}
    </div>
  )
}
