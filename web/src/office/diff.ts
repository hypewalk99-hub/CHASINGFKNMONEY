export type DiffKind = 'same' | 'add' | 'del'

export interface DiffLine {
  kind: DiffKind
  text: string
}

/**
 * Calcula um diff linha a linha simples e determinístico para visualização executiva.
 */
export function buildLineDiff(beforeText: string, afterText: string, maxLines = 180): DiffLine[] {
  const a = (beforeText || '').replace(/\r\n/g, '\n').split('\n')
  const b = (afterText || '').replace(/\r\n/g, '\n').split('\n')

  if (!beforeText.trim()) {
    return b.slice(0, maxLines).map((text) => ({ kind: 'add' as const, text }))
  }

  // Fallback linear para arquivos muito longos
  if (a.length * b.length > 40_000) {
    const out: DiffLine[] = []
    for (const line of a.slice(0, Math.floor(maxLines / 2))) out.push({ kind: 'del', text: line })
    for (const line of b.slice(0, Math.floor(maxLines / 2))) out.push({ kind: 'add', text: line })
    return out
  }

  const m = a.length
  const n = b.length
  const dp: number[][] = Array.from({ length: m + 1 }, () => new Array<number>(n + 1).fill(0))
  for (let i = m - 1; i >= 0; i -= 1) {
    for (let j = n - 1; j >= 0; j -= 1) {
      dp[i][j] = a[i] === b[j] ? 1 + dp[i + 1][j + 1] : Math.max(dp[i + 1][j], dp[i][j + 1])
    }
  }

  const full: DiffLine[] = []
  let i = 0
  let j = 0
  while (i < m && j < n) {
    if (a[i] === b[j]) {
      full.push({ kind: 'same', text: a[i] })
      i += 1
      j += 1
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      full.push({ kind: 'del', text: a[i] })
      i += 1
    } else {
      full.push({ kind: 'add', text: b[j] })
      j += 1
    }
  }
  while (i < m) {
    full.push({ kind: 'del', text: a[i] })
    i += 1
  }
  while (j < n) {
    full.push({ kind: 'add', text: b[j] })
    j += 1
  }

  // Mantém apenas linhas alteradas + 2 linhas de contexto ao redor
  const keep = new Array<boolean>(full.length).fill(false)
  for (let idx = 0; idx < full.length; idx += 1) {
    if (full[idx].kind !== 'same') {
      for (let k = Math.max(0, idx - 2); k <= Math.min(full.length - 1, idx + 2); k += 1) {
        keep[k] = true
      }
    }
  }
  const compact = full.filter((_, idx) => keep[idx])
  return (compact.length > 0 ? compact : full).slice(0, maxLines)
}
