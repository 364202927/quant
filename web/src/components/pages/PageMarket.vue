<script setup lang="ts">
import {
  computed,
  nextTick,
  onActivated,
  onDeactivated,
  onMounted,
  onUnmounted,
  ref,
  shallowRef,
  watch,
} from "vue";
import * as echarts from "echarts";
import LightweightChart from "../../utils/LightweightChart.vue";
import { eMsg, type CandlestickData, type PoiZone, type RiskContext } from "../../types";
import { postMessage } from "../../utils/common";
import { uiColors } from "../../config/theme";
import {
  barTimeSeconds,
  fixedPeriodSeconds,
  type KlinePeriod,
} from "../../utils/kline";
import type {
  DepthGrid,
  HeatCell,
  LiqGrid,
} from "../../utils/heatmapPrimitive";

const YEAR_SECONDS = 365 * 86400;
const LATEST_POLL_MS = 60 * 1000;
const HEAT_RETRY_MS = 2 * 1000;
const HEAT_RETRY_MAX = 20;
const MAX_LATEST_GAP_SECONDS = 3600;
const INITIAL_VISIBLE_BARS = 576;
const GRID_BUCKETS = 800;
const GRID_DEBOUNCE_MS = 250;
const GRID_MOVE_RATIO = 0.08;
// 初始价格轴包含最近价 ±4% 内的清算档位, 让热力带和 K 线同时可见
const LIQ_PRICE_SPAN = 0.04;
const VISIBLE_DEBOUNCE_MS = 120;
const OLDER_COOLDOWN_MS = 300;
const POI_POLL_MS = 60 * 1000;

interface MarketResponse {
  kLine?: unknown;
  start?: number | null;
  end?: number | null;
  hasMore?: boolean;
  depth?: unknown;
  liq?: unknown;
  grid?: boolean;
  heatEnd?: number | null;
  heatUpdated?: boolean;
}

interface VisibleRangePayload {
  from: number;
  to: number;
  timeFrom: number;
  timeTo: number;
}

interface PoiPairView {
  side: string;
  reactionLow: number;
  reactionHigh: number;
  liquidityLow: number;
  liquidityHigh: number;
  targets: number;
}

const coins = ref<string[]>([]);
const selectedCoin = ref("");
const period = ref<KlinePeriod>("5m");
const allKline = shallowRef<CandlestickData[]>([]);
const hasMore = ref(false);
const isBusy = ref(false);
const isLoadingCoins = ref(false);
const busyTitle = ref("");
const busyHint = ref("");
const loadError = ref("");
const flowHint = ref("");
const showDepth = ref(true);
const showLiq = ref(true);
const showPoi = ref(true);
const poiActiveZones = shallowRef<PoiZone[]>([]);
const poiOneDayZones = shallowRef<PoiZone[]>([]);
const poiCoin = ref("");
const poiRisk = shallowRef<RiskContext | null>(null);
const poiPairs = shallowRef<PoiPairView[]>([]);
const poiWarnings = shallowRef<string[]>([]);
const depthGrid = shallowRef<DepthGrid | null>(null);
const liqGrid = shallowRef<LiqGrid | null>(null);
const chartRef = ref<InstanceType<typeof LightweightChart> | null>(null);
let loadToken = 0;
let poiToken = 0;
let poiTimer: number | null = null;
let latestTimer: number | null = null;
let latestRetryTimer: number | null = null;
let lastHeatEnd = 0;
let heatRetryLeft = 0;
let visibleTimer: number | null = null;
let gridTimer: number | null = null;
let gridToken = 0;
let lastGridRange: { from: number; to: number } | null = null;
let lastOlderAt = 0;

const marketTitle = computed(() => selectedCoin.value || "K线");
const periodLabel = computed(() =>
  period.value === "1M" ? "month" : period.value,
);
const poiMatched = computed(
  () => !!poiCoin.value && poiCoin.value === selectedCoin.value,
);
const poiCurrentZones = computed(() =>
  ["5m", "15m", "30m", "1h", "4h"].includes(period.value)
    ? poiActiveZones.value
    : poiOneDayZones.value,
);
const poiAvailable = computed(
  () => poiCurrentZones.value.length > 0 && poiMatched.value,
);
const poiStatus = computed(() => {
  const risk = poiRisk.value;
  if (!risk || !poiMatched.value) return "";
  const alerts = Array.isArray(risk.alerts) && risk.alerts.length
    ? ` · ${risk.alerts.join(" / ")}`
    : "";
  return `${risk.riskState} · 1D ${risk.trend1d} · 资金分位 ${(risk.fundingPct * 100).toFixed(0)}%${alerts}`;
});
const poiPairStatus = computed(() => {
  if (!poiMatched.value || !poiPairs.value.length) return "";
  return poiPairs.value
    .map(
      (pair) =>
        `${pair.side} 反应 ${pair.reactionLow.toFixed(0)}-${pair.reactionHigh.toFixed(0)} · 流动性 ${pair.liquidityLow.toFixed(0)}-${pair.liquidityHigh.toFixed(0)} · 目标 ${pair.targets}`,
    )
    .join(" | ");
});
const poiWarningStatus = computed(() =>
  poiMatched.value && poiWarnings.value.length
    ? `POI告警: ${poiWarnings.value.join(" / ")}`
    : "",
);
const visiblePoiZones = computed(() =>
  poiAvailable.value && showPoi.value ? poiCurrentZones.value : [],
);
const klineSummary = computed(() => {
  if (!selectedCoin.value) return "请选择币种";
  const bars = allKline.value;
  const first = bars[0];
  const last = bars[bars.length - 1];
  if (!first || !last) return `${periodLabel.value} · 暂无数据`;
  return `${periodLabel.value} · 已加载 ${bars.length} 根 · ${formatBarTime(first)} ~ ${formatBarTime(last)}`;
});

const fearGreedValue = ref(50);
const fearGreedChart = ref<HTMLDivElement | null>(null);
let echartsInstance: echarts.ECharts | null = null;

function toNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

function isValidNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function hasFlowValue(bar: CandlestickData): boolean {
  return isValidNumber(bar.oi) || isValidNumber(bar.cvd);
}

function formatBarTime(bar: CandlestickData): string {
  const seconds = barTimeSeconds(bar.time);
  if (seconds === null) return "-";
  const date = new Date(seconds * 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function normalizeKlineRows(rows: unknown): CandlestickData[] {
  if (!Array.isArray(rows)) return [];
  const result: CandlestickData[] = [];
  rows.forEach((row) => {
    const item = row as Record<string, unknown>;
    const open = toNumber(item.open);
    const high = toNumber(item.high);
    const low = toNumber(item.low);
    const close = toNumber(item.close);
    if (
      item.time === undefined ||
      open === null ||
      high === null ||
      low === null ||
      close === null
    )
      return;

    const bar: CandlestickData = {
      time: typeof item.time === "number" ? item.time : String(item.time),
      open,
      high,
      low,
      close,
    };
    const volume = toNumber(item.volume ?? item.vol);
    if (volume !== null) bar.volume = volume;
    const fundingBps = toNumber(item.funding_bps ?? item.fundingBps);
    if (fundingBps !== null) bar.fundingBps = fundingBps;
    const oi = toNumber(item.oi);
    if (oi !== null) bar.oi = oi;
    const cvd = toNumber(item.cvd);
    if (cvd !== null) bar.cvd = cvd;
    result.push(bar);
  });
  return result;
}

function normalizeCells(raw: unknown, clampToOne = true): HeatCell[] {
  if (!Array.isArray(raw)) return [];
  const cells: HeatCell[] = [];
  raw.forEach((entry) => {
    if (!Array.isArray(entry) || entry.length < 3) return;
    const time = toNumber(entry[0]);
    const row = toNumber(entry[1]);
    const value = toNumber(entry[2]);
    if (time === null || row === null || value === null || value <= 0) return;
    cells.push([Math.floor(time), Math.floor(row), clampToOne ? Math.min(value, 1) : value]);
  });
  return cells;
}

function normalizeDepth(raw: unknown): DepthGrid | null {
  if (!raw || typeof raw !== "object") return null;
  const item = raw as Record<string, unknown>;
  const start = toNumber(item.start);
  const end = toNumber(item.end);
  const step = toNumber(item.step);
  const priceMin = toNumber(item.priceMin);
  const rows = toNumber(item.rows);
  if (
    start === null ||
    end === null ||
    step === null ||
    priceMin === null ||
    rows === null
  )
    return null;
  if (step <= 0 || rows <= 0 || end <= start) return null;
  const rowCount = Math.floor(rows);
  const bid = normalizeCells(item.bid).filter((cell) => cell[1] < rowCount);
  const ask = normalizeCells(item.ask).filter((cell) => cell[1] < rowCount);
  if (!bid.length && !ask.length) return null;
  return {
    start,
    end,
    step,
    priceMin,
    rows: rowCount,
    interval: toNumber(item.interval) ?? 300,
    bid,
    ask,
  };
}

function normalizeLiq(raw: unknown): LiqGrid | null {
  if (!raw || typeof raw !== "object") return null;
  const item = raw as Record<string, unknown>;
  const start = toNumber(item.start);
  const end = toNumber(item.end);
  const step = toNumber(item.step);
  const priceMin = toNumber(item.priceMin);
  const rows = toNumber(item.rows);
  const interval = toNumber(item.interval);
  const max = toNumber(item.max);
  if (
    start === null ||
    end === null ||
    step === null ||
    priceMin === null ||
    rows === null ||
    interval === null ||
    max === null
  )
    return null;
  if (step <= 0 || rows <= 0 || end <= start || interval <= 0 || max <= 0) return null;
  const rowCount = Math.floor(rows);
  const cells = normalizeCells(item.cells, false).filter((cell) => cell[1] < rowCount);
  if (!cells.length) return null;
  return {
    start,
    end,
    step,
    priceMin,
    rows: rowCount,
    interval,
    max,
    cells,
  };
}

function alignCvd(
  rows: CandlestickData[],
  boundaryTime: number,
  anchorCvd: number | null | undefined,
): CandlestickData[] {
  if (!isValidNumber(anchorCvd)) return rows;
  const boundary = rows.find(
    (bar) => barTimeSeconds(bar.time) === boundaryTime,
  );
  if (!boundary || !isValidNumber(boundary.cvd)) return rows;
  const offset = anchorCvd - boundary.cvd;
  if (offset === 0) return rows;
  return rows.map((bar) =>
    isValidNumber(bar.cvd) ? { ...bar, cvd: bar.cvd + offset } : bar,
  );
}

function refreshFlowHint(bars: CandlestickData[]): void {
  flowHint.value = bars.some(hasFlowValue) ? "" : "无 OrderFlow 数据";
}

function normalizePoiReactions(raw: unknown): PoiZone[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const item = entry as Record<string, unknown>;
    const low = toNumber(item.low);
    const high = toNumber(item.high);
    const mid = toNumber(item.mid);
    const startAt = toNumber(item.startAt) ?? 0;
    const tf = typeof item.tf === "string" ? item.tf : "";
    const side = typeof item.side === "string" ? item.side : "";
    const tier = typeof item.tier === "string" ? item.tier : "";
    const parentId = typeof item.parentId === "string" ? item.parentId : "";
    if (low === null || high === null || mid === null || !tf || !side) return [];
    return [{ low, high, mid, tf, side, startAt, tier, parentId }];
  });
}

function normalizeRisk(raw: unknown): RiskContext | null {
  if (!raw || typeof raw !== "object") return null;
  const item = raw as Record<string, unknown>;
  const fundingPct = toNumber(item.fundingPct);
  const snapshotAt = toNumber(item.snapshotAt) ?? 0;
  if (fundingPct === null) return null;
  return {
    trend1d: typeof item.trend1d === "string" ? item.trend1d : "range",
    riskState: typeof item.riskState === "string" ? item.riskState : "NORMAL",
    fundingPct,
    alerts: Array.isArray(item.alerts) ? item.alerts.filter((x): x is string => typeof x === "string") : [],
    dataOk: item.dataOk !== false,
    snapshotAt,
  };
}

function normalizePoiPairs(raw: unknown): PoiPairView[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const item = entry as Record<string, unknown>;
    const reaction = item.reaction as Record<string, unknown> | undefined;
    const liquidity = item.entryLiquidity as Record<string, unknown> | undefined;
    const reactionLow = toNumber(reaction?.low);
    const reactionHigh = toNumber(reaction?.high);
    const liquidityLow = toNumber(liquidity?.low);
    const liquidityHigh = toNumber(liquidity?.high);
    if (
      reactionLow === null ||
      reactionHigh === null ||
      liquidityLow === null ||
      liquidityHigh === null ||
      typeof item.side !== "string"
    )
      return [];
    return [
      {
        side: item.side,
        reactionLow,
        reactionHigh,
        liquidityLow,
        liquidityHigh,
        targets: Array.isArray(item.targetPois)
          ? item.targetPois.length
          : Array.isArray(item.targetLiquidity)
            ? item.targetLiquidity.length
            : 0,
      },
    ];
  });
}

function applyPoiPayload(raw: unknown): void {
  if (!raw || typeof raw !== "object") {
    poiCoin.value = "";
    poiRisk.value = null;
    poiPairs.value = [];
    poiWarnings.value = [];
    poiActiveZones.value = [];
    poiOneDayZones.value = [];
    return;
  }
  const payload = raw as Record<string, unknown>;
  poiCoin.value = typeof payload.coin === "string" ? payload.coin : "";
  const reactions = normalizePoiReactions(payload.reactions);
  poiOneDayZones.value = reactions.filter(
    (zone) => zone.tf === "1D" && zone.tier !== "SECONDARY",
  );
  // 少于1D周期: 只画当前剧本的 reaction POI(多空各一个), 与剧本严格一致
  poiActiveZones.value = normalizePoiReactions(payload.activeReactions);
  poiRisk.value = normalizeRisk(payload.risk);
  poiPairs.value = normalizePoiPairs(payload.pairs);
  poiWarnings.value = Array.isArray(payload.warnings)
    ? payload.warnings.filter((item): item is string => typeof item === "string")
    : [];
}

async function loadPoi(): Promise<void> {
  const coin = selectedCoin.value;
  if (!coin) return;
  const token = ++poiToken;
  try {
    const response = await postMessage(eMsg.ePage_poi);
    if (token !== poiToken || coin !== selectedCoin.value) return;
    applyPoiPayload((response.received?.args as { poi?: unknown } | undefined)?.poi);
  } catch (error) {
    console.error("POI 加载失败", error);
  }
}

function startPoiPoll(): void {
  stopPoiPoll();
  poiTimer = window.setInterval(() => {
    void loadPoi();
  }, POI_POLL_MS);
}

function stopPoiPoll(): void {
  if (poiTimer !== null) {
    window.clearInterval(poiTimer);
    poiTimer = null;
  }
}

// 显示清算热力时, 让初始价格轴同时容纳可见K线和最近价 ±4% 内的清算档位
function fitLiqPriceRange(): void {
  const bars = allKline.value;
  const range = chartRef.value?.visibleTimeRange();
  if (!bars.length || !range) return;
  let last: CandlestickData | null = null;
  let from = Infinity;
  let to = -Infinity;
  for (const bar of bars) {
    const seconds = barTimeSeconds(bar.time);
    if (seconds === null || seconds < range.from || seconds > range.to) continue;
    last = bar;
    from = Math.min(from, bar.low);
    to = Math.max(to, bar.high);
  }
  if (!last) return;
  const grid = liqGrid.value;
  if (grid) {
    const low = last.close * (1 - LIQ_PRICE_SPAN);
    const high = last.close * (1 + LIQ_PRICE_SPAN);
    for (const [, row] of grid.cells) {
      const price = grid.priceMin + row * grid.step;
      if (price < low || price > high) continue;
      from = Math.min(from, price);
      to = Math.max(to, price);
    }
  }
  if (!Number.isFinite(from) || !Number.isFinite(to) || to <= from) return;
  const pad = (to - from) * 0.04;
  chartRef.value?.setPriceRange({ from: from - pad, to: to + pad });
}

function beginBusy(title: string, hint: string): void {
  busyTitle.value = title;
  busyHint.value = hint;
  isBusy.value = true;
}

function endBusy(): void {
  isBusy.value = false;
}

function resetGrid(): void {
  gridToken += 1;
  lastGridRange = null;
  lastHeatEnd = 0;
  heatRetryLeft = 0;
  if (latestRetryTimer !== null) {
    window.clearTimeout(latestRetryTimer);
    latestRetryTimer = null;
  }
  liqGrid.value = null;
  depthGrid.value = null;
  chartRef.value?.applyLiqHeatmap(null);
  chartRef.value?.applyDepthHeatmap(null);
}

function applyLiqPayload(raw: unknown): void {
  const grid = normalizeLiq(raw);
  liqGrid.value = grid;
  chartRef.value?.applyLiqHeatmap(showLiq.value ? grid : null);
}

function applyDepthPayload(raw: unknown): void {
  const grid = normalizeDepth(raw);
  depthGrid.value = grid;
  chartRef.value?.applyDepthHeatmap(showDepth.value ? grid : null);
}

function periodSeconds(): number {
  return fixedPeriodSeconds[period.value] || 30 * 86400;
}

function lastBarsTimeRange(): { from: number; to: number } | null {
  const bars = allKline.value;
  if (!bars.length) return null;
  const firstIndex = Math.max(bars.length - INITIAL_VISIBLE_BARS, 0);
  const from = barTimeSeconds(bars[firstIndex]!.time);
  const to = barTimeSeconds(bars[bars.length - 1]!.time);
  if (from === null || to === null || to <= from) return null;
  return { from, to: to + periodSeconds() };
}

// 按图表当前可见时间窗取热力网格(列宽随区间自适应), 平移/缩放后重新取
async function requestGrid(range?: { from: number; to: number }): Promise<void> {
  const coin = selectedCoin.value;
  if (!coin) return;
  const visible = range ?? chartRef.value?.visibleTimeRange() ?? lastBarsTimeRange();
  if (!visible) return;
  const from = Math.floor(visible.from);
  // 可见区右端是最后一根 bar 的起点, 补一个周期, 保证最后一根 bar 也被热力覆盖
  const to = Math.ceil(visible.to + periodSeconds());
  if (to - from < 60) return;
  const token = ++gridToken;
  // 记录的是"可见区"范围(不含补的周期), 供 handleVisibleRange 比较是否需要重取
  lastGridRange = { from, to: Math.ceil(visible.to) };
  try {
    const response = await postMessage(eMsg.ePage_k, coin, {
      grid: { start: from, end: to, buckets: GRID_BUCKETS },
    });
    if (token !== gridToken || coin !== selectedCoin.value) return;
    const payload = (response.received?.args ?? {}) as MarketResponse;
    if (payload.grid !== true) return;
    const heatEnd = toNumber(payload.heatEnd);
    if (heatEnd !== null) lastHeatEnd = heatEnd;
    applyLiqPayload(payload.liq);
    applyDepthPayload(payload.depth);
  } catch (error) {
    console.error("热力网格加载失败", error);
  }
}

function scheduleGridRefresh(delay = GRID_DEBOUNCE_MS): void {
  if (gridTimer !== null) window.clearTimeout(gridTimer);
  gridTimer = window.setTimeout(() => {
    gridTimer = null;
    void requestGrid();
  }, delay);
}

async function loadCoins(): Promise<void> {
  if (isLoadingCoins.value) return;
  isLoadingCoins.value = true;
  loadError.value = "";
  try {
    const response = await postMessage(eMsg.ePage_k);
    const list = response.received?.args;
    coins.value = Array.isArray(list)
      ? list.filter((item): item is string => typeof item === "string")
      : [];
  } catch (error) {
    console.error("币种列表加载失败", error);
    loadError.value = "币种列表加载失败";
    coins.value = [];
  } finally {
    isLoadingCoins.value = false;
  }
}

async function loadMarket(coin: string): Promise<void> {
  if (!coin) return;
  const token = ++loadToken;
  allKline.value = [];
  hasMore.value = false;
  resetGrid();
  loadError.value = "";
  flowHint.value = "";
  void loadPoi();
  beginBusy("正在加载 K 线…", "最近一年 · 5m 原始数据（首次需补齐历史）");
  try {
    const response = await postMessage(eMsg.ePage_k, coin);
    if (token !== loadToken) return;
    const payload = (response.received?.args ?? {}) as MarketResponse;
    const bars = normalizeKlineRows(payload.kLine);
    if (!bars.length) {
      loadError.value = "暂无 K 线数据";
      return;
    }
    allKline.value = bars;
    hasMore.value = payload.hasMore === true;
    refreshFlowHint(bars);
    await nextTick();
    chartRef.value?.scrollToLast(INITIAL_VISIBLE_BARS, true);
    await requestGrid();
    fitLiqPriceRange();
  } catch (error) {
    if (token !== loadToken) return;
    console.error("行情加载失败", error);
    loadError.value = "K 线加载失败";
  } finally {
    if (token === loadToken) endBusy();
  }
}

async function loadOlder(): Promise<void> {
  const coin = selectedCoin.value;
  const first = allKline.value[0];
  if (!coin || !first || !hasMore.value || isBusy.value) return;
  const firstTime = barTimeSeconds(first.time);
  if (firstTime === null) return;
  lastOlderAt = Date.now();
  const token = ++loadToken;
  beginBusy("正在加载历史 K 线…", "向前一年");
  try {
    const response = await postMessage(eMsg.ePage_k, coin, {
      start: firstTime - YEAR_SECONDS,
      end: firstTime,
    });
    if (token !== loadToken) return;
    const payload = (response.received?.args ?? {}) as MarketResponse;
    const rows = normalizeKlineRows(payload.kLine);
    if (!rows.length) {
      hasMore.value = false;
      return;
    }
    hasMore.value = payload.hasMore === true;
    const aligned = alignCvd(rows, firstTime, first.cvd);
    const older = aligned.filter(
      (bar) => (barTimeSeconds(bar.time) ?? Infinity) < firstTime,
    );
    if (!older.length) {
      hasMore.value = false;
      return;
    }
    allKline.value = [...older, ...allKline.value];
    refreshFlowHint(allKline.value);
    await nextTick();
    scheduleGridRefresh();
  } catch (error) {
    if (token !== loadToken) return;
    console.error("历史 K 线加载失败", error);
    loadError.value = "历史 K 线加载失败";
  } finally {
    if (token === loadToken) endBusy();
  }
}

async function refreshLatest(fromRetry = false): Promise<void> {
  const coin = selectedCoin.value;
  const bars = allKline.value;
  const last = bars[bars.length - 1];
  if (!coin || !last || isBusy.value) return;
  const lastTime = barTimeSeconds(last.time);
  if (lastTime === null) return;
  const token = loadToken;
  if (!fromRetry) heatRetryLeft = HEAT_RETRY_MAX;
  try {
    const response = await postMessage(eMsg.ePage_k, coin, {
      latest: true,
      after: lastTime,
      // 上次的1m热力写入时间: 后端未更新时立即返回 heatUpdated=false, 前端隔2s重试
      heatAfter: lastHeatEnd,
    });
    if (token !== loadToken || coin !== selectedCoin.value) return;
    const payload = (response.received?.args ?? {}) as MarketResponse;
    const heatEnd = toNumber(payload.heatEnd);
    const heatUpdated = payload.heatUpdated === true && heatEnd !== null;
    if (heatUpdated) lastHeatEnd = heatEnd;
    const rows = normalizeKlineRows(payload.kLine);
    const firstRow = rows[0];
    let appended = false;
    if (firstRow) {
      const firstTime = barTimeSeconds(firstRow.time);
      if (firstTime !== null && firstTime - lastTime > MAX_LATEST_GAP_SECONDS) {
        // 增量已跳到很新的位置, 说明页面停在旧数据上(首次加载曾回退旧文件), 整体重载最近一年
        await loadMarket(coin);
        return;
      }
      const anchor = rows.find((bar) => barTimeSeconds(bar.time) === lastTime);
      const aligned = alignCvd(rows, lastTime, last.cvd);
      const next = aligned.filter(
        (bar) => (barTimeSeconds(bar.time) ?? -Infinity) > lastTime,
      );
      if (next.length) {
        allKline.value = [...bars, ...next];
        refreshFlowHint(allKline.value);
        appended = true;
      } else if (anchor) {
        refreshFlowHint(bars);
      }
    }
    if (appended) {
      scheduleGridRefresh();
    } else if (heatUpdated) {
      // 后端1m热力已写入新一分钟后才取网格; 看历史区间时不必每分钟重算
      if (isNearLive()) scheduleGridRefresh();
    } else if (heatEnd !== null) {
      // 后端已有1m热力数据但当前分钟还没写完: 2s后重试; 完全没有热力数据时等下个周期
      scheduleHeatRetry();
    }
  } catch (error) {
    console.error("行情刷新失败", error);
  }
}

function scheduleHeatRetry(): void {
  if (heatRetryLeft <= 0) return;
  heatRetryLeft -= 1;
  if (latestRetryTimer !== null) window.clearTimeout(latestRetryTimer);
  latestRetryTimer = window.setTimeout(() => {
    latestRetryTimer = null;
    void refreshLatest(true);
  }, HEAT_RETRY_MS);
}

// 图表右端贴近最新K线时才跟随1m热力刷新, 翻看历史时保留原图
function isNearLive(): boolean {
  const range = chartRef.value?.visibleTimeRange();
  const bars = allKline.value;
  const lastBar = bars[bars.length - 1];
  if (!range || !lastBar) return true;
  const lastTime = barTimeSeconds(lastBar.time);
  if (lastTime === null) return true;
  return range.to + periodSeconds() * 2 >= lastTime;
}

function handleVisibleRange(payload: VisibleRangePayload): void {
  if (!isBusy.value && selectedCoin.value) {
    const span = Math.max(payload.timeTo - payload.timeFrom, 1);
    const moved = lastGridRange === null
      || Math.abs(payload.timeFrom - lastGridRange.from) > span * GRID_MOVE_RATIO
      || Math.abs(payload.timeTo - lastGridRange.to) > span * GRID_MOVE_RATIO;
    if (moved) scheduleGridRefresh();
  }
  if (visibleTimer !== null) window.clearTimeout(visibleTimer);
  visibleTimer = window.setTimeout(() => {
    visibleTimer = null;
    if (payload.from > 2 || !hasMore.value || isBusy.value) return;
    if (Date.now() - lastOlderAt < OLDER_COOLDOWN_MS) return;
    void loadOlder();
  }, VISIBLE_DEBOUNCE_MS);
}

function startLatestPoll(): void {
  stopLatestPoll();
  latestTimer = window.setInterval(() => {
    void refreshLatest();
  }, LATEST_POLL_MS);
}

function stopLatestPoll(): void {
  if (latestTimer !== null) {
    window.clearInterval(latestTimer);
    latestTimer = null;
  }
  if (latestRetryTimer !== null) {
    window.clearTimeout(latestRetryTimer);
    latestRetryTimer = null;
  }
}

watch(showDepth, () => {
  chartRef.value?.applyDepthHeatmap(showDepth.value ? depthGrid.value : null);
});

watch(showLiq, () => {
  chartRef.value?.applyLiqHeatmap(showLiq.value ? liqGrid.value : null);
  if (showLiq.value) fitLiqPriceRange();
  else chartRef.value?.fitPriceToVisible();
});

// 获取恐慌贪婪指数颜色
function getFearGreedColor(value: number): string {
  if (value < 25) return "#ef4444";
  if (value < 50) return "#f97316";
  if (value < 75) return "#eab308";
  return "#22c55e";
}

// 获取恐慌贪婪文字档位
function getFearGreedLabel(value: number): string {
  if (value < 25) return "极度恐惧";
  if (value < 50) return "恐惧";
  if (value < 75) return "中性";
  return "极度贪婪";
}

// 初始化恐慌贪婪指数图表
function initFearGreedChart(): void {
  if (!fearGreedChart.value) return;

  echartsInstance = echarts.init(fearGreedChart.value);

  const option: echarts.EChartsOption = {
    series: [
      {
        type: "gauge",
        startAngle: 180,
        endAngle: 0,
        min: 0,
        max: 100,
        splitNumber: 10,
        itemStyle: {
          color: getFearGreedColor(fearGreedValue.value),
        },
        progress: { show: true, width: 20 },
        pointer: { show: false },
        axisLine: {
          lineStyle: {
            width: 20,
            color: [
              [0.25, "#ef4444"],
              [0.5, "#f97316"],
              [0.75, "#eab308"],
              [1, "#22c55e"],
            ],
          },
        },
        axisTick: { show: false },
        splitLine: { show: false },
        axisLabel: { show: false },
        title: {
          offsetCenter: [0, "32%"],
          fontSize: 11,
          color: uiColors.textSoft,
          fontWeight: "normal",
        },
        detail: {
          valueAnimation: true,
          fontSize: 40,
          fontWeight: "bold",
          offsetCenter: [0, "0%"],
          formatter: "{value}",
          color: uiColors.text,
        },
        data: [{ value: fearGreedValue.value, name: "当前指数" }],
      },
    ],
  };

  echartsInstance.setOption(option);
}

function handleResize(): void {
  echartsInstance?.resize();
}

onMounted(() => {
  fearGreedValue.value = Math.floor(Math.random() * 100);
  initFearGreedChart();
  window.addEventListener("resize", handleResize);
  void loadCoins();
  startLatestPoll();
  startPoiPoll();
});

onActivated(() => {
  if (!coins.value.length) void loadCoins();
  if (selectedCoin.value && allKline.value.length) {
    void refreshLatest();
    scheduleGridRefresh();
  }
  if (selectedCoin.value) void loadPoi();
  startLatestPoll();
  startPoiPoll();
});

onDeactivated(() => {
  stopLatestPoll();
  stopPoiPoll();
  if (gridTimer !== null) {
    window.clearTimeout(gridTimer);
    gridTimer = null;
  }
});

onUnmounted(() => {
  stopLatestPoll();
  stopPoiPoll();
  if (visibleTimer !== null) {
    window.clearTimeout(visibleTimer);
    visibleTimer = null;
  }
  if (gridTimer !== null) {
    window.clearTimeout(gridTimer);
    gridTimer = null;
  }
  window.removeEventListener("resize", handleResize);
  echartsInstance?.dispose();
  echartsInstance = null;
});
</script>

<template>
  <div class="page-body flex flex-col">
    <div class="grid min-h-0 flex-1 gap-4 xl:grid-cols-3">
      <!-- K线图区域 -->
      <section class="panel flex min-h-[560px] flex-col p-4 xl:col-span-2">
        <header class="mb-3 flex shrink-0 flex-col gap-2">
          <div class="flex items-start justify-between gap-3">
            <div>
              <h2 class="text-base font-semibold text-ink">
                {{ marketTitle }}
              </h2>
              <p class="mt-0.5 text-xs text-ink-soft">{{ klineSummary }}</p>
              <p v-if="poiStatus" class="mt-0.5 text-[11px] text-ink-faint">{{ poiStatus }}</p>
              <p v-if="poiPairStatus" class="mt-0.5 text-[11px] text-ink-faint">{{ poiPairStatus }}</p>
              <p v-if="poiWarningStatus" class="mt-0.5 text-[11px] text-rose-600">{{ poiWarningStatus }}</p>
            </div>
            <span
              v-if="isLoadingCoins"
              class="inline-flex items-center gap-1.5 rounded-full border border-paper-line bg-paper px-2.5 py-1 text-[11px] text-ink-soft"
            >
              <i class="ri-loader-4-line animate-spin text-xs"></i>
              加载中…
            </span>
            <span
              v-else-if="loadError"
              class="rounded-full border border-rose-200 bg-rose-50 px-2.5 py-1 text-[11px] text-rose-600"
            >
              {{ loadError }}
            </span>
            <span
              v-else-if="flowHint"
              class="rounded-full border border-paper-line bg-paper px-2.5 py-1 text-[11px] text-ink-faint"
            >
              {{ flowHint }}
            </span>
            <span
              v-else
              class="rounded-full border border-paper-line bg-paper px-2.5 py-1 text-[11px] text-ink-soft"
            >
              已加载
            </span>
          </div>

          <div class="flex flex-wrap items-center gap-2">
            <div class="relative min-w-40 max-w-64 flex-1">
              <select
                v-model="selectedCoin"
                @change="loadMarket(selectedCoin)"
                :disabled="isLoadingCoins && !coins.length"
                title="选择币种"
                class="w-full cursor-pointer appearance-none rounded-lg border border-paper-line bg-paper py-1.5 pl-3 pr-8 text-sm font-medium text-ink transition-all focus:border-transparent focus:outline-none focus:ring-2 focus:ring-indigo-400/40 disabled:cursor-not-allowed disabled:opacity-60"
              >
                <option value="" disabled>
                  {{ coins.length ? "选择币种" : "暂无币种" }}
                </option>
                <option v-for="coin in coins" :key="coin" :value="coin">
                  {{ coin }}
                </option>
              </select>
              <svg
                class="pointer-events-none absolute right-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-ink-faint"
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
                stroke-width="2.5"
              >
                <path
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  d="M19 9l-7 7-7-7"
                />
              </svg>
            </div>
            <div class="ml-auto flex items-center gap-1.5">
              <button
                type="button"
                title="显示/隐藏深度热力图"
                class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors"
                :class="
                  showDepth
                    ? 'border-indigo-300 bg-indigo-50 text-indigo-700'
                    : 'border-paper-line bg-paper text-ink-soft hover:bg-paper-soft'
                "
                @click="showDepth = !showDepth"
              >
                深度热力
              </button>
              <button
                type="button"
                title="显示/隐藏清算热力图"
                class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors"
                :class="
                  showLiq
                    ? 'border-indigo-300 bg-indigo-50 text-indigo-700'
                    : 'border-paper-line bg-paper text-ink-soft hover:bg-paper-soft'
                "
                @click="showLiq = !showLiq"
              >
                清算热力
              </button>
              <button
                type="button"
                :title="
                  poiAvailable
                    ? showPoi ? '隐藏反应端 POI' : '显示反应端 POI'
                    : 'POI 仅支持 BTC/USDT 永续'
                "
                :disabled="!poiAvailable"
                class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors"
                :class="
                  !poiAvailable
                    ? 'cursor-not-allowed border-paper-line bg-paper text-ink-faint opacity-50'
                    : !showPoi
                      ? 'border-paper-line bg-paper text-ink-soft hover:bg-paper-soft'
                      : 'border-indigo-300 bg-indigo-50 text-indigo-700'
                "
                @click="showPoi = !showPoi"
              >
                {{ showPoi ? "反应POI" : "POI已隐藏" }}
              </button>
            </div>
          </div>
        </header>
        <div class="flex min-h-0 flex-1">
          <LightweightChart
            ref="chartRef"
            v-model:period="period"
            class="min-h-0 flex-1"
            :data="allKline"
            :auto-price-range="false"
            :poi-zones="visiblePoiZones"
            stream
            @visible-range="handleVisibleRange"
            fill
          />
        </div>
      </section>

      <!-- 恐慌贪婪指数 -->
      <section class="panel flex min-h-[460px] flex-col p-4">
        <header class="flex shrink-0 items-start justify-between gap-3">
          <div>
            <h2 class="text-base font-semibold text-ink">市场情绪</h2>
            <p class="mt-0.5 text-xs text-ink-soft">恐慌与贪婪指数</p>
          </div>
          <span
            class="rounded-full border px-2.5 py-1 text-[11px] font-medium"
            :style="{
              color: getFearGreedColor(fearGreedValue),
              borderColor: getFearGreedColor(fearGreedValue) + '55',
            }"
          >
            {{ getFearGreedLabel(fearGreedValue) }}
          </span>
        </header>

        <div
          class="flex flex-1 flex-col items-center justify-center gap-3 py-3"
        >
          <div ref="fearGreedChart" class="h-56 w-full max-w-sm"></div>
          <div
            class="grid w-full max-w-sm grid-cols-3 gap-2 border-t border-paper-line pt-4 text-center"
          >
            <div>
              <span
                class="mx-auto mb-1 block h-1.5 w-1.5 rounded-full bg-red-500"
              ></span>
              <p class="text-[11px] font-medium text-ink-soft">0–24</p>
              <p class="text-[10px] text-ink-faint">恐惧</p>
            </div>
            <div>
              <span
                class="mx-auto mb-1 block h-1.5 w-1.5 rounded-full bg-amber-500"
              ></span>
              <p class="text-[11px] font-medium text-ink-soft">25–74</p>
              <p class="text-[10px] text-ink-faint">中性</p>
            </div>
            <div>
              <span
                class="mx-auto mb-1 block h-1.5 w-1.5 rounded-full bg-emerald-500"
              ></span>
              <p class="text-[11px] font-medium text-ink-soft">75–100</p>
              <p class="text-[10px] text-ink-faint">贪婪</p>
            </div>
          </div>
          <p
            class="max-w-sm text-center text-[11px] leading-relaxed text-ink-faint"
          >
            指数越低代表市场越恐慌，越高代表越贪婪，可作为仓位与情绪的辅助参考。
          </p>
        </div>
      </section>
    </div>

    <!-- 加载遮罩：首次/切币/翻年期间拦截全部点击 -->
    <div
      v-if="isBusy"
      class="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm cursor-wait"
    >
      <div
        class="flex flex-col items-center gap-2 rounded-xl border border-paper-line bg-paper-soft px-8 py-6 shadow-2xl"
      >
        <i class="ri-loader-4-line animate-spin text-2xl text-indigo-600"></i>
        <p class="text-sm font-semibold text-ink">{{ busyTitle }}</p>
        <p class="text-xs text-ink-faint">{{ busyHint }}</p>
      </div>
    </div>
  </div>
</template>
