// 通用类型
export type TradeSide = 'buy' | 'sell'
export type OrderType = 'market' | 'limit'
export type OrderStatus = 'open' | 'closed' | 'canceled'
export type StrategyStatus = 'running' | 'stopped' | 'error'

// K线数据
export interface CandlestickData {
  time: number | string
  open: number
  high: number
  low: number
  close: number
  volume?: number
  vwap?: number | null
  fundingBps?: number | null
  oi?: number | null
  cvd?: number | null
}

// 反应端 POI(后端 poiSentinel 快照)
export interface PoiZone {
  low: number
  high: number
  mid: number
  tf: string
  side: string
  startAt: number
  tier?: string
  parentId?: string
  weight?: number
  kind?: string
  state?: string
  touches?: number
}

export interface PoiLiquidityPool {
  id: string
  low: number
  high: number
  mid: number
  side: string
  tf: string
  source: string
  estimated: boolean
  state: string
}

export interface PoiPair {
  id: string
  side: string
  state: string
  reaction: PoiZone
  entryLiquidity: PoiLiquidityPool
  targetPois: PoiZone[]
  createdAt?: number
}

export interface RiskContext {
  trend1d: string
  riskState: string
  fundingPct: number
  alerts: string[]
  dataOk: boolean
  snapshotAt: number
}

// 策略日志分类: 普通/信号/订单/错误
export type LogCategory = 'log' | 'signal' | 'order' | 'error'

export interface LogEntry {
  id: string
  time: string
  category: LogCategory
  message: string
}

// 策略
export interface Strategy {
  id: string
  name: string
  symbol: string
  timeframe: string
  status: StrategyStatus
  profit: number
  winRate: number
}

// 订单
export interface Order {
  id: string
  symbol: string
  side: TradeSide
  type: OrderType
  price: number
  amount: number
  filled: number
  status: OrderStatus
  timestamp: number
}

// 回测订单
export interface BacktestOrder {
  id: string
  time: string
  symbol: string
  side: TradeSide
  price: number
  amount: number
  profit: number
}

export interface BacktestTrade {
  behavior: TradeSide
  lv: number
  pos: number
  'position%': number
  price?: number
  profit?: number
  stop?: number | null
}

export interface BacktestTradeRecord {
  type: 'contract' | 'spot' | 'stock' | string
  dir: 'SHORT' | 'LONG' | string
  symbol?: string
  trades: BacktestTrade[]
}

export interface BacktestTradeRow extends BacktestTrade {
  id: string
  type: string
  dir: string
  label: string
}

// 菜单项
export interface MenuItem {
  id: eMenuId
  name: string
  icon: string
}

// 菜单 ID
export const eMenuId = {
  eAssets: 0,      // 资产
  eMarket: 1,      // 行情
  eStrategy: 2,    // 策略管理
  eBacktest: 3,    // 回测
  eOrders: 4,      // 订单管理
  eSettings: 20,   // 设置
} as const
export type eMenuId = typeof eMenuId[keyof typeof eMenuId]

export const eMsg = {
  // get 数据
  eWebInit: 1000,     // web 初始化
  ePage_k: 1001,      // 行情
  ePage_cta: 1002,
  ePage_test: 1003,
  ePage_order: 1004,
  ePage_poi: 1005,    // 行情页 POI
  ePage_log: 1010,    // 策略日志

  // save 数据
  eSaveFile: 10000,   // 同步后台
  eBacktest: 11000,   // 发送回测数据
} as const
export type eMsg = typeof eMsg[keyof typeof eMsg]
