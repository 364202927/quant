import { computed, ref, shallowRef, type Ref } from 'vue'
import type { BacktestTradeRecord, CandlestickData } from '../types'
import {
  barTimeSeconds,
  bucketStart,
  lowerBoundTime,
  resampleKline,
  type KlinePeriod,
} from './kline'

type SimSide = 'LONG' | 'SHORT'

interface SimLeg {
  behavior: 'buy' | 'sell'
  time: number
  lv: number
  position: number
  price: number
  profit?: number
  stop?: number | null
}

interface SimRecord {
  dir: SimSide
  legs: SimLeg[]
}

interface SimPosition {
  side: 1 | -1
  dir: SimSide
  entry: number
  qty: number
  margin: number
  fee: number
  lv: number
  stop: number | null
  recordIndex: number
}

interface SimSnapshot {
  cash: number
  position: SimPosition | null
  records: SimRecord[]
}

function clampPercent(value: number): number {
  return Math.min(Math.max(value, 0), 100)
}

const INITIAL_REVEAL_SECONDS = 60 * 24 * 60 * 60  // 回测从 2 个月开始
const FEE_RATE = 0.0005  // 简单手续费: 0.05%/边
const QTY_EPS = 1e-8

// 模拟回测状态机: 服务端只给 5m K 线, 这里负责按周期揭示、下单、撤销与实时权益
export function useSimBacktest(period: Ref<KlinePeriod>) {
  const symbol = ref('binance_swap_BTCUSDT')
  const principal = ref(1000)

  const started = ref(false)
  const rawBars = shallowRef<CandlestickData[]>([])
  const revealed = ref(0)
  const cash = ref(0)
  const position = shallowRef<SimPosition | null>(null)
  const records = shallowRef<SimRecord[]>([])
  const snapshot = shallowRef<SimSnapshot | null>(null)

  const fullBars = computed(() => resampleKline(rawBars.value, period.value))
  const displayBars = computed(() =>
    resampleKline(rawBars.value, period.value, revealed.value),
  )
  const hasMore = computed(
    () => started.value && revealed.value < rawBars.value.length,
  )
  const lastBar = computed(() => displayBars.value[displayBars.value.length - 1] ?? null)
  const equity = computed(() => {
    const bar = lastBar.value
    const pos = position.value
    if (!bar || !pos) return cash.value
    return cash.value + (bar.close - pos.entry) * pos.qty * pos.side
  })
  const positionDir = computed<SimSide | null>(() => position.value?.dir ?? null)

  const principalModel = computed<number>({
    get: () => (started.value ? Number(equity.value.toFixed(2)) : principal.value),
    set: (value) => {
      if (!started.value) principal.value = Number(value) || 0
    },
  })

  const tradeRecords = computed<BacktestTradeRecord[]>(() => {
    const indexByTime = new Map<number, number>()
    displayBars.value.forEach((bar, index) => {
      const seconds = barTimeSeconds(bar.time)
      if (seconds !== null) indexByTime.set(seconds, index)
    })
    return records.value.flatMap((record) => {
      const trades = record.legs.flatMap((leg) => {
        const pos =
          indexByTime.get(leg.time) ??
          indexByTime.get(bucketStart(leg.time, period.value))
        if (pos === undefined) return []
        return [{
          behavior: leg.behavior,
          lv: leg.lv,
          pos,
          'position%': leg.position,
          price: leg.price,
          profit: leg.profit,
          stop: leg.stop,
        }]
      })
      if (!trades.length) return []
      return [{ type: 'contract', dir: record.dir, symbol: symbol.value, trades }]
    })
  })

  function lastRevealedTime(): number {
    const bar = rawBars.value[revealed.value - 1]
    return bar ? (barTimeSeconds(bar.time) ?? 0) : 0
  }

  function cloneSnapshot(): SimSnapshot {
    return {
      cash: cash.value,
      position: position.value ? { ...position.value } : null,
      records: records.value.map((record) => ({
        ...record,
        legs: record.legs.map((leg) => ({ ...leg })),
      })),
    }
  }

  // 揭示从第一根起 initialSeconds 内的 5m K线, 模拟回测固定先看 1 个月
  function revealForDuration(initialSeconds: number): void {
    const first = rawBars.value[0]
    const firstSeconds = first ? barTimeSeconds(first.time) : null
    if (firstSeconds === null) {
      revealed.value = 0
      return
    }
    revealed.value = lowerBoundTime(rawBars.value, firstSeconds + initialSeconds)
  }

  function start(bars: CandlestickData[]): void {
    rawBars.value = bars
    revealed.value = 0
    cash.value = Number(principal.value) || 0
    position.value = null
    records.value = []
    snapshot.value = null
    started.value = true
    revealForDuration(INITIAL_REVEAL_SECONDS)
  }

  function play(): boolean {
    if (!started.value) return false
    const currentIndex = displayBars.value.length - 1
    if (currentIndex < 0) return false
    const boundaryBar = fullBars.value[currentIndex + 2]
    const boundary = boundaryBar
      ? (barTimeSeconds(boundaryBar.time) ?? Infinity)
      : Infinity
    const next = lowerBoundTime(rawBars.value, boundary)
    if (next <= revealed.value) return false
    revealed.value = next
    checkStop()
    return true
  }

  // 止损: 多仓看 low, 空仓看 high; 跳空穿过止损价时按更差的今开成交
  function checkStop(): void {
    const pos = position.value
    const bar = lastBar.value
    if (!pos || pos.stop === null || !bar) return
    const hit = pos.side === 1 ? bar.low <= pos.stop : bar.high >= pos.stop
    if (!hit) return
    const fill = pos.side === 1 ? Math.min(pos.stop, bar.open) : Math.max(pos.stop, bar.open)
    closeAt(100, fill)
  }

  // 预警切周期前回退当前周期最后一根 K 线: 让 5m 从触发前开始重放, 不跳过上涨/下跌那几根
  function rewindLastBar(): void {
    const bars = displayBars.value
    const last = bars[bars.length - 1]
    const seconds = last ? barTimeSeconds(last.time) : null
    if (seconds === null) return
    revealed.value = lowerBoundTime(
      rawBars.value,
      bucketStart(seconds, period.value),
    )
  }

  // 同向已有持仓时加仓(均价合并, 追加到同一条轨迹); 反向持仓中不开仓
  function open(dir: SimSide, percent: number, leverage: number, stop: number | null): void {
    const held = position.value
    if (!started.value || (held && held.dir !== dir)) return
    const bar = lastBar.value
    if (!bar || !(bar.close > 0)) return
    const time = lastRevealedTime()
    const openedThisBar = records.value.some((record) =>
      record.legs.some((l) => l.time === time && l.behavior === (record.dir === 'LONG' ? 'buy' : 'sell')),
    )
    if (openedThisBar) return  // 每根 5m K线只开 1 次仓, 避免同K线多笔冲突
    const percentValue = clampPercent(Number(percent) || 0)
    if (percentValue <= 0) return
    const free = Math.max(equity.value - (held?.margin ?? 0), 0)
    const margin = Math.min((Math.max(equity.value, 0) * percentValue) / 100, free)
    if (margin <= 0) return
    const leverageValue = Math.max(Math.floor(Number(leverage) || 1), 1)
    const notional = margin * leverageValue
    const heldQty = held?.qty ?? 0
    const qty = heldQty + notional / bar.close
    const pos: SimPosition = {
      side: dir === 'LONG' ? 1 : -1,
      dir,
      entry: ((held?.entry ?? 0) * heldQty + notional) / qty,
      qty,
      margin: (held?.margin ?? 0) + margin,
      fee: (held?.fee ?? 0) + notional * FEE_RATE,
      lv: leverageValue,
      stop: stop ?? held?.stop ?? null,
      recordIndex: held?.recordIndex ?? records.value.length,
    }
    const leg: SimLeg = {
      behavior: dir === 'LONG' ? 'buy' : 'sell',
      time,
      lv: leverageValue,
      position: percentValue,
      price: bar.close,
      stop: pos.stop,
    }
    snapshot.value = cloneSnapshot()
    cash.value -= notional * FEE_RATE
    position.value = pos
    records.value = held
      ? records.value.map((record, index) =>
          index === pos.recordIndex ? { ...record, legs: [...record.legs, leg] } : record,
        )
      : [...records.value, { dir, legs: [leg] }]
  }

  // 平仓同样按下注百分比: 100% 全平, 其余按比例减仓
  function close(percent: number): void {
    const bar = lastBar.value
    if (bar) closeAt(percent, bar.close)
  }

  // 统一平仓入口: price 为成交价(手动平仓取收盘, 止损取止损价)
  function closeAt(percent: number, price: number): void {
    if (!started.value) return
    const pos = position.value
    if (!pos) return
    const percentValue = clampPercent(Number(percent) || 0)
    if (percentValue <= 0) return
    const fraction = percentValue / 100
    const closeQty = pos.qty * fraction
    if (closeQty <= QTY_EPS) return
    const full = fraction >= 1 || closeQty >= pos.qty - QTY_EPS
    snapshot.value = cloneSnapshot()
    const realized = (price - pos.entry) * closeQty * pos.side
    const closeFee = closeQty * price * FEE_RATE
    const openFee = pos.fee * fraction
    cash.value += realized - closeFee
    const remainingQty = full ? 0 : pos.qty - closeQty
    position.value = full
      ? null
      : {
          ...pos,
          qty: remainingQty,
          margin: pos.margin * (1 - fraction),
          fee: pos.fee - openFee,
        }
    records.value = records.value.map((record, index) => {
      if (index !== pos.recordIndex) return record
      return {
        ...record,
        legs: [
          ...record.legs,
          {
            behavior: pos.side === 1 ? 'sell' : 'buy',
            time: lastRevealedTime(),
            lv: pos.lv,
            position: full ? 100 : fraction * 100,
            price,
            profit: realized - closeFee - openFee,
          },
        ],
      }
    })
  }

  // esc: 仅撤销最近一次下单, 恢复当时的现金/持仓/轨迹
  function undo(): void {
    const saved = snapshot.value
    if (!started.value || !saved) return
    cash.value = saved.cash
    position.value = saved.position
    records.value = saved.records
    snapshot.value = null
  }

  // 开始按钮变为取消测试时调用: 结束并清空本次模拟, 表单值保留
  function cancelTest(): void {
    started.value = false
    rawBars.value = []
    revealed.value = 0
    cash.value = 0
    position.value = null
    records.value = []
    snapshot.value = null
  }

  return {
    symbol,
    principal,
    started,
    hasMore,
    principalModel,
    displayBars,
    tradeRecords,
    equity,
    positionDir,
    start,
    play,
    rewindLastBar,
    openLong: (percent: number, leverage: number, stop: number | null) =>
      open('LONG', percent, leverage, stop),
    openShort: (percent: number, leverage: number, stop: number | null) =>
      open('SHORT', percent, leverage, stop),
    close,
    undo,
    cancelTest,
  }
}
