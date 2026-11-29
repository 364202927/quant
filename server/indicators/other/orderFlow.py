import json
import math
import numpy as np
import pandas as pd
from server.indicators.baseIndicators import baseIndicators
from server.indicators.volume.cvd import cvd
from server.indicators.derivatives.openInterest import openInterest
from server.market import eMarketId, kHeatHead, kOfHead, priceStep
from server.utils import evtFire, evtReturn, kEvt_Market, pdData, log


class orderFlow(baseIndicators):
    """OrderFlow聚合与热力指标: 组合CVD/OI, 专注盘口深度Heatmap与清算爆仓Heatmap"""

    def init(self):
        self._exName: str | None = None
        self._pd = pdData(head=kOfHead)
        self._cvd = cvd()
        self._oi = openInterest()
        self._depthMatrix: pd.DataFrame = pd.DataFrame()
        self._depthGrid: dict | None = None
        self._liqGrid: dict | None = None
        self._liqPools: dict[str, dict[float, float]] = {'long_liq': {}, 'short_liq': {}}
        self._params = {
            'cvdWin': 20, 'absorbVolMult': 1.5, 'absorbBodyRatio': 0.3,
            'leverages': (10, 25, 50, 100), 'levWeights': (0.15, 0.35, 0.35, 0.15),
            'mmr': 0.005, 'depthWindow': 0, 'liqWindow': 0, 'liqSample': 12,
            'gridStart': 0, 'gridInterval': 0, 'gridTopRows': 30, 'depthTopRows': 30,
        }

    def delimit(self, exName: str = '', symbols: list[str] | None = None, **kWargs):
        if kWargs:
            self._params.update(kWargs)
            self._cvd.delimit(
                rollWin=self._params['cvdWin'],
                absorbVolMult=self._params['absorbVolMult'],
                absorbBodyRatio=self._params['absorbBodyRatio'],
            )
        if exName and symbols:
            self._exName = exName
            evtFire(kEvt_Market, eMarketId['scOrderFlow'], {exName: symbols})

    async def getOrderFlow(self, symbol: str, seTime: list | None = None,
                           timeFrame: str = '5m', klinePd: pdData | None = None, cover: bool = True) -> pdData:
        request = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcOrderFlow'], self._exName, symbol)
        if request is None:
            raise RuntimeError('OrderFlow缓存服务未启动')
        ofData: pdData = await request
        if klinePd is not None and not klinePd.empty():
            mergedDf = klinePd.pfMerge([klinePd, ofData], key='compared')
            ofData = pdData(head=mergedDf.columns.tolist(), data=mergedDf, style='copy')
        if seTime or timeFrame != '5m':
            sampledDf = ofData.resample(timeFrame, seTime, offsetUtc=False)
            ofData = pdData(head=sampledDf.columns.tolist(), data=sampledDf, style='copy')
        if cover:
            self._pd = ofData
        return ofData

    def historyOrderFlow(self, symbol: str, seTime: list | None = None,
                         timeFrame: str = '5m', klinePd: pdData | None = None, cover: bool = False) -> pdData:
        if not self._exName:
            raise ValueError("请先通过 delimit 设置交易所名称")
        fileName = f"{self._exName}_{symbol}_of"
        ofData = pdData(head=kOfHead)
        if seTime:
            ofData.readRange(fileName, seTime[0], seTime[1] if len(seTime) > 1 else None)
        else:
            ofData.readFile(fileName, True)
        if klinePd is not None and not klinePd.empty():
            mergedDf = klinePd.pfMerge([klinePd, ofData], key='compared')
            ofData = pdData(head=mergedDf.columns.tolist(), data=mergedDf, style='copy')
        if (seTime or timeFrame != '5m') and not ofData.empty():
            sampledDf = ofData.resample(timeFrame, seTime, offsetUtc=False)
            ofData = pdData(head=sampledDf.columns.tolist(), data=sampledDf, style='copy')
        if cover:
            self._pd = ofData
        return ofData

    async def getHeat(self, symbol: str) -> pdData:
        request = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcHeat'], self._exName, symbol)
        if request is None:
            raise RuntimeError('热力数据缓存服务未启动')
        return await request

    def historyHeat(self, symbol: str, seTime: list | None = None) -> pdData:
        if not self._exName:
            raise ValueError("请先通过 delimit 设置交易所名称")
        heatData = pdData(head=kHeatHead)
        fileName = f"{self._exName}_{symbol}_ht"
        if seTime:
            heatData.readRange(fileName, seTime[0], seTime[1] if len(seTime) > 1 else None)
        else:
            heatData.readFile(fileName, True)
        return heatData

    def calculate(self, pdObj: pdData | pd.DataFrame | None = None, grids: bool = True) -> pdData:
        targetDf = self._prepareInput(pdObj)
        self._depthGrid = None
        self._liqGrid = None
        if targetDf.empty:
            return pdData(data=targetDf, style='copy')
        if {'taker_buy_vol', 'vol'}.issubset(targetDf.columns):
            self._cvd.apply(targetDf, useTa=True)
        if 'oi' in targetDf.columns:
            self._oi.apply(targetDf)
        if grids:
            self._calcDepthHeatmap(targetDf)
            self._calcLiqHeatmap(targetDf)
        resultPd = pdData(head=targetDf.columns.tolist(), data=targetDf, style='copy')
        self._pd = resultPd
        return resultPd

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

    def _prepareInput(self, pdObj: pdData | pd.DataFrame | None) -> pd.DataFrame:
        if pdObj is None:
            return self._pd.raw().copy()
        incomingDf = pdObj.raw().copy() if isinstance(pdObj, pdData) else pdObj.copy()
        if 'taker_buy_vol' not in incomingDf.columns and not self._pd.empty() and len(incomingDf) >= 2:
            dtSec = (incomingDf['candle_begin_time'].iloc[-1] - incomingDf['candle_begin_time'].iloc[-2]).total_seconds()
            tfMap = {300: '5m', 900: '15m', 1800: '30m', 3600: '1h', 14400: '4h', 86400: '1D', 604800: '1W'}
            tf = tfMap.get(int(dtSec), '5m')
            ofSource = self._pd.resample(tf, offsetUtc=False) if tf != '5m' else self._pd.raw()
            tempPd = pdData(head=incomingDf.columns.tolist(), data=incomingDf, style='copy')
            return tempPd.pfMerge([tempPd, ofSource], key='compared')
        return incomingDf

    @staticmethod
    def _barSeconds(df: pd.DataFrame) -> int:
        diffs = df['candle_begin_time'].diff().dt.total_seconds().dropna()
        return max(int(diffs.median()) if len(diffs) else 300, 1)

    @classmethod
    def _sampleBars(cls, df: pd.DataFrame, gridInterval: int) -> int:
        return max(1, int(round(gridInterval / cls._barSeconds(df)))) if gridInterval > 0 else 1

    @classmethod
    def _sampleInterval(cls, df: pd.DataFrame, sampleBars: int) -> int:
        return cls._barSeconds(df) * max(sampleBars, 1)

    def _calcDepthHeatmap(self, df: pd.DataFrame) -> None:
        if 'ob_bids' not in df.columns or 'ob_asks' not in df.columns:
            return
        depthWindow = int(self._params['depthWindow'])
        gridInterval = int(self._params['gridInterval'])
        gridStart = int(self._params['gridStart'])
        tailStart = max(len(df) - depthWindow, 0) if depthWindow > 0 else 0
        sampleBars = self._sampleBars(df, gridInterval) if gridInterval <= 0 else 1
        interval = gridInterval if gridInterval > 0 else self._sampleInterval(df, sampleBars)
        obiList, bidWalls, askWalls = [np.nan] * tailStart, [np.nan] * tailStart, [np.nan] * tailStart
        matrixRows: list[tuple] = []
        books: list[tuple] = []

        for pos, (_, row) in enumerate(df.iloc[tailStart:].iterrows(), start=tailStart):
            bRaw, aRaw = row.get('ob_bids'), row.get('ob_asks')
            bids = json.loads(bRaw) if isinstance(bRaw, str) and bRaw.startswith('{') else {}
            asks = json.loads(aRaw) if isinstance(aRaw, str) and aRaw.startswith('{') else {}
            if not bids and not asks:
                obiList.append(np.nan)
                bidWalls.append(np.nan)
                askWalls.append(np.nan)
                continue
            bSum, aSum = sum(bids.values()), sum(asks.values())
            tot = bSum + aSum
            obiList.append((bSum - aSum) / tot if tot > 0 else 0.0)
            bidWalls.append(float(max(bids.items(), key=lambda x: x[1])[0]) if bids else np.nan)
            askWalls.append(float(max(asks.items(), key=lambda x: x[1])[0]) if asks else np.nan)
            t = row['candle_begin_time']
            tSec = int(pd.Timestamp(t).value // 10 ** 9)
            if gridStart and tSec < gridStart:
                continue
            if gridInterval > 0:
                books.append((tSec, bids, asks))
                continue
            if sampleBars > 1 and pos % sampleBars != 0:
                continue
            matrixRows.extend((t, float(p), 'bid', float(v)) for p, v in bids.items())
            matrixRows.extend((t, float(p), 'ask', float(v)) for p, v in asks.items())

        df['obi'], df['bid_wall_price'], df['ask_wall_price'] = obiList, bidWalls, askWalls
        if gridInterval > 0:
            matrixRows = self._depthBookBuckets(books, gridStart, interval)
        self._depthMatrix = pd.DataFrame(matrixRows, columns=['candle_begin_time', 'price', 'side', 'notional'])
        if (depthWindow > 0 or gridInterval > 0) and matrixRows:
            self._depthGrid = self._buildDepthGrid(
                matrixRows, df.iloc[tailStart:], interval, int(self._params['depthTopRows'])
            )

    @staticmethod
    def _depthBookBuckets(books: list[tuple], gridStart: int, interval: int) -> list[tuple]:
        if not books or interval <= 0:
            return []
        start = gridStart if gridStart else (books[0][0] // interval) * interval
        buckets = {(tSec - start) // interval: (bids, asks) for tSec, bids, asks in books}
        cells: list[tuple] = []
        book: tuple[dict, dict] | None = None
        for index in range(min(buckets), max(buckets) + 1):
            book = buckets.get(index, book)
            if book is None:
                continue
            t = pd.Timestamp(start + index * interval, unit='s')
            cells.extend((t, float(p), 'bid', float(v)) for p, v in book[0].items())
            cells.extend((t, float(p), 'ask', float(v)) for p, v in book[1].items())
        return cells

    @staticmethod
    def _buildDepthGrid(matrixRows: list[tuple], window: pd.DataFrame,
                        interval: int = 300, topRows: int = 30) -> dict | None:
        closes = window['close'].dropna() if 'close' in window.columns else pd.Series(dtype=float)
        step = priceStep(float(closes.median()) if not closes.empty else float(matrixRows[-1][1]))
        prices = [float(item[1]) for item in matrixRows]
        priceMin, priceMax = math.floor(min(prices) / step) * step, math.ceil(max(prices) / step) * step
        rows = int(round((priceMax - priceMin) / step)) + 1
        buckets: dict[tuple[int, str, int], float] = {}
        for t, price, side, notional in matrixRows:
            row = min(max(int(round((float(price) - priceMin) / step)), 0), rows - 1)
            key = (int(pd.Timestamp(t).value // 10 ** 9), side, row)
            buckets[key] = buckets.get(key, 0.0) + float(notional)

        for t, side, row in list(buckets):
            if side != 'bid' or (t, 'ask', row) not in buckets:
                continue
            dropKey = (t, 'ask', row) if buckets[(t, 'bid', row)] >= buckets[(t, 'ask', row)] else (t, 'bid', row)
            buckets.pop(dropKey)
        if not buckets:
            return None

        grouped: dict[tuple[int, str], list[tuple[int, float]]] = {}
        for (t, side, row), value in buckets.items():
            grouped.setdefault((t, side), []).append((row, value))
        kept: dict[tuple[int, str, int], float] = {}
        for (t, side), items in grouped.items():
            for row, value in sorted(items, key=lambda x: x[1], reverse=True)[:topRows]:
                kept[(t, side, row)] = value
        if not kept:
            return None

        def _sideCells(side: str) -> list[list]:
            vals = [v for (_, s, _), v in kept.items() if s == side and v > 0]
            if not vals:
                return []
            scale = float(np.quantile(vals, 0.95)) or max(vals)
            return sorted(([t, r, round(v / scale, 4)] for (t, s, r), v in kept.items() if s == side and v > 0),
                          key=lambda x: (x[0], x[1]))

        times = [key[0] for key in kept]
        return {
            'start': min(times), 'end': max(times) + interval, 'step': step, 'interval': interval,
            'priceMin': round(priceMin, 8), 'rows': rows,
            'bid': _sideCells('bid'), 'ask': _sideCells('ask'),
        }

    def _calcLiqHeatmap(self, df: pd.DataFrame) -> None:
        if not {'high', 'low', 'close', 'oi'}.issubset(df.columns):
            return
        leverages, weights, mmr = self._params['leverages'], self._params['levWeights'], self._params['mmr']
        liqWindow, gridInterval = int(self._params['liqWindow']), int(self._params['gridInterval'])
        gridStart, topRows = int(self._params['gridStart']), max(int(self._params['gridTopRows']), 1)
        liqSample = max(int(self._params['liqSample']), 1)
        tailStart = max(len(df) - liqWindow, 0) if liqWindow > 0 else 0
        window = df.iloc[tailStart:]
        collect = liqWindow > 0 or gridInterval > 0
        sampleBars = 1 if gridInterval > 0 else liqSample
        interval = gridInterval if gridInterval > 0 else (self._sampleInterval(df, sampleBars) if collect else 3600)
        closes = window['close'].dropna()
        step = priceStep(float(closes.median()) if not closes.empty else float(df['close'].iloc[-1]))

        longPool: dict[float, float] = {}
        shortPool: dict[float, float] = {}
        magDown, magUp = [np.nan] * tailStart, [np.nan] * tailStart
        snapshots: list[tuple] = []
        bucketStates: dict[int, tuple[dict, dict]] = {}
        spread = ((-2, 0.12), (-1, 0.24), (0, 0.28), (1, 0.24), (2, 0.12))
        oiValSeries = df['oi_val'] if 'oi_val' in df.columns else df['oi'] * df['close']
        oiValChg = oiValSeries.diff().fillna(0.0)

        for pos, (_, row) in enumerate(window.iterrows(), start=tailStart):
            h, l, c = float(row['high']), float(row['low']), float(row['close'])
            oiTot = float(oiValSeries.iloc[pos]) if pd.notna(oiValSeries.iloc[pos]) else 0.0
            dOiVal = float(oiValChg.iloc[pos])

            if dOiVal > 0:
                tp = (h + l + c) / 3.0
                imb = float(row.get('delta_imb', 0.0)) if pd.notna(row.get('delta_imb')) else 0.0
                longShare = np.clip(0.5 + 0.5 * imb, 0.2, 0.8)
                for lev, w in zip(leverages, weights):
                    pLong = round(round(tp * (1.0 - 1.0 / lev + mmr) / step) * step, 8)
                    pShort = round(round(tp * (1.0 + 1.0 / lev - mmr) / step) * step, 8)
                    amtL, amtS = dOiVal * longShare * w, dOiVal * (1.0 - longShare) * w
                    for k, wk in spread:
                        lp, sp = round(pLong + k * step, 8), round(pShort + k * step, 8)
                        if lp > 0:
                            longPool[lp] = longPool.get(lp, 0.0) + amtL * wk
                        if sp > 0:
                            shortPool[sp] = shortPool.get(sp, 0.0) + amtS * wk
            elif dOiVal < 0 and oiTot > 0:
                prior = oiTot - dOiVal
                decay = max(0.0, 1.0 + dOiVal / prior) if prior > 0 else 0.0
                longPool = {p: v * decay for p, v in longPool.items()}
                shortPool = {p: v * decay for p, v in shortPool.items()}

            longPool = {p: v for p, v in longPool.items() if p < l}
            shortPool = {p: v for p, v in shortPool.items() if p > h}

            if collect:
                t = row['candle_begin_time']
                tSec = int(pd.Timestamp(t).value // 10 ** 9)
                if gridInterval > 0 and tSec >= gridStart:
                    bucketStates[(tSec - gridStart) // interval] = (dict(longPool), dict(shortPool))
                elif gridInterval <= 0 and pos % sampleBars == 0 and (not gridStart or tSec >= gridStart):
                    for pool in (longPool, shortPool):
                        snapshots.extend((t, float(p), float(v)) for p, v in pool.items() if v > 0)

            magDown.append(max(longPool.items(), key=lambda x: x[1])[0] if longPool else np.nan)
            magUp.append(max(shortPool.items(), key=lambda x: x[1])[0] if shortPool else np.nan)

        df['liq_magnet_down'], df['liq_magnet_up'] = magDown, magUp
        self._liqPools = {'long_liq': longPool, 'short_liq': shortPool}
        if gridInterval > 0:
            snapshots = self._liqBucketSnapshots(bucketStates, gridStart, interval)
        if collect and snapshots:
            self._liqGrid = self._buildLiqGrid(snapshots, step, interval, topRows)

    @staticmethod
    def _liqBucketSnapshots(states: dict[int, tuple[dict, dict]], gridStart: int, interval: int) -> list[tuple]:
        if not states or interval <= 0:
            return []
        snapshots: list[tuple] = []
        current: tuple[dict, dict] | None = None
        for index in range(min(states), max(states) + 1):
            current = states.get(index, current)
            if current is None:
                continue
            t = pd.Timestamp(gridStart + index * interval, unit='s')
            for pool in current:
                snapshots.extend((t, float(p), float(v)) for p, v in pool.items() if v > 0)
        return snapshots

    @staticmethod
    def _buildLiqGrid(snapshots: list[tuple], step: float, interval: int, topRows: int = 30) -> dict | None:
        prices = [float(item[1]) for item in snapshots]
        priceMin = round(math.floor(min(prices) / step) * step, 8)
        rows = int(round((math.ceil(max(prices) / step) * step - priceMin) / step)) + 1
        buckets: dict[tuple[int, int], float] = {}
        for t, price, value in snapshots:
            row = min(max(int(round((float(price) - priceMin) / step)), 0), rows - 1)
            key = (int(pd.Timestamp(t).value // 10 ** 9), row)
            buckets[key] = buckets.get(key, 0.0) + float(value)
        if not buckets:
            return None

        columns: dict[int, dict[int, float]] = {}
        for (t, row), value in buckets.items():
            columns.setdefault(t, {})[row] = value
        cells: list[list] = []
        previous: set[int] = set()
        peakCount = max(topRows // 3, 6)

        for t in sorted(columns):
            col = columns[t]
            colMax = max(col.values())
            peaks = [r for r in previous if col.get(r, 0.0) >= colMax * 0.2]
            for r, _ in sorted(col.items(), key=lambda x: x[1], reverse=True):
                if len(peaks) >= peakCount:
                    break
                if not any(abs(r - other) <= 2 for other in peaks):
                    peaks.append(r)
            previous = set(peaks)
            bandRows = sorted({r for p in peaks for r in (p - 1, p, p + 1) if r in col})
            cells.extend([t, r, int(round(col[r]))] for r in bandRows)

        cells.sort(key=lambda x: (x[0], x[1]))
        times = [key[0] for key in buckets]
        return {
            'start': min(times), 'end': max(times) + interval, 'step': step, 'interval': interval,
            'priceMin': priceMin, 'rows': rows, 'max': round(float(max(buckets.values())), 2), 'cells': cells,
        }