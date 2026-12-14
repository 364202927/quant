import { ref } from 'vue'
import { eMsg, type LogCategory, type LogEntry } from '../types'
import { postMessage } from './common'

// 策略日志轮询: 模块级单例, 铃铛与日志面板共用同一份状态
const POLL_MS = 3000
const LIMIT = 100
const MAX_ENTRIES = 500

const entries = ref<LogEntry[]>([])
const unread = ref(0)
let lastId = ''
let started = false
let initialized = false
let timer: number | null = null

function normalizeCategory(value: unknown): LogCategory {
  return value === 'signal' || value === 'order' || value === 'error' ? value : 'log'
}

function toEntry(raw: unknown): LogEntry | null {
  if (!raw || typeof raw !== 'object') return null
  const item = raw as Record<string, unknown>
  if (typeof item.id !== 'string') return null
  return {
    id: item.id,
    time: String(item.time ?? ''),
    category: normalizeCategory(item.cat),
    message: String(item.msg ?? ''),
  }
}

function mergeEntries(incoming: LogEntry[]): number {
  const known = new Set(entries.value.map((entry) => entry.id))
  const fresh = incoming.filter((entry) => !known.has(entry.id))
  if (!fresh.length) return 0
  entries.value = [...entries.value, ...fresh]
    .sort((left, right) => (left.time < right.time ? -1 : left.time > right.time ? 1 : 0))
    .slice(-MAX_ENTRIES)
  return fresh.length
}

async function fetchLogs(): Promise<void> {
  const response = await postMessage(eMsg.ePage_log, { afterId: lastId, limit: LIMIT })
  const payload = (response.received?.args ?? {}) as { items?: unknown; lastId?: unknown }
  if (typeof payload.lastId === 'string') lastId = payload.lastId
  const incoming = Array.isArray(payload.items)
    ? payload.items.flatMap((raw) => toEntry(raw) ?? [])
    : []
  const fresh = mergeEntries(incoming)
  // 首次拉取作为基线, 历史日志不计未读
  if (!initialized) {
    initialized = true
    return
  }
  unread.value += fresh
}

async function tick(): Promise<void> {
  try {
    if (!document.hidden) await fetchLogs()
  } catch {
    // 后端暂不可用: 保留现有日志, 下一轮重试
  }
  if (!started) return
  timer = window.setTimeout(() => void tick(), POLL_MS)
}

function start(): void {
  if (started) return
  started = true
  void tick()
}

function stop(): void {
  started = false
  if (timer === null) return
  window.clearTimeout(timer)
  timer = null
}

function markRead(): void {
  unread.value = 0
}

export const logFeed = { entries, unread, start, stop, markRead, refresh: fetchLogs }
