<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import type { LogCategory } from '../types'
import { logFeed } from '../utils/logFeed'

type Filter = 'all' | Exclude<LogCategory, 'log'>

const CATEGORIES: { value: Filter; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'signal', label: '信号' },
  { value: 'order', label: '订单' },
  { value: 'error', label: '错误' },
]
const CATEGORY_LABEL: Record<LogCategory, string> = {
  log: '日志',
  signal: '信号',
  order: '订单',
  error: '错误',
}
// 普通日志默认白色, 其余按分类着色
const CATEGORY_CLASS: Record<LogCategory, string> = {
  log: 'text-ink',
  signal: 'text-blue-400',
  order: 'text-amber-400',
  error: 'text-rose-400',
}

const emit = defineEmits<{
  close: []
}>()

const { entries } = logFeed
const selected = ref<Filter>('all')
const listRef = ref<HTMLDivElement | null>(null)
let atBottom = true

const filtered = computed(() => {
  return selected.value === 'all'
    ? entries.value
    : entries.value.filter((entry) => entry.category === selected.value)
})

function handleScroll(): void {
  const el = listRef.value
  if (el) atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40
}

// 停留在底部时跟随新日志, 上翻查看历史时不被拉回
watch(() => filtered.value.length, async () => {
  if (!atBottom) return
  await nextTick()
  const el = listRef.value
  if (el) el.scrollTop = el.scrollHeight
})
</script>

<template>
  <aside class="absolute inset-y-0 right-0 z-20 flex w-72 max-w-[85vw] flex-col border-l border-paper-line bg-paper-base text-ink shadow-2xl xl:static xl:z-auto">
    <!-- 标题栏 -->
    <div class="flex h-14 shrink-0 items-center gap-2 border-b border-paper-line px-3">
      <i class="ri-terminal-box-line text-base text-amber-400"></i>
      <span class="text-sm font-medium tracking-wide text-ink">运行日志</span>
      <span class="rounded-full bg-paper-deep px-1.5 py-0.5 text-[10px] text-ink-soft">{{ filtered.length }}</span>
      <button @click="emit('close')" title="收起日志"
        class="ml-auto flex h-7 w-7 items-center justify-center rounded-md text-ink-faint transition-colors hover:bg-paper-deep hover:text-ink">
        <i class="ri-close-line text-base"></i>
      </button>
    </div>

    <!-- 分类筛选 -->
    <div class="shrink-0 border-b border-paper-line px-3 py-2">
      <select v-model="selected"
        class="w-full rounded-md border border-paper-line bg-paper-deep px-2 py-1.5 text-xs text-ink outline-none transition-colors focus:border-indigo-400">
        <option v-for="cat in CATEGORIES" :key="cat.value" :value="cat.value">{{ cat.label }}</option>
      </select>
    </div>

    <!-- 日志列表 -->
    <div ref="listRef" class="min-h-0 flex-1 overflow-y-auto" @scroll="handleScroll">
      <div v-for="entry in filtered" :key="entry.id"
        class="border-b border-paper-line/50 px-3 py-2 transition-colors hover:bg-paper-deep/40">
        <div class="mb-0.5 flex items-center justify-between gap-2 text-[10px]">
          <span :class="CATEGORY_CLASS[entry.category]" class="font-medium">[{{ CATEGORY_LABEL[entry.category] }}]</span>
          <span class="font-mono text-ink-faint">{{ entry.time }}</span>
        </div>
        <p :class="CATEGORY_CLASS[entry.category]" class="whitespace-pre-wrap break-words text-xs leading-relaxed">{{ entry.message }}</p>
      </div>
      <p v-if="!filtered.length" class="px-3 py-8 text-center text-xs text-ink-faint">暂无日志</p>
    </div>

    <!-- 底部状态 -->
    <div class="flex shrink-0 items-center justify-between border-t border-paper-line px-3 py-2 text-[10px] text-ink-faint">
      <span>最近 {{ entries.length }} 条记录</span>
      <span class="font-mono">UTC+8</span>
    </div>
  </aside>
</template>
