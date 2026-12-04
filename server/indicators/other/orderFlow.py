"""OrderFlow热力指标: 消费外部已算好的cvd/oi列, 专注盘口深度Heatmap与清算爆仓Heatmap

用法:
    of = orderFlow()
    of.delimit('binance', ['BTC/USDT:USDT'], window=300, gridInterval=900)   # 只传要改的, None=保持当前值
    ofData = await of.getOrderFlow(symbol, klinePd=klines)                   # 或 historyOrderFlow 读文件
    result = of.calculate(ofData.raw())          # 追加 obi/墙价/爆仓磁吸列, 并生成热力
    of.depthGrid(), of.liqGrid()                 # 前端网格; getDepthHeatmapMatrix()/getLiqHeatmapDict() 取明细
"""
import json
import math
from collections.abc import Iterator

import numpy as np
import pandas as pd

from server.indicators.baseIndicators import baseIndicators
from server.market import eMarketId, kHeatHead, kOfHead, priceStep
from server.utils import evtFire, evtReturn, kEvt_Market, pdData

kLeverages = ((10, 0.15), (25, 0.35), (50, 0.35), (100, 0.15))          # (杠杆, 新增持仓占比)
kMmr = 0.005                                                              # 维持保证金率
kLiqSpread = ((-2, 0.12), (-1, 0.24), (0, 0.28), (1, 0.24), (2, 0.12))    # 爆仓价向两侧扩散的档位权重
kLiqSample = 12                  # 非网格模式: 爆仓快照每 N 根采样一次
kDepthTopRows = 30               # 深度网格: 每个时间列每侧最多保留的档位数
kLiqPeakCount = 10               # 爆仓网格: 每个时间列最多追踪的峰值档位数


class orderFlow(baseIndicators):
    """OrderFlow聚合与热力指标"""

    def init(self) -> None:
        self._exName: str | None = None
        self._pd = pdData(head=kOfHead)
        self._window = self._gridInterval = self._gridStart = 0
        self._clearHeat()

    def delimit(self, exName: str = '', symbols: list[str] | None = None, window: int | None = None, gridInterval: int | None = None, gridStart: int | None = None) -> None:
        """exName+symbols 同时给出时订阅行情; 其余参数 None=保持当前值, 其余细节为模块常量
        window: 热力只算最近 N 根, 0=全部
        gridInterval: 热力网格时间桶(秒), 0=不分桶(按每根/采样)
        gridStart: 网格起点(epoch秒), 0=自动对齐首根"""
        self._window = self._window if window is None else window
        self._gridInterval = self._gridInterval if gridInterval is None else gridInterval
        self._gridStart = self._gridStart if gridStart is None else gridStart
        if exName and symbols:
            self._exName = exName
            evtFire(kEvt_Market, eMarketId['scOrderFlow'], {exName: symbols})

    # ── 数据获取 ──
    async def getOrderFlow(self, symbol: str, seTime: list | None = None, timeFrame: str = '5m', klinePd: pdData | None = None, cover: bool = True) -> pdData:
        ofData = self._shape(await self._subscribe('gcOrderFlow', symbol), seTime, timeFrame, klinePd)
        if cover:
            self._pd = ofData
        return ofData

    def historyOrderFlow(self, symbol: str, seTime: list | None = None, timeFrame: str = '5m', klinePd: pdData | None = None, cover: bool = False) -> pdData:
        ofData = self._shape(self._readHistory('of', kOfHead, symbol, seTime), seTime, timeFrame, klinePd)
        if cover:
            self._pd = ofData
        return ofData

    async def getHeat(self, symbol: str) -> pdData:
        return await self._subscribe('gcHeat', symbol)

    def historyHeat(self, symbol: str, seTime: list | None = None) -> pdData:
        return self._readHistory('ht', kHeatHead, symbol, seTime)

    # ── 计算入口 ──
    def calculate(self, pdObj: pdData | pd.DataFrame | None = None, grids: bool = True) -> pdData:
        """grids=False 只校验并透传; 缺 cvd/oi 直接 raise; 无 ob_*/OHLC 列时对应热力不计算"""
        self._clearHeat()
        source = self._pd if pdObj is None else pdObj
        df = (source.raw() if isinstance(source, pdData) else source).copy()
        if df.empty:
            return pdData(data=df, style='copy')
        missing = [col for col in ('cvd', 'oi') if col not in df.columns]
        if missing:
            raise KeyError(f'orderFlow 输入缺少指标列{missing}, 请先计算cvd与openInterest指标')
        if grids:
            tailStart = max(len(df) - self._window, 0) if self._window > 0 else 0
            barSec = self._barSeconds(df)
            secs = [int(pd.Timestamp(t).value // 10 ** 9) for t in df['candle_begin_time'].iloc[tailStart:]]
            self._calcDepth(df, tailStart, barSec, secs)
            self._calcLiq(df, tailStart, barSec, secs)
        self._pd = self._wrap(df)
        return self._pd

    def calculateTa(self, pdObj: pdData | pd.DataFrame) -> pd.DataFrame:
        return self.calculate(pdObj).raw()

    def getDepthHeatmapMatrix(self) -> pd.DataFrame:
        return self._depthMatrix

    def getLiqHeatmapDict(self) -> dict[str, dict[float, float]]:
        return self._liqPools

    def depthGrid(self) -> dict | None:
        return self._depthGrid

    def liqGrid(self) -> dict | None:
        return self._liqGrid

    # ── 内部: 数据获取 ──
    def _exchange(self) -> str:
        if not self._exName:
            raise ValueError('请先通过 delimit 设置交易所名称')
        return self._exName

    async def _subscribe(self, marketKey: str, symbol: str) -> pdData:
        request = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId[marketKey], self._exchange(), symbol)
        if request is None:
            raise RuntimeError(f'{marketKey} 缓存服务未启动')
        return await request

    def _readHistory(self, suffix: str, head: list, symbol: str, seTime: list | None) -> pdData:
        data = pdData(head=head)
        fileName = f'{self._exchange()}_{symbol}_{suffix}'
        if seTime:
            data.readRange(fileName, seTime[0], seTime[1] if len(seTime) > 1 else None)
        else:
            data.readFile(fileName, True)
        return data

    @classmethod
    def _shape(cls, ofData: pdData, seTime: list | None, timeFrame: str, klinePd: pdData | None) -> pdData:
        """与K线合并, 并按需重采样"""
        if klinePd is not None and not klinePd.empty():
            ofData = cls._wrap(klinePd.pfMerge([klinePd, ofData], key='compared'))
        if (seTime or timeFrame != '5m') and not ofData.empty():
            ofData = cls._wrap(ofData.resample(timeFrame, seTime, offsetUtc=False))
        return ofData

    @staticmethod
    def _wrap(df: pd.DataFrame) -> pdData:
        return pdData(head=df.columns.tolist(), data=df, style='copy')

    # ── 内部: 热力公共 ──
    def _clearHeat(self) -> None:
        self._depthMatrix = pd.DataFrame()
        self._depthGrid: dict | None = None
        self._liqGrid: dict | None = None
        self._liqPools: dict[str, dict[float, float]] = {'long_liq': {}, 'short_liq': {}}

    @staticmethod
    def _barSeconds(df: pd.DataFrame) -> int:
        diffs = df['candle_begin_time'].diff().dt.total_seconds().dropna()
        return max(int(diffs.median()) if len(diffs) else 300, 1)

    @staticmethod
    def _stepOf(df: pd.DataFrame, tailStart: int, fallback: float) -> float:
        """热力网格档位: 窗口内收盘价中位数决定, 无有效收盘价时用 fallback"""
        closes = df['close'].iloc[tailStart:].dropna() if 'close' in df.columns else pd.Series(dtype=float)
        return priceStep(float(closes.median()) if not closes.empty else float(fallback))

    @staticmethod
    def _forwardFill(states: dict[int, tuple], start: int, interval: int) -> Iterator[tuple[int, tuple]]:
        """按时间桶补齐空档: 缺失桶沿用上一个有效状态, 产出 (桶起始秒, 状态)"""
        if not states:
            return
        current = None
        for index in range(min(states), max(states) + 1):
            current = states.get(index, current)
            yield start + index * interval, current

    # ── 内部: 盘口深度热力 ──
    @staticmethod
    def _book(raw) -> dict:
        return json.loads(raw) if isinstance(raw, str) and raw.startswith('{') else {}

    def _calcDepth(self, df: pd.DataFrame, tailStart: int, barSec: int, secs: list[int]) -> None:
        if 'ob_bids' not in df.columns or 'ob_asks' not in df.columns:
            return
        gridInterval, gridStart = self._gridInterval, self._gridStart
        interval = gridInterval or barSec
        obi, bidWall, askWall = (np.full(len(df), np.nan) for _ in range(3))
        snaps: list[tuple] = []             # (t, sec, bids, asks): 非网格=每根一本; 网格=每桶最后一本
        buckets: dict[int, tuple] = {}
        start = None
        window = df.iloc[tailStart:]
        for i, (t, bRaw, aRaw) in enumerate(zip(window['candle_begin_time'], window['ob_bids'], window['ob_asks'])):
            bids, asks = self._book(bRaw), self._book(aRaw)
            if not bids and not asks:
                continue
            pos, sec = tailStart + i, secs[i]
            bSum, aSum = sum(bids.values()), sum(asks.values())
            obi[pos] = (bSum - aSum) / (bSum + aSum) if bSum + aSum > 0 else 0.0
            if bids:
                bidWall[pos] = float(max(bids.items(), key=lambda x: x[1])[0])
            if asks:
                askWall[pos] = float(max(asks.items(), key=lambda x: x[1])[0])
            if sec < gridStart:
                continue
            if not gridInterval:
                snaps.append((t, sec, bids, asks))
                continue
            if start is None:
                start = gridStart or (sec // interval) * interval
            buckets[(sec - start) // interval] = (bids, asks)

        df['obi'], df['bid_wall_price'], df['ask_wall_price'] = obi, bidWall, askWall
        if gridInterval:
            snaps = [(pd.Timestamp(sec, unit='s'), sec, *book) for sec, book in self._forwardFill(buckets, start, interval)]
        cells = pd.DataFrame([(t, sec, float(p), side, float(v)) for t, sec, bids, asks in snaps
                              for side, book in (('bid', bids), ('ask', asks)) for p, v in book.items()],
                             columns=['candle_begin_time', 'sec', 'price', 'side', 'notional'])
        self._depthMatrix = cells.drop(columns='sec')
        if (self._window > 0 or gridInterval > 0) and not cells.empty:
            step = self._stepOf(df, tailStart, cells['price'].iloc[-1])
            self._depthGrid = self._depthGridOf(cells, step, interval)

    @staticmethod
    def _depthGridOf(cells: pd.DataFrame, step: float, interval: int) -> dict | None:
        priceMin = math.floor(cells['price'].min() / step) * step
        rows = int(round((math.ceil(cells['price'].max() / step) * step - priceMin) / step)) + 1
        row = np.clip(np.rint((cells['price'] - priceMin) / step), 0, rows - 1).astype(int)
        notional = (cells.assign(row=row).groupby(['sec', 'side', 'row'])['notional'].sum()
                    .unstack('side').reindex(columns=['bid', 'ask']))
        bid, ask = notional['bid'], notional['ask']
        # 同一(时间, 档位)买卖并存时只留较大的一侧(相等留买)
        sides = {'bid': bid.where(ask.isna() | (bid >= ask)), 'ask': ask.where(bid.isna() | (ask > bid))}
        grid: dict[str, list[list]] = {}
        for side, series in sides.items():
            kept = series.dropna()
            kept = kept[kept > 0].sort_values(ascending=False, kind='stable').groupby(level='sec').head(kDepthTopRows)
            scale = (float(np.quantile(kept, 0.95)) or float(kept.max())) if len(kept) else 1.0
            grid[side] = sorted([int(sec), int(r), round(float(v) / scale, 4)] for (sec, r), v in kept.items())
        times = [cell[0] for sideCells in grid.values() for cell in sideCells]
        if not times:
            return None
        return {'start': min(times), 'end': max(times) + interval, 'step': step, 'interval': interval,
                'priceMin': round(priceMin, 8), 'rows': rows, 'bid': grid['bid'], 'ask': grid['ask']}

    # ── 内部: 清算爆仓热力 ──
    @staticmethod
    def _spread(pool: dict[float, float], center: float, amount: float, step: float) -> None:
        """把一笔爆仓量按档位权重扩散到 center 两侧"""
        for k, weight in kLiqSpread:
            price = round(center + k * step, 8)
            if price > 0:
                pool[price] = pool.get(price, 0.0) + amount * weight

    def _calcLiq(self, df: pd.DataFrame, tailStart: int, barSec: int, secs: list[int]) -> None:
        if not {'high', 'low', 'close'}.issubset(df.columns):
            return
        gridInterval, gridStart = self._gridInterval, self._gridStart
        collect = self._window > 0 or gridInterval > 0
        sampling = collect and not gridInterval
        interval = gridInterval or barSec * kLiqSample
        step = self._stepOf(df, tailStart, df['close'].iloc[-1])
        oiVal = df['oi_val'] if 'oi_val' in df.columns else df['oi'] * df['close']
        imbalance = df['delta_imb'] if 'delta_imb' in df.columns else pd.Series(0.0, index=df.index)
        bars = pd.DataFrame({'high': df['high'], 'low': df['low'], 'close': df['close'],
                             'imb': imbalance.fillna(0.0), 'oi': oiVal.fillna(0.0),
                             'dOi': oiVal.diff().fillna(0.0)}).iloc[tailStart:]

        longPool: dict[float, float] = {}
        shortPool: dict[float, float] = {}
        magDown, magUp = np.full(len(df), np.nan), np.full(len(df), np.nan)
        snapshots: list[tuple] = []         # (sec, price, value)
        states: dict[int, tuple] = {}       # 网格模式: 时间桶 -> 桶内最后一根的 (多头池, 空头池)
        lastBucket = None
        for i, (h, l, c, imb, oiTotal, delta) in enumerate(zip(bars['high'], bars['low'], bars['close'],
                                                               bars['imb'], bars['oi'], bars['dOi'])):
            pos, sec = tailStart + i, secs[i]
            bucket = (sec - gridStart) // interval if gridInterval and sec >= gridStart else None
            if bucket is not None and bucket != lastBucket:     # 桶切换时的池子 = 上一桶最后一根的状态
                if lastBucket is not None:
                    states[lastBucket] = (dict(longPool), dict(shortPool))
                lastBucket = bucket

            if delta > 0:       # 持仓增加: 按杠杆分档推算新仓爆仓价
                tp = (h + l + c) / 3.0
                longShare = min(max(0.5 + 0.5 * imb, 0.2), 0.8)
                for lev, weight in kLeverages:
                    pLong = round(round(tp * (1.0 - 1.0 / lev + kMmr) / step) * step, 8)
                    pShort = round(round(tp * (1.0 + 1.0 / lev - kMmr) / step) * step, 8)
                    self._spread(longPool, pLong, delta * longShare * weight, step)
                    self._spread(shortPool, pShort, delta * (1.0 - longShare) * weight, step)
            elif delta < 0 and oiTotal > 0:     # 持仓减少: 现有池子等比例衰减
                decay = 1.0 + delta / (oiTotal - delta)
                longPool = {p: v * decay for p, v in longPool.items()}
                shortPool = {p: v * decay for p, v in shortPool.items()}
            longPool = {p: v for p, v in longPool.items() if p < l}     # 被本根扫过的爆仓价已被清算
            shortPool = {p: v for p, v in shortPool.items() if p > h}

            if sampling and pos % kLiqSample == 0 and sec >= gridStart:
                snapshots.extend((sec, p, v) for pool in (longPool, shortPool) for p, v in pool.items() if v > 0)
            magDown[pos] = max(longPool.items(), key=lambda x: x[1])[0] if longPool else np.nan
            magUp[pos] = max(shortPool.items(), key=lambda x: x[1])[0] if shortPool else np.nan

        df['liq_magnet_down'], df['liq_magnet_up'] = magDown, magUp
        self._liqPools = {'long_liq': longPool, 'short_liq': shortPool}
        if lastBucket is not None:
            states[lastBucket] = (dict(longPool), dict(shortPool))
            snapshots = [(sec, p, v) for sec, pools in self._forwardFill(states, gridStart, interval)
                         for pool in pools for p, v in pool.items() if v > 0]
        if collect and snapshots:
            self._liqGrid = self._liqGridOf(snapshots, step, interval)

    @staticmethod
    def _liqGridOf(snapshots: list[tuple], step: float, interval: int) -> dict:
        frame = pd.DataFrame(snapshots, columns=['sec', 'price', 'value'])
        priceMin = round(math.floor(frame['price'].min() / step) * step, 8)
        rows = int(round((math.ceil(frame['price'].max() / step) * step - priceMin) / step)) + 1
        frame['row'] = np.clip(np.rint((frame['price'] - priceMin) / step), 0, rows - 1).astype(int)
        totals = frame.groupby(['sec', 'row'], as_index=False)['value'].sum()
        # 逐列追踪峰值: 上一列的峰值只要仍 >= 本列最大值的 20% 就延续, 再补入互相间隔 > 2 档的新峰值
        cells: list[list] = []
        previous: set[int] = set()
        for sec, part in totals.groupby('sec'):
            col = dict(zip(part['row'].tolist(), part['value'].tolist()))
            colMax = max(col.values())
            peaks = [r for r in previous if col.get(r, 0.0) >= colMax * 0.2]
            for r in sorted(col, key=col.get, reverse=True):
                if len(peaks) >= kLiqPeakCount:
                    break
                if all(abs(r - peak) > 2 for peak in peaks):
                    peaks.append(r)
            previous = set(peaks)
            bandRows = sorted({r for peak in peaks for r in (peak - 1, peak, peak + 1) if r in col})
            cells.extend([int(sec), r, int(round(col[r]))] for r in bandRows)
        return {'start': int(totals['sec'].min()), 'end': int(totals['sec'].max()) + interval, 'step': step,
                'interval': interval, 'priceMin': priceMin, 'rows': rows,
                'max': round(float(totals['value'].max()), 2), 'cells': cells}