import {
  applyDrag,
  makeCoords,
  type Drawing,
  type DrawingManager,
  type DrawingStyle,
  type OHLC,
} from "lightweight-charts-drawing";
import type { IChartApi, ISeriesApi } from "lightweight-charts";

/** 数字键 1~9 的颜色表 */
const KEY_COLORS: Record<string, string> = {
  "1": "#ef4444",
  "2": "#f97316",
  "3": "#eab308",
  "4": "#22c55e",
  "5": "#06b6d4",
  "6": "#3b82f6",
  "7": "#8b5cf6",
  "8": "#ec4899",
  "9": "#e5e7eb",
};
const PRICE_STEP_RATIO = 0.01;
const EDITABLE_TAGS = ["INPUT", "TEXTAREA", "SELECT"];

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  return EDITABLE_TAGS.includes(target.tagName);
}

function selectedDrawings(manager: DrawingManager): Drawing[] {
  return manager.selection().flatMap((id) => manager.get(id) ?? []);
}

/** 递归把样式里所有颜色字段替换成目标色: 线、填充、文字、fib 各级颜色等 */
function recolorStyle(style: DrawingStyle, color: string): DrawingStyle {
  const replace = (value: unknown): unknown => {
    if (Array.isArray(value)) return value.map(replace);
    if (value === null || typeof value !== "object") return value;
    const result: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value)) {
      const isColor = key.toLowerCase().includes("color") && typeof item === "string";
      result[key] = isColor ? color : replace(item);
    }
    return result;
  };
  return replace(style) as DrawingStyle;
}

/**
 * 选中图形的键盘操作: 方向键移动(水平1根K线, 垂直1%可见价格区间),
 * 数字键 1~9 换颜色, L 锁定/解锁。返回解绑函数。
 */
export function attachDrawingKeyboard(
  manager: DrawingManager,
  chart: IChartApi,
  series: ISeriesApi<"Candlestick">,
  bars: () => OHLC[],
): () => void {
  const coords = makeCoords(chart, series, bars);

  function translate(drawing: Drawing, dx: number, dy: number): Drawing | null {
    const startScreen = drawing.points.flatMap((point) => {
      const x = coords.timeToX(point.time);
      const y = coords.priceToY(point.price);
      return x === null || y === null ? [] : [{ x, y }];
    });
    if (startScreen.length !== drawing.points.length || !startScreen.length) return null;
    const startCursor = startScreen[0]!;
    const pane = chart.paneSize(series.getPane().paneIndex());
    return applyDrag(
      {
        id: drawing.id,
        start: drawing,
        startCursor,
        startScreen,
        mode: { hit: "body" },
        active: true,
        pane: { w: pane.width, h: pane.height },
      },
      { x: startCursor.x + dx, y: startCursor.y + dy },
      coords,
      (point) => point,
    );
  }

  function arrowDelta(key: string): { dx: number; dy: number } | null {
    const barSpacing = Math.max(chart.timeScale().options().barSpacing, 1);
    const paneHeight = chart.paneSize(series.getPane().paneIndex()).height;
    const dy = Math.max(paneHeight * PRICE_STEP_RATIO, 1);
    switch (key) {
      case "ArrowLeft":
        return { dx: -barSpacing, dy: 0 };
      case "ArrowRight":
        return { dx: barSpacing, dy: 0 };
      case "ArrowUp":
        return { dx: 0, dy: -dy };
      case "ArrowDown":
        return { dx: 0, dy };
      default:
        return null;
    }
  }

  function move(drawings: Drawing[], dx: number, dy: number): void {
    for (const drawing of drawings) {
      if (drawing.locked) continue;
      const moved = translate(drawing, dx, dy);
      if (moved) manager.update(moved);
    }
  }

  function recolor(drawings: Drawing[], color: string): void {
    for (const drawing of drawings) {
      if (drawing.locked) continue;
      manager.update({ ...drawing, style: recolorStyle(drawing.style, color) });
    }
  }

  /** 混合选中时: 全部已锁则全解锁, 否则全部锁定 */
  function toggleLock(drawings: Drawing[]): void {
    const locked = !drawings.every((drawing) => drawing.locked);
    for (const drawing of drawings) manager.update({ ...drawing, locked });
  }

  function onKeyDown(event: KeyboardEvent): void {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    if (isEditableTarget(event.target)) return;
    const drawings = selectedDrawings(manager);
    if (!drawings.length) return;

    const color = KEY_COLORS[event.key];
    if (color) {
      event.preventDefault();
      recolor(drawings, color);
      return;
    }

    if (event.key === "l" || event.key === "L") {
      if (event.repeat) return;
      event.preventDefault();
      toggleLock(drawings);
      return;
    }

    const delta = arrowDelta(event.key);
    if (!delta) return;
    event.preventDefault();
    move(drawings, delta.dx, delta.dy);
  }

  window.addEventListener("keydown", onKeyDown);
  return () => window.removeEventListener("keydown", onKeyDown);
}
