import asyncio
import json
import math
from typing import Any, Coroutine
import ccxt
import numpy as np
import pandas as pd
from server.market import (
    eMarketId, kFullKlineHead, kHeatHead, kKlineHead, kOfHead, kSpot, priceStep
)
from server.market.baseExchange import baseExchange
from server.utils import (
    diff_Pdtime, evtConnect, evtFire, evtFireAsync, evtReturn,
    kEvt_GetTime, kEvt_Market, kEvt_Time, pdData, switchFn,
    timeFrame2Float, warn, log, err, threadCall, spawnTask
)

kFileType = '.parquet'
kOfSuffix = '_of'
kHeatSuffix = '_ht'
kCheckOrderTime = '5s'
kKlineTimeframe = '5m'
kSaveTimeframe = '1h'
kHeatTimeframe = '1m'
kDepthLevels = 1000
kDepthStepRatio = 5
kColdStartOfBars = 1500


def _compressDepth(depthRaw: dict | None) -> tuple[str, str]:
    """将原始盘口按固定绝对价格桶聚合成紧凑JSON"""
    if not depthRaw or not depthRaw.get('bids') or not depthRaw.get('asks'):
        return '{}', '{}'
    midPrice = (float(depthRaw['bids'][0][0]) + float(depthRaw['asks'][0][0])) * 0.5
    step = priceStep(midPrice) / kDepthStepRatio
    decimals = max(0, -int(math.floor(math.log10(step))) + 1)

    def _bucketize(levels: list) -> str:
        buckets: dict[str, float] = {}
        for priceStr, qtyStr in levels:
            p, q = float(priceStr), float(qtyStr)
            key = f"{round(round(p / step) * step, decimals):g}"
            buckets[key] = round(buckets.get(key, 0.0) + p * q, 2)
        return json.dumps(buckets, separators=(',', ':'))

    return _bucketize(depthRaw['bids']), _bucketize(depthRaw['asks'])


async def persistMarketData(buffer: dict, historyCache: dict) -> None:
    """独立统一落盘入口: 整理5m K线/OrderFlow/1m热力/长周期历史快照并并行落盘"""
    snapshots: list[tuple[pdData, str]] = []
    for canonical, symbols in buffer.items():
        for symbol, slot in symbols.items():
            baseName = f"{canonical}_{symbol}"
            if slot['ready'].is_set() and slot['kLine'] is not None:
                snapshots.append((pdData(head=kKlineHead, data=slot['kLine'].raw(), style='copy'),
                                  f"{baseName}{kFileType}"))
            if not slot['enableOf']:
                continue
            if slot['ofReady'].is_set() and slot['orderFlow'] is not None:
                snapshots.append((pdData(head=kOfHead, data=slot['orderFlow'].raw(), style='copy'),
                                  f"{baseName}{kOfSuffix}{kFileType}"))
            if slot['heatReady'].is_set() and not slot['heat'].empty():
                snapshots.append((pdData(head=kHeatHead, data=slot['heat'].raw(), style='copy'),
                                  f"{baseName}{kHeatSuffix}{kFileType}"))

    for (canonical, symbol, timeframe), histPd in historyCache.items():
        if histPd is not None and not histPd.empty():
            snapshots.append((pdData(head=kFullKlineHead, data=histPd.raw(), style='copy'),
                              f"{canonical}_{symbol}_{timeframe}{kFileType}"))

    if not snapshots:
        return
    await asyncio.gather(*(
        asyncio.to_thread(snapshot.save2File, fileName)
        for snapshot, fileName in snapshots
    ))


class storageSubscribe:
    """原始行情数据订阅、定时采集、内存缓存与统一持久化"""

    def __init__(self) -> None:
        self._exchanges: dict[str, baseExchange] = {}
        self._buffer: dict[str, dict[str, dict[str, Any]]] = {}
        self._history: dict[tuple[str, str, str], pdData] = {}
        self._latest: dict[tuple[str, str], pd.DataFrame] = {}
        self._watchSymbols: dict[tuple[str, str], set[str]] = {}
        self._watchOfSymbols: dict[str, set[str]] = {}
        self._watchTasks: dict[tuple[str, str], asyncio.Task] = {}
        self._liqTasks: dict[str, asyncio.Task] = {}
        self._heatTask: asyncio.Task | None = None
        self._refreshTasks: dict[tuple[str, str], asyncio.Task] = {}
        self._saveTask: asyncio.Task | None = None
        evtConnect(kEvt_Market, self)
        evtConnect(kEvt_GetTime, self)
        evtFire(kEvt_Time, 'subscribe', [kKlineTimeframe, kSaveTimeframe, kHeatTimeframe])

    def setMarket(self, markets: dict[str, baseExchange]) -> None:
        self._exchanges = {}
        for exName, exchange in markets.items():
            self._exchanges[exName] = exchange
            self._exchanges[exchange.get('id')] = exchange

    def evtProcess(self, key: object, *args: Any) -> Any:
        id = args[0]
        if key == kEvt_GetTime:
            return self._handleTimeEvt(id, args)
        if key != kEvt_Market:
            return None

        return switchFn({
            eMarketId['scKline']:        lambda: self._subscribe(args[1], enableOf=False),
            eMarketId['scOrderFlow']:    lambda: self._subscribe(args[1], enableOf=True),
            eMarketId['gcKline']:        lambda: self._waitData(args[1], args[2], isOf=False),
            eMarketId['gcOrderFlow']:    lambda: self._waitData(args[1], args[2], isOf=True),
            eMarketId['gcFunding']:      lambda: self._fundingData(args[1], args[2], args[3]),
            eMarketId['gcHeat']:         lambda: self._waitHeatData(args[1], args[2]),
            eMarketId['gcHeatInfo']:     lambda: self._heatInfo(args[1], args[2]),
            eMarketId['gcRawKline']:     lambda: self._rawKlineData(
                args[1], args[2], args[3], args[4] if len(args) > 4 else [], args[5] if len(args) > 5 else 0
            ),
            eMarketId['gcHistory']:      lambda: self._historyData(
                args[1], args[2], args[3], args[4] if len(args) > 4 else 0
            ),
            eMarketId['gcLatestPrice']:  lambda: self._latestPrice(args[1], args[2]),
            eMarketId['gcPremiumIndex']: lambda: self._premiumIndexData(args[1], args[2]),
        }, key=id)

    def _handleTimeEvt(self, id: Any, args: tuple) -> Any:
        if id == 'subscribe':
            if len(args) < 2 or args[1] != kCheckOrderTime:
                return False
            orders = evtReturn(kEvt_Market, 'storageOrders', eMarketId['gOpenOrders']) or []
            if orders:
                log(f"[subscribe] 触发订单追踪: {len(orders)}笔挂单")
                evtFireAsync(kEvt_Market, eMarketId['checkOrders'])
            else:
                log('[subscribe] 订单追踪结束: 当前无挂单')
            return not orders
        if id == kCheckOrderTime:
            evtFireAsync(kEvt_Market, eMarketId['checkOrders'])
        elif id == kKlineTimeframe:
            self._startTask(self._updateAll(), '5分钟数据更新')
        elif id == kSaveTimeframe:
            self._scheduleSave()
        elif id == kHeatTimeframe and (self._heatTask is None or self._heatTask.done()):
            self._heatTask = self._startTask(self._updateHeatAll(), '1分钟热力更新')
        return None

    def _startTask(self, coroutine: Coroutine[Any, Any, Any], label: str) -> asyncio.Task:
        return spawnTask(coroutine, name=f"subscribe:{label}")

    def _canonicalExchange(self, exName: str) -> tuple[str, baseExchange]:
        exchange = self._exchanges.get(exName)
        if exchange is None:
            raise ValueError(f"订阅交易所不存在: {exName}")
        return exchange.get('id'), exchange

    def _subscribe(self, subscribeData: dict[str, list[str]], enableOf: bool = False) -> None:
        subscriptions: list[tuple[str, baseExchange, str, str]] = []
        for exName, symbols in subscribeData.items():
            canonical, exchange = self._canonicalExchange(exName)
            for symbol in dict.fromkeys(symbols):
                category, symbolInfo = exchange.coinInfo(symbol)
                if symbolInfo is None:
                    raise ValueError(f"订阅交易对不存在: {canonical}/{symbol}")
                subscriptions.append((canonical, exchange, category, symbol))

        changedGroups: set[tuple[str, str]] = set()
        changedLiqEx: set[str] = set()
        for canonical, exchange, category, symbol in subscriptions:
            slot = self._buffer.setdefault(canonical, {}).setdefault(symbol, {
                'kLine': None, 'orderFlow': None, 'heat': None, 'enableOf': False,
                'liqBuffer': {'long': 0.0, 'short': 0.0},
                'ready': asyncio.Event(), 'ofReady': asyncio.Event(),
                'heatReady': asyncio.Event(), 'heatEnd': None,
            })
            if enableOf and not slot['enableOf']:
                slot['enableOf'] = True
                if category != kSpot and symbol not in self._watchOfSymbols.setdefault(canonical, set()):
                    self._watchOfSymbols[canonical].add(symbol)
                    changedLiqEx.add(canonical)

            group = (canonical, category)
            if symbol not in self._watchSymbols.setdefault(group, set()):
                self._watchSymbols[group].add(symbol)
                changedGroups.add(group)

            if not slot['ready'].is_set() or (enableOf and not slot['ofReady'].is_set()):
                self._scheduleRefresh(canonical, exchange, symbol, initial=True)

        for group in changedGroups:
            self._restartWatcher(group)
        for canonical in changedLiqEx:
            self._restartLiqWatcher(canonical)

    def _restartWatcher(self, group: tuple[str, str]) -> None:
        current = self._watchTasks.get(group)
        if current is not None and not current.done():
            current.cancel()
        canonical, category = group
        self._watchTasks[group] = self._startTask(
            self._watchLoop(canonical, self._exchanges[canonical], category, sorted(self._watchSymbols[group])),
            f"K线WS监听 {canonical}/{category}"
        )

    def _restartLiqWatcher(self, canonical: str) -> None:
        current = self._liqTasks.get(canonical)
        if current is not None and not current.done():
            current.cancel()
        symbols = sorted(self._watchOfSymbols.get(canonical, set()))
        if symbols:
            self._liqTasks[canonical] = self._startTask(
                self._watchLiqLoop(canonical, self._exchanges[canonical], symbols),
                f"强平WS监听 {canonical}"
            )

    async def _watchLoop(self, canonical: str, exchange: baseExchange, category: str, symbols: list[str]) -> None:
        delay = 5.0
        while True:
            try:
                updates = await exchange.watchKlines(category, symbols, kKlineTimeframe)
                delay = 5.0
                for symbol, candle in updates.items():
                    formatted = pdData(head=kKlineHead)
                    formatted.format([candle[:6]], style='candle')
                    self._latest[(canonical, symbol)] = formatted.raw()
                if not updates:
                    await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                raise
            except ccxt.BaseError as exception:
                warn(f"[subscribe] K线WS网络异常 {canonical}/{category}: {exception}, {delay:.0f}s后重试")
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 60.0)

    async def _watchLiqLoop(self, canonical: str, exchange: baseExchange, symbols: list[str]) -> None:
        delay = 5.0
        while True:
            try:
                liqs = await exchange.watchLiquidations(symbols)
                delay = 5.0
                for item in liqs:
                    slot = self._buffer.get(canonical, {}).get(item['symbol'])
                    if slot is not None:
                        slot['liqBuffer']['long'] += item['liq_long']
                        slot['liqBuffer']['short'] += item['liq_short']
            except asyncio.CancelledError:
                raise
            except ccxt.BaseError as exception:
                warn(f"[subscribe] 强平WS网络异常 {canonical}: {exception}, {delay:.0f}s后重试")
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 60.0)

    def _scheduleRefresh(self, canonical: str, exchange: baseExchange, symbol: str, initial: bool) -> None:
        key = (canonical, symbol)
        current = self._refreshTasks.get(key)
        if current is not None and not current.done():
            return
        op = self._initialize(canonical, exchange, symbol) if initial else self._fallback(canonical, exchange, symbol)
        task = self._startTask(op, f"数据REST更新 {canonical}/{symbol}")
        self._refreshTasks[key] = task
        task.add_done_callback(lambda t: self._refreshTasks.pop(key, None) if self._refreshTasks.get(key) is t else None)

    @staticmethod
    async def _safeApi(exchange: baseExchange, fn, *args) -> Any:
        try:
            return await threadCall(exchange, fn, *args)
        except ccxt.BaseError as exception:
            warn(f"[subscribe] 交易所API异常 {exchange.get('id')}.{fn.__name__}: {exception}")
            return None

    async def _fetchKline(self, exchange: baseExchange, symbol: str, seTime: list,
                          limit: int, timeframe: str = kKlineTimeframe) -> pd.DataFrame | None:
        frame = await self._safeApi(exchange, exchange.getKline, symbol, seTime, timeframe, limit)
        return None if frame is None or frame.empty else frame

    @staticmethod
    def _applyOi(ofCache: pdData, oiFrame: pd.DataFrame | None) -> None:
        if oiFrame is None or oiFrame.empty:
            return
        frame = ofCache.raw()
        for col in ("oi", "oi_val"):
            if col not in oiFrame.columns:
                continue
            if col not in frame.columns:
                frame[col] = np.nan
            matched = frame['candle_begin_time'].map(dict(zip(oiFrame['candle_begin_time'], oiFrame[col])))
            mask = matched.notna()
            if mask.any():
                frame.loc[mask, col] = matched[mask]

    @staticmethod
    def _applyFunding(pdObj: pdData, funding: pd.DataFrame | None, start=None) -> None:
        if funding is None or funding.empty:
            return
        frame = pdObj.raw()
        if 'funding_bps' not in frame.columns:
            frame['funding_bps'] = np.nan
        rateMap = dict(zip(funding['candle_begin_time'], funding['funding_bps']))
        if start is None:
            matched = frame['candle_begin_time'].map(rateMap)
            mask = matched.notna()
            if mask.any():
                frame.loc[mask, 'funding_bps'] = matched[mask]
            return
        mask = frame['candle_begin_time'] >= start
        if mask.any():
            frame.loc[mask, 'funding_bps'] = frame.loc[mask, 'candle_begin_time'].map(rateMap)

    async def _initialize(self, canonical: str, exchange: baseExchange, symbol: str) -> None:
        slot = self._buffer[canonical][symbol]
        baseFile = f"{canonical}_{symbol}"
        cache: pdData | None = slot.get('kLine')
        if cache is None:
            cache = await asyncio.to_thread(pdData, head=kKlineHead, read=baseFile)
            slot['kLine'] = cache

        needInc = not cache.empty()
        seTime = [cache.raw(-1, 'candle_begin_time'), 'now'] if needInc else []
        frame = None
        if not needInc or diff_Pdtime(seTime[0]) >= timeFrame2Float(kKlineTimeframe):
            frame = await self._fetchKline(exchange, symbol, seTime, 0)
        baseFirst = cache.raw()['candle_begin_time'].iloc[0] if not cache.empty() else (
            frame['candle_begin_time'].iloc[0] if frame is not None else None)
        funding = await self._safeApi(exchange, exchange.fundingHistory, symbol, [baseFirst, 'now']) if baseFirst else None

        if frame is not None:
            klineFrame = frame[list(kKlineHead)]
            if funding is not None and not funding.empty:
                klineFrame = pd.merge(klineFrame, funding, on='candle_begin_time', how='left')
            cache.pfConcat(klineFrame)
        elif cache.empty():
            err(f"[subscribe] K线初始化无数据, 等待重试: {canonical}/{symbol}")
            return
        self._applyFunding(cache, funding, baseFirst)
        slot['ready'].set()
        bigCatchUp = frame is not None and len(frame) > 1000

        if not slot['enableOf']:
            if bigCatchUp:
                self._scheduleSave()
            return

        ofCache: pdData | None = slot.get('orderFlow')
        if ofCache is None:
            ofCache = await asyncio.to_thread(pdData, head=kOfHead, read=baseFile + kOfSuffix)
            slot['orderFlow'] = ofCache

        if ofCache.empty():
            coldStart = pd.Timestamp.now(tz='UTC').tz_localize(None) - pd.Timedelta(
                seconds=kColdStartOfBars * timeFrame2Float(kKlineTimeframe))
            frame = await self._fetchKline(exchange, symbol, [coldStart, 'now'], 0)
        else:
            ofSeTime = [ofCache.raw(-1, 'candle_begin_time'), 'now']
            if (frame is None or ofSeTime != seTime) and diff_Pdtime(ofSeTime[0]) >= timeFrame2Float(kKlineTimeframe):
                frame = await self._fetchKline(exchange, symbol, ofSeTime, 0)

        ofDf = None
        if frame is not None and not frame.empty:
            ofCols = [c for c in ("candle_begin_time", "quote_vol", "taker_buy_vol", "taker_buy_quote_vol") if c in frame.columns]
            ofDf = frame[ofCols].copy()

        baseFirst = ofCache.raw()['candle_begin_time'].iloc[0] if not ofCache.empty() else (
            ofDf['candle_begin_time'].iloc[0] if ofDf is not None else None)
        if baseFirst is not None:
            oiFrame = await self._safeApi(exchange, exchange.getOiHist, symbol, [baseFirst, 'now'], kKlineTimeframe, 0)
            depthRaw = await self._safeApi(exchange, exchange.depth, symbol, kDepthLevels)
            bidsJson, asksJson = _compressDepth(depthRaw)
            if ofDf is not None and oiFrame is not None and not oiFrame.empty:
                ofDf = pd.merge(ofDf, oiFrame, on='candle_begin_time', how='left')
            target = ofDf if ofDf is not None else (ofCache.raw() if not ofCache.empty() else None)
            if target is not None and (bidsJson != '{}' or asksJson != '{}'):
                for col, value in (('ob_bids', bidsJson), ('ob_asks', asksJson)):
                    if col not in target.columns:
                        target[col] = np.nan
                    target.loc[target.index[-1], col] = value
            if ofDf is not None:
                ofCache.pfConcat(ofDf)
            self._applyOi(ofCache, oiFrame)
        slot['ofReady'].set()
        if bigCatchUp:
            self._scheduleSave()

    async def _fallback(self, canonical: str, exchange: baseExchange, symbol: str) -> None:
        slot = self._buffer[canonical][symbol]
        frame = await self._fetchKline(exchange, symbol, [], 2)
        if frame is None:
            return
        closedFrame = frame.iloc[:-1] if len(frame) > 1 else frame
        if closedFrame.empty:
            return
        lastRow = closedFrame.iloc[-1]
        beginTime = lastRow['candle_begin_time']
        funding = await self._safeApi(exchange, exchange.fundingHistory, symbol,
                                      [beginTime - pd.Timedelta(hours=8), 'now'])
        klineFrame = closedFrame[list(kKlineHead)]
        if funding is not None and not funding.empty:
            klineFrame = pd.merge(klineFrame, funding, on='candle_begin_time', how='left')
        slot['kLine'].pfConcat(klineFrame)
        self._applyFunding(slot['kLine'], funding, beginTime - pd.Timedelta(hours=8))

        if not slot['enableOf']:
            return
        oiVal, oiUsdt = np.nan, np.nan
        oiFrame = await self._safeApi(exchange, exchange.getOiHist, symbol, [], kKlineTimeframe, 2)
        if oiFrame is not None and not oiFrame.empty:
            matched = oiFrame[oiFrame['candle_begin_time'] == beginTime]
            targetOi = matched.iloc[-1] if not matched.empty else oiFrame.iloc[-1]
            oiVal, oiUsdt = float(targetOi['oi']), float(targetOi['oi_val'])

        bidsJson, asksJson = _compressDepth(await self._safeApi(exchange, exchange.depth, symbol, kDepthLevels))
        liqLong, liqShort = slot['liqBuffer']['long'], slot['liqBuffer']['short']
        slot['liqBuffer'] = {'long': 0.0, 'short': 0.0}
        slot['orderFlow'].dataConcat({
            'candle_begin_time': beginTime,
            'quote_vol': float(lastRow.get('quote_vol', np.nan)),
            'taker_buy_vol': float(lastRow.get('taker_buy_vol', np.nan)),
            'taker_buy_quote_vol': float(lastRow.get('taker_buy_quote_vol', np.nan)),
            'oi': oiVal, 'oi_val': oiUsdt,
            'liq_long_vol': liqLong, 'liq_short_vol': liqShort,
            'ob_bids': bidsJson, 'ob_asks': asksJson,
        })

    async def _updateExchange(self, canonical: str, symbols: dict[str, dict[str, Any]]) -> None:
        exchange = self._exchanges.get(canonical)
        if exchange is None:
            return
        for symbol, slot in list(symbols.items()):
            if not slot['ready'].is_set() or (slot['enableOf'] and not slot['ofReady'].is_set()):
                self._scheduleRefresh(canonical, exchange, symbol, initial=True)
                continue
            if diff_Pdtime(slot['kLine'].raw(-1, 'candle_begin_time')) >= 3 * timeFrame2Float(kKlineTimeframe):
                self._scheduleRefresh(canonical, exchange, symbol, initial=True)
                continue
            latest = self._latest.pop((canonical, symbol), None)
            if not slot['enableOf'] and latest is not None and slot['kLine'] is not None:
                slot['kLine'].pfConcat(latest)
                continue
            await self._fallback(canonical, exchange, symbol)

    async def _updateAll(self) -> None:
        await asyncio.gather(*(self._updateExchange(c, s) for c, s in list(self._buffer.items())))

    async def _updateHeatAll(self) -> None:
        await asyncio.gather(*(self._updateHeatExchange(c, s) for c, s in list(self._buffer.items())))

    async def _updateHeatExchange(self, canonical: str, symbols: dict[str, dict[str, Any]]) -> None:
        exchange = self._exchanges.get(canonical)
        if exchange is None:
            return
        for symbol, slot in list(symbols.items()):
            if slot['enableOf']:
                await self._updateHeatSymbol(canonical, exchange, symbol, slot)

    async def _updateHeatSymbol(self, canonical: str, exchange: baseExchange, symbol: str, slot: dict[str, Any]) -> None:
        heat: pdData | None = slot.get('heat')
        if heat is None:
            heat = await asyncio.to_thread(pdData, head=kHeatHead, read=f"{canonical}_{symbol}{kHeatSuffix}")
            slot['heat'] = heat
        lastTime = heat.raw(-1, 'candle_begin_time') if not heat.empty() else None
        frame = await self._fetchKline(exchange, symbol, [], 3, timeframe=kHeatTimeframe)
        if frame is None:
            return
        closed = frame.iloc[:-1] if len(frame) > 1 else frame.iloc[0:0]
        if lastTime is not None:
            closed = closed[closed['candle_begin_time'] > lastTime]
        if closed.empty:
            return

        bidsJson, asksJson = _compressDepth(await self._safeApi(exchange, exchange.depth, symbol, kDepthLevels))
        liveOi = await self._safeApi(exchange, exchange.openInterest, symbol)
        prevOi = heat.raw(-1, 'oi') if not heat.empty() else np.nan
        prevOiVal = heat.raw(-1, 'oi_val') if not heat.empty() else np.nan
        rows = []
        lastIndex = len(closed) - 1
        for index, (_, row) in enumerate(closed.iterrows()):
            close = float(row['close'])
            oi, oiVal = (liveOi, liveOi * close) if liveOi is not None else (prevOi, prevOiVal)
            rows.append({
                'candle_begin_time': row['candle_begin_time'],
                'open': row['open'], 'high': row['high'], 'low': row['low'], 'close': close,
                'vol': row['vol'], 'quote_vol': row['quote_vol'],
                'taker_buy_vol': row['taker_buy_vol'],
                'taker_buy_quote_vol': row['taker_buy_quote_vol'],
                'oi': oi, 'oi_val': oiVal,
                'ob_bids': bidsJson if index == lastIndex else np.nan,
                'ob_asks': asksJson if index == lastIndex else np.nan,
            })
        heat.pfConcat(pd.DataFrame(rows))
        slot['heatEnd'] = heat.raw(-1, 'candle_begin_time')
        slot['heatReady'].set()

    async def _rawKlineData(self, exName: str, symbol: str, timeframe: str, seTime: list, limit: int = 0) -> pdData:
        """透传拉取原始K线(不入缓存、不落盘), 供kLine按需处理(如1m)"""
        _, exchange = self._canonicalExchange(exName)
        frame = await self._fetchKline(exchange, symbol, seTime, limit, timeframe=timeframe)
        if frame is None:
            return pdData(head=kFullKlineHead)
        return pdData(head=kFullKlineHead, data=frame, style='copy')

    async def _historyData(self, exName: str, symbol: str, timeframe: str, days: int = 0) -> pdData:
        """长周期历史数据: a.读本地全量 -> b.无旧数据拉交易所最大量(或days天) -> c.本地+增量合并"""
        canonical, exchange = self._canonicalExchange(exName)
        key = (canonical, symbol, timeframe)
        cache = self._history.get(key)
        if cache is None:
            cache = pdData(head=kFullKlineHead)
            await asyncio.to_thread(cache.readFile, f"{canonical}_{symbol}_{timeframe}", True)
            self._history[key] = cache

        tfSec = timeFrame2Float(timeframe)
        if cache.empty():
            seTime = [pd.Timestamp.now(tz='UTC').tz_localize(None) - pd.Timedelta(days=days), 'now'] if days > 0 else []
            frame = await self._fetchKline(exchange, symbol, seTime, 0, timeframe=timeframe)
            if frame is not None:
                cache.pfConcat(frame)
        else:
            lastTime = cache.raw(-1, 'candle_begin_time')
            if diff_Pdtime(lastTime) >= tfSec:
                frame = await self._fetchKline(exchange, symbol, [lastTime, 'now'], 0, timeframe=timeframe)
                if frame is not None:
                    cache.pfConcat(frame)
        return pdData(head=kFullKlineHead, data=cache.raw(), style='copy')

    async def _latestPrice(self, exName: str, symbol: str) -> float | None:
        canonical, exchange = self._canonicalExchange(exName)
        latest = self._latest.get((canonical, symbol))
        if latest is not None and not latest.empty:
            return float(latest['close'].iloc[-1])
        ticker = await self._safeApi(exchange, exchange.tickers, symbol)
        return float(ticker['price']) if ticker and ticker.get('price') is not None else None

    async def _premiumIndexData(self, exName: str, symbol: str) -> dict | None:
        _, exchange = self._canonicalExchange(exName)
        return await self._safeApi(exchange, exchange.premiumIndex, symbol)

    def _heatInfo(self, exName: str, symbol: str) -> dict:
        canonical, _ = self._canonicalExchange(exName)
        slot = self._buffer.get(canonical, {}).get(symbol)
        if slot is None:
            return {'end': None, 'ready': False}
        end = slot.get('heatEnd')
        return {
            'end': int(pd.Timestamp(end).value // 10 ** 9) if end is not None else None,
            'ready': bool(slot.get('heatReady') and slot['heatReady'].is_set()),
        }

    async def _waitHeatData(self, exName: str, symbol: str) -> pdData:
        canonical, _ = self._canonicalExchange(exName)
        slot = self._buffer.get(canonical, {}).get(symbol)
        if slot is None or slot.get('heat') is None or not slot['heatReady'].is_set():
            return pdData(head=kHeatHead)
        return pdData(head=kHeatHead, data=slot['heat'].raw(), style='copy')

    async def _fundingData(self, exName: str, symbol: str, seTime: list) -> pdData:
        _, exchange = self._canonicalExchange(exName)
        head = ("candle_begin_time", "funding_bps")
        frame = await self._safeApi(exchange, exchange.fundingHistory, symbol, seTime)
        if frame is None or frame.empty:
            return pdData(head=head)
        return pdData(head=head, data=frame, style='copy')

    async def _waitData(self, exName: str, symbol: str, isOf: bool = False) -> pdData:
        canonical, _ = self._canonicalExchange(exName)
        slot = self._buffer.get(canonical, {}).get(symbol)
        if slot is None:
            raise ValueError(f"数据尚未订阅: {canonical}/{symbol}")
        await (slot['ofReady'] if isOf else slot['ready']).wait()
        key, head = ('orderFlow', kOfHead) if isOf else ('kLine', kKlineHead)
        return pdData(head=head, data=slot[key].raw(), style='copy')

    def _scheduleSave(self) -> None:
        if self._saveTask is not None and not self._saveTask.done():
            return
        self._saveTask = self._startTask(persistMarketData(self._buffer, self._history), '数据小时统一落盘')

    async def shutdown(self) -> None:
        tasks: list[asyncio.Task] = [*self._watchTasks.values(), *self._liqTasks.values(), *self._refreshTasks.values()]
        if self._heatTask is not None:
            tasks.append(self._heatTask)
        if self._saveTask is not None:
            tasks.append(self._saveTask)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        exchanges = list({id(ex): ex for ex in self._exchanges.values()}.values())
        await asyncio.gather(*(ex.closeKlineWs() for ex in exchanges), return_exceptions=True)