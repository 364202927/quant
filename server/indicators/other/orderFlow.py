import json
import numpy as np
import pandas as pd
from server.indicators.baseIndicators import baseIndicators
from server.market import eMarketId, kOfHead
from server.utils import evtFire, evtReturn, kEvt_Market, pdData


class orderFlow(baseIndicators):
    """OrderFlow指标类: 计算CVD、OI多空四象限、盘口深度Heatmap及清算爆仓Heatmap"""

    def init(self):
        self._exName: str | None = None
        self._pd = pdData(head=kOfHead)
        self._depthMatrix: pd.DataFrame = pd.DataFrame()
        self._liqPools: dict[str, dict[float, float]] = {'long_liq': {}, 'short_liq': {}}
        self._params = {
            'cvdWin': 20,                       # 滚动CVD周期
            'absorbVolMult': 1.5,               # 吸收信号成交量放大倍数
            'absorbBodyRatio': 0.3,             # 吸收信号K线实体占比上限
            'leverages': (10, 25, 50, 100),     # 清算热力推算杠杆档位
            'levWeights': (0.15, 0.35, 0.35, 0.15),
            'mmr': 0.005,                       # 维持保证金率
            'bucketStepPct': 0.002,             # 清算价格分桶步长(0.2%)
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

    def calculate(self, pdObj: pdData | pd.DataFrame | None = None) -> pdData:
        targetDf = self._prepareInput(pdObj)
        if targetDf.empty:
            return pdData(data=targetDf, style='copy')
        self._calcCvdMetrics(targetDf)
        self._calcOiMetrics(targetDf)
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

    def _prepareInput(self, pdObj: pdData | pd.DataFrame | None) -> pd.DataFrame:
        if pdObj is None:
            return self._pd.raw().copy()
        incomingDf = pdObj.raw().copy() if isinstance(pdObj, pdData) else pdObj.copy()
        if 'taker_buy_vol' not in incomingDf.columns and not self._pd.empty():
            tempPd = pdData(head=incomingDf.columns.tolist(), data=incomingDf, style='copy')
            return tempPd.pfMerge([tempPd, self._pd], key='compared')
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

    def _calcDepthHeatmap(self, df: pd.DataFrame) -> None:
        if 'ob_bids' not in df.columns or 'ob_asks' not in df.columns:
            return
        obiList, bidWalls, askWalls, matrixRows = [], [], [], []
        for idx, row in df.iterrows():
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
            for pStr, val in bids.items():
                matrixRows.append((t, float(pStr), 'bid', val))
            for pStr, val in asks.items():
                matrixRows.append((t, float(pStr), 'ask', val))

        df['obi'] = obiList
        df['bid_wall_price'] = bidWalls
        df['ask_wall_price'] = askWalls
        self._depthMatrix = pd.DataFrame(matrixRows, columns=['candle_begin_time', 'price', 'side', 'notional'])

    def _calcLiqHeatmap(self, df: pd.DataFrame) -> None:
        if not {'high', 'low', 'close', 'oi'}.issubset(df.columns):
            return
        leverages = self._params['leverages']
        weights = self._params['levWeights']
        mmr = self._params['mmr']
        stepPct = self._params['bucketStepPct']
        longLiqPool: dict[float, float] = {}
        shortLiqPool: dict[float, float] = {}
        magDownList, magUpList = [], []

        oiValSeries = df['oi_val'] if 'oi_val' in df.columns else df['oi'] * df['close']
        oiValChg = oiValSeries.diff().fillna(0.0)

        for idx, row in df.iterrows():
            h, l, c = float(row['high']), float(row['low']), float(row['close'])
            oiTot = float(oiValSeries.iloc[idx]) if pd.notna(oiValSeries.iloc[idx]) else 0.0
            dOiVal = float(oiValChg.iloc[idx])
            step = max(c * stepPct, 1e-4)

            # 1. 价格触及核销已被打爆的强平池
            longLiqPool = {p: v for p, v in longLiqPool.items() if p < l}
            shortLiqPool = {p: v for p, v in shortLiqPool.items() if p > h}

            # 2. 持仓增加时按杠杆分布推算新增多空强平密集桶; 持仓减少时按比例衰减
            if dOiVal > 0:
                tp = (h + l + c) / 3.0
                imb = float(row.get('delta_imb', 0.0)) if pd.notna(row.get('delta_imb')) else 0.0
                longShare = np.clip(0.5 + 0.5 * imb, 0.2, 0.8)
                for lev, w in zip(leverages, weights):
                    pLong = round(round(tp * (1.0 - 1.0 / lev + mmr) / step) * step, 4)
                    pShort = round(round(tp * (1.0 + 1.0 / lev - mmr) / step) * step, 4)
                    longLiqPool[pLong] = longLiqPool.get(pLong, 0.0) + dOiVal * longShare * w
                    shortLiqPool[pShort] = shortLiqPool.get(pShort, 0.0) + dOiVal * (1.0 - longShare) * w
            elif dOiVal < 0 and oiTot > 0:
                decay = max(0.0, 1.0 + dOiVal / (oiTot - dOiVal))
                longLiqPool = {p: v * decay for p, v in longLiqPool.items()}
                shortLiqPool = {p: v * decay for p, v in shortLiqPool.items()}

            magDownList.append(max(longLiqPool.items(), key=lambda x: x[1])[0] if longLiqPool else np.nan)
            magUpList.append(max(shortLiqPool.items(), key=lambda x: x[1])[0] if shortLiqPool else np.nan)

        df['liq_magnet_down'] = magDownList
        df['liq_magnet_up'] = magUpList
        self._liqPools = {'long_liq': longLiqPool, 'short_liq': shortLiqPool}