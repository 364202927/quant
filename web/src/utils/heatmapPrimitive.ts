import type {
  IChartApi,
  IPrimitivePaneRenderer,
  IPrimitivePaneView,
  ISeriesApi,
  ISeriesPrimitive,
  PrimitivePaneViewZOrder,
  SeriesAttachedParameter,
  Time,
} from "lightweight-charts";

/** 热力格: [epoch 秒, 价格行, 强度] */
export type HeatCell = [time: number, row: number, value: number];

export interface HeatGridBase {
  /** 网格时间范围, epoch 秒 */
  start: number;
  end: number;
  /** 固定价格步长 */
  step: number;
  /** 行 0 对应的绝对价格 */
  priceMin: number;
  rows: number;
}

export interface DepthGrid extends HeatGridBase {
  /** 每格覆盖的秒数; 缺省按 300s 处理 */
  interval?: number;
  bid: HeatCell[];
  ask: HeatCell[];
}

/** 清算热力: 多空合并, 强度为 USDT, 每格覆盖 [time, time+interval] */
export interface LiqGrid extends HeatGridBase {
  interval: number;
  /** 色标上限(USDT) */
  max: number;
  cells: HeatCell[];
}

/** bar 桶信息: [from, to) 是时间桶, x0/x1 是对应的屏幕左右边界 */
export interface BarRange {
  index: number;
  from: number;
  to: number;
  x0: number;
  x1: number;
}

export type BarResolver = (time: number) => BarRange | null;

type DrawTarget = Parameters<IPrimitivePaneRenderer["draw"]>[0];
type Rgb = readonly [number, number, number];

const MAX_BAND_PX = 8;

function mixColor(from: Rgb, to: Rgb, ratio: number): Rgb {
  return [
    Math.round(from[0] + (to[0] - from[0]) * ratio),
    Math.round(from[1] + (to[1] - from[1]) * ratio),
    Math.round(from[2] + (to[2] - from[2]) * ratio),
  ];
}

/** 把色标插值成固定级数, 避免每个格子拼 rgb 字符串 */
function buildRamp(stops: readonly Rgb[], steps = 24): string[] {
  const colors: string[] = [];
  for (let i = 0; i < steps; i += 1) {
    const position = (i / (steps - 1)) * (stops.length - 1);
    const index = Math.min(Math.floor(position), stops.length - 2);
    const [r, g, b] = mixColor(stops[index]!, stops[index + 1]!, position - index);
    colors.push(`rgb(${r},${g},${b})`);
  }
  return colors;
}

/** 把任意时间点映射到屏幕 x; bar 桶内线性插值, 桶外按斜率外推 */
export function timeToX(range: BarRange | null, seconds: number): number | null {
  if (!range) return null;
  const span = range.to - range.from;
  if (span <= 0) return (range.x0 + range.x1) / 2;
  return range.x0 + ((seconds - range.from) / span) * (range.x1 - range.x0);
}

/** 通用时间×价格热力层: 每格画成 [t, t+interval] 的时间段, 同一行相邻段自动桥接 */
abstract class HeatLayerPrimitive implements ISeriesPrimitive<Time> {
  protected readonly chart: IChartApi;
  protected readonly series: ISeriesApi<"Candlestick">;
  protected readonly resolveBar: BarResolver;
  private readonly views: readonly IPrimitivePaneView[];
  private grid: HeatGridBase | null = null;
  private interval = 300;
  private canvas: HTMLCanvasElement | null = null;
  private cacheKey = "";
  private version = 0;
  private requestUpdate: (() => void) | null = null;

  protected constructor(
    chart: IChartApi,
    series: ISeriesApi<"Candlestick">,
    resolveBar: BarResolver,
    zOrder: PrimitivePaneViewZOrder = "bottom",
  ) {
    this.chart = chart;
    this.series = series;
    this.resolveBar = resolveBar;
    this.views = [
      {
        zOrder: () => zOrder,
        renderer: () => this.createRenderer(),
      },
    ];
  }

  attached(param: SeriesAttachedParameter<Time>): void {
    this.requestUpdate = param.requestUpdate;
  }

  detached(): void {
    this.requestUpdate = null;
  }

  paneViews(): readonly IPrimitivePaneView[] {
    return this.views;
  }

  protected setGrid(grid: HeatGridBase | null, interval: number): void {
    this.grid = grid;
    this.interval = interval > 0 ? interval : 300;
    this.version += 1;
    this.requestUpdate?.();
  }

  /** 显示周期/数据源/阈值变化后强制重绘 */
  refresh(): void {
    this.version += 1;
    this.requestUpdate?.();
  }

  protected abstract sidesOf(grid: HeatGridBase): readonly [HeatCell[], HeatCell[]];

  protected abstract colorize(
    value: number,
    side: number,
    grid: HeatGridBase,
  ): { color: string; alpha: number } | null;

  private createRenderer(): IPrimitivePaneRenderer | null {
    if (!this.grid) return null;
    return { draw: (target) => this.draw(target) };
  }

  private draw(target: DrawTarget): void {
    const grid = this.grid;
    if (!grid) return;
    const logical = this.chart.timeScale().getVisibleLogicalRange();
    const priceRange = this.series.priceScale().getVisibleRange();
    if (!logical || !priceRange) return;

    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      if (mediaSize.width <= 0 || mediaSize.height <= 0) return;
      context.globalAlpha = 1;
      const key = [
        mediaSize.width,
        mediaSize.height,
        logical.from,
        logical.to,
        priceRange.from,
        priceRange.to,
        this.version,
      ].join("|");
      const cached = this.canvas;
      if (cached && key === this.cacheKey) {
        context.drawImage(cached, 0, 0, mediaSize.width, mediaSize.height);
        return;
      }

      const canvas = cached ?? document.createElement("canvas");
      this.canvas = canvas;
      const width = Math.max(1, Math.round(mediaSize.width));
      const height = Math.max(1, Math.round(mediaSize.height));
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.clearRect(0, 0, width, height);
      this.paint(ctx, grid, width, height);
      this.cacheKey = key;
      context.drawImage(canvas, 0, 0, mediaSize.width, mediaSize.height);
    });
  }

  private paint(
    ctx: CanvasRenderingContext2D,
    grid: HeatGridBase,
    width: number,
    height: number,
  ): void {
    const sides = this.sidesOf(grid);
    const barCache = new Map<number, BarRange | null>();
    const barAt = (seconds: number): BarRange | null => {
      if (!barCache.has(seconds)) barCache.set(seconds, this.resolveBar(seconds));
      return barCache.get(seconds) ?? null;
    };

    for (let side = 0; side < 2; side += 1) {
      const cells = sides[side]!;
      if (!cells.length) continue;
      const byRow = new Map<number, HeatCell[]>();
      for (const cell of cells) {
        const [, row, value] = cell;
        if (!(value > 0) || row < 0 || row >= grid.rows) continue;
        let list = byRow.get(row);
        if (!list) {
          list = [];
          byRow.set(row, list);
        }
        list.push(cell);
      }

      for (const [row, list] of byRow) {
        const y0 = this.series.priceToCoordinate(grid.priceMin + row * grid.step);
        const y1 = this.series.priceToCoordinate(grid.priceMin + (row + 1) * grid.step);
        if (y0 === null || y1 === null) continue;
        const top = Math.min(y0, y1);
        const rowHeight = Math.abs(y1 - y0);
        if (rowHeight <= 0) continue;
        const bandHeight = Math.min(Math.max(rowHeight, 1), MAX_BAND_PX);
        const bandTop = top + (rowHeight - bandHeight) / 2;
        if (bandTop + bandHeight < 0 || bandTop > height) continue;

        list.sort((left, right) => left[0] - right[0]);
        for (let i = 0; i < list.length; i += 1) {
          const cell = list[i]!;
          const [time, , value] = cell;
          const style = this.colorize(value, side, grid);
          if (!style) continue;
          const startBar = barAt(time);
          if (!startBar) continue;
          const x0 = timeToX(startBar, time);
          if (x0 === null) continue;
          // 默认覆盖一个 interval; 与下一格间隔不超过 2 个 interval 时桥接,
          // 避免采样/选行抖动在色带上留下整段空洞
          let endTime = Math.min(time + this.interval, grid.end);
          const next = list[i + 1];
          if (next && next[0] - time <= this.interval * 2) {
            endTime = Math.max(endTime, Math.min(next[0], grid.end));
          }
          const endBar = barAt(endTime);
          const x1 = timeToX(endBar, endTime) ?? x0 + (startBar.x1 - startBar.x0);
          if (x1 <= 0 || x0 >= width) continue;
          ctx.fillStyle = style.color;
          ctx.globalAlpha = style.alpha;
          // 多画 0.5px 防止相邻色段出现抗锯齿细缝
          ctx.fillRect(x0, bandTop, Math.max(x1 - x0, 0.8) + 0.5, bandHeight);
        }
      }
    }
    ctx.globalAlpha = 1;
  }
}

const BID_RAMP: readonly Rgb[] = [
  [20, 83, 45],
  [22, 101, 52],
  [34, 197, 94],
  [74, 222, 128],
];
const ASK_RAMP: readonly Rgb[] = [
  [127, 29, 29],
  [153, 27, 27],
  [239, 68, 68],
  [248, 113, 113],
];
// 清算: 多空合并, 深紫→蓝→青→绿→黄 单一色标
const LIQ_RAMP: readonly Rgb[] = [
  [46, 30, 100],
  [49, 75, 126],
  [46, 106, 140],
  [53, 143, 137],
  [59, 172, 121],
  [86, 196, 93],
  [148, 212, 54],
  [230, 229, 13],
];

/** 盘口深度: 买盘绿 / 卖盘红, 按名义价值透明度渐变 */
export class DepthHeatmapPrimitive extends HeatLayerPrimitive {
  constructor(chart: IChartApi, series: ISeriesApi<"Candlestick">, resolveBar: BarResolver) {
    super(chart, series, resolveBar);
  }

  setData(grid: DepthGrid | null): void {
    this.setGrid(grid, grid?.interval ?? 300);
  }

  protected sidesOf(grid: HeatGridBase): readonly [HeatCell[], HeatCell[]] {
    const depth = grid as DepthGrid;
    return [depth.bid, depth.ask];
  }

  protected colorize(value: number, side: number, _grid: HeatGridBase) {
    const intensity = Math.sqrt(Math.min(Math.max(value, 0), 1));
    const colors = this.colorsFor(side);
    const index = Math.min(colors.length - 1, Math.max(0, Math.floor(intensity * (colors.length - 1))));
    return {
      color: colors[index]!,
      alpha: 0.18 + (0.8 - 0.18) * intensity,
    };
  }

  private colorsFor(side: number): readonly string[] {
    return side === 0 ? BID_COLORS : ASK_COLORS;
  }
}

/** 清算热力: 单一色标 + 流动性阈值重映射, 阈值以下不画, 越弱越透明 */
export class LiqHeatmapPrimitive extends HeatLayerPrimitive {
  private threshold = 0.2;

  constructor(chart: IChartApi, series: ISeriesApi<"Candlestick">, resolveBar: BarResolver) {
    super(chart, series, resolveBar);
  }

  setData(grid: LiqGrid | null): void {
    this.setGrid(grid, grid?.interval ?? 3600);
  }

  /** 流动性阈值(0..1): 低于阈值的格子不画, 颜色按 (v-threshold)/(max-threshold) 重映射 */
  setThreshold(threshold: number): void {
    this.threshold = Math.min(Math.max(threshold, 0), 0.95);
    this.refresh();
  }

  protected sidesOf(grid: HeatGridBase): readonly [HeatCell[], HeatCell[]] {
    const liq = grid as LiqGrid;
    return [liq.cells, []];
  }

  protected colorize(value: number, _side: number, grid: HeatGridBase) {
    const liq = grid as LiqGrid;
    if (!(liq.max > 0)) return null;
    const norm = value / liq.max;
    if (norm < this.threshold) return null;
    const ratio = (norm - this.threshold) / Math.max(1 - this.threshold, 1e-6);
    const index = Math.min(LIQ_COLORS.length - 1, Math.floor(ratio * (LIQ_COLORS.length - 1)));
    // 越靠近色标底部(越弱)越透明: 阈值附近几乎不可见, 最强接近不透明
    return { color: LIQ_COLORS[index]!, alpha: 0.05 + 0.95 * ratio ** 1.2 };
  }
}

const BID_COLORS = buildRamp(BID_RAMP, 24);
const ASK_COLORS = buildRamp(ASK_RAMP, 24);
const LIQ_COLORS = buildRamp(LIQ_RAMP, 24);
