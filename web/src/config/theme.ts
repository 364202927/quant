// canvas / ECharts 等无法用 Tailwind class 的场景使用同一套深色主题色
// Tailwind 侧的同名色值见 tailwind.config.js, 两处需保持一致
export const chartColors = {
  background: '#161b22',
  text: '#9aa4b2',
  grid: '#202832',
  border: '#2a323d',
  paneSeparator: '#2a323d',
  paneTitle: 'rgba(154, 164, 178, 0.55)',
  volumeUp: 'rgba(34, 197, 94, 0.38)',
  volumeDown: 'rgba(239, 68, 68, 0.38)',
  volumeFallback: 'rgba(148, 163, 184, 0.35)',
  vwap: '#60a5fa',
} as const

export const uiColors = {
  text: '#e6eaf0',
  textSoft: '#9aa4b2',
  textFaint: '#6b7583',
  surface: '#161b22',
  surfaceDeep: '#1d232c',
  border: '#2a323d',
  up: '#22c55e',
  down: '#ef4444',
} as const

// POI 矩形按周期区分颜色; fill 为填充色, line 为边框与文字色
export const poiColors: Record<string, { fill: string; line: string }> = {
  '1W': { fill: 'rgba(245, 158, 11, 0.10)', line: 'rgba(245, 158, 11, 0.85)' },
  '1D': { fill: 'rgba(167, 139, 250, 0.10)', line: 'rgba(167, 139, 250, 0.85)' },
  '4h': { fill: 'rgba(56, 189, 248, 0.10)', line: 'rgba(56, 189, 248, 0.85)' },
  '1h': { fill: 'rgba(52, 211, 153, 0.10)', line: 'rgba(52, 211, 153, 0.85)' },
}
