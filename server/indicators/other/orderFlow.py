import json
import math
import numpy as np
import pandas as pd
from server.indicators.baseIndicators import baseIndicators
from server.market import eMarketId, kHeatHead, kOfHead, priceStep
from server.utils import evtFire, evtReturn, kEvt_Market, pdData, log


class orderFlow(baseIndicators):
    """OrderFlow指标类: 计算CVD、OI多空四象限、盘口深度Heatmap及清算爆仓Heatmap"""

    def init(self):
        self._exName: str | None = None
        self._pd = pdData(head=kOfHead)
        self._depthMatrix: pd.DataFrame = pd.DataFrame()
        self._depthGrid: dict | None = None
        self._liqGrid: dict | None = None
        self._liqPools: dict[str, dict[float, float]] = {'long_liq': {}, 'short_liq': {}}
        self._params = {
            'cvdWin': 20,                       # 滚动CVD周期
            'absorbVolMult': 1.5,               # 吸收信号成交量放大倍数
            'absorbBodyRatio': 0.3,             # 吸收信号K线实体占比上限
            'leverages': (10, 25, 50, 100),     # 清算热力推算杠杆档位
            'levWeights': (0.15, 0.35, 0.35, 0.15),
            'mmr': 0.005,                       # 维持保证金率
            'depthWindow': 0,                   # 深度矩阵只算尾部N根, 0=全量(保持回测默认行为)
            'liqWindow': 0,                     # 清算池只算尾部N根, 0=全量(保持回测默认行为)
            'liqSample': 12,                    # 清算热力快照间隔(根K线), 5m×12=1小时
            'gridStart': 0,                     # 热力网格只采集该时间之后的快照(epoch秒), 0=不过滤
            'gridInterval': 0,                  # 热力网格采样间隔(秒), >0 时按该间隔采样
            'gridTopRows': 30,                  # 每列保留的清算档位数
            'depthTopRows': 30,                 # 每列/每侧保留的深度档位数
        }

    def delimit(self, exName: str = '', symbols: list[str] | None = None, **kWargs):
        if kWargs:
            self._params.update(kWargs)
        if exName and symbols:
            self._exName = exName
            evtFire(kEvt_Market, eMarketId['scOrderFlow'], {exName: symbols})

    async def getOrderFlow(self, symbol: str, seTime: list | None = None,timeFrame: str = '5m', klinePd: pdData | None = None, cover: bool = True) -> pdData:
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

    def historyOrderFlow(self, symbol: str, seTime: list | None = None,timeFrame: str = '5m', klinePd: pdData | None = None, cover: bool = False) -> pdData:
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
        fileName = f"{self._exName}_{symbol}_ht"
        heatData = pdData(head=kHeatHead)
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
        self._calcCvdMetrics(targetDf)
        self._calcOiMetrics(targetDf)
        # 行情页K线请求不需要重建整段热力网格, 由可见区网格请求单独计算
        if grids:
            self._calcDepthHeatmap(targetDf)
            self._calcLiqHeatmap(targetDf)
        resultPd = pdData(head=targetDf.columns.tolist(), data=targetDf, style='copy')
        self._pd = resultPd
        return resultPd

    def calculateTa(self, pdObj: pdData | pd.DataFrame) -> pd.DataFrame:
        return self.calculate(pdObj).raw()

    def getDepthHeatmapMatrix(self) -> pd.DataFrame:
        """获取展开后的盘口深度热力图矩阵: [candle_begin_time, price, side, notional]"""
        return self._depthMatrix

    def getLiqHeatmapDict(self) -> dict[str, dict[float, float]]:
        """获取当前未平仓多空清算热力分布池: {'long_liq': {price: usdt}, 'short_liq': {price: usdt}}"""
        return self._liqPools

    def depthGrid(self) -> dict | None:
        """深度热力网格: {start,end,step,priceMin,rows,bid,ask}, cell=[epoch秒,price行,强度0..1]"""
        return self._depthGrid

    def liqGrid(self) -> dict | None:
        """清算热力网格: {start,end,step,priceMin,rows,interval,max,cells}, cell=[epoch秒,price行,强度USDT]"""
        return self._liqGrid

    def _prepareInput(self, pdObj: pdData | pd.DataFrame | None) -> pd.DataFrame:
        if pdObj is None:
            return self._pd.raw().copy()
        incomingDf = pdObj.raw().copy() if isinstance(pdObj, pdData) else pdObj.copy()
        # if 'taker_buy_vol' not in incomingDf.columns and not self._pd.empty():
            # tempPd = pdData(head=incomingDf.columns.tolist(), data=incomingDf, style='copy')
            # return tempPd.pfMerge([tempPd, self._pd], key='compared')
        if 'taker_buy_vol' not in incomingDf.columns and not self._pd.empty() and len(incomingDf) >= 2:
            # 自动检测外部传入K线的时间周期(如1h/1d), 若大于5m则先对内部OrderFlow重采样再合并
            dtSec = (incomingDf['candle_begin_time'].iloc[-1] - incomingDf['candle_begin_time'].iloc[-2]).total_seconds()
            tfMap = {300: '5m', 900: '15m', 1800: '30m', 3600: '1h', 14400: '4h', 86400: '1D', 604800: '1W'}
            tf = tfMap.get(int(dtSec), '5m')
            ofSource = self._pd.resample(tf, offsetUtc=False) if tf != '5m' else self._pd.raw()
            tempPd = pdData(head=incomingDf.columns.tolist(), data=incomingDf, style='copy')
            return tempPd.pfMerge([tempPd, ofSource], key='compared')
        return incomingDf

    def _calcCvdMetrics(self, df: pd.DataFrame) -> None:
        if 'taker_buy_vol' not in df.columns or 'vol' not in df.columns:
            return
        win = self._params['cvdWin']
        vol = df['vol'].replace(0, np.nan)
        df['delta'] = 2.0 * df['taker_buy_vol'] - df['vol']
        if 'taker_buy_quote_vol' in df.columns and 'quote_vol' in df.columns:
            df['quote_delta'] = 2.0 * df['taker_buy_quote_vol'] - df['quote_vol']
        df['cvd'] = df['delta'].fillna(0.0).cumsum()
        df['cvd_roll'] = df['delta'].fillna(0.0).rolling(win, min_periods=1).sum()
        # delta 缺失说明该段没有 OrderFlow 数据(或缺 vol), 不要把填充的 0 当成真实 CVD 画到图上
        missing = df['delta'].isna()
        if missing.any():
            df.loc[missing, 'cvd'] = np.nan
            df.loc[missing, 'cvd_roll'] = np.nan
        df['delta_imb'] = (df['delta'] / vol).clip(-1.0, 1.0).fillna(0.0)

        if not {'open', 'high', 'low', 'close'}.issubset(df.columns):
            return
        rng = (df['high'] - df['low']).replace(0, np.nan)
        bodyRatio = ((df['close'] - df['open']).abs() / rng).fillna(1.0)
        volMa = df['vol'].rolling(win, min_periods=1).mean()
        isHighVolSmallBody = (df['vol'] > volMa * self._params['absorbVolMult']) & (bodyRatio <= self._params['absorbBodyRatio'])
        # 1: 底部被动买单吸收(大量主动卖单砸盘但跌不下去); -1: 顶部被动卖单吸收(大量主动买单追高但涨不上去)
        df['absorption'] = np.select(
            [isHighVolSmallBody & (df['delta_imb'] < -0.35), isHighVolSmallBody & (df['delta_imb'] > 0.35)],
            [1, -1], default=0
        )

    def _calcOiMetrics(self, df: pd.DataFrame) -> None:
        if 'oi' not in df.columns:
            return
        df['oi_chg'] = df['oi'].diff()
        df['oi_pct'] = df['oi'].pct_change(fill_method=None) * 100.0
        if 'close' not in df.columns:
            return
        priceChg = df['close'].diff()
        # 1: 多头建仓(价涨仓增), -1: 空头建仓(价跌仓增), 2: 空头回补(价涨仓减), -2: 多头平仓/强平(价跌仓减)
        df['oi_state'] = np.select(
            [(priceChg > 0) & (df['oi_chg'] > 0),
             (priceChg < 0) & (df['oi_chg'] > 0),
             (priceChg > 0) & (df['oi_chg'] < 0),
             (priceChg < 0) & (df['oi_chg'] < 0)],
            [1, -1, 2, -2], default=0
        )

    @staticmethod
    def _barSeconds(df: pd.DataFrame) -> int:
        diffs = df['candle_begin_time'].diff().dt.total_seconds().dropna()
        return max(int(diffs.median()) if len(diffs) else 300, 1)

    @classmethod
    def _sampleBars(cls, df: pd.DataFrame, gridInterval: int) -> int:
        """网格采样间隔(秒)换算成每多少根K线采样一次"""
        if gridInterval <= 0:
            return 1
        return max(1, int(round(gridInterval / cls._barSeconds(df))))

    @classmethod
    def _sampleInterval(cls, df: pd.DataFrame, sampleBars: int) -> int:
        return cls._barSeconds(df) * max(sampleBars, 1)

    def _calcDepthHeatmap(self, df: pd.DataFrame) -> None:
        if 'ob_bids' not in df.columns or 'ob_asks' not in df.columns:
            log(f"[depth] calc skipped: ob columns missing {list(df.columns)[:12]}")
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
            bSum = sum(bids.values())
            aSum = sum(asks.values())
            tot = bSum + aSum
            obiList.append((bSum - aSum) / tot if tot > 0 else 0.0)
            bidWalls.append(float(max(bids.items(), key=lambda x: x[1])[0]) if bids else np.nan)
            askWalls.append(float(max(asks.items(), key=lambda x: x[1])[0]) if asks else np.nan)
            t = row['candle_begin_time']
            tSec = int(pd.Timestamp(t).value // 10 ** 9)
            if gridStart and tSec < gridStart:
                continue
            if gridInterval > 0:
                # 网格路径: 先收集盘口, 循环结束后按时间桶聚合(支持5m历史+1m新增混合)
                books.append((tSec, bids, asks))
                continue
            if sampleBars > 1 and pos % sampleBars != 0:
                continue
            for pStr, val in bids.items():
                matrixRows.append((t, float(pStr), 'bid', float(val)))
            for pStr, val in asks.items():
                matrixRows.append((t, float(pStr), 'ask', float(val)))

        df['obi'] = obiList
        df['bid_wall_price'] = bidWalls
        df['ask_wall_price'] = askWalls
        if gridInterval > 0:
            matrixRows = self._depthBookBuckets(books, gridStart, interval)
        self._depthMatrix = pd.DataFrame(matrixRows, columns=['candle_begin_time', 'price', 'side', 'notional'])
        if (depthWindow > 0 or gridInterval > 0) and matrixRows:
            self._depthGrid = self._buildDepthGrid(matrixRows, df.iloc[tailStart:], interval)
        log(f"[depth] calc rows={len(df)} tailStart={tailStart} sampleBars={sampleBars} "
            f"nonEmpty={len(df) - df['obi'].isna().sum() if 'obi' in df.columns else 0} matrixRows={len(matrixRows)}")

    @staticmethod
    def _depthBookBuckets(books: list[tuple], gridStart: int, interval: int) -> list[tuple]:
        """盘口按时间桶聚合: 每桶取桶内最后一笔盘口, 空桶沿用上一桶, 保证热力带连续"""
        if not books or interval <= 0:
            return []
        start = gridStart if gridStart else (books[0][0] // interval) * interval
        buckets: dict[int, tuple[dict, dict]] = {}
        for tSec, bids, asks in books:
            buckets[(tSec - start) // interval] = (bids, asks)
        cells: list[tuple] = []
        book: tuple[dict, dict] | None = None
        for index in range(min(buckets), max(buckets) + 1):
            book = buckets.get(index, book)
            if book is None:
                continue
            t = pd.Timestamp(start + index * interval, unit='s')
            for pStr, val in book[0].items():
                cells.append((t, float(pStr), 'bid', float(val)))
            for pStr, val in book[1].items():
                cells.append((t, float(pStr), 'ask', float(val)))
        return cells

    @staticmethod
    def _buildDepthGrid(matrixRows: list[tuple], window: pd.DataFrame,
                        interval: int = 300, topRows: int = 30) -> dict | None:
        """固定步长聚合: 列=采样时间, 行=绝对价格档, 值=该档名义价值/p95; 每列每侧只留 topRows 档"""
        closes = window['close'].dropna() if 'close' in window.columns else pd.Series(dtype=float)
        priceSample = float(closes.median()) if not closes.empty else float(matrixRows[-1][1])
        step = priceStep(priceSample)
        prices = [float(item[1]) for item in matrixRows]
        priceMin = math.floor(min(prices) / step) * step
        priceMax = math.ceil(max(prices) / step) * step
        rows = int(round((priceMax - priceMin) / step)) + 1
        buckets: dict[tuple[int, str, int], float] = {}
        for t, price, side, notional in matrixRows:
            row = min(max(int(round((float(price) - priceMin) / step)), 0), rows - 1)
            key = (int(pd.Timestamp(t).value // 10 ** 9), side, row)
            buckets[key] = buckets.get(key, 0.0) + float(notional)
        # 盘口买卖在价差处可能落进同一个价格档; 只保留名义价值大的一侧, 避免绿红叠加成棕色
        for t, side, row in list(buckets):
            if side != 'bid':
                continue
            askKey = (t, 'ask', row)
            if askKey not in buckets:
                continue
            if buckets[(t, 'bid', row)] >= buckets[askKey]:
                buckets.pop(askKey)
            else:
                buckets.pop((t, 'bid', row))
        if not buckets:
            return None

        # 每列每侧只留最强 topRows 档, 控制长区间网格体积
        grouped: dict[tuple[int, str], list[tuple[int, float]]] = {}
        for (t, side, row), value in buckets.items():
            grouped.setdefault((t, side), []).append((row, value))
        kept: dict[tuple[int, str, int], float] = {}
        for (t, side), items in grouped.items():
            items.sort(key=lambda item: item[1], reverse=True)
            for row, value in items[:topRows]:
                kept[(t, side, row)] = value
        if not kept:
            return None

        def _sideCells(side: str) -> list[list]:
            values = [value for (_, cellSide, _), value in kept.items() if cellSide == side and value > 0]
            if not values:
                return []
            scale = float(np.quantile(values, 0.95))
            scale = scale if scale > 0 else max(values)
            return sorted(([t, row, round(value / scale, 4)]
                           for (t, cellSide, row), value in kept.items()
                           if cellSide == side and value > 0), key=lambda item: (item[0], item[1]))

        times = [key[0] for key in kept]
        start, end = min(times), max(times) + interval
        grid = {
            'start': start, 'end': end, 'step': step, 'interval': interval,
            'priceMin': round(priceMin, 8), 'rows': rows,
            'bid': _sideCells('bid'), 'ask': _sideCells('ask'),
        }
        log(f"[depth] grid step={step:g} rows={rows} time=[{pd.Timestamp(start, unit='s')}]..[{pd.Timestamp(end, unit='s')}] "
            f"cells={len(grid['bid']) + len(grid['ask'])} bid={len(grid['bid'])} ask={len(grid['ask'])} interval={interval}s")
        return grid

    def _calcLiqHeatmap(self, df: pd.DataFrame) -> None:
        if not {'high', 'low', 'close', 'oi'}.issubset(df.columns):
            return
        leverages = self._params['leverages']
        weights = self._params['levWeights']
        mmr = self._params['mmr']
        liqWindow = int(self._params['liqWindow'])
        gridInterval = int(self._params['gridInterval'])
        gridStart = int(self._params['gridStart'])
        topRows = max(int(self._params['gridTopRows']), 1)
        liqSample = max(int(self._params['liqSample']), 1)
        tailStart = max(len(df) - liqWindow, 0) if liqWindow > 0 else 0
        window = df.iloc[tailStart:]
        collect = liqWindow > 0 or gridInterval > 0
        sampleBars = 1 if gridInterval > 0 else liqSample
        interval = gridInterval if gridInterval > 0 else (self._sampleInterval(df, sampleBars) if collect else 3600)
        closes = window['close'].dropna() if 'close' in window.columns else pd.Series(dtype=float)
        priceSample = float(closes.median()) if not closes.empty else float(df['close'].iloc[-1])
        step = priceStep(priceSample)
        longLiqPool: dict[float, float] = {}
        shortLiqPool: dict[float, float] = {}
        magDownList, magUpList = [np.nan] * tailStart, [np.nan] * tailStart
        snapshots: list[tuple] = []
        bucketStates: dict[int, tuple[dict, dict]] = {}
        spread = ((-2, 0.12), (-1, 0.24), (0, 0.28), (1, 0.24), (2, 0.12))

        oiValSeries = df['oi_val'] if 'oi_val' in df.columns else df['oi'] * df['close']
        oiValChg = oiValSeries.diff().fillna(0.0)

        for pos, (_, row) in enumerate(window.iterrows(), start=tailStart):
            h, l, c = float(row['high']), float(row['low']), float(row['close'])
            oiTot = float(oiValSeries.iloc[pos]) if pd.notna(oiValSeries.iloc[pos]) else 0.0
            dOiVal = float(oiValChg.iloc[pos])

            # 1. 持仓增加时按杠杆分布推算新增多空强平密集桶; 持仓减少时按比例衰减
            if dOiVal > 0:
                tp = (h + l + c) / 3.0
                imb = float(row.get('delta_imb', 0.0)) if pd.notna(row.get('delta_imb')) else 0.0
                longShare = np.clip(0.5 + 0.5 * imb, 0.2, 0.8)
                for lev, w in zip(leverages, weights):
                    pLong = round(round(tp * (1.0 - 1.0 / lev + mmr) / step) * step, 8)
                    pShort = round(round(tp * (1.0 + 1.0 / lev - mmr) / step) * step, 8)
                    amountLong = dOiVal * longShare * w
                    amountShort = dOiVal * (1.0 - longShare) * w
                    for k, wk in spread:
                        longPrice = round(pLong + k * step, 8)
                        shortPrice = round(pShort + k * step, 8)
                        if longPrice > 0:
                            longLiqPool[longPrice] = longLiqPool.get(longPrice, 0.0) + amountLong * wk
                        if shortPrice > 0:
                            shortLiqPool[shortPrice] = shortLiqPool.get(shortPrice, 0.0) + amountShort * wk
            elif dOiVal < 0 and oiTot > 0:
                prior = oiTot - dOiVal
                decay = max(0.0, 1.0 + dOiVal / prior) if prior > 0 else 0.0
                longLiqPool = {p: v * decay for p, v in longLiqPool.items()}
                shortLiqPool = {p: v * decay for p, v in shortLiqPool.items()}

            # 2. 本根 high/low 触及的档位立即核销(含本根新增), 该 bar 起不再显示
            longLiqPool = {p: v for p, v in longLiqPool.items() if p < l}
            shortLiqPool = {p: v for p, v in shortLiqPool.items() if p > h}

            if collect:
                t = row['candle_begin_time']
                tSec = int(pd.Timestamp(t).value // 10 ** 9)
                if gridInterval > 0:
                    if tSec >= gridStart:
                        # 网格路径: 按时间桶记录池状态, 循环结束后前向填充发射(支持5m+1m混合)
                        bucketStates[(tSec - gridStart) // interval] = (dict(longLiqPool), dict(shortLiqPool))
                elif pos % sampleBars == 0 and (not gridStart or tSec >= gridStart):
                    for pool in (longLiqPool, shortLiqPool):
                        for price, value in pool.items():
                            if value > 0:
                                snapshots.append((t, float(price), float(value)))
            magDownList.append(max(longLiqPool.items(), key=lambda x: x[1])[0] if longLiqPool else np.nan)
            magUpList.append(max(shortLiqPool.items(), key=lambda x: x[1])[0] if shortLiqPool else np.nan)

        df['liq_magnet_down'] = magDownList
        df['liq_magnet_up'] = magUpList
        self._liqPools = {'long_liq': longLiqPool, 'short_liq': shortLiqPool}
        if gridInterval > 0:
            snapshots = self._liqBucketSnapshots(bucketStates, gridStart, interval)
        if collect and snapshots:
            self._liqGrid = self._buildLiqGrid(snapshots, step, interval, topRows)

    @staticmethod
    def _liqBucketSnapshots(states: dict[int, tuple[dict, dict]], gridStart: int, interval: int) -> list[tuple]:
        """清算池按时间桶快照: 每桶取桶末池状态, 空桶沿用上一桶, 保证热力带连续"""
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
                for price, value in pool.items():
                    if value > 0:
                        snapshots.append((t, float(price), float(value)))
        return snapshots

    @staticmethod
    def _buildLiqGrid(snapshots: list[tuple], step: float, interval: int,
                      topRows: int = 30) -> dict | None:
        """固定步长聚合清算池快照: 多空合并为单色标热力, 每列保留 topRows 档并沿用上一列行集保证连续"""
        prices = [float(item[1]) for item in snapshots]
        priceMin = round(math.floor(min(prices) / step) * step, 8)
        priceMax = math.ceil(max(prices) / step) * step
        rows = int(round((priceMax - priceMin) / step)) + 1
        buckets: dict[tuple[int, int], float] = {}
        for t, price, value in snapshots:
            row = min(max(int(round((float(price) - priceMin) / step)), 0), rows - 1)
            key = (int(pd.Timestamp(t).value // 10 ** 9), row)
            buckets[key] = buckets.get(key, 0.0) + float(value)
        if not buckets:
            return None
        scale = float(max(buckets.values()))

        columns: dict[int, dict[int, float]] = {}
        for (t, row), value in buckets.items():
            columns.setdefault(t, {})[row] = value
        cells: list[list] = []
        previous: set[int] = set()
        # 每列挑选峰值档(间距≥3档), 再向两侧各扩1档, 形成 3 档厚、互不重叠的细带;
        # 上一列仍强的峰值继续保留, 保证同价位跨列连续
        peakCount = max(topRows // 3, 6)
        for t in sorted(columns):
            column = columns[t]
            columnMax = max(column.values())
            peaks = [row for row in previous if column.get(row, 0.0) >= columnMax * 0.2]
            if len(peaks) < peakCount:
                for row, value in sorted(column.items(), key=lambda item: item[1], reverse=True):
                    if len(peaks) >= peakCount:
                        break
                    if any(abs(row - other) <= 2 for other in peaks):
                        continue
                    peaks.append(row)
            bandRows = sorted({r for row in peaks for r in (row - 1, row, row + 1) if r in column})
            # 只把峰值行带到下一列; 扩展行仅用于本次输出, 避免行集逐列膨胀成整片
            previous = set(peaks)
            for row in bandRows:
                cells.append([t, row, int(round(column[row]))])
        cells.sort(key=lambda item: (item[0], item[1]))
        times = [key[0] for key in buckets]
        start, end = min(times), max(times) + interval
        grid = {
            'start': start, 'end': end, 'step': step, 'interval': interval,
            'priceMin': priceMin, 'rows': rows, 'max': round(scale, 2), 'cells': cells,
        }
        log(f"[liq] grid step={step:g} rows={rows} time=[{pd.Timestamp(start, unit='s')}]..[{pd.Timestamp(end, unit='s')}] "
            f"cells={len(cells)} samples={len(columns)} interval={interval}s max={scale:.0f}")
        return grid
