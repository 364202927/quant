import asyncio
import json
from typing import Any, Coroutine
import numpy as np
import pandas as pd
from server.market import eMarketId, kKlineHead, kOfHead, kSpot
from server.market.baseExchange import baseExchange
from server.utils import (
    diff_Pdtime, evtConnect, evtFire, evtFireAsync, evtReturn,
    kEvt_GetTime, kEvt_Market, kEvt_Time, pdData, switchFn,
    timeFrame2Float, warn, log, threadCall, spawnTask
)

kFileType = '.parquet'
kOfSuffix = '_of'
kCheckOrderTime = '5s'
kKlineTimeframe = '5m'
kSaveTimeframe = '1h'
kBucketPct = 0.001  # 盘口深度聚合分桶步长(0.1%)

def _compressDepth(depthRaw: dict | None, bucketPct: float = kBucketPct) -> tuple[str, str]:
    """将500档原始盘口按价格相对宽度分桶聚合成紧凑JSON, 体积压缩95%以上"""
    if not depthRaw or not depthRaw.get('bids') or not depthRaw.get('asks'):
        return '{}', '{}'
    bestBid = float(depthRaw['bids'][0][0])
    bestAsk = float(depthRaw['asks'][0][0])
    midPrice = (bestBid + bestAsk) * 0.5
    step = max(midPrice * bucketPct, 1e-6)

    def _bucketize(levels: list) -> str:
        buckets: dict[str, float] = {}
        for priceStr, qtyStr in levels:
            p, q = float(priceStr), float(qtyStr)
            bucketPrice = round(round(p / step) * step, 4)
            key = f"{bucketPrice:g}"
            buckets[key] = round(buckets.get(key, 0.0) + p * q, 2)  # 存名义价值(USDT)
        return json.dumps(buckets, separators=(',', ':'))

    return _bucketize(depthRaw['bids']), _bucketize(depthRaw['asks'])


class storageSubscribe:
    """K线与OrderFlow订阅、内存缓存和定时持久化。"""

    def __init__(self) -> None:
        self._exchanges: dict[str, baseExchange] = {}
        self._buffer: dict[str, dict[str, dict[str, Any]]] = {}
        self._latest: dict[tuple[str, str], pd.DataFrame] = {}
        self._watchSymbols: dict[tuple[str, str], set[str]] = {}
        self._watchOfSymbols: dict[str, set[str]] = {}
        self._watchTasks: dict[tuple[str, str], asyncio.Task] = {}
        self._liqTasks: dict[str, asyncio.Task] = {}
        self._refreshTasks: dict[tuple[str, str], asyncio.Task] = {}
        self._saveTask: asyncio.Task | None = None
        evtConnect(kEvt_Market, self)
        evtConnect(kEvt_GetTime, self)
        evtFire(kEvt_Time, 'subscribe', [kKlineTimeframe, kSaveTimeframe])

    def setMarket(self, markets: dict[str, baseExchange]) -> None:
        self._exchanges = {}
        for exName, exchange in markets.items():
            self._exchanges[exName] = exchange
            self._exchanges[exchange.get('id')] = exchange
        print("~~~~~storageSubscribe 交易所~~~~", self._exchanges)

    def evtProcess(self, key: object, *args: Any) -> Any:
        id = args[0]
        if key == kEvt_GetTime:
            if id == 'subscribe':
                if len(args) < 2 or args[1] != kCheckOrderTime:
                    return False
                orders = evtReturn(kEvt_Market, 'storageOrders', eMarketId['gOpenOrders']) or []
                hasOrders = bool(orders)
                if hasOrders:
                    log(f"[subscribe] 触发订单追踪: {len(orders)}笔挂单")
                    evtFireAsync(kEvt_Market, eMarketId['checkOrders'])
                else:
                    log('[subscribe] 订单追踪结束: 当前无挂单')
                return not hasOrders
            if id == kCheckOrderTime:
                evtFireAsync(kEvt_Market, eMarketId['checkOrders'])
            elif id == kKlineTimeframe:
                self._startTask(self._updateAll(), '5分钟数据更新')
            elif id == kSaveTimeframe:
                self._scheduleSave()
            return None

        if key != kEvt_Market:
            return None

        def _addKlines() -> None:
            self._subscribe(args[1], enableOf=False)

        def _addOrderFlow() -> None:
            self._subscribe(args[1], enableOf=True)

        async def _getCandles() -> pdData:
            return await self._waitData(args[1], args[2], isOf=False)

        async def _getOrderFlow() -> pdData:
            return await self._waitData(args[1], args[2], isOf=True)

        return switchFn({
            eMarketId['scKline']: _addKlines,
            eMarketId['scOrderFlow']: _addOrderFlow,
            eMarketId['gcKline']: _getCandles,
            eMarketId['gcOrderFlow']: _getOrderFlow,
        }, key=id)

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
                'kLine': None,
                'orderFlow': None,
                'enableOf': False,
                'liqBuffer': {'long': 0.0, 'short': 0.0},
                'ready': asyncio.Event(),
                'ofReady': asyncio.Event(),
            })
            if enableOf and not slot['enableOf']:
                slot['enableOf'] = True
                if category != kSpot:
                    ofSet = self._watchOfSymbols.setdefault(canonical, set())
                    if symbol not in ofSet:
                        ofSet.add(symbol)
                        changedLiqEx.add(canonical)

            group = (canonical, category)
            watchedSymbols = self._watchSymbols.setdefault(group, set())
            if symbol not in watchedSymbols:
                watchedSymbols.add(symbol)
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
        exchange = self._exchanges[canonical]
        symbols = sorted(self._watchSymbols[group])
        self._watchTasks[group] = self._startTask(
            self._watchLoop(canonical, exchange, category, symbols),
            f"K线WS监听 {canonical}/{category}"
        )

    def _restartLiqWatcher(self, canonical: str) -> None:
        current = self._liqTasks.get(canonical)
        if current is not None and not current.done():
            current.cancel()
        exchange = self._exchanges[canonical]
        symbols = sorted(self._watchOfSymbols.get(canonical, set()))
        if symbols:
            self._liqTasks[canonical] = self._startTask(
                self._watchLiqLoop(canonical, exchange, symbols),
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
            except Exception as exception:
                warn(f"[subscribe] K线WS异常 {canonical}/{category}: {exception}, {delay:.0f}s后重试")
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
            except Exception as exception:
                warn(f"[subscribe] 强平WS异常 {canonical}: {exception}, {delay:.0f}s后重试")
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 60.0)

    def _scheduleRefresh(self, canonical: str, exchange: baseExchange, symbol: str, initial: bool) -> None:
        key = (canonical, symbol)
        current = self._refreshTasks.get(key)
        if current is not None and not current.done():
            return
        operation = self._initialize(canonical, exchange, symbol) if initial \
            else self._fallback(canonical, exchange, symbol)
        task = self._startTask(operation, f"数据REST更新 {canonical}/{symbol}")
        self._refreshTasks[key] = task

        def _clear(doneTask: asyncio.Task) -> None:
            if self._refreshTasks.get(key) is doneTask:
                self._refreshTasks.pop(key, None)

        task.add_done_callback(_clear)

    async def _fetchKline(self, exchange: baseExchange, symbol: str, seTime: list, limit: int, errorMsg: str) -> pd.DataFrame:
        frame = await threadCall(exchange, exchange.getKline, symbol, seTime, kKlineTimeframe, limit)
        if frame is None or frame.empty:
            raise RuntimeError(errorMsg)
        return frame

    async def _initialize(self, canonical: str, exchange: baseExchange, symbol: str) -> None:
        slot = self._buffer[canonical][symbol]
        baseFile = f"{canonical}_{symbol}"
        cache: pdData | None = slot.get('kLine')
        if cache is None:
            cache = await asyncio.to_thread(pdData, head=kKlineHead, read=baseFile)
            slot['kLine'] = cache

        needIncremental = not cache.empty()
        seTime = [cache.raw(-1, 'candle_begin_time'), 'now'] if needIncremental else []
        frame = None
        if not needIncremental or diff_Pdtime(seTime[0]) >= timeFrame2Float(kKlineTimeframe):
            frame = await self._fetchKline(exchange, symbol, seTime, 0, '交易所未返回K线')
            cache.pfConcat(frame[list(kKlineHead)])
        slot['ready'].set()

        if not slot['enableOf']:
            return

        ofCache: pdData | None = slot.get('orderFlow')
        if ofCache is None:
            ofCache = await asyncio.to_thread(pdData, head=kOfHead, read=baseFile + kOfSuffix)
            slot['orderFlow'] = ofCache

        ofSeTime = [ofCache.raw(-1, 'candle_begin_time'), 'now'] if not ofCache.empty() else []
        if frame is None or (ofSeTime and ofSeTime != seTime):
            if not ofSeTime or diff_Pdtime(ofSeTime[0]) >= timeFrame2Float(kKlineTimeframe):
                frame = await self._fetchKline(exchange, symbol, ofSeTime, 0, '交易所未返回OF增量K线')

        if frame is not None and not frame.empty:
            ofCols = [c for c in ("candle_begin_time", "quote_vol", "taker_buy_vol", "taker_buy_quote_vol") if c in frame.columns]
            ofDf = frame[ofCols].copy()
            oiFrame = await threadCall(exchange, exchange.getOiHist, symbol, ofSeTime, kKlineTimeframe, 0)
            if oiFrame is not None and not oiFrame.empty:
                ofDf = pd.merge(ofDf, oiFrame, on='candle_begin_time', how='left')
            ofCache.pfConcat(ofDf)
        slot['ofReady'].set()

    async def _fallback(self, canonical: str, exchange: baseExchange, symbol: str) -> None:
        slot = self._buffer[canonical][symbol]
        # 取limit=2防止整点刚开盘1秒的残缺K线覆盖历史, 若已开启OrderFlow则顺带采集OI与Depth
        frame = await self._fetchKline(exchange, symbol, [], 2, '交易所未返回最新K线')
        closedFrame = frame.iloc[:-1] if len(frame) > 1 else frame
        slot['kLine'].pfConcat(closedFrame[list(kKlineHead)])

        if not slot['enableOf'] or closedFrame.empty:
            return
        lastRow = closedFrame.iloc[-1]
        beginTime = lastRow['candle_begin_time']
        oiVal, oiUsdt = np.nan, np.nan
        oiFrame = await threadCall(exchange, exchange.getOiHist, symbol, [], kKlineTimeframe, 2)
        if oiFrame is not None and not oiFrame.empty:
            matched = oiFrame[oiFrame['candle_begin_time'] == beginTime]
            targetOi = matched.iloc[-1] if not matched.empty else oiFrame.iloc[-1]
            oiVal, oiUsdt = float(targetOi['oi']), float(targetOi['oi_val'])

        depthRaw = await threadCall(exchange, exchange.depth, symbol, 500)
        bidsJson, asksJson = _compressDepth(depthRaw)
        liqLong = slot['liqBuffer']['long']
        liqShort = slot['liqBuffer']['short']
        slot['liqBuffer'] = {'long': 0.0, 'short': 0.0}

        slot['orderFlow'].dataConcat({
            'candle_begin_time': beginTime,
            'quote_vol': float(lastRow.get('quote_vol', np.nan)),
            'taker_buy_vol': float(lastRow.get('taker_buy_vol', np.nan)),
            'taker_buy_quote_vol': float(lastRow.get('taker_buy_quote_vol', np.nan)),
            'oi': oiVal,
            'oi_val': oiUsdt,
            'liq_long_vol': liqLong,
            'liq_short_vol': liqShort,
            'ob_bids': bidsJson,
            'ob_asks': asksJson,
        })

    async def _updateExchange(self, canonical: str, symbols: dict[str, dict[str, Any]]) -> None:
        exchange = self._exchanges.get(canonical)
        if exchange is None:
            return
        for symbol, slot in list(symbols.items()):
            key = (canonical, symbol)
            if not slot['ready'].is_set() or (slot['enableOf'] and not slot['ofReady'].is_set()):
                self._scheduleRefresh(canonical, exchange, symbol, initial=True)
                continue
            # 开启OrderFlow的币种走REST采样(需精确TakerVol/OI/Depth); 普通币种优先用WS缓存
            latest = self._latest.pop(key, None)
            if not slot['enableOf'] and latest is not None and slot['kLine'] is not None:
                slot['kLine'].pfConcat(latest)
                continue
            await self._fallback(canonical, exchange, symbol)

    async def _updateAll(self) -> None:
        # 交易所之间并发执行, 单交易所内部串行排队复用单线程executor
        await asyncio.gather(*(
            self._updateExchange(canonical, symbols)
            for canonical, symbols in list(self._buffer.items())
        ), return_exceptions=True)

    async def _waitData(self, exName: str, symbol: str, isOf: bool = False) -> pdData:
        canonical, _ = self._canonicalExchange(exName)
        slot = self._buffer.get(canonical, {}).get(symbol)
        if slot is None:
            raise ValueError(f"数据尚未订阅: {canonical}/{symbol}")
        targetEvent = slot['ofReady'] if isOf else slot['ready']
        targetKey = 'orderFlow' if isOf else 'kLine'
        targetHead = kOfHead if isOf else kKlineHead
        await targetEvent.wait()
        return pdData(head=targetHead, data=slot[targetKey].raw(), style='copy')

    def _scheduleSave(self) -> None:
        if self._saveTask is not None and not self._saveTask.done():
            return
        snapshots: list[tuple[pdData, str]] = []
        for canonical, symbols in self._buffer.items():
            for symbol, slot in symbols.items():
                if slot['ready'].is_set() and slot['kLine'] is not None:
                    snapK = pdData(head=kKlineHead, data=slot['kLine'].raw(), style='copy')
                    snapshots.append((snapK, f"{canonical}_{symbol}{kFileType}"))
                if slot['enableOf'] and slot['ofReady'].is_set() and slot['orderFlow'] is not None:
                    snapOf = pdData(head=kOfHead, data=slot['orderFlow'].raw(), style='copy')
                    snapshots.append((snapOf, f"{canonical}_{symbol}{kOfSuffix}{kFileType}"))
        self._saveTask = self._startTask(self._saveAll(snapshots), '数据小时保存')

    async def _saveAll(self, snapshots: list[tuple[pdData, str]]) -> None:
        await asyncio.gather(*(
            asyncio.to_thread(snapshot.save2File, fileName)
            for snapshot, fileName in snapshots
        ))

    async def shutdown(self) -> None:
        tasks: list[asyncio.Task] = [
            *self._watchTasks.values(),
            *self._liqTasks.values(),
            *self._refreshTasks.values()
        ]
        if self._saveTask is not None:
            tasks.append(self._saveTask)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        exchanges: list[baseExchange] = list({id(ex): ex for ex in self._exchanges.values()}.values())
        await asyncio.gather(*(exchange.closeKlineWs() for exchange in exchanges), return_exceptions=True)