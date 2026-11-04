import {
  createTextWatermark,
  HistogramSeries,
  LineSeries,
  type HistogramData,
  type IChartApi,
  type ISeriesApi,
  type ITextWatermarkPluginApi,
  type LineData,
  type Time,
} from "lightweight-charts";

type PaneKind = "histogram" | "line";

export interface PaneSample {
  time: Time;
  value: number;
  /** 直方图单根颜色, 不传用系列默认色 */
  color?: string;
}

export interface PaneConfig<T> {
  /** 面板序号, 0 是 K 线主图 */
  index: number;
  /** 左上角标题 */
  title: string;
  /** 系列类型: 资金费率/CVD 用 line, 持仓量等用 histogram */
  kind?: PaneKind;
  /** line 系列的颜色 */
  color?: string;
  /** 价格轴刻度格式 */
  format: (value: number) => string;
  /** 每根 K 线取一个样本, 返回 null 表示该根不画 */
  sample: (bar: T) => PaneSample | null;
  /** 面板高度占图表总高度的比例与上下限(px) */
  ratio?: number;
  minHeight?: number;
  maxHeight?: number;
  minMove?: number;
}

const TITLE_COLOR = "rgba(116, 102, 79, 0.5)";
const TITLE_SIZE = 11;

// 独立指标面板: 一个系列 + 左上标题 + 固定比例高度; 资金费率/CVD/持仓各建一个
export class DataPane<T> {
  private readonly chart: IChartApi;
  private readonly config: Required<PaneConfig<T>>;
  private series: ISeriesApi<"Histogram"> | ISeriesApi<"Line"> | null = null;
  private watermark: ITextWatermarkPluginApi<Time> | null = null;
  private suffix = "";

  constructor(chart: IChartApi, config: PaneConfig<T>) {
    this.chart = chart;
    this.config = {
      kind: "histogram",
      color: "rgba(37, 99, 235, 0.9)",
      ratio: 0.2,
      minHeight: 56,
      maxHeight: 110,
      minMove: 0.01,
      ...config,
    };
  }

  /** 有样本时创建并刷新系列, 没有样本时移除整个面板 */
  update(bars: T[]): void {
    const rows: HistogramData[] = [];
    bars.forEach((bar) => {
      const point = this.config.sample(bar);
      if (point) rows.push(point);
    });
    if (!rows.length) {
      this.remove();
      return;
    }
    this.ensure();
    const series = this.series;
    if (!series) return;
    if (this.config.kind === "line")
      (series as ISeriesApi<"Line">).setData(rows as LineData[]);
    else (series as ISeriesApi<"Histogram">).setData(rows);
  }

  /** 标题后面的实时数值, 通常跟随十字光标 */
  setLabel(suffix: string): void {
    if (this.suffix === suffix) return;
    this.suffix = suffix;
    this.drawTitle();
  }

  /** 图表总高变化后重新分配面板高度 */
  resize(totalHeight: number): void {
    if (!this.series) return;
    const { ratio, minHeight, maxHeight } = this.config;
    const height = Math.round(Math.min(Math.max(totalHeight * ratio, minHeight), maxHeight));
    this.chart.panes()[this.config.index]?.setHeight(height);
  }

  destroy(): void {
    this.remove();
  }

  private ensure(): void {
    if (this.series) return;
    const { index, kind, color, minMove, format } = this.config;
    const priceFormat = { type: "custom" as const, minMove, formatter: format };
    this.series = kind === "line"
      ? this.chart.addSeries(LineSeries, {
        color,
        lineWidth: 2,
        priceFormat,
        priceLineVisible: false,
        lastValueVisible: false,
      }, index)
      : this.chart.addSeries(HistogramSeries, {
        priceFormat,
        priceLineVisible: false,
        lastValueVisible: false,
      }, index);
    // 面板布局要等下一帧才生效, 之后才能校正高度与刻度边距
    requestAnimationFrame(() => {
      if (!this.series) return;
      this.resize(this.chart.options().height);
      this.drawTitle();
    });
  }

  private drawTitle(): void {
    const text = this.suffix ? `${this.config.title} ${this.suffix}` : this.config.title;
    if (this.watermark) {
      this.watermark.applyOptions({ lines: [{ text, color: TITLE_COLOR, fontSize: TITLE_SIZE }] });
      return;
    }
    const pane = this.chart.panes()[this.config.index];
    if (!pane) return;
    pane.priceScale("right").applyOptions({ scaleMargins: { top: 0.15, bottom: 0 } });
    this.watermark = createTextWatermark(pane, {
      horzAlign: "left",
      vertAlign: "top",
      lines: [{ text, color: TITLE_COLOR, fontSize: TITLE_SIZE }],
    });
  }

  private remove(): void {
    this.watermark?.detach();
    this.watermark = null;
    if (!this.series) return;
    this.chart.removeSeries(this.series);
    this.series = null;
  }
}
