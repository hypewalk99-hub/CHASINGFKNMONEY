// Tipos compartilhados pela camada 2D do Escritório (adaptado do Habblaud, licença MIT).
import type { AppearanceParts } from './appearance';

export type AgentKind = 'main' | 'sub';
export type Provider = 'claude' | 'codex';
export type AgentStatus = 'working' | 'waiting' | 'idle' | 'shell' | 'done' | 'offline';

export interface ShellJob {
  id: string;
  label: string;
  command?: string;
  startedAt: number;
  background: boolean;
  kind: 'shell' | 'monitor';
}

export type ActivityKind =
  | 'prompt'
  | 'think'
  | 'respond'
  | 'read'
  | 'search'
  | 'edit'
  | 'write'
  | 'run'
  | 'test'
  | 'git'
  | 'web'
  | 'browser'
  | 'plan'
  | 'delegate'
  | 'communicate'
  | 'ask'
  | 'mcp'
  | 'skill'
  | 'wait'
  | 'error'
  | 'compact'
  | 'done'
  | 'other';

export interface Activity {
  id: string;
  kind: ActivityKind;
  icon: string;
  text: string;
  detail?: string;
  tool?: string;
  at: number;
  durationMs?: number;
  error?: boolean;
}

export type TaskStatus = 'pending' | 'in_progress' | 'completed';

export interface TaskItem {
  id: string;
  title: string;
  status: TaskStatus;
  activeForm?: string;
}

export interface AgentInfo {
  id: string;
  kind: AgentKind;
  provider?: Provider;
  parentId?: string;
  roomId: string;
  name: string;
  look: 'f' | 'm';
  role: string;
  title?: string;
  sessionId: string;
  account: string;
  status: AgentStatus;
  waitingFor?: string;
  activity?: Activity;
  recent: Activity[];
  tasks: TaskItem[];
  shells?: ShellJob[];
  model?: string;
  startedAt: number;
  lastEventAt: number;
  statusSince: number;
  seed: number;
  parts?: AppearanceParts;
  /** Preferência fixa de mesa (0..5) na ilha da sala. */
  seatRank?: number;
  /** Estado específico da esteira CHASINGFKNMONEY para indicadores visuais. */
  reviewStatus?: 'aguardando_revisao' | 'devolvido';
  /** Erro recente de ciclo associado a este agente. */
  cycleError?: string | null;
}

export interface RoomEffect {
  kind: 'party' | 'alarm';
  text: string;
  at: number;
  until: number;
  agentId?: string;
}

export interface RoomInfo {
  id: string;
  name: string;
  path: string;
  slot: number;
  seed: number;
  createdAt: number;
  effect?: RoomEffect;
}

export interface AccountInfo {
  id: string;
  provider?: Provider;
  short: string;
  name: string;
  color: string;
  configDir: string;
  sessions: number;
}

export interface OfficeSnapshot {
  rev: number;
  serverTime: number;
  rooms: RoomInfo[];
  agents: AgentInfo[];
  accounts: AccountInfo[];
}
