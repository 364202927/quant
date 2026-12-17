<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import {
  createChart,
  createSeriesMarkers,
  CandlestickSeries,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  type CandlestickData as LWCandlestickData,
  type HistogramData,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type LineData,
  type LogicalRange,
  type SeriesMarker,
  type Time,
} from "lightweight-charts";
import { DrawingManager, type DrawingKind, type OHLC } from "lightweight-charts-drawing";
import { attachDrawingKeyboard } from "./drawingKeyboard";
import type { BacktestTradeRecord, CandlestickData, PoiZone } from "../types";
import { chartColors } from "../config/theme";
import { PoiZonePrimitive } from "./poiPrimitive";
import {
  DepthHeatmapPrimitive,
  LiqHeatmapPrimitive,
  type BarRange,
  type BarResolver,
  type DepthGrid,
  type LiqGrid,
} from "./heatmapPrimitive";
import {
  bucketStart,
  liqThresholdByPeriod,
  lowerBoundTime,
  periodOptions,
  resampleKline,
  type KlinePeriod,
} from "./kline";
defineOptions({ name: "LightweightChart" });

//========charuyutiles=======
function isValidNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function timeToSeconds(time: CandlestickData["time"] | Time): number | null {
  if (typeof time === "number" && Number.isFinite(time)) return time;
  const parsed = Date.parse(String(time));
  return Number.isFinite(parsed) ? parsed / 1000 : null;
}

function formatIndicatorValue(value: number | null | undefined): string {
  if (!isValidNumber(value)) return "--";
  const abs = Math.abs(value);
  return value.toFixed(abs >= 1000 ? 2 : abs >= 1 ? 4 : 6);
}

/** 一组 K 线的 [最低, 最高] 加上 ratio 比例的上下留白; 没有有效价格返回 null */
function paddedRange(
  bars: readonly CandlestickData[],
  ratio: number,
): { from: number; to: number } | null {
  let min = Infinity;
  let max = -Infinity;
  for (const bar of bars) {
    if (isValidNumber(bar.low)) min = Math.min(min, bar.low);
    if (isValidNumber(bar.high)) max = Math.max(max, bar.high);
  }
  if (min === Infinity || max === -Infinity) return null;
  const padding = Math.max((max - min) * ratio, Math.abs(max || min) * 0.001, 1);
  return { from: min - padding, to: max + padding };
}
// ==timecoordinate=================
// 返回 bar 桶 [from,to) 与对应左右屏幕边界, 热力层据此把任意时间线性映射到 x
function createBarResolver(chart: IChartApi, getBars: () => CandlestickData[]): BarResolver {
  return (time: number): BarRange | null => {
    const bars = getBars();
    if (!bars.length) return null;
    let low = 0;
    let high = bars.length - 1;
    let index = -1;
    while (low <= high) {
      const mid = (low + high) >> 1;
      const seconds = timeToSeconds(bars[mid]!.time);
      if (seconds === null) return null;
      if (seconds <= time) {
        index = mid;
        low = mid + 1;
      } else {
        high = mid - 1;
      }
    }
    if (index < 0) return null;
    const bar = bars[index]!;
    const from = timeToSeconds(bar.time);
    if (from === null) return null;
    const center = chart.timeScale().timeToCoordinate(bar.time as Time);
    if (center === null) return null;
    const prevBar = bars[index - 1];
    const nextBar = bars[index + 1];
    const prevTime = prevBar ? timeToSeconds(prevBar.time) : null;
    const nextTime = nextBar ? timeToSeconds(nextBar.time) : null;
    const to = nextTime ?? from + (prevTime !== null ? from - prevTime : 300);
    const prevCenter = prevBar ? chart.timeScale().timeToCoordinate(prevBar.time as Time) : null;
    const nextCenter = nextBar ? chart.timeScale().timeToCoordinate(nextBar.time as Time) : null;
    let spacing: number;
    if (prevCenter !== null && nextCenter !== null) spacing = (nextCenter - prevCenter) / 2;
    else if (nextCenter !== null) spacing = nextCenter - center;
    else if (prevCenter !== null) spacing = center - prevCenter;
    else spacing = 6;
    if (!Number.isFinite(spacing) || spacing <= 0) spacing = 6;
    return { index, from, to, x0: center - spacing / 2, x1: center + spacing / 2 };
  };
}
// ===indicatorpanes============
import { DataPane } from "./chartPane";
type IndicatorPanes = ReturnType<typeof createIndicatorPanes>;
const FUNDING_UP_COLOR = "rgba(34, 197, 94, 0.55)";
const FUNDING_DOWN_COLOR = "rgba(239, 68, 68, 0.55)";
const formatFunding = (bps: number): string => `${(bps / 100).toFixed(4)}%`;
const labelOf = (value: number | null | undefined): string => isValidNumber(value) ? formatIndicatorValue(value) : "";
// OI / CVD: 用相邻两根的指标值构成蜡烛, 无字段时面板自动移除
function createFlowPane(chart: IChartApi, title: string, field: "oi" | "cvd"): DataPane<CandlestickData> {
  let previous: number | null = null;
  return new DataPane<CandlestickData>(chart, {
    title,
    kind: "candle",
    format: formatIndicatorValue,
    beforeUpdate: () => {
      previous = null;
    },
    sample: (bar) => {
      const value = bar[field];
      if (!isValidNumber(value)) return null;
      const open = previous ?? value;
      previous = value;
      return {
        time: bar.time as Time,
        open,
        high: Math.max(open, value),
        low: Math.min(open, value),
        close: value,
      };
    },
  });
}

/** 资金费率(仅 fundingEnabled 时显示) / OI / CVD 三个副图面板; 没有可画数据的面板自动移除 */
function createIndicatorPanes(chart: IChartApi, fundingEnabled: () => boolean) {
  const funding = new DataPane<CandlestickData>(chart, {
    title: "资金费率",
    format: formatFunding,
    sample: (bar) => isValidNumber(bar.fundingBps) ? {
      time: bar.time as Time,
      value: bar.fundingBps,
      color: bar.fundingBps >= 0 ? FUNDING_UP_COLOR : FUNDING_DOWN_COLOR,
    } : null,
  });
  const oi = createFlowPane(chart, "OI", "oi");
  const cvd = createFlowPane(chart, "CVD", "cvd");

  return {
    update(bars: CandlestickData[]): void {
      funding.update(fundingEnabled() ? bars : []);
      oi.update(bars);
      cvd.update(bars);
    },
    /** 标题后的数值跟随十字光标所在(或最新)的一根 */
    setLabels(bar: CandlestickData | null): void {
      const bps = bar?.fundingBps;
      funding.setLabel(fundingEnabled() && isValidNumber(bps) ? formatFunding(bps) : "");
      oi.setLabel(labelOf(bar?.oi));
      cvd.setLabel(labelOf(bar?.cvd));
    },
    remove(): void {
      funding.remove();
      oi.remove();
      cvd.remove();
    },
  };
}
//==========trademarkers===================
const COLOR = "#f59e0b";
interface Leg {
  /** 开仓腿的 behavior */
  opening: string;
  open: string;
  close: string;
}
const LEGS: Record<string, Leg> = {
  LONG: { opening: "buy", open: "开多", close: "平多" },
  SHORT: { opening: "sell", open: "开空", close: "平空" },
};
const SPOT: Leg = { opening: "buy", open: "买", close: "卖" };
const round2 = (value: number): string => String(Math.round(value * 100) / 100);
function lineMarker(id: string, time: Time, position: "aboveBar" | "belowBar", text: string): SeriesMarker<Time> {
  return { id, time, position, shape: "circle", color: COLOR, text, size: 0 };
}

/**
 * 同一根显示K线上的订单归组: 开仓在顶部、平仓在底部, 各一个箭头, 订单文字逐行堆叠。
 * indexOfRawPos 把原始K线下标映射成显示K线下标。
 */
function buildTradeMarkers(
  records: BacktestTradeRecord[],
  bars: CandlestickData[],
  indexOfRawPos: (pos: number) => number | null,
): SeriesMarker<Time>[] {
  const groups = new Map<number, { top: string[]; bottom: string[] }>();
  const orders = records.flatMap((record) => (record.trades ?? []).map((trade) => ({ record, trade })));
  for (const { record, trade } of orders) {
    const index = indexOfRawPos(trade.pos);
    if (index === null) continue;
    const leg = LEGS[record.dir] ?? SPOT;
    const opening = trade.behavior === leg.opening;
    const group = groups.get(index) ?? { top: [], bottom: [] };
    const lines = opening ? group.top : group.bottom;
    lines.push(
      `${lines.length + 1}. ${opening ? leg.open : leg.close} lv:${round2(trade.lv)} ${round2(trade["position%"])}%`,
    );
    groups.set(index, group);
  }

  const markers: SeriesMarker<Time>[] = [];
  bars.forEach((bar, index) => {
    const group = groups.get(index);
    if (!group) return;
    const time = bar.time as Time;
    const [firstBottom, ...restBottom] = group.bottom;
    if (firstBottom !== undefined) {
      markers.push({ id: `${index}-bottom`, time, position: "belowBar", shape: "arrowUp", color: COLOR, text: firstBottom, size: 1.2 });
      restBottom.forEach((line, offset) => markers.push(lineMarker(`${index}-bottom-${offset + 1}`, time, "belowBar", line)));
    }
    if (group.top.length) {
      // 顶部: 文字倒序堆叠后追加箭头, 视觉上箭头在上, 订单从 1 开始向下
      [...group.top].reverse().forEach((line, offset) => markers.push(lineMarker(`${index}-top-${offset}`, time, "aboveBar", line)));
      markers.push({ id: `${index}-top-arrow`, time, position: "aboveBar", shape: "arrowDown", color: COLOR, size: 1.2 });
    }
  });
  return markers;
}
// ====drawings===========
import type { Ref } from "vue";
type Drawings = ReturnType<typeof createDrawings>;
const drawingTools: { kind: DrawingKind; label: string; title: string }[] = [
  { kind: "horizontal-line", label: "H", title: "水平线" },
  { kind: "trend-line", label: "T", title: "趋势线" },
  { kind: "parallel-channel", label: "C", title: "平行通道" },
  { kind: "fib-retracement", label: "F", title: "斐波那契回撤" },
  { kind: "rectangle", label: "R", title: "矩形" },
  { kind: "fixed-range-volume-profile", label: "VP", title: "固定成交量分布图" },
];

/** 绘图工具: DrawingManager + localStorage 持久化; activeTool 由库的 tool 事件同步 */
function createDrawings(
  chart: IChartApi,
  series: ISeriesApi<"Candlestick">,
  bars: () => OHLC[],
  storageKey: () => string,
  activeTool: Ref<DrawingKind | null>,
) {
  const manager = new DrawingManager(chart, series, { magnet: "weak", bars });
  const detachKeyboard = attachDrawingKeyboard(manager, chart, series, bars);
  // 放置完成后库会自动 setTool(null), 同步按钮高亮与拖拽放行状态
  manager.on("tool", (tool) => {
    activeTool.value = tool;
    // 矩形要求预览精确跟随鼠标, 只在矩形工具打开时关闭弱吸附
    manager.setMagnet(tool === "rectangle" ? "off" : "weak");
  });

  // 不在绘图模式下改 handleScroll/handleScale: DrawingManager 手势期间会自己 holdChart,
  // 并在 pointerup 时还原按下瞬间的图表配置, 两者互相覆盖会让滚轮/标尺缩放永久失效
  function toggle(tool: DrawingKind): void {
    manager.setTool(activeTool.value === tool ? null : tool);
  }

  function clear(): void {
    manager.clear();
    manager.setTool(null);
  }

  function save(): void {
    try {
      localStorage.setItem(storageKey(), manager.exportJSON());
    } catch {
      // 存储配额等原生错误
    }
  }

  // 需在 K 线数据设置之后调用; 旧版本/损坏的存档不应让图表挂载失败
  function restore(): void {
    try {
      const saved = localStorage.getItem(storageKey());
      if (saved) manager.importJSON(saved);
    } catch {
      // 存档读取/解析失败
    }
  }
  return {
    toggle,
    clear,
    save,
    restore,
    hasSelection: () => manager.selection().length > 0,
    destroy: () => {
      detachKeyboard();
      manager.destroy();
    },
  };
}
// =========pricerange=======
const PRICE_FLOOR = 0;
type PriceRange = ReturnType<typeof createPriceRange>;
/** 主图价格轴: 设置可见范围时保证下沿不低于 0; 提供拖拽/滚轮后的延迟回正 */
function createPriceRange(chart: IChartApi) {
  let frame = 0;
  let timer = 0;

  function apply(range: { from: number; to: number }): void {
    const shift = Math.max(PRICE_FLOOR - range.from, 0);
    chart.priceScale("right").setVisibleRange({ from: range.from + shift, to: range.to + shift });
  }

  function clamp(): void {
    const range = chart.priceScale("right").getVisibleRange();
    if (range && range.from < PRICE_FLOOR) apply(range);
  }

  // 库自身的轴缩放/惯性在事件之后才落地, rAF + 60ms 两次兜底
  function scheduleClamp(): void {
    if (!frame) {
      frame = requestAnimationFrame(() => {
        frame = 0;
        clamp();
      });
    }
    window.clearTimeout(timer);
    timer = window.setTimeout(clamp, 60);
  }

  function dispose(): void {
    cancelAnimationFrame(frame);
    window.clearTimeout(timer);
    frame = 0;
    timer = 0;
  }

  return { apply, scheduleClamp, dispose };
}
// =====alertlines=======
type AlertSide = "up" | "down";
type AlertLines = ReturnType<typeof createAlertLines>;

const SIDES = ["up", "down"] as const;
const STYLES = {
  up: { title: "上涨预警", color: "#a855f7" },
  down: { title: "下跌预警", color: "#c026d3" },
} as const;
const HIT_RADIUS = 6;

/** 预警水平线: 外部价格有值即画线, 可命中检测与拖动 */
function createAlertLines(
  series: ISeriesApi<"Candlestick">,
  getPrice: (side: AlertSide) => number | null | undefined,
) {
  const lines: Record<AlertSide, IPriceLine | null> = { up: null, down: null };

  function priceOf(side: AlertSide): number | null {
    const value = getPrice(side);
    return isValidNumber(value) && value > 0 ? value : null;
  }

  function sync(): void {
    for (const side of SIDES) {
      const price = priceOf(side);
      const line = lines[side];
      if (price === null) {
        if (line) series.removePriceLine(line);
        lines[side] = null;
      } else if (line) {
        line.applyOptions({ price });
      } else {
        lines[side] = series.createPriceLine({
          price,
          color: STYLES[side].color,
          title: STYLES[side].title,
          lineWidth: 3,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
        });
      }
    }
  }

  /** 距 localY 最近且在 6px 内的预警线; 等距时后者(down)优先 */
  function hit(localY: number): AlertSide | null {
    let best: AlertSide | null = null;
    let bestDistance = HIT_RADIUS;
    for (const side of SIDES) {
      const price = priceOf(side);
      const y = price === null ? null : series.priceToCoordinate(price);
      if (y === null) continue;
      const distance = Math.abs(y - localY);
      if (distance > bestDistance) continue;
      bestDistance = distance;
      best = side;
    }
    return best;
  }

  /** 拖动: 按像素 y 换算价格, 移动线并返回取整后的触发价; 价格无效返回 null */
  function moveTo(side: AlertSide, localY: number): number | null {
    const price = series.coordinateToPrice(localY);
    if (!isValidNumber(price) || price <= 0) return null;
    const digits = price >= 1000 ? 2 : price >= 1 ? 4 : price >= 0.01 ? 6 : 8;
    const value = Number(price.toFixed(digits));
    lines[side]?.applyOptions({ price: value });
    return value;
  }

  return { sync, hit, moveTo };
}
// =========charypointer===============
interface PointerHooks {
  isDrawing: () => boolean;
  onAlertDrag: (side: AlertSide, price: number) => void;
}

interface PanState {
  pointerId: number;
  startX: number;
  startY: number;
  logical: LogicalRange | null;
  price: { from: number; to: number } | null;
  plotHeight: number;
}

/**
 * 自定义拖拽平移 + 预警线拖动。绘图模式、价格/时间轴、窗格分隔条等非画布目标一律放行。
 * 返回解绑函数, 同时负责滚轮/抬起后的价格轴回正。
 */
function attachChartPointer(
  chart: IChartApi,
  container: HTMLElement,
  alerts: AlertLines,
  range: PriceRange,
  hooks: PointerHooks,
): () => void {
  let pan: PanState | null = null;
  let alertDrag: { pointerId: number; side: AlertSide } | null = null;

  // 绘图区内(扣除价格轴与时间轴)的局部坐标, 区外返回 null
  function plotPoint(event: PointerEvent): { x: number; y: number } | null {
    const rect = container.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const inside =
      x >= 0 &&
      y >= 0 &&
      x < rect.width - chart.priceScale("right").width() &&
      y < rect.height - chart.timeScale().height();
    return inside ? { x, y } : null;
  }

  function onDown(event: PointerEvent): void {
    // 绘图模式交给 DrawingManager; 非画布目标(窗格分隔条等)交给 lightweight-charts 自己处理
    if (hooks.isDrawing() || !(event.target instanceof HTMLCanvasElement) || event.button !== 0) return;
    const point = plotPoint(event);
    if (!point) return;

    const side = alerts.hit(point.y);
    if (side) {
      alertDrag = { pointerId: event.pointerId, side };
    } else {
      pan = {
        pointerId: event.pointerId,
        startX: point.x,
        startY: event.clientY,
        logical: chart.timeScale().getVisibleLogicalRange(),
        price: chart.priceScale("right").getVisibleRange(),
        plotHeight: Math.max(container.clientHeight - chart.timeScale().height(), 1),
      };
    }
    container.setPointerCapture(event.pointerId);
    event.preventDefault();
  }

  function onMove(event: PointerEvent): void {
    const drag = alertDrag;
    const start = pan;

    if (drag?.pointerId === event.pointerId) {
      const rect = container.getBoundingClientRect();
      const plotHeight = rect.height - chart.timeScale().height();
      const y = Math.min(Math.max(event.clientY - rect.top, 0), plotHeight - 1);
      const price = alerts.moveTo(drag.side, y);
      if (price !== null) hooks.onAlertDrag(drag.side, price);
      event.preventDefault();
      return;
    }

    if (!start || start.pointerId !== event.pointerId) {
      if (hooks.isDrawing()) return;
      const point = plotPoint(event);
      container.style.cursor = point && alerts.hit(point.y) ? "ns-resize" : "";
      return;
    }

    if (start.logical) {
      const x = event.clientX - container.getBoundingClientRect().left;
      const from = chart.timeScale().coordinateToLogical(start.startX);
      const to = chart.timeScale().coordinateToLogical(x);
      if (from !== null && to !== null) {
        const delta = from - to;
        chart.timeScale().setVisibleLogicalRange({
          from: start.logical.from + delta,
          to: start.logical.to + delta,
        });
      }
    }
    if (start.price) {
      const size = start.price.to - start.price.from;
      const delta = ((event.clientY - start.startY) / start.plotHeight) * size;
      range.apply({ from: start.price.from + delta, to: start.price.to + delta });
    }
    event.preventDefault();
  }

  function onUp(event: PointerEvent): void {
    if ((alertDrag ?? pan)?.pointerId !== event.pointerId) return;
    container.releasePointerCapture(event.pointerId);
    alertDrag = null;
    pan = null;
  }

  // 拖完预警线后光标从 ns-resize 恢复, 避免离开图表仍显示
  function onLeave(): void {
    if (!alertDrag) container.style.cursor = "";
  }

  const abort = new AbortController();
  const { signal } = abort;
  container.addEventListener("pointerdown", onDown, { signal });
  container.addEventListener("pointermove", onMove, { signal });
  container.addEventListener("pointerup", onUp, { signal });
  container.addEventListener("pointercancel", onUp, { signal });
  container.addEventListener("pointerleave", onLeave, { signal });
  container.addEventListener("wheel", range.scheduleClamp, { passive: true, signal });
  window.addEventListener("pointerup", range.scheduleClamp, { capture: true, signal });
  window.addEventListener("pointercancel", range.scheduleClamp, { capture: true, signal });
  return () => abort.abort();
}

// ===================
interface Props {
  data: CandlestickData[];
  tradeRecords?: BacktestTradeRecord[];
  period?: KlinePeriod;
  width?: number;
  height?: number;
  autosize?: boolean;
  fill?: boolean;
  autoPriceRange?: boolean;
  upAlert?: number | null;
  downAlert?: number | null;
  /** 行情页开启: 可见区事件 + 前插保持视口 + 尾部追加跟随 */
  stream?: boolean;
  /** 行情页 POI 水平位(已按周期/全周期筛选) */
  poiZones?: PoiZone[];
}

const props = withDefaults(defineProps<Props>(), {
  tradeRecords: () => [],
  width: 600,
  height: 400,
  autosize: true,
  fill: false,
  autoPriceRange: true,
  upAlert: null,
  downAlert: null,
  stream: false,
  poiZones: () => [],
});

const emit = defineEmits<{
  crosshairMove: [param: { time: Time; price: number } | null];
  click: [param: { time: Time; price: number }];
  "update:period": [value: KlinePeriod];
  "update:upAlert": [value: number];
  "update:downAlert": [value: number];
  visibleRange: [param: { from: number; to: number; timeFrom: number; timeTo: number }];
}>();

const VOLUME_UP_COLOR = chartColors.volumeUp;
const VOLUME_DOWN_COLOR = chartColors.volumeDown;
const AUTO_PADDING = 0.08;
const FIT_PADDING = 0.12;
const TRADE_SIDE_BARS = 35;

// --- 状态 ---
const chartContainer = ref<HTMLDivElement | null>(null);
const hoveredBar = ref<CandlestickData | null>(null);
const innerPeriod = ref<KlinePeriod>("5m");
const activeTool = ref<DrawingKind | null>(null);

const activePeriod = computed<KlinePeriod>(() => props.period ?? innerPeriod.value);
const displayData = computed(() => resampleKline(props.data, activePeriod.value));
const displayIndexByTime = computed(() => {
  const result = new Map<number, number>();
  displayData.value.forEach((bar, index) => {
    const seconds = timeToSeconds(bar.time);
    if (seconds !== null) result.set(seconds, index);
  });
  return result;
});
// 成交量分布图按 volume 分箱, K 线 series 自身不带成交量, 需单独提供给绘图管理器
const drawingBars = computed<OHLC[]>(() =>
  displayData.value.map((bar) => ({
    time: bar.time as Time,
    open: bar.open,
    high: bar.high,
    low: bar.low,
    close: bar.close,
    volume: isValidNumber(bar.volume) ? bar.volume : 0,
  })),
);
// 资金费率只在 1h 及以上周期显示
const fundingEnabled = computed(() => {
  const rank = (period: KlinePeriod) => periodOptions.findIndex((item) => item.value === period);
  return rank(activePeriod.value) >= rank("1h");
});
const periodLabel = computed(() => {
  const value = activePeriod.value;
  return periodOptions.find((item) => item.value === value)?.label ?? value;
});
const containerStyle = computed(() => ({
  touchAction: "none",
  ...(props.fill ? { height: "100%", minHeight: "240px" } : { height: `${props.height}px` }),
}));

function latestBar(): CandlestickData | null {
  const bars = displayData.value;
  return bars[bars.length - 1] ?? null;
}

const infoBar = computed(() => hoveredBar.value ?? latestBar());
const infoItems = computed(() => {
  const bar = infoBar.value;
  if (!bar) return [];
  const required = [["O", bar.open], ["H", bar.high], ["L", bar.low], ["C", bar.close]] as const;
  const optional = ([["VOL", bar.volume], ["VWAP", bar.vwap]] as const).filter(([, value]) =>
    isValidNumber(value),
  );
  return [...required, ...optional].map(([label, value]) => ({
    label,
    value: formatIndicatorValue(value),
  }));
});

let chart: IChartApi | null = null;
let candlestickSeries: ISeriesApi<"Candlestick"> | null = null;
let volumeSeries: ISeriesApi<"Histogram"> | null = null;
let vwapSeries: ISeriesApi<"Line"> | null = null;
let tradeMarkers: ISeriesMarkersPluginApi<Time> | null = null;
let depthPrimitive: DepthHeatmapPrimitive | null = null;
let liqPrimitive: LiqHeatmapPrimitive | null = null;
let poiPrimitive: PoiZonePrimitive | null = null;
let priceRange: PriceRange | null = null;
let panes: IndicatorPanes | null = null;
let alertLines: AlertLines | null = null;
let drawings: Drawings | null = null;
let detachPointer: (() => void) | null = null;
let visibleRangeFrame = 0;
let renderedPeriod: KlinePeriod | null = null;

// --- 时间 / 下标换算 ---
function resolveBarByTime(time: Time): CandlestickData | null {
  const seconds = timeToSeconds(time);
  const index = seconds === null ? undefined : displayIndexByTime.value.get(seconds);
  return index === undefined ? null : (displayData.value[index] ?? null);
}

// 显示周期可能已聚合: 精确时间取不到时退回所在周期桶的起点
function indexOfSeconds(seconds: number): number | null {
  const indexes = displayIndexByTime.value;
  return indexes.get(seconds) ?? indexes.get(bucketStart(seconds, activePeriod.value)) ?? null;
}

function displayIndexForRawPos(pos: number): number | null {
  const bar = props.data[pos];
  const seconds = bar ? timeToSeconds(bar.time) : null;
  return seconds === null ? null : indexOfSeconds(seconds);
}

function visibleTimeRange(): { from: number; to: number } | null {
  const range = chart?.timeScale().getVisibleRange();
  if (!range) return null;
  const from = timeToSeconds(range.from);
  const to = timeToSeconds(range.to);
  return from !== null && to !== null ? { from, to } : null;
}

// --- 成交量 / VWAP 叠加系列 ---
function volumePoint(bar: CandlestickData): HistogramData | null {
  if (!isValidNumber(bar.volume)) return null;
  return {
    time: bar.time as Time,
    value: bar.volume,
    color: bar.close >= bar.open ? VOLUME_UP_COLOR : VOLUME_DOWN_COLOR,
  };
}

function vwapPoint(bar: CandlestickData): LineData | null {
  return isValidNumber(bar.vwap) ? { time: bar.time as Time, value: bar.vwap } : null;
}

function ensureVolumeSeries(instance: IChartApi): ISeriesApi<"Histogram"> {
  if (!volumeSeries) {
    volumeSeries = instance.addSeries(HistogramSeries, {
      color: chartColors.volumeFallback,
      priceFormat: { type: "volume" },
      priceScaleId: "volume",
    });
    instance.priceScale("volume").applyOptions({ scaleMargins: { top: 0.78, bottom: 0 } });
  }
  return volumeSeries;
}

function ensureVwapSeries(instance: IChartApi): ISeriesApi<"Line"> {
  vwapSeries ??= instance.addSeries(LineSeries, {
    color: chartColors.vwap,
    lineWidth: 2,
    priceLineVisible: false,
    lastValueVisible: false,
  });
  return vwapSeries;
}

function updateIndicators(bars: CandlestickData[]): void {
  if (!chart) return;
  const volumeData = bars.flatMap((bar) => volumePoint(bar) ?? []);
  if (volumeData.length) {
    ensureVolumeSeries(chart).setData(volumeData);
  } else if (volumeSeries) {
    chart.removeSeries(volumeSeries);
    volumeSeries = null;
  }
  const vwapData = bars.flatMap((bar) => vwapPoint(bar) ?? []);
  if (vwapData.length) {
    ensureVwapSeries(chart).setData(vwapData);
  } else if (vwapSeries) {
    chart.removeSeries(vwapSeries);
    vwapSeries = null;
  }
  panes?.update(bars);
  panes?.setLabels(infoBar.value);
}

function updateTradeMarkers(): void {
  if (!candlestickSeries) return;
  tradeMarkers ??= createSeriesMarkers(candlestickSeries, [], { zOrder: "top" });
  tradeMarkers.setMarkers(
    buildTradeMarkers(props.tradeRecords, displayData.value, displayIndexForRawPos),
  );
}

function refreshChartData(bars: CandlestickData[]): void {
  if (!candlestickSeries) return;
  candlestickSeries.setData(bars as LWCandlestickData[]);
  hoveredBar.value = bars[bars.length - 1] ?? null;
  const range = props.autoPriceRange ? paddedRange(bars, AUTO_PADDING) : null;
  if (range) priceRange?.apply(range);
  updateIndicators(bars);
  updateTradeMarkers();
}

// --- 视口 / 价格轴 ---
// 价格轴已冻结时, 最新一根超出可见区只平移窗口(高度 span 不变), 不缩放
function followLastBar(): void {
  const bar = latestBar();
  const range = chart?.priceScale("right").getVisibleRange();
  if (!bar || !range) return;
  const span = range.to - range.from;
  const pad = span * 0.1;
  if (bar.low >= range.from + pad && bar.high <= range.to - pad) return;
  const center = (bar.high + bar.low) / 2;
  priceRange?.apply({ from: center - span / 2, to: center + span / 2 });
}

// 只水平滚动到最新一根; fitPrice 为 true 时按可见窗口重设一次价格范围
function scrollToLast(visibleBars = 80, fitPrice = false): void {
  const bars = displayData.value;
  if (!chart || !bars.length) return;
  const to = bars.length - 1 + 8;
  chart.timeScale().setVisibleLogicalRange({ from: Math.max(to - visibleBars, 0), to });
  if (!fitPrice) {
    followLastBar();
    return;
  }
  const range = paddedRange(bars.slice(Math.max(bars.length - visibleBars, 0)), FIT_PADDING);
  if (range) priceRange?.apply(range);
}

function focusTrade(pos: number): void {
  const index = displayIndexForRawPos(pos);
  if (!chart || index === null) return;
  const bars = displayData.value;
  const from = Math.max(index - TRADE_SIDE_BARS, 0);
  const to = Math.min(index + TRADE_SIDE_BARS, bars.length - 1);
  chart.timeScale().setVisibleLogicalRange({ from, to });
  const range = paddedRange(bars.slice(from, to + 1), FIT_PADDING);
  if (range) priceRange?.apply(range);
}

// 历史翻到价格区间完全不同的时段时, 当前价格轴可能整段看不到K线; 仅在完全无交集时按可见区重设
function ensurePriceVisible(): void {
  const logical = chart?.timeScale().getVisibleLogicalRange();
  const price = chart?.priceScale("right").getVisibleRange();
  const bars = displayData.value;
  if (!logical || !price || !bars.length) return;
  const from = Math.max(Math.floor(logical.from), 0);
  const to = Math.min(Math.ceil(logical.to), bars.length - 1);
  const range = to < from ? null : paddedRange(bars.slice(from, to + 1), AUTO_PADDING);
  if (range && (range.to < price.from || range.from > price.to)) priceRange?.apply(range);
}

// 可见区变化: rAF 节流后抛给页面, 用于选深度热力段与判断是否翻年
function emitVisibleRange(): void {
  if (!props.stream || !chart || visibleRangeFrame) return;
  visibleRangeFrame = requestAnimationFrame(() => {
    visibleRangeFrame = 0;
    const logical = chart?.timeScale().getVisibleLogicalRange();
    const time = visibleTimeRange();
    if (!logical || !time) return;
    emit("visibleRange", { from: logical.from, to: logical.to, timeFrom: time.from, timeTo: time.to });
    ensurePriceVisible();
  });
}

// --- 热力图 / 强平位: 两个 primitive 成对创建, 保持固定的绘制顺序 ---
function ensureHeatmapPrimitives(): void {
  if (!chart || !candlestickSeries || depthPrimitive) return;
  const resolveBar = createBarResolver(chart, () => displayData.value);
  depthPrimitive = new DepthHeatmapPrimitive(chart, candlestickSeries, resolveBar);
  candlestickSeries.attachPrimitive(depthPrimitive);
  liqPrimitive = new LiqHeatmapPrimitive(chart, candlestickSeries, resolveBar);
  liqPrimitive.setThreshold(liqThresholdByPeriod[activePeriod.value]);
  candlestickSeries.attachPrimitive(liqPrimitive);
}

function applyDepthHeatmap(grid: DepthGrid | null): void {
  if (grid) ensureHeatmapPrimitives();
  depthPrimitive?.setData(grid);
}

function applyLiqHeatmap(grid: LiqGrid | null): void {
  if (grid) ensureHeatmapPrimitives();
  if (grid) liqPrimitive?.setThreshold(liqThresholdByPeriod[activePeriod.value]);
  liqPrimitive?.setData(grid);
}

// --- 外部接口 ---
function appendData(bar: CandlestickData): void {
  if (!chart || !candlestickSeries) return;
  candlestickSeries.update(bar as LWCandlestickData);
  const volume = volumePoint(bar);
  if (volume) ensureVolumeSeries(chart).update(volume);
  const vwap = vwapPoint(bar);
  if (vwap) ensureVwapSeries(chart).update(vwap);
}

function toggleTool(kind: DrawingKind): void {
  drawings?.toggle(kind);
}

function clearDrawings(): void {
  drawings?.clear();
}

function saveDrawings(): void {
  drawings?.save();
}

function hasDrawingSelection(): boolean {
  return drawings?.hasSelection() ?? false;
}

function handlePeriodChange(event: Event): void {
  const value = (event.target as HTMLSelectElement).value as KlinePeriod;
  innerPeriod.value = value;
  emit("update:period", value);
}

function handleResize(): void {
  const container = chartContainer.value;
  if (!chart || !container || chart.autoSizeActive()) return;
  chart.resize(container.clientWidth, props.fill ? container.clientHeight : props.height, true);
}

// --- 初始化 ---
function initChart(): void {
  const container = chartContainer.value;
  if (!container) return;

  chart = createChart(container, {
    autoSize: props.autosize,
    width: container.clientWidth,
    height: props.fill ? container.clientHeight : props.height,
    layout: {
      background: { color: chartColors.background },
      textColor: chartColors.text,
      attributionLogo: false,
      panes: {
        enableResize: true,
        separatorColor: chartColors.paneSeparator,
        separatorHoverColor: "rgba(154, 164, 178, 0.18)",
      },
    },
    grid: {
      vertLines: { color: chartColors.grid },
      horzLines: { color: chartColors.grid },
    },
    handleScroll: {
      mouseWheel: true,
      pressedMouseMove: false,
      horzTouchDrag: true,
      vertTouchDrag: true,
    },
    handleScale: {
      mouseWheel: true,
      pinch: true,
      axisPressedMouseMove: { time: true, price: true },
      axisDoubleClickReset: { time: true, price: true },
    },
    crosshair: { mode: CrosshairMode.Normal },
    rightPriceScale: {
      borderColor: chartColors.border,
      autoScale: false,
      scaleMargins: { top: 0.1, bottom: 0.25 },
    },
    timeScale: {
      borderColor: chartColors.border,
      timeVisible: true,
      secondsVisible: false,
      rightOffset: 8,
      shiftVisibleRangeOnNewBar: true,
    },
  });

  const series = chart.addSeries(CandlestickSeries, {
    upColor: "#22c55e",
    downColor: "#ef4444",
    borderUpColor: "#22c55e",
    borderDownColor: "#ef4444",
    wickUpColor: "#22c55e",
    wickDownColor: "#ef4444",
  });
  candlestickSeries = series;

  priceRange = createPriceRange(chart);
  panes = createIndicatorPanes(chart, () => fundingEnabled.value);
  poiPrimitive = new PoiZonePrimitive(series, createBarResolver(chart, () => displayData.value));
  series.attachPrimitive(poiPrimitive);
  poiPrimitive.setZones(props.poiZones);
  alertLines = createAlertLines(series, (side) => (side === "up" ? props.upAlert : props.downAlert));
  drawings = createDrawings(
    chart,
    series,
    () => drawingBars.value,
    () => `chart-drawings-${props.period ? periodLabel.value : "default"}`,
    activeTool,
  );
  detachPointer = attachChartPointer(chart, container, alertLines, priceRange, {
    isDrawing: () => activeTool.value !== null,
    onAlertDrag: (side, price) => {
      if (side === "up") emit("update:upAlert", price);
      else emit("update:downAlert", price);
    },
  });

  if (displayData.value.length) refreshChartData(displayData.value);
  drawings.restore(); // 需在数据设置之后
  alertLines.sync();

  const priceAt = (y: number): number => series.coordinateToPrice(y) ?? 0;

  chart.subscribeCrosshairMove(({ time, point }) => {
    hoveredBar.value = time && point ? resolveBarByTime(time) : latestBar();
    panes?.setLabels(infoBar.value);
    emit("crosshairMove", time && point ? { time, price: priceAt(point.y) } : null);
  });

  chart.subscribeClick(({ time, point }) => {
    if (time && point) emit("click", { time, price: priceAt(point.y) });
  });

  if (props.stream) chart.timeScale().subscribeVisibleLogicalRangeChange(emitVisibleRange);
}

// --- 数据变化: 前插保持视口, 尾部追加跟随 ---
const secondsOf = (bar: CandlestickData | undefined): number | null =>
  bar ? timeToSeconds(bar.time) : null;

// 前插: 新首根更早、末根不变; 返回旧首根在新显示数据中的下标(即视口平移量)
function prependShift(next: CandlestickData[], prev: CandlestickData[]): number | null {
  if (!prev.length || next.length <= prev.length) return null;
  const prevFirst = secondsOf(prev[0]);
  const nextFirst = secondsOf(next[0]);
  const prevLast = secondsOf(prev[prev.length - 1]);
  const nextLast = secondsOf(next[next.length - 1]);
  if (prevFirst === null || nextFirst === null || prevLast === null) return null;
  if (nextFirst >= prevFirst || nextLast !== prevLast) return null;
  return indexOfSeconds(prevFirst) ?? 0;
}

watch(displayData, (next, prev) => {
  const visible = chart?.timeScale().getVisibleLogicalRange();
  // 切换周期时保留"可见时间范围"而不是"可见根数", 否则 5m→1d 会把时间跨度放大几百倍
  const periodChanged = renderedPeriod !== null && renderedPeriod !== activePeriod.value;
  let previousTimes: { from: number; to: number } | null = null;
  if (periodChanged && visible && prev.length) {
    const prevFrom = secondsOf(prev[Math.min(Math.max(Math.floor(visible.from), 0), prev.length - 1)]);
    const prevTo = secondsOf(prev[Math.min(Math.max(Math.ceil(visible.to), 0), prev.length - 1)]);
    if (prevFrom !== null && prevTo !== null && prevTo > prevFrom) previousTimes = { from: prevFrom, to: prevTo };
  }
  const shift = props.stream ? prependShift(next, prev) : null;
  const nextFirst = secondsOf(next[0]);
  // 尾部追加: 首根不变且数据变长
  const appended =
    props.stream && prev.length > 0 && next.length > prev.length && nextFirst !== null && nextFirst === secondsOf(prev[0]);
  refreshChartData(next);
  renderedPeriod = activePeriod.value;
  depthPrimitive?.refresh();
  liqPrimitive?.refresh();
  if (!chart || !visible) return;
  if (previousTimes !== null) {
    const fromIndex = lowerBoundTime(next, previousTimes.from);
    const toIndex = Math.max(fromIndex + 1, lowerBoundTime(next, previousTimes.to) - 1);
    chart.timeScale().setVisibleLogicalRange({
      from: Math.max(fromIndex, 0),
      to: Math.min(toIndex, next.length - 1),
    });
    ensurePriceVisible();
    return;
  }
  if (shift !== null) {
    chart.timeScale().setVisibleLogicalRange({ from: visible.from + shift, to: visible.to + shift });
    ensurePriceVisible();
  } else if (appended && visible.to >= prev.length - 1) {
    chart.timeScale().scrollToRealTime();
    followLastBar();
  }
});

watch(() => props.tradeRecords, updateTradeMarkers);
watch(() => props.poiZones, (zones) => poiPrimitive?.setZones(zones));
watch([() => props.upAlert, () => props.downAlert], () => alertLines?.sync());
watch(activePeriod, () => {
  liqPrimitive?.setThreshold(liqThresholdByPeriod[activePeriod.value]);
  depthPrimitive?.refresh();
  liqPrimitive?.refresh();
});
// 外部拖拽调整高度时同步 canvas 尺寸
watch(() => props.height, handleResize, { flush: "post" });

onMounted(() => {
  initChart();
  window.addEventListener("resize", handleResize); // autoSize 生效时 handleResize 直接返回
});

onUnmounted(() => {
  drawings?.save(); // 组件卸载前自动保存
  detachPointer?.();
  window.removeEventListener("resize", handleResize);
  priceRange?.dispose();
  drawings?.destroy(); // 解绑管理器的 window 键盘监听与 series primitive
  if (props.stream) chart?.timeScale().unsubscribeVisibleLogicalRangeChange(emitVisibleRange);
  cancelAnimationFrame(visibleRangeFrame);
  visibleRangeFrame = 0;
  if (depthPrimitive) candlestickSeries?.detachPrimitive(depthPrimitive);
  if (liqPrimitive) candlestickSeries?.detachPrimitive(liqPrimitive);
  if (poiPrimitive) candlestickSeries?.detachPrimitive(poiPrimitive);
  panes?.remove();
  chart?.remove();
  chart = candlestickSeries = null;
  depthPrimitive = liqPrimitive = poiPrimitive = null;
  priceRange = panes = alertLines = drawings = detachPointer = null;
});

function setPriceRange(range: { from: number; to: number } | null): void {
  if (range) priceRange?.apply(range);
}

function fitPriceToVisible(): void {
  const logical = chart?.timeScale().getVisibleLogicalRange();
  const bars = displayData.value;
  if (!logical || !bars.length) return;
  const from = Math.max(Math.floor(logical.from), 0);
  const to = Math.min(Math.ceil(logical.to), bars.length - 1);
  const range = to < from ? null : paddedRange(bars.slice(from, to + 1), FIT_PADDING);
  if (range) priceRange?.apply(range);
}

defineExpose({
  updateData: refreshChartData,
  appendData,
  focusTrade,
  scrollToLast,
  setPriceRange,
  fitPriceToVisible,
  clearDrawings,
  saveDrawings,
  hasDrawingSelection,
  activeTool,
  applyDepthHeatmap,
  applyLiqHeatmap,
  visibleTimeRange,
});
</script>

<template>
  <div class="flex flex-col w-full" :style="{ height: fill ? '100%' : undefined }">
    <!-- 绘图工具栏 -->
    <div class="flex items-center gap-1 px-2 py-1 bg-paper-soft border-b border-paper-line">
      <button v-for="tool in drawingTools" :key="tool.kind"
        class="flex items-center justify-center w-7 h-7 text-xs font-semibold rounded transition-colors" :class="activeTool === tool.kind
            ? 'bg-ink text-paper'
            : 'text-ink-soft hover:bg-paper-line/50'
          " :title="tool.title" @click="toggleTool(tool.kind)">
        {{ tool.label }}
      </button>
      <div class="w-px h-4 mx-1 bg-paper-line" />
      <button class="px-2 h-7 text-xs font-semibold rounded text-ink-faint hover:bg-paper-line/50 transition-colors"
        title="清除所有绘图" @click="clearDrawings">
        清除
      </button>
      <div class="w-px h-4 mx-1 bg-paper-line" />
      <select :value="activePeriod" title="选择周期"
        class="h-7 cursor-pointer rounded border border-paper-line bg-paper px-2 text-xs font-semibold text-ink-soft focus:outline-none focus:ring-1 focus:ring-indigo-400/40"
        @change="handlePeriodChange">
        <option v-for="item in periodOptions" :key="item.value" :value="item.value">
          {{ item.label }}
        </option>
      </select>
    </div>

    <!-- 图表容器 -->
    <div ref="chartContainer" class="relative w-full select-none overflow-hidden" :style="containerStyle">
      <div v-if="displayData.length"
        class="pointer-events-none absolute left-2 top-2 z-10 flex flex-wrap items-center gap-x-3 gap-y-1 rounded border border-paper-line/80 bg-paper/90 px-2 py-1 text-xs font-semibold text-ink-soft backdrop-blur-sm">
        <span class="text-ink">{{ periodLabel }}</span>
        <span v-for="item in infoItems" :key="item.label" class="whitespace-nowrap">
          <span class="text-ink-faint">{{ item.label }}</span>
          <span class="ml-1 text-ink">{{ item.value }}</span>
        </span>
      </div>
      <div v-else class="absolute inset-0 z-10 flex items-center justify-center bg-paper-soft">
        <div class="flex flex-col items-center gap-2 text-ink-faint">
          <i class="ri-line-chart-line text-2xl"></i>
          <span class="text-xs">暂无 K 线数据</span>
        </div>
      </div>
    </div>
  </div>
</template>