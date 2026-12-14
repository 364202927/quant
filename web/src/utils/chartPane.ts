import {
  CandlestickSeries,
  createTextWatermark,
  HistogramSeries,
  LineSeries,
  type IChartApi,
  type IPaneApi,
  type ISeriesApi,
  type ITextWatermarkPluginApi,
  type LineData,
  type Time,
} from "lightweight-charts";
import { chartColors } from "../config/theme";

type PaneKind = "histogram" | "line" | "candle";

/** line / histogram 单值, color 仅直方图单根着色 */
export interface ValueSample {
  time: Time;
  value: number;
  color?: string;
}

/** candle 四价 */
export interface CandleSample {
  time: Time;
  open: number;
  high: number;
  low: number;
  close: number;
}

export type PaneSample = ValueSample | CandleSample;

export interface PaneConfig<T> {
  /** 左上角标题 */
  title: string;
  /** 系列类型: 默认 histogram(可逐根着色), line 单线, candle 四价蜡烛 */
  kind?: PaneKind;
  /** line 系列的颜色 */
  color?: string;
  /** candle 涨/跌颜色 */
  upColor?: string;
  downColor?: string;
  /** 价格轴刻度格式 */
  format: (value: number) => string;
  /** 每根 K 线取一个样本, 返回 null 表示该根不画 */
  sample: (bar: T) => PaneSample | null;
  /** 每次重算样本前重置内部状态(如 candle 的前值) */
  beforeUpdate?: () => void;
  /** 面板相对主图的高度比例, 默认 0.28 */
  stretch?: number;
  minMove?: number;
}

const TITLE_COLOR = chartColors.paneTitle;
const TITLE_SIZE = 11;

// 独立指标面板: 一个系列 + 左上标题; 面板由库按 stretch factor 分配高度, 不再依赖固定下标
export class DataPane<T> {
  private readonly chart: IChartApi;
  private readonly config: Required<PaneConfig<T>>;
  private pane: IPaneApi<Time> | null = null;
  private series: ISeriesApi<"Histogram"> | ISeriesApi<"Line"> | ISeriesApi<"Candlestick"> | null = null;
  private watermark: ITextWatermarkPluginApi<Time> | null = null;
  private autoScaleAbort: AbortController | null = null;
  private suffix = "";

  constructor(chart: IChartApi, config: PaneConfig<T>) {
    this.chart = chart;
    this.config = {
      kind: "histogram",
      color: "rgba(37, 99, 235, 0.9)",
      upColor: "#22c55e",
      downColor: "#ef4444",
      beforeUpdate: () => undefined,
      stretch: 0.28,
      minMove: 0.01,
      ...config,
    };
  }

  /** 有样本时创建并刷新系列, 没有样本时移除整个面板 */
  update(bars: T[]): void {
    this.config.beforeUpdate();
    const rows = bars.flatMap((bar) => this.config.sample(bar) ?? []);
    if (!rows.length) {
      this.remove();
      return;
    }
    this.ensure();
    // 数据形状由 kind 与 sample 保证一致, 三种系列的 setData 签名只能统一断言
    (this.series as ISeriesApi<"Line"> | null)?.setData(rows as LineData[]);
  }

  /** 标题后面的实时数值, 通常跟随十字光标 */
  setLabel(suffix: string): void {
    if (this.suffix === suffix) return;
    this.suffix = suffix;
    this.drawTitle();
  }

  remove(): void {
    this.autoScaleAbort?.abort();
    this.autoScaleAbort = null;
    this.watermark?.detach();
    this.watermark = null;
    if (this.series) this.chart.removeSeries(this.series);
    this.series = null;
    this.pane = null;
  }

  private ensure(): void {
    if (this.series) return;
    const { kind, color, upColor, downColor, minMove, format, stretch } = this.config;
    const common = {
      priceFormat: { type: "custom" as const, minMove, formatter: format },
      priceLineVisible: false,
      lastValueVisible: false,
    };
    const pane = this.chart.addPane();
    pane.setStretchFactor(stretch);
    this.pane = pane;
    // 新建面板继承主图 autoScale: false, 必须显式开启; 否则只有创建时那一次自适应
    const priceScale = pane.priceScale("right");
    priceScale.applyOptions({ autoScale: true, scaleMargins: { top: 0.15, bottom: 0 } });
    // 拖动价格轴会让库关闭 autoScale, 松开后重新开启, 保证每次调整后 K 线都自适应显示
    const abort = new AbortController();
    window.addEventListener(
      "pointerup",
      () => {
        if (!priceScale.options().autoScale) priceScale.setAutoScale(true);
      },
      { signal: abort.signal },
    );
    this.autoScaleAbort = abort;
    if (kind === "line") {
      this.series = pane.addSeries(LineSeries, { ...common, color, lineWidth: 2 });
    } else if (kind === "candle") {
      this.series = pane.addSeries(CandlestickSeries, {
        ...common,
        upColor,
        downColor,
        borderVisible: false,
        wickUpColor: upColor,
        wickDownColor: downColor,
      });
    } else {
      this.series = pane.addSeries(HistogramSeries, common);
    }
    // 面板布局要等下一帧才生效, 之后才能画标题; 期间被移除则 pane 为 null, drawTitle 直接返回
    requestAnimationFrame(() => this.drawTitle());
  }

  private drawTitle(): void {
    const pane = this.pane;
    if (!pane) return;
    const text = this.suffix ? `${this.config.title} ${this.suffix}` : this.config.title;
    const lines = [{ text, color: TITLE_COLOR, fontSize: TITLE_SIZE }];
    if (this.watermark) {
      this.watermark.applyOptions({ lines });
      return;
    }
    this.watermark = createTextWatermark(pane, { horzAlign: "left", vertAlign: "top", lines });
  }
}