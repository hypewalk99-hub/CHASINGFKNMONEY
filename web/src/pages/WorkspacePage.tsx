import { useEffect, useRef, useState } from 'react'
import { EditorState, type Extension } from '@codemirror/state'
import { EditorView, keymap } from '@codemirror/view'
import { defaultKeymap, history, historyKeymap } from '@codemirror/commands'
import { javascript } from '@codemirror/lang-javascript'
import { json } from '@codemirror/lang-json'
import { markdown } from '@codemirror/lang-markdown'
import { python } from '@codemirror/lang-python'
import { oneDark } from '@codemirror/theme-one-dark'
import {
  File,
  FilePlus,
  Folder,
  FolderPlus,
  Lock,
  Pencil,
  Save,
  Trash2,
} from 'lucide-react'
import { ApiError, apiClient, type WorkspaceNode } from '../api/client'

function languageExtension(path: string): Extension {
  const lower = path.toLowerCase()
  if (lower.endsWith('.py')) return python()
  if (lower.endsWith('.json')) return json()
  if (lower.endsWith('.md')) return markdown()
  if (lower.endsWith('.ts') || lower.endsWith('.tsx') || lower.endsWith('.js') || lower.endsWith('.jsx')) {
    return javascript({ typescript: lower.endsWith('.ts') || lower.endsWith('.tsx'), jsx: true })
  }
  return []
}

function formatWorkspaceError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return `Não autorizado (${err.code}): token local ausente ou expirado.`
    if (err.status === 403) return `Acesso bloqueado (${err.code}): ${err.message}`
    if (err.status === 409) return `Conflito (${err.code}): ${err.message}`
    if (err.status === 415) return `Tipo não suportado (${err.code}): arquivo binário não editável.`
    return `${err.message} (${err.code})`
  }
  return err instanceof Error ? err.message : 'Erro desconhecido no workspace.'
}

export function WorkspacePage() {
  const [tree, setTree] = useState<WorkspaceNode[]>([])
  const [selectedPath, setSelectedPath] = useState<string | null>(null)
  const [selectedProtected, setSelectedProtected] = useState(false)
  const [content, setContent] = useState('')
  const [dirty, setDirty] = useState(false)
  const [statusMsg, setStatusMsg] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const editorHostRef = useRef<HTMLDivElement | null>(null)
  const editorViewRef = useRef<EditorView | null>(null)

  const loadTree = async () => {
    setError(null)
    try {
      const res = await apiClient.getWorkspaceTree()
      setTree(res.items)
    } catch (err) {
      setError(formatWorkspaceError(err))
    }
  }

  useEffect(() => {
    void loadTree()
  }, [])

  useEffect(() => {
    if (!editorHostRef.current) return
    if (editorViewRef.current) {
      editorViewRef.current.destroy()
      editorViewRef.current = null
    }
    if (!selectedPath) return

    const state = EditorState.create({
      doc: content,
      extensions: [
        history(),
        keymap.of([...defaultKeymap, ...historyKeymap]),
        oneDark,
        languageExtension(selectedPath),
        EditorView.editable.of(!selectedProtected),
        EditorView.updateListener.of((update) => {
          if (update.docChanged) {
            setContent(update.state.doc.toString())
            setDirty(true)
          }
        }),
      ],
    })

    editorViewRef.current = new EditorView({
      state,
      parent: editorHostRef.current,
    })

    return () => {
      editorViewRef.current?.destroy()
      editorViewRef.current = null
    }
  }, [selectedPath, selectedProtected])

  const openFile = async (node: WorkspaceNode) => {
    setError(null)
    setStatusMsg(null)
    try {
      const res = await apiClient.getWorkspaceFile(node.path)
      setSelectedPath(res.path)
      setSelectedProtected(node.protected)
      setContent(res.content)
      setDirty(false)
    } catch (err) {
      setError(formatWorkspaceError(err))
    }
  }

  const handleSave = async () => {
    if (!selectedPath) return
    setError(null)
    setStatusMsg(null)
    try {
      await apiClient.updateWorkspaceFile(selectedPath, content)
      setDirty(false)
      setStatusMsg(`Arquivo salvo: ${selectedPath}`)
    } catch (err) {
      setError(formatWorkspaceError(err))
    }
  }

  const handleCreateFile = async () => {
    const path = window.prompt('Caminho relativo do novo arquivo (ex.: docs/nota.md):')
    if (!path?.trim()) return
    setError(null)
    setStatusMsg(null)
    try {
      await apiClient.createWorkspaceFile(path.trim(), '')
      await loadTree()
      setSelectedPath(path.trim())
      setSelectedProtected(false)
      setContent('')
      setDirty(false)
      setStatusMsg(`Arquivo criado: ${path.trim()}`)
    } catch (err) {
      setError(formatWorkspaceError(err))
    }
  }

  const handleCreateFolder = async () => {
    const path = window.prompt('Caminho relativo da nova pasta (ex.: docs/rascunhos):')
    if (!path?.trim()) return
    setError(null)
    setStatusMsg(null)
    try {
      await apiClient.createWorkspaceFolder(path.trim())
      await loadTree()
      setStatusMsg(`Pasta criada: ${path.trim()}`)
    } catch (err) {
      setError(formatWorkspaceError(err))
    }
  }

  const handleRename = async () => {
    if (!selectedPath) return
    const toPath = window.prompt('Novo caminho relativo:', selectedPath)
    if (!toPath?.trim() || toPath.trim() === selectedPath) return
    setError(null)
    setStatusMsg(null)
    try {
      await apiClient.renameWorkspaceItem(selectedPath, toPath.trim())
      await loadTree()
      setSelectedPath(toPath.trim())
      setStatusMsg(`Renomeado para: ${toPath.trim()}`)
    } catch (err) {
      setError(formatWorkspaceError(err))
    }
  }

  const handleDelete = async () => {
    if (!selectedPath) return
    if (!window.confirm(`Remover "${selectedPath}"?`)) return
    setError(null)
    setStatusMsg(null)
    try {
      await apiClient.deleteWorkspaceFile(selectedPath)
      setSelectedPath(null)
      setContent('')
      setDirty(false)
      await loadTree()
      setStatusMsg('Arquivo removido.')
    } catch (err) {
      setError(formatWorkspaceError(err))
    }
  }

  const renderNodes = (nodes: WorkspaceNode[], depth = 0) =>
    nodes.map((node) => (
      <div key={node.path}>
        <button
          onClick={() => {
            if (node.type === 'file') void openFile(node)
          }}
          style={{ paddingLeft: `${depth * 14 + 10}px` }}
          className={`w-full flex items-center justify-between gap-2 py-1.5 pr-2 rounded text-xs text-left cursor-pointer ${
            selectedPath === node.path
              ? 'bg-[#1a2744] text-[#00FFA7]'
              : 'text-[#D0D5DD] hover:bg-[#1e2d3d]'
          }`}
        >
          <span className="flex items-center gap-1.5 truncate">
            {node.type === 'directory' ? (
              <Folder className="w-3.5 h-3.5 text-amber-400 shrink-0" />
            ) : (
              <File className="w-3.5 h-3.5 text-[#667085] shrink-0" />
            )}
            <span className="truncate">{node.name}</span>
          </span>
          {node.protected && (
            <span title="Caminho protegido">
              <Lock className="w-3 h-3 text-amber-400 shrink-0" />
            </span>
          )}
        </button>
        {node.children && node.children.length > 0 && renderNodes(node.children, depth + 1)}
      </div>
    ))

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Workspace</h1>
          <p className="text-sm text-[#667085]">
            Navegação e edição local protegida contra traversal, symlinks/junctions e caminhos sensíveis.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => void handleCreateFile()}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#182230] border border-[#344054] text-xs hover:bg-[#1e2d3d] cursor-pointer"
          >
            <FilePlus className="w-3.5 h-3.5" /> Novo Arquivo
          </button>
          <button
            onClick={() => void handleCreateFolder()}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#182230] border border-[#344054] text-xs hover:bg-[#1e2d3d] cursor-pointer"
          >
            <FolderPlus className="w-3.5 h-3.5" /> Nova Pasta
          </button>
          {selectedPath && (
            <>
              <button
                onClick={() => void handleRename()}
                disabled={selectedProtected}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#182230] border border-[#344054] text-xs hover:bg-[#1e2d3d] disabled:opacity-40 cursor-pointer"
              >
                <Pencil className="w-3.5 h-3.5" /> Renomear
              </button>
              <button
                onClick={() => void handleDelete()}
                disabled={selectedProtected}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-red-500/15 border border-red-500/40 text-red-300 text-xs hover:bg-red-500/25 disabled:opacity-40 cursor-pointer"
              >
                <Trash2 className="w-3.5 h-3.5" /> Excluir
              </button>
              <button
                onClick={() => void handleSave()}
                disabled={!dirty || selectedProtected}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#00FFA7] text-[#0C111D] font-semibold text-xs disabled:opacity-40 cursor-pointer"
              >
                <Save className="w-3.5 h-3.5" /> Salvar
              </button>
            </>
          )}
        </div>
      </div>

      {error && (
        <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">
          {error}
        </div>
      )}
      {statusMsg && (
        <div className="p-3 rounded-lg bg-[#00FFA7]/10 border border-[#00FFA7]/40 text-[#00FFA7] text-sm">
          {statusMsg}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-4 gap-4">
        <div className="lg:col-span-1 p-3 rounded-xl bg-[#182230] border border-[#344054] max-h-[72vh] overflow-y-auto">
          {tree.length === 0 ? (
            <div className="text-xs text-[#667085] p-2">Árvore vazia.</div>
          ) : (
            renderNodes(tree)
          )}
        </div>

        <div className="lg:col-span-3 rounded-xl bg-[#182230] border border-[#344054] overflow-hidden flex flex-col min-h-[72vh]">
          <div className="px-4 py-2.5 border-b border-[#344054] flex items-center justify-between text-xs">
            <span className="font-mono text-[#D0D5DD]">
              {selectedPath ?? 'Selecione um arquivo na árvore ao lado'}
            </span>
            {selectedProtected && (
              <span className="flex items-center gap-1 text-amber-400">
                <Lock className="w-3.5 h-3.5" /> Somente leitura (protegido)
              </span>
            )}
          </div>
          <div ref={editorHostRef} className="flex-1 overflow-auto text-sm" />
        </div>
      </div>
    </div>
  )
}
