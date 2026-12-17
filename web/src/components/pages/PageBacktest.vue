<script setup lang="ts">
import { computed, ref, inject, nextTick, onActivated, onDeactivated, onMounted, watch, type Ref } from 'vue'
import LightweightChart from '../../utils/LightweightChart.vue'
import { eMsg, type BacktestTrade, type BacktestTradeRecord, type CandlestickData } from '../../types'
import { postMessage } from '../../utils/common'
import { detectKlinePeriod, type KlinePeriod } from '../../utils/kline'
import { useSimBacktest } from '../../utils/simBacktest'

const SIM_TASK = '__sim__'

const klineData = ref<CandlestickData[]>([])
const tradeRecords = ref<BacktestTradeRecord[]>([])
const backtestSummary = ref<Record<string, unknown> | null>(null)
const expandedRecords = ref<Set<number>>(new Set())
const chartRef = ref<InstanceType<typeof LightweightChart> | null>(null)
const chartHeight = ref(360)
let chartResizeStart: { y: number; height: number } | null = null
const activeTab = ref<'orders' | 'results'>('orders')
const isRunning = ref(false)
const isolateData = ref(true)
const errorMessage = ref('')
const isSimLoading = ref(false)
const isPlaying = ref(false)
let playTimer: number | null = null
const chartPeriod = ref<KlinePeriod>('5m')
const sim = useSimBacktest(chartPeriod)
const {
  symbol: simSymbol,
  principalModel: simPrincipal,
  started: simStarted,
  hasMore: simHasMore,
  displayBars: simDisplayBars,
  tradeRecords: simTradeRecords,
  positionDir: simPositionDir,
} = sim

type OrderAction = 'LONG' | 'SHORT' | 'CLOSE'

const orderDialog = ref<{ open: boolean; action: OrderAction }>({ open: false, action: 'LONG' })
const orderBet = ref(10)
const orderLv = ref(1)
const orderStop = ref<number | ''>('')
const orderBetInput = ref<HTMLInputElement | null>(null)
const lastSimClose = computed(() => {
  const bar = simDisplayBars.value[simDisplayBars.value.length - 1]
  return bar ? bar.close : null
})
const orderPrice = computed(() => formatPrice(lastSimClose.value))

const upAlert = ref<number | ''>('')
const upAlertOn = ref(false)
const downAlert = ref<number | ''>('')
const downAlertOn = ref(false)

const tabs = [
  { key: 'orders', label: '交易轨迹' },
  { key: 'results', label: '回测结果' },
] as const

type SummaryTone = 'profit' | 'risk' | 'score' | 'verdict' | 'neutral'

type SummaryMetricConfig = {
  label: string
  path: string
  unit?: string
  digits?: number
  tone?: SummaryTone
  important?: boolean
}

type SummaryMetric = SummaryMetricConfig & {
  value: string
  raw: unknown
}

const highlightMetricConfigs: SummaryMetricConfig[] = [
  { label: '综合评分', path: 'score.total_score', tone: 'score', important: true },
  { label: '最终建议', path: 'score.verdict', tone: 'verdict', important: true },
  { label: '总收益率', path: 'return_quality.total_return_pct', unit: '%', tone: 'profit', important: true },
  { label: '净利润', path: 'basic.net_profit', tone: 'profit', important: true },
  { label: '最大回撤', path: 'live_tolerance.max_drawdown_pct', unit: '%', tone: 'risk', important: true },
  { label: '夏普', path: 'overfit_filter.sharpe_ratio', digits: 4, tone: 'profit', important: true },
  { label: '胜率', path: 'basic.win_rate_pct', unit: '%', tone: 'profit', important: true },
  { label: '盈利因子', path: 'return_quality.profit_factor', digits: 4, tone: 'profit', important: true },
]

const summaryGroupConfigs: { title: string; metrics: SummaryMetricConfig[] }[] = [
  {
    title: '基础',
    metrics: [
      { label: '初始本金', path: 'basic.initial_principal' },
      { label: '起始权益', path: 'basic.initial_equity' },
      { label: '期末权益', path: 'basic.margin' },
      { label: '平均杠杆', path: 'basic.leverage', unit: 'x' },
      { label: '总交易', path: 'basic.n_trades', unit: '次' },
      { label: '交易日', path: 'basic.trading_days', unit: '天' },
      { label: '手续费', path: 'basic.total_trade_fee', tone: 'risk' },
      { label: '滑点成本', path: 'basic.total_slippage_cost', tone: 'risk' },
      { label: '资金费', path: 'basic.total_funding_fee', tone: 'risk' },
      { label: '放弃开仓', path: 'basic.skipped_opens', unit: '次' },
      { label: '爆仓', path: 'basic.blowup' },
    ]
  },
  {
    title: '收益',
    metrics: [
      { label: '年化收益', path: 'return_quality.cagr_pct', unit: '%', tone: 'profit' },
      { label: '总收益', path: 'return_quality.total_return_pct', unit: '%', tone: 'profit' },
      { label: '盈亏比', path: 'return_quality.win_loss_ratio', digits: 4, tone: 'profit' },
      { label: '盈利因子', path: 'return_quality.profit_factor', digits: 4, tone: 'profit' },
      { label: '去极值利润', path: 'return_quality.trimmed_profit', tone: 'profit' },
    ]
  },
  {
    title: '风险',
    metrics: [
      { label: '最大回撤', path: 'live_tolerance.max_drawdown_pct', unit: '%', tone: 'risk' },
      { label: '日波动率', path: 'post_cost_survival.daily_volatility', digits: 6, tone: 'risk' },
      { label: '年化波动率', path: 'post_cost_survival.annual_volatility', digits: 4, tone: 'risk' },
      { label: '日CVaR95', path: 'post_cost_survival.cvar_95_pct', unit: '%', tone: 'risk' },
      { label: '最大占用保证金', path: 'live_tolerance.max_margin_used' },
      { label: '年化换手', path: 'live_tolerance.turnover_rate_annual', digits: 4, tone: 'risk' },
    ]
  },
  {
    title: '稳健',
    metrics: [
      { label: '夏普', path: 'overfit_filter.sharpe_ratio', digits: 4, tone: 'profit' },
      { label: '卡玛', path: 'overfit_filter.calmar_ratio', digits: 4, tone: 'profit' },
      { label: 'DSR P值', path: 'overfit_filter.deflated_sharpe_pvalue', digits: 4 },
      { label: '后半段夏普变化', path: 'live_tolerance.oos_sharpe_change', digits: 4 },
      { label: '成本盈亏平衡', path: 'live_tolerance.cost_breakeven_multiple', unit: 'x', digits: 4 },
      { label: '2倍成本利润', path: 'live_tolerance.stress_2x_cost_profit', tone: 'profit' },
    ]
  }
]

// inject 必须在 setup 顶层
const taskList = ref<string[]>([])
const selectedTask = ref<string>('')
const simMode = computed(() => selectedTask.value === SIM_TASK)
const chartData = computed(() => (simMode.value ? simDisplayBars.value : klineData.value))
const chartTrades = computed(() => (simMode.value ? simTradeRecords.value : tradeRecords.value))

type KlineRow = Partial<CandlestickData> & {
  vol?: number | null
  [key: string]: unknown
}

interface BacktestPayload {
  kLine?: KlineRow[]
  pf?: KlineRow[]
  tradeRecords?: BacktestTradeRecord[]
  summarize?: Record<string, unknown>
  error?: string
}

type TradeTableRow = {
  key: string
  child: boolean
  recordIndex: number
  trade?: BacktestTrade
  sequence: string
  symbol: string
  time: string
  duration: number | string
  openPrice: string
  closePrice: string
  direction: string
  profit: string
  profitTone: string
  count: number | string
  level: number | string
  position: number | string
}

function toNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null
  const num = Number(value)
  return Number.isFinite(num) ? num : null
}

function getSummaryValue(source: Record<string, unknown> | null, path: string): unknown {
  if (!source) return null
  return path.split('.').reduce<unknown>((current, key) => {
    if (current === null || current === undefined || typeof current !== 'object') return null
    return (current as Record<string, unknown>)[key]
  }, source)
}

function formatSummaryValue(raw: unknown, digits = 2): string {
  if (raw === null || raw === undefined || raw === '') return '--'
  if (typeof raw === 'string') return raw
  if (typeof raw === 'boolean') return raw ? '是' : '否'
  const num = Number(raw)
  if (!Number.isFinite(num)) return String(raw)
  if (Number.isInteger(num)) return String(num)
  return num.toFixed(digits)
}

function summaryValueClass(config: SummaryMetricConfig, raw: unknown): string {
  const tone = config.tone ?? 'neutral'
  const important = config.important
  const neutral = important ? 'text-slate-900' : 'text-slate-700'

  if (config.path === 'basic.blowup') return raw ? 'text-rose-600' : 'text-emerald-600'

  if (typeof raw === 'string') {
    if (tone !== 'verdict') return neutral
    if (raw.includes('可实盘')) return 'text-emerald-600'
    if (raw.includes('继续改善')) return 'text-amber-600'
    return 'text-rose-600'
  }

  const num = Number(raw)
  if (!Number.isFinite(num)) return important ? 'text-slate-900' : 'text-slate-600'

  if (config.path === 'score.total_score') {
    if (num >= 80) return 'text-emerald-600'
    if (num >= 60) return 'text-amber-600'
    return 'text-rose-600'
  }

  if (config.path === 'overfit_filter.deflated_sharpe_pvalue') {
    if (num <= 0.05) return 'text-emerald-600'
    if (num <= 0.1) return 'text-amber-600'
    return 'text-rose-600'
  }

  if (config.path === 'live_tolerance.oos_sharpe_change') {
    if (num >= -0.3) return 'text-emerald-600'
    if (num >= -0.5) return 'text-amber-600'
    return 'text-rose-600'
  }

  if (tone === 'profit') return num >= 0 ? 'text-emerald-600' : 'text-rose-600'
  if (tone === 'risk') return num <= 0 ? 'text-emerald-600' : 'text-rose-600'
  return neutral
}

function summaryCardClass(config: SummaryMetricConfig, raw: unknown): string {
  const important = config.important
  const tone = summaryValueClass(config, raw)
  return [
    'rounded-lg border px-4 py-3 flex flex-col gap-1',
    important ? 'bg-paper border-paper-line' : 'bg-paper-deep/40 border-paper-line/70',
    tone.includes('emerald') ? 'shadow-[inset_0_0_0_1px_rgba(16,185,129,0.18)]' : '',
    tone.includes('rose') ? 'shadow-[inset_0_0_0_1px_rgba(244,63,94,0.12)]' : ''
  ].filter(Boolean).join(' ')
}

function buildSummaryMetric(config: SummaryMetricConfig): SummaryMetric | null {
  const raw = getSummaryValue(backtestSummary.value, config.path)
  if (raw === null || raw === undefined) return null
  return {
    ...config,
    raw,
    value: formatSummaryValue(raw, config.digits ?? 2)
  }
}

const summaryHighlights = computed<SummaryMetric[]>(() => highlightMetricConfigs
  .map((config) => buildSummaryMetric(config))
  .filter((item): item is SummaryMetric => item !== null))

const summarySections = computed(() => summaryGroupConfigs
  .map((group) => ({
    title: group.title,
    metrics: group.metrics
      .map((config) => buildSummaryMetric(config))
      .filter((item): item is SummaryMetric => item !== null)
  }))
  .filter((group) => group.metrics.length > 0))

const scoreDetails = computed(() => {
  const details = getSummaryValue(backtestSummary.value, 'score.details')
  return Array.isArray(details) ? details.map((item) => String(item)) : []
})

function normalizeKline(rows: unknown): CandlestickData[] {
  if (!Array.isArray(rows)) return []

  const result: CandlestickData[] = []

  rows.forEach((row) => {
    const item = row as KlineRow
    const open = toNumber(item.open)
    const high = toNumber(item.high)
    const low = toNumber(item.low)
    const close = toNumber(item.close)

    if (item.time === undefined || open === null || high === null || low === null || close === null)
      return

    const bar: CandlestickData = {
      time: typeof item.time === 'number' ? item.time : String(item.time),
      open, high, low, close
    }

    const volume = toNumber(item.volume ?? item.vol)
    if (volume !== null)
      bar.volume = volume

    const vwap = toNumber(item.vwap)
    if (vwap !== null)
      bar.vwap = vwap

    const fundingBps = toNumber(item.funding_bps ?? item.fundingBps)
    if (fundingBps !== null)
      bar.fundingBps = fundingBps

    result.push(bar)
  })

  return result
}

function normalizeTradeRecords(records: unknown): BacktestTradeRecord[] {
  if (!Array.isArray(records)) return []

  return records.flatMap((record) => {
    const item = record as BacktestTradeRecord
    if (!Array.isArray(item.trades)) return []
    return [{
      type: String(item.type ?? ''),
      dir: String(item.dir ?? ''),
      symbol: item.symbol ? String(item.symbol) : undefined,
      trades: item.trades.flatMap((trade) => {
        const pos = toNumber(trade.pos)
        const lv = toNumber(trade.lv)
        const position = toNumber(trade['position%'])
        const price = toNumber(trade.price)
        const profit = toNumber(trade.profit)
        if (trade.behavior !== 'buy' && trade.behavior !== 'sell') return []
        if (pos === null || lv === null || position === null) return []
        return [{
          behavior: trade.behavior,
          lv,
          pos,
          'position%': position,
          price: price ?? undefined,
          profit: profit ?? undefined
        }]
      })
    }]
  })
}

function formatTimeByPos(pos: number): string {
  const time = chartData.value[pos]?.time
  if (time === undefined) return '-'
  if (typeof time === 'number') {
    return new Date(time * 1000).toLocaleString()
  }
  return String(time)
}

function directionText(record: BacktestTradeRecord, trade?: BacktestTrade): string {
  if (!trade) return '-'
  return `${record.dir || ''}_${trade.behavior}`
}

function durationMinutes(record: BacktestTradeRecord): number | string {
  const first = record.trades[0]
  const last = record.trades[record.trades.length - 1]
  if (!first || !last) return '-'
  return durationBetweenTrades(first, last)
}

function durationBetweenTrades(current: BacktestTrade, next?: BacktestTrade): number | string {
  if (!next) return '-'
  const currentTime = chartData.value[current.pos]?.time
  const nextTime = chartData.value[next.pos]?.time
  if (typeof currentTime === 'number' && typeof nextTime === 'number') {
    return Math.max(Math.round((nextTime - currentTime) / 60), 0)
  }
  return Math.max(next.pos - current.pos, 0)
}

function coinLabel(symbol?: string): string {
  if (!symbol) return '-'
  const parts = symbol.split('_')
  return (parts[parts.length - 1] || symbol).toUpperCase()
}

function tradePrice(trade: BacktestTrade): number | null {
  const price = toNumber(trade.price)
  if (price !== null) return price
  return toNumber(chartData.value[trade.pos]?.close)
}

function average(values: number[]): number | null {
  return values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null
}

function formatPrice(value: number | null): string {
  if (value === null) return '-'
  const abs = Math.abs(value)
  if (abs >= 1000) return value.toFixed(2)
  if (abs >= 1) return value.toFixed(4)
  return value.toFixed(6)
}

function formatAverage(value: number | null, digits = 2): string {
  if (value === null) return '-'
  return String(Number(value.toFixed(digits)))
}

function formatProfit(value: number | null): string {
  if (value === null) return '-'
  const abs = Math.abs(value)
  const text = abs >= 1 ? value.toFixed(2) : value.toFixed(4)
  return value > 0 ? `+${text}` : text
}

function profitTone(value: number | null): string {
  if (value === null) return 'text-gray-400'
  if (value > 0) return 'text-emerald-600'
  if (value < 0) return 'text-rose-600'
  return 'text-gray-500'
}

// 盈亏只取平仓腿: 开仓腿没有实现盈亏
function closeProfit(record: BacktestTradeRecord): number | null {
  const profits = record.trades
    .filter((trade) => !isOpenLeg(record, trade))
    .map((trade) => toNumber(trade.profit))
    .filter((value): value is number => value !== null)
  if (!profits.length) return null
  return profits.reduce((sum, value) => sum + value, 0)
}

// 多头 buy 为开仓、sell 为平仓；空头相反
function isOpenLeg(record: BacktestTradeRecord, trade: BacktestTrade): boolean {
  if (record.dir === 'LONG') return trade.behavior === 'buy'
  if (record.dir === 'SHORT') return trade.behavior === 'sell'
  return trade.behavior === 'buy'
}

function averagePrices(record: BacktestTradeRecord, open: boolean): string {
  const prices = record.trades
    .filter((trade) => isOpenLeg(record, trade) === open)
    .map(tradePrice)
    .filter((value): value is number => value !== null)
  return formatPrice(average(prices))
}

function buildParentRow(record: BacktestTradeRecord, recordIndex: number): TradeTableRow {
  const first = record.trades[0]
  const levels = record.trades.map((trade) => trade.lv)
  // 仓位取开仓腿: 平仓腿的 position% 表示减仓比例, 混入平均会失真
  const openPositions = record.trades
    .filter((trade) => isOpenLeg(record, trade))
    .map((trade) => trade['position%'])
  const totalProfit = closeProfit(record)
  return {
    key: `record-${recordIndex}`,
    child: false,
    recordIndex,
    trade: first,
    sequence: String(recordIndex + 1),
    symbol: coinLabel(record.symbol),
    time: formatTimeByPos(first?.pos ?? -1),
    duration: durationMinutes(record),
    openPrice: averagePrices(record, true),
    closePrice: averagePrices(record, false),
    direction: record.dir || '-',
    profit: formatProfit(totalProfit),
    profitTone: profitTone(totalProfit),
    count: record.trades.length,
    level: formatAverage(average(levels)),
    position: formatAverage(average(openPositions))
  }
}

function buildChildRow(record: BacktestTradeRecord, recordIndex: number, tradeIndex: number): TradeTableRow {
  const trade = record.trades[tradeIndex]!
  const price = formatPrice(tradePrice(trade))
  const open = isOpenLeg(record, trade)
  const stop = toNumber(trade.stop)
  const profit = open ? null : toNumber(trade.profit)
  return {
    key: `record-${recordIndex}-trade-${tradeIndex}`,
    child: true,
    recordIndex,
    trade,
    sequence: `${recordIndex + 1}.${tradeIndex + 1}`,
    symbol: '-',
    time: formatTimeByPos(trade.pos),
    duration: '-',
    openPrice: open ? price : '-',
    closePrice: open ? (stop === null ? '-' : `止损:${formatPrice(stop)}`) : price,
    direction: directionText(record, trade),
    profit: formatProfit(profit),
    profitTone: profitTone(profit),
    count: '-',
    level: formatAverage(trade.lv),
    position: formatAverage(trade['position%'])
  }
}

const tableRows = computed<TradeTableRow[]>(() => chartTrades.value.flatMap((record, recordIndex) => {
  const rows = [buildParentRow(record, recordIndex)]
  if (!expandedRecords.value.has(recordIndex)) return rows

  record.trades.forEach((_, tradeIndex) => {
    rows.push(buildChildRow(record, recordIndex, tradeIndex))
  })
  return rows
}))

function toggleRecord(index: number): void {
  const next = new Set(expandedRecords.value)
  if (next.has(index)) next.delete(index)
  else next.add(index)
  expandedRecords.value = next
}

function focusTrade(pos: number): void {
  chartRef.value?.focusTrade(pos)
}

async function focusFirstTrade(records: BacktestTradeRecord[]): Promise<void> {
  const firstPos = records.find((record) => record.trades.length)?.trades[0]?.pos
  if (firstPos === undefined) return
  await nextTick()
  focusTrade(firstPos)
}

const busy = computed(() => (simMode.value ? isSimLoading.value : isRunning.value))
const cancelMode = computed(() => simMode.value && simStarted.value)
const primaryLabel = computed(() => {
  if (simMode.value) {
    if (isSimLoading.value) return '加载中…'
    return simStarted.value ? '取消测试' : '开始回测'
  }
  return isRunning.value ? '回测中…' : '开始回测'
})
const busyTitle = computed(() => (simMode.value ? '正在加载 K 线数据…' : '回测运行中…'))
const busyHint = computed(() => {
  if (simMode.value)
    return `${simSymbol.value.trim() || 'symbol'} · 随机截取约 1 年 5m K 线`
  return isolateData.value
    ? '数据隔离模式：逐段揭示 K 线，跑完整段后返回'
    : '快速回测：全量一次计算'
})

async function focusSimLast(fitPrice = false): Promise<void> {
  if (!simDisplayBars.value.length) return
  await nextTick()
  chartRef.value?.scrollToLast(80, fitPrice)
}

// 拖动分隔条: 记录起点, 高度跟随指针并限制在可用区间
function startChartResize(event: PointerEvent): void {
  chartResizeStart = { y: event.clientY, height: chartHeight.value }
  ;(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId)
}

function moveChartResize(event: PointerEvent): void {
  if (!chartResizeStart) return
  const next = chartResizeStart.height + event.clientY - chartResizeStart.y
  const max = Math.max(window.innerHeight - 320, 240)
  chartHeight.value = Math.min(Math.max(next, 160), max)
}

function endChartResize(event: PointerEvent): void {
  if (!chartResizeStart) return
  chartResizeStart = null
  ;(event.currentTarget as HTMLElement).releasePointerCapture(event.pointerId)
}

const playbackLabel = computed(() => {
  if (!simHasMore.value) return '已播完'
  return isPlaying.value ? '播放中' : '已暂停'
})

function stopPlayback(): void {
  if (playTimer !== null) {
    window.clearInterval(playTimer)
    playTimer = null
  }
  isPlaying.value = false
}

// 播放节奏: 0.5s 推进一根当前周期 K 线
const PLAY_INTERVAL_MS = 500

function startPlayback(): void {
  if (!simStarted.value || !simHasMore.value || playTimer !== null) return
  isPlaying.value = true
  playTimer = window.setInterval(tickPlayback, PLAY_INTERVAL_MS)
}

function tickPlayback(): void {
  if (!simMode.value || !simStarted.value || !sim.play()) {
    stopPlayback()
    return
  }
  checkAlerts()
  void focusSimLast()
}

// 空格：播放中停止，停止后再按继续
function togglePlayback(): void {
  if (isPlaying.value) {
    stopPlayback()
    return
  }
  startPlayback()
}

function handlePlaybackToggle(event: MouseEvent): void {
  if (orderDialog.value.open) return
  togglePlayback()
  ;(event.currentTarget as HTMLElement | null)?.blur()
}

const orderTitle = computed(() => {
  if (orderDialog.value.action === 'LONG') return '开多'
  if (orderDialog.value.action === 'SHORT') return '开空'
  return '平仓'
})

// 止损价校验: 多仓须低于当前价, 空仓须高于当前价, 留空表示不设止损
function stopError(action: OrderAction, value: number | ''): string {
  if (action === 'CLOSE' || value === '') return ''
  const price = lastSimClose.value
  const stop = Number(value)
  if (!(stop > 0) || price === null) return '止损价无效'
  if (action === 'LONG') return stop < price ? '' : '多仓止损需低于当前价'
  return stop > price ? '' : '空仓止损需高于当前价'
}

const orderStopTip = computed(() => stopError(orderDialog.value.action, orderStop.value))

const orderValid = computed(() => {
  const percent = Number(orderBet.value)
  if (!(percent > 0 && percent <= 100)) return false
  if (orderDialog.value.action === 'CLOSE') return true
  const leverage = Number(orderLv.value)
  if (!(Number.isInteger(leverage) && leverage >= 1)) return false
  return stopError(orderDialog.value.action, orderStop.value) === ''
})

function closeOrderDialog(): void {
  if (!orderDialog.value.open) return
  orderDialog.value = { ...orderDialog.value, open: false }
  ;(document.activeElement as HTMLElement | null)?.blur()
}

// s/l/c: 先暂停, 再用二级框填写本次下注与杠杆
function openOrderDialog(action: OrderAction): void {
  if (!simStarted.value || isSimLoading.value) return
  const held = simPositionDir.value
  if (action === 'CLOSE' ? held === null : held !== null && held !== action) return
  stopPlayback()
  orderDialog.value = { open: true, action }
  orderBet.value = action === 'CLOSE' ? 100 : 10
  orderLv.value = 1
  orderStop.value = ''
  void nextTick(() => {
    orderBetInput.value?.focus()
    orderBetInput.value?.select()
  })
}

function confirmOrder(): void {
  if (!orderDialog.value.open || !orderValid.value) return
  const percent = Number(orderBet.value)
  const leverage = Math.floor(Number(orderLv.value))
  const stop = orderStop.value === '' ? null : Number(orderStop.value)
  if (orderDialog.value.action === 'LONG') sim.openLong(percent, leverage, stop)
  else if (orderDialog.value.action === 'SHORT') sim.openShort(percent, leverage, stop)
  else sim.close(percent)
  closeOrderDialog()
}

function alertPrice(value: number | ''): number | null {
  const num = Number(value)
  return value !== '' && Number.isFinite(num) && num > 0 ? num : null
}

// 拖动图表上的预警线回写输入框
function setUpAlert(value: number): void {
  upAlert.value = value
}

function setDownAlert(value: number): void {
  downAlert.value = value
}

// 当前周期命中后回退该周期最后一根, 再切 5m 重放; 5m 命中则暂停并取消该方向勾选
function checkAlerts(): void {
  const bar = simDisplayBars.value[simDisplayBars.value.length - 1]
  if (!bar) return
  const up = alertPrice(upAlert.value)
  const down = alertPrice(downAlert.value)
  const upHit = upAlertOn.value && up !== null && bar.high >= up
  const downHit = downAlertOn.value && down !== null && bar.low <= down
  if (!upHit && !downHit) return
  if (chartPeriod.value !== '5m') {
    sim.rewindLastBar()
    chartPeriod.value = '5m'
    return
  }
  stopPlayback()
  if (upHit) upAlertOn.value = false
  if (downHit) downAlertOn.value = false
}

async function runTaskBacktest(): Promise<void> {
  if (!selectedTask.value || simMode.value) return

  isRunning.value = true
  errorMessage.value = ''
  try {
    const response = await postMessage(eMsg.eBacktest, {
      id: isolateData.value ? 0 : 1,
      selectedTask: selectedTask.value
    })
    const payload = response as BacktestPayload & { received?: { args?: BacktestPayload } }
    const result = payload.received?.args ?? payload
    if (result?.error) {
      errorMessage.value = result.error
      return
    }
    const kLine = result?.kLine ?? []
    const records = normalizeTradeRecords(result?.tradeRecords)
    backtestSummary.value = (payload.summarize ?? result?.summarize ?? null) as Record<string, unknown> | null
    klineData.value = normalizeKline(kLine)
    tradeRecords.value = records
    expandedRecords.value = new Set()
    chartPeriod.value = detectKlinePeriod(klineData.value)
    await focusFirstTrade(records)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : String(error)
  } finally {
    isRunning.value = false
  }
}

function clearTaskBacktest(): void {
  klineData.value = []
  tradeRecords.value = []
  backtestSummary.value = null
  expandedRecords.value = new Set()
  errorMessage.value = ''
}

async function startSim(): Promise<void> {
  const name = simSymbol.value.trim() || 'binance_swap_BTCUSDT'
  simSymbol.value = name
  if (sim.principal.value <= 0) {
    errorMessage.value = '请检查本金'
    return
  }

  isSimLoading.value = true
  errorMessage.value = ''
  upAlertOn.value = false
  downAlertOn.value = false
  ;(document.activeElement as HTMLElement | null)?.blur()
  try {
    const response = await postMessage(eMsg.eBacktest, { id: name })
    const payload = response as BacktestPayload & { received?: { args?: BacktestPayload } }
    const result = payload.received?.args ?? payload
    if (result?.error) {
      errorMessage.value = result.error
      return
    }
    const bars = normalizeKline(result?.kLine ?? [])
    if (!bars.length) {
      errorMessage.value = '未获取到K线数据'
      return
    }
    sim.start(bars)
    await focusSimLast(true)
    startPlayback()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : String(error)
  } finally {
    isSimLoading.value = false
  }
}

// 点击K线时让输入框/周期下拉失焦, 快捷键才能恢复
function blurActive(): void {
  ;(document.activeElement as HTMLElement | null)?.blur()
}

function handlePrimaryAction(): void {
  if (simMode.value) {
    if (simStarted.value) {
      stopPlayback()
      closeOrderDialog()
      upAlertOn.value = false
      downAlertOn.value = false
      sim.cancelTest()
      ;(document.activeElement as HTMLElement | null)?.blur()
      return
    }
    void startSim()
    return
  }
  void runTaskBacktest()
}

function handleSimKey(event: KeyboardEvent): void {
  if (!simMode.value || !simStarted.value || isSimLoading.value) return
  // 二级框优先: 输入框聚焦时也要能 Enter 确认 / Esc 取消
  if (orderDialog.value.open) {
    if (event.key === 'Enter') {
      event.preventDefault()
      event.stopPropagation()
      confirmOrder()
      return
    }
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      closeOrderDialog()
      return
    }
    if (event.key === ' ') event.preventDefault()
    return
  }
  const target = event.target as HTMLElement | null
  if (
    target &&
    (target.isContentEditable ||
      ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))
  )
    return
  switch (event.key) {
    case ' ':
    case 'Spacebar':
      event.preventDefault()
      if (event.repeat) return
      togglePlayback()
      return
    case 'l':
    case 'L':
      if (chartRef.value?.hasDrawingSelection()) return
      openOrderDialog('LONG')
      return
    case 's':
    case 'S':
      openOrderDialog('SHORT')
      return
    case 'c':
    case 'C':
      openOrderDialog('CLOSE')
      return
    case 'Escape':
      if (!chartRef.value?.activeTool) sim.undo()
  }
}

watch(selectedTask, (value, oldValue) => {
  stopPlayback()
  closeOrderDialog()
  if (value === SIM_TASK) {
    clearTaskBacktest()
    sim.cancelTest()
    upAlertOn.value = false
    downAlertOn.value = false
    activeTab.value = 'orders'
    return
  }
  if (oldValue === SIM_TASK) sim.cancelTest()
})

watch(chartPeriod, () => {
  if (simMode.value && simStarted.value) void focusSimLast()
})

onActivated(() => {
  window.addEventListener('keydown', handleSimKey, true)  // 捕获阶段先于绘图库取消工具, 才能判断 Esc 是否在绘图
})

onDeactivated(() => {
  stopPlayback()
  closeOrderDialog()
  window.removeEventListener('keydown', handleSimKey, true)
})

onMounted(() => {
  const pageData = inject<Ref<any>>('pageData')
  const list = pageData?.value as string[] | undefined
  taskList.value = list ?? []
  if (taskList.value.length)
    selectedTask.value = taskList.value[0]!
})
</script>

<template>
  <div class="page-body flex flex-col gap-3 overflow-hidden">

    <!-- K线图区域 -->
    <div class="panel relative shrink-0 p-4">
      <!-- 实例选择栏 -->
      <div class="flex flex-wrap items-center gap-3 mb-3">
        <span class="text-xs font-semibold text-ink-faint uppercase tracking-widest whitespace-nowrap">实例</span>

        <!-- 实例下拉 -->
        <div class="relative min-w-40 flex-1 max-w-56">
          <select v-model="selectedTask" :disabled="isRunning || isSimLoading" class="w-full appearance-none bg-paper border border-paper-line rounded-lg
                   pl-3 pr-8 py-1.5 text-sm font-medium text-ink
                   focus:outline-none focus:ring-2 focus:ring-indigo-400/40 focus:border-transparent
                   transition-all cursor-pointer disabled:cursor-not-allowed disabled:opacity-60">
            <option v-if="!taskList.length" value="" disabled>暂无实例</option>
            <option v-for="task in taskList" :key="task" :value="task">{{ task }}</option>
            <option :value="SIM_TASK">模拟回测</option>
          </select>
          <svg class="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-ink-faint"
            fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.5">
            <path stroke-linecap="round" stroke-linejoin="round" d="M19 9l-7 7-7-7" />
          </svg>
        </div>

        <!-- 模拟回测状态 -->
        <button v-if="simMode && simStarted" type="button" @click="handlePlaybackToggle"
          class="cursor-pointer rounded-full border px-2 py-0.5 text-[11px] font-medium transition-colors"
          :class="isPlaying
            ? 'border-emerald-200 bg-emerald-50 text-emerald-600'
            : 'border-amber-200 bg-amber-50 text-amber-600'"
          title="空格暂停/继续，每 0.5s 新增一根 K 线">
          {{ playbackLabel }}
        </button>

        <!-- 操作按钮组 -->
        <div class="ml-auto flex flex-wrap items-center justify-end gap-2">
          <template v-if="simMode">
            <div class="flex items-center gap-1 text-[11px] font-medium text-ink-soft"
              title="当前周期最高价达到该价→切到5m；5m再次达到→暂停并取消勾选">
              <span>上涨</span>
              <input v-model.number="upAlert" type="number" step="any" placeholder="价格"
                class="w-24 rounded border border-paper-line bg-paper px-2 py-1 text-xs text-ink focus:outline-none focus:ring-1 focus:ring-indigo-400/40" />
              <input v-model="upAlertOn" type="checkbox" title="启用上涨预警"
                class="h-3.5 w-3.5 accent-emerald-600 cursor-pointer" />
            </div>
            <div class="flex items-center gap-1 text-[11px] font-medium text-ink-soft"
              title="当前周期最低价达到该价→切到5m；5m再次达到→暂停并取消勾选">
              <span>下跌</span>
              <input v-model.number="downAlert" type="number" step="any" placeholder="价格"
                class="w-24 rounded border border-paper-line bg-paper px-2 py-1 text-xs text-ink focus:outline-none focus:ring-1 focus:ring-indigo-400/40" />
              <input v-model="downAlertOn" type="checkbox" title="启用下跌预警"
                class="h-3.5 w-3.5 accent-rose-600 cursor-pointer" />
            </div>
            <!-- symbol / 本金 靠右紧贴开始回测 -->
            <label class="flex items-center gap-1 text-[11px] font-medium text-ink-soft">
              <span>symbol</span>
              <input v-model="simSymbol" :readonly="simStarted" type="text" placeholder="binance_swap_BTCUSDT"
                class="w-44 rounded border border-paper-line bg-paper px-2 py-1 text-xs text-ink focus:outline-none focus:ring-1 focus:ring-indigo-400/40 read-only:bg-paper-deep/40" />
            </label>
            <label class="flex items-center gap-1 text-[11px] font-medium text-ink-soft">
              <span>本金</span>
              <input v-model.number="simPrincipal" :readonly="simStarted" type="number" min="1" step="100"
                class="w-20 rounded border border-paper-line bg-paper px-2 py-1 text-xs text-ink focus:outline-none focus:ring-1 focus:ring-indigo-400/40 read-only:bg-paper-deep/40" />
            </label>
          </template>

          <!-- 数据隔离开关 -->
          <label class="mr-1 flex items-center gap-1.5 text-xs font-medium text-ink-soft select-none cursor-pointer"
            :style="{ display: simMode ? 'none' : 'flex' }"
            :title="isolateData ? '数据隔离：逐根揭示K线回放，跑完整段才返回' : '快速回测：全量一次计算'">
            <input v-model="isolateData" type="checkbox" :disabled="isRunning"
              class="h-3.5 w-3.5 accent-indigo-600 cursor-pointer disabled:cursor-not-allowed" />
            数据隔离
          </label>

          <!-- 开始回测 / 取消测试 -->
          <button @click="handlePrimaryAction" :disabled="busy" :title="cancelMode ? '取消测试' : '开始回测'" class="group flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-semibold
                   transition-all duration-150 select-none
                   active:scale-95
                   disabled:opacity-50 disabled:cursor-not-allowed disabled:active:scale-100"
            :class="cancelMode
              ? 'bg-rose-600 hover:bg-rose-700 text-paper shadow-sm shadow-rose-200/50'
              : 'bg-emerald-600 hover:bg-emerald-700 text-paper shadow-sm shadow-emerald-200/50'">
            <svg v-if="cancelMode" class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="currentColor">
              <rect x="6" y="6" width="12" height="12" rx="1" />
            </svg>
            <svg v-else class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="currentColor">
              <path d="M8 5v14l11-7z" />
            </svg>
            {{ primaryLabel }}
          </button>

          <!-- 清空按钮 -->
          <button @click="clearTaskBacktest" title="清空回测结果" :style="{ display: simMode ? 'none' : 'flex' }" class="items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold
                   border border-paper-line bg-paper text-ink-soft
                   hover:bg-paper-deep hover:text-ink
                   active:scale-95 transition-all duration-150">
            <svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round"
                d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
            </svg>
            清空
          </button>
        </div>
      </div>

      <LightweightChart ref="chartRef" @pointerdown.capture="blurActive" v-model:period="chartPeriod" :data="chartData" :trade-records="chartTrades"
        :auto-price-range="!simMode" :height="chartHeight"
        :up-alert="simMode ? alertPrice(upAlert) : null"
        :down-alert="simMode ? alertPrice(downAlert) : null"
        @update:up-alert="setUpAlert" @update:down-alert="setDownAlert" />

      <!-- 下单二级框: s/l/c 先暂停, 再确认下注与杠杆 -->
      <div v-if="orderDialog.open"
        class="absolute left-1/2 top-24 z-30 w-72 -translate-x-1/2 rounded-xl border border-paper-line bg-paper/95 p-3 shadow-xl backdrop-blur">
        <div class="mb-2 flex items-center justify-between">
          <span class="text-xs font-semibold text-ink">{{ orderTitle }}</span>
          <span class="text-[11px] text-ink-faint">
            当前价 <span class="ml-1 font-mono text-ink">{{ orderPrice }}</span>
          </span>
        </div>
        <label class="mb-2 flex items-center gap-2 text-[11px] font-medium text-ink-soft">
          <span class="w-12">下注%</span>
          <input ref="orderBetInput" v-model.number="orderBet" type="number" min="1" max="100" step="1"
            class="min-w-0 flex-1 rounded border border-paper-line bg-paper px-2 py-1 text-xs text-ink focus:outline-none focus:ring-1 focus:ring-indigo-400/40" />
        </label>
        <label v-if="orderDialog.action !== 'CLOSE'" class="mb-2 flex items-center gap-2 text-[11px] font-medium text-ink-soft">
          <span class="w-12">lv</span>
          <input v-model.number="orderLv" type="number" min="1" step="1"
            class="min-w-0 flex-1 rounded border border-paper-line bg-paper px-2 py-1 text-xs text-ink focus:outline-none focus:ring-1 focus:ring-indigo-400/40" />
        </label>
        <p v-else class="mb-2 text-[11px] text-ink-faint">100% = 全部平仓</p>
        <template v-if="orderDialog.action !== 'CLOSE'">
          <label class="mb-2 flex items-center gap-2 text-[11px] font-medium text-ink-soft">
            <span class="w-12">止损价</span>
            <input v-model.number="orderStop" type="number" min="0" step="any" placeholder="可选"
              class="min-w-0 flex-1 rounded border border-paper-line bg-paper px-2 py-1 text-xs text-ink focus:outline-none focus:ring-1 focus:ring-indigo-400/40" />
          </label>
          <p v-if="orderStopTip" class="-mt-1 mb-2 text-[11px] text-rose-600">{{ orderStopTip }}</p>
        </template>
        <div class="flex items-center justify-end gap-2">
          <button type="button" @click="closeOrderDialog"
            class="rounded-lg border border-paper-line bg-paper px-3 py-1 text-xs font-semibold text-ink-soft hover:bg-paper-deep">
            取消
          </button>
          <button type="button" :disabled="!orderValid" @click="confirmOrder"
            class="rounded-lg bg-indigo-600 px-3 py-1 text-xs font-semibold text-white hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50">
            确认
          </button>
        </div>
      </div>
    </div>

    <!-- 拖拽分隔条: 上下调整 K 线图高度 -->
    <div class="group relative z-10 -my-2 flex h-2 shrink-0 cursor-row-resize items-center justify-center select-none"
      title="拖动调整 K 线图高度"
      @pointerdown.prevent="startChartResize" @pointermove.prevent="moveChartResize"
      @pointerup="endChartResize" @pointercancel="endChartResize">
      <span class="h-0.5 w-full rounded-full bg-paper-line transition-colors group-hover:bg-indigo-400/70"></span>
    </div>

    <!-- 下单记录 / 回测结果 -->
    <div class="panel flex-1 flex flex-col min-h-0">
      <!-- Tab 导航 -->
      <div class="flex items-center gap-3 px-4 py-3 border-b border-paper-line shrink-0">
        <div class="inline-flex rounded-lg bg-paper-deep p-1 gap-1">
          <button v-for="tab in tabs" :key="tab.key" @click="activeTab = tab.key"
            class="relative px-4 py-1.5 rounded-md text-sm font-medium transition-all duration-150 select-none" :class="activeTab === tab.key
              ? 'text-white bg-indigo-600 shadow-sm'
              : 'text-ink-soft bg-paper-soft hover:text-ink'">
            {{ tab.label }}
          </button>
        </div>
        <p v-if="errorMessage" class="ml-auto truncate text-xs font-medium text-rose-600" :title="errorMessage">
          {{ errorMessage }}
        </p>
      </div>

      <!-- Tab 内容 -->
      <div class="flex-1 overflow-auto min-h-0 [scrollbar-gutter:stable]">

        <!-- 下单记录 -->
        <template v-if="activeTab === 'orders'">
          <table class="w-full min-w-[1100px]">
            <thead class="bg-paper-deep/70 sticky top-0 z-10 backdrop-blur">
              <tr>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">顺序</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">币种</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">时间</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">持续时间(m)</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">开仓价</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">平仓价</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">方向</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">盈亏</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">交易次数</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">杠杆</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">仓位%</th>
                <th class="px-3 py-2.5 text-center text-xs font-semibold text-gray-400 uppercase tracking-wide">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-50">
              <tr v-if="!chartTrades.length">
                <td colspan="12" class="px-4 py-12 text-center text-sm text-gray-300">暂无交易轨迹</td>
              </tr>
              <tr v-for="row in tableRows" :key="row.key"
                :class="row.child ? 'bg-paper-deep/60' : 'hover:bg-gray-50 transition-colors duration-75'">
                <td class="px-3 py-2.5 text-center text-xs font-mono whitespace-nowrap"
                  :class="row.child ? 'text-gray-400' : 'text-gray-600 font-medium'">
                  {{ row.sequence }}
                </td>
                <td class="px-3 py-2.5 text-center text-xs whitespace-nowrap"
                  :class="row.child ? 'text-gray-400' : 'text-gray-700 font-medium'">
                  {{ row.symbol }}
                </td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-500 whitespace-nowrap" :title="row.time">{{ row.time }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-500 whitespace-nowrap">{{ row.duration }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-600 whitespace-nowrap">{{ row.openPrice }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-600 whitespace-nowrap">{{ row.closePrice }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-600 whitespace-nowrap">{{ row.direction }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono whitespace-nowrap" :class="row.profitTone">{{ row.profit }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-600 whitespace-nowrap">{{ row.count }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-500 whitespace-nowrap">{{ row.level }}</td>
                <td class="px-3 py-2.5 text-center text-xs font-mono text-gray-500 whitespace-nowrap">{{ row.position }}</td>
                <td class="px-3 py-2.5 text-center">
                  <div v-if="!row.child" class="flex items-center justify-center gap-2">
                    <button
                      class="px-2.5 py-1 rounded-md text-xs font-semibold text-indigo-600 bg-indigo-50 hover:bg-indigo-100"
                      @click="focusTrade(row.trade?.pos ?? 0)">
                      追踪
                    </button>
                    <button
                      class="min-w-9 px-2.5 py-1 rounded-md text-xs font-semibold text-indigo-600 bg-indigo-50 hover:bg-indigo-100 inline-flex items-center justify-center"
                      :aria-expanded="expandedRecords.has(row.recordIndex)"
                      :title="expandedRecords.has(row.recordIndex) ? '收起成交明细' : '展开成交明细'"
                      @click="toggleRecord(row.recordIndex)">
                      {{ expandedRecords.has(row.recordIndex) ? '^' : 'v' }}
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </template>

        <!-- 回测结果 -->
        <template v-else>
          <div v-if="backtestSummary" class="p-4 space-y-4">
            <div class="grid grid-cols-2 xl:grid-cols-4 gap-3">
              <div v-for="metric in summaryHighlights" :key="metric.path" :class="summaryCardClass(metric, metric.raw)">
                <span class="text-xs text-slate-400 font-medium">{{ metric.label }}</span>
                <span :class="['text-2xl font-bold font-mono leading-none', summaryValueClass(metric, metric.raw)]">
                  {{ metric.value }}<span v-if="metric.unit" class="text-sm font-normal ml-0.5">{{ metric.unit }}</span>
                </span>
              </div>
            </div>

            <div v-for="section in summarySections" :key="section.title" class="rounded-xl border border-paper-line bg-paper-soft">
              <div class="flex items-center justify-between px-4 pt-4 pb-3">
                <h3 class="text-sm font-semibold text-slate-700">{{ section.title }}</h3>
                <span class="text-xs text-slate-400">{{ section.metrics.length }}项</span>
              </div>
              <div class="grid grid-cols-2 xl:grid-cols-3 gap-3 px-4 pb-4">
                <div v-for="metric in section.metrics" :key="metric.path" :class="summaryCardClass(metric, metric.raw)">
                  <span class="text-xs text-slate-400 font-medium">{{ metric.label }}</span>
                  <span :class="['text-lg font-bold font-mono leading-none', summaryValueClass(metric, metric.raw)]">
                    {{ metric.value }}<span v-if="metric.unit" class="text-sm font-normal ml-0.5">{{ metric.unit }}</span>
                  </span>
                </div>
              </div>
            </div>

            <div v-if="scoreDetails.length" class="rounded-xl border border-paper-line bg-paper-soft p-4">
              <div class="flex items-center justify-between mb-3">
                <h3 class="text-sm font-semibold text-slate-700">评分说明</h3>
                <span class="text-xs text-slate-400">{{ scoreDetails.length }}条</span>
              </div>
              <div class="space-y-2">
                <div v-for="(detail, index) in scoreDetails" :key="`${index}-${detail}`"
                  class="rounded-lg bg-paper px-3 py-2 text-sm text-ink-soft">
                  {{ detail }}
                </div>
              </div>
            </div>
          </div>
          <div v-else class="p-8 text-center text-sm text-ink-faint">
            暂无回测结果
          </div>
        </template>

      </div>
    </div>

    <!-- 回测/取数进行中的遮罩：拦截全部点击，避免加载期间误操作 -->
    <div v-if="busy" class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm cursor-wait">
      <div class="flex flex-col items-center gap-2 rounded-xl border border-paper-line bg-paper-soft px-8 py-6 shadow-2xl">
        <i class="ri-loader-4-line animate-spin text-2xl text-indigo-600"></i>
        <p class="text-sm font-semibold text-ink">{{ busyTitle }}</p>
        <p class="text-xs text-ink-faint">{{ busyHint }}</p>
      </div>
    </div>

  </div>
</template>
