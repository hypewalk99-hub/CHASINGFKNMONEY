import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { BellRing } from 'lucide-react'
import { apiClient } from '../api/client'

const POLL_MS = 10_000

export function PendingApprovalsPill() {
  const [count, setCount] = useState(0)
  const navigate = useNavigate()

  useEffect(() => {
    let active = true
    const load = async () => {
      try {
        const res = await apiClient.getApprovals('pending')
        if (active) setCount(res.approvals.length)
      } catch {
        if (active) setCount(0)
      }
    }
    void load()
    const timer = window.setInterval(() => void load(), POLL_MS)
    return () => {
      active = false
      window.clearInterval(timer)
    }
  }, [])

  if (count === 0) return null

  return (
    <button
      onClick={() => navigate('/office?approvals=open')}
      title="Abrir decisões pendentes no Escritório"
      className="flex items-center gap-2 px-3 py-1.5 rounded-full bg-purple-500/15 border border-purple-400/50 text-purple-200 text-xs font-medium hover:bg-purple-500/25 cursor-pointer"
    >
      <BellRing className="w-3.5 h-3.5" />
      <span className="font-bold">{count}</span>
      <span>{count === 1 ? 'pendência esperando seu OK' : 'pendências esperando seu OK'}</span>
    </button>
  )
}
