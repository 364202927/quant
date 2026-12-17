import type {
  IPrimitivePaneRenderer,
  IPrimitivePaneView,
  ISeriesApi,
  ISeriesPrimitive,
  PrimitivePaneViewZOrder,
  SeriesAttachedParameter,
  Time,
} from "lightweight-charts";
import type { PoiZone } from "../types";
import { poiColors } from "../config/theme";
import { timeToX, type BarResolver } from "./heatmapPrimitive";

type DrawTarget = Parameters<IPrimitivePaneRenderer["draw"]>[0];
type PriceRange = { from: number; to: number };

const MIN_HEIGHT_PX = 2;
const LABEL_MIN_HEIGHT_PX = 12;
const LABEL_MIN_WIDTH_PX = 48;
const LABEL_FONT = "10px Inter, sans-serif";
const LABEL_COLOR = "#ffffff";

function formatPrice(value: number): string {
  const digits = value >= 1000 ? 0 : value >= 1 ? 2 : 4;
  return value.toFixed(digits);
}

/** POI 水平位矩形: 从区间起始K线画到最后一根K线右边缘, 阻力蓝/支撑黄各50%透明 */
export class PoiZonePrimitive implements ISeriesPrimitive<Time> {
  private readonly series: ISeriesApi<"Candlestick">;
  private readonly resolveBar: BarResolver;
  private readonly views: readonly IPrimitivePaneView[];
  private zones: PoiZone[] = [];
  private requestUpdate: (() => void) | null = null;

  constructor(series: ISeriesApi<"Candlestick">, resolveBar: BarResolver) {
    this.series = series;
    this.resolveBar = resolveBar;
    this.views = [{
      zOrder: (): PrimitivePaneViewZOrder => "normal",
      renderer: (): IPrimitivePaneRenderer => ({ draw: (target) => this.draw(target) }),
    }];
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

  setZones(zones: PoiZone[]): void {
    this.zones = zones;
    this.requestUpdate?.();
  }

  private draw(target: DrawTarget): void {
    if (!this.zones.length) return;
    const priceRange = this.series.priceScale().getVisibleRange();
    if (!priceRange) return;
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      if (mediaSize.width <= 0 || mediaSize.height <= 0) return;
      for (const zone of this.zones) this.paintZone(context, mediaSize.width, zone, priceRange);
    });
  }

  private paintZone(
    context: CanvasRenderingContext2D,
    width: number,
    zone: PoiZone,
    priceRange: PriceRange,
  ): void {
    const colors = poiColors[zone.side];
    if (!colors) return;
    if (zone.high < priceRange.from || zone.low > priceRange.to) return;
    const highY = this.series.priceToCoordinate(zone.high);
    const lowY = this.series.priceToCoordinate(zone.low);
    if (highY === null || lowY === null) return;

    const rawHeight = Math.abs(lowY - highY);
    const height = Math.max(rawHeight, MIN_HEIGHT_PX);
    const top = Math.min(highY, lowY) - (height - rawHeight) / 2;
    const left = Math.min(this.xOf(zone.startAt), width);
    const right = this.rightEdge(width);
    if (left >= right) return;
    const boxWidth = right - left;

    context.fillStyle = colors.fill;
    context.fillRect(left, top, boxWidth, height);
    context.strokeStyle = colors.line;
    context.lineWidth = 1;
    context.setLineDash(zone.side === "R" ? [4, 3] : []);
    context.strokeRect(left + 0.5, top + 0.5, Math.max(boxWidth - 1, 0), Math.max(height - 1, 0));
    context.setLineDash([]);
    if (height < LABEL_MIN_HEIGHT_PX || boxWidth < LABEL_MIN_WIDTH_PX) return;
    context.fillStyle = LABEL_COLOR;
    context.font = LABEL_FONT;
    context.textAlign = "center";
    context.textBaseline = "middle";
    const side = zone.side === "S" ? "支撑" : "阻力";
    const tierLabel = zone.tier === "SECONDARY" ? "次级" : "1D";
    context.fillText(
      `${tierLabel} ${side} ${formatPrice(zone.low)}~${formatPrice(zone.high)}`,
      left + boxWidth / 2,
      top + height / 2,
    );
  }

  /** 最后一张K线的右边缘; 最后一根不在视口内时退回视口右边缘 */
  private rightEdge(width: number): number {
    const last = this.resolveBar(Number.MAX_SAFE_INTEGER);
    return last ? Math.min(last.x1, width) : width;
  }

  /** 起始时间 → x 像素; 早于已加载数据或 Fib 位(startAt=0)从左边画起 */
  private xOf(startAt: number): number {
    if (!(startAt > 0)) return 0;
    const x = timeToX(this.resolveBar(startAt), startAt);
    return x === null ? 0 : Math.max(x, 0);
  }
}
