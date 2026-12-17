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

// POI 矩形按方向区分颜色: 阻力蓝、支撑黄; fill 为 50% 透明填充, line 为边框色; 框内文字统一白色
export const poiColors: Record<string, { fill: string; line: string }> = {
  R: { fill: 'rgba(59, 130, 246, 0.50)', line: 'rgba(59, 130, 246, 0.85)' },
  S: { fill: 'rgba(250, 204, 21, 0.50)', line: 'rgba(250, 204, 21, 0.85)' },
}
