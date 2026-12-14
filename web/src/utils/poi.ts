import type { KlinePeriod } from './kline'
import type { PoiZone } from '../types'

// 图表周期与服务器 POI 周期(1W/1D/4h/1h)精确对应; 没有对应周期就不画
const PERIOD_TF: Partial<Record<KlinePeriod, string>> = {
  '1h': '1h',
  '4h': '4h',
  '1d': '1D',
  '1w': '1W',
}
// 少于 1h 的周期是特例: 画现价最近的支撑 + 阻力各一条
const NEAREST_PERIODS = new Set<KlinePeriod>(['5m', '15m', '30m'])

export type PoiMode = 'all' | 'current' | 'off'

export interface PoiFilterOptions {
  mode: PoiMode
  period: KlinePeriod
  price: number
}

function nearestZone(zones: PoiZone[], side: string, price: number): PoiZone | null {
  let best: PoiZone | null = null
  let bestDistance = Infinity
  for (const zone of zones) {
    if (zone.side !== side) continue
    const distance = Math.abs(zone.mid - price)
    if (distance >= bestDistance) continue
    bestDistance = distance
    best = zone
  }
  return best
}

/** 行情页 POI 筛选: 全周期 / 当前周期 / 不显示; 少于1h的当前周期取最近支撑+阻力 */
export function selectPoiZones(zones: PoiZone[], options: PoiFilterOptions): PoiZone[] {
  if (!zones.length || options.mode === 'off') return []
  if (options.mode === 'all') return zones
  const tf = PERIOD_TF[options.period]
  if (tf) return zones.filter((zone) => zone.tf === tf)
  if (!NEAREST_PERIODS.has(options.period)) return []
  return ['S', 'R']
    .map((side) => nearestZone(zones, side, options.price))
    .filter((zone): zone is PoiZone => zone !== null)
}
