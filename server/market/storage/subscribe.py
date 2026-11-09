import asyncio
import json
import math
from typing import Any, Coroutine
import ccxt
import numpy as np
import pandas as pd
from server.market import eMarketId, kHeatHead, kKlineHead, kOfHead, kSpot, priceStep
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
kHeatTimeframe = '1m'  # 深度/清算热力数据采集周期(纯REST)
kDepthLevels = 1000  # 盘口快照档位; 期货上限1000, 约覆盖现价±65 USDT
kDepthStepRatio = 5  # 存储桶 = 显示档位/5, 保留细节给显示网格再聚合
kColdStartOfBars = 1500  # 无保存OF数据时按单次最大量回补(合约单页上限), 避免首屏热力只有几根

def _compressDepth(depthRaw: dict | None) -> tuple[str, str]:
    """将原始盘口按固定绝对价格桶聚合成紧凑JSON; 步长约为显示档位的1/5"""
    if not depthRaw or not depthRaw.get('bids') or not depthRaw.get('asks'):
        return '{}', '{}'
    bestBid = float(depthRaw['bids'][0][0])
    bestAsk = float(depthRaw['asks'][0][0])
    midPrice = (bestBid + bestAsk) * 0.5
    step = priceStep(midPrice) / kDepthStepRatio
    decimals = max(0, -int(math.floor(math.log10(step))) + 1)

    def _bucketize(levels: list) -> str:
        buckets: dict[str, float] = {}
        for priceStr, qtyStr in levels:
            p, q = float(priceStr), float(qtyStr)
            bucketPrice = round(round(p / step) * step, decimals)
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
        print("~~~~~storageSubscribe 交易所~~~~", self._exchanges)

    def evtProcess(self, key: object, *args: Any) -> Any:
        id = args[0]
        if key == kEvt_GetTime:
            # print("~~evtProcess~~~",id)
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
            elif id == kHeatTimeframe:
                # 上一轮未结束(交易所慢/限频)时跳过本轮, 避免并发写同一缓存
                if self._heatTask is None or self._heatTask.done():
                    self._heatTask = self._startTask(self._updateHeatAll(), '1分钟热力更新')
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

        async def _getFunding() -> pdData:
            return await self._fundingData(args[1], args[2], args[3])

        async def _getHeat() -> pdData:
            return await self._waitHeatData(args[1], args[2])

        def _getHeatInfo() -> dict:
            return self._heatInfo(args[1], args[2])

        return switchFn({
            eMarketId['scKline']: _addKlines,
            eMarketId['scOrderFlow']: _addOrderFlow,
            eMarketId['gcKline']: _getCandles,
            eMarketId['gcOrderFlow']: _getOrderFlow,
            eMarketId['gcFunding']: _getFunding,
            eMarketId['gcHeat']: _getHeat,
            eMarketId['gcHeatInfo']: _getHeatInfo,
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
                'heat': None,
                'enableOf': False,
                'liqBuffer': {'long': 0.0, 'short': 0.0},
                'ready': asyncio.Event(),
                'ofReady': asyncio.Event(),
                'heatReady': asyncio.Event(),
                'heatEnd': None,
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

    async def _fetchKline(self, exchange: baseExchange, symbol: str, seTime: list, limit: int, errorMsg: str) -> pd.DataFrame | None:
        try:
            frame = await threadCall(exchange, exchange.getKline, symbol, seTime, kKlineTimeframe, limit)
        except ccxt.BaseError as exception:
            warn(f"[subscribe] {errorMsg}: {exchange.get('id')}/{symbol} {exception}")
            return None
        if frame is None or frame.empty:
            warn(f"[subscribe] {errorMsg}: {exchange.get('id')}/{symbol} seTime={seTime} limit={limit}")
            return None
        return frame

    async def _fetchFunding(self, exchange: baseExchange, symbol: str, seTime: list) -> pd.DataFrame | None:
        try:
            return await threadCall(exchange, exchange.fundingHistory, symbol, seTime)
        except ccxt.BaseError as exception:
            warn(f"[subscribe] 资金费率获取失败: {exchange.get('id')}/{symbol} {exception}")
            return None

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
            valueMap = dict(zip(oiFrame['candle_begin_time'], oiFrame[col]))
            matched = frame['candle_begin_time'].map(valueMap)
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
        # 指定起点时整段重写: 资金费只在结算bar有值, 其余置空, 覆盖历史文件里的占位值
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

        needIncremental = not cache.empty()
        seTime = [cache.raw(-1, 'candle_begin_time'), 'now'] if needIncremental else []
        frame = None
        if not needIncremental or diff_Pdtime(seTime[0]) >= timeFrame2Float(kKlineTimeframe):
            frame = await self._fetchKline(exchange, symbol, seTime, 0, '交易所未返回K线')
        baseFirst = cache.raw()['candle_begin_time'].iloc[0] if not cache.empty() else (
            frame['candle_begin_time'].iloc[0] if frame is not None else None)
        funding = await self._fetchFunding(exchange, symbol, [baseFirst, 'now']) \
            if baseFirst is not None else None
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
            # 没有保存的OF历史: 回补一次单次最大量(合约1500根/现货1000根), 而不是从当前bar开始累积
            backfill = kColdStartOfBars * timeFrame2Float(kKlineTimeframe)
            coldStart = pd.Timestamp.now(tz='UTC').tz_localize(None) - pd.Timedelta(seconds=backfill)
            frame = await self._fetchKline(exchange, symbol, [coldStart, 'now'], 0, '交易所未返回OF冷启动K线')
            log(f"[subscribe] OF冷启动回补 {canonical}/{symbol} bars≈{kColdStartOfBars} from={coldStart}")
        else:
            ofSeTime = [ofCache.raw(-1, 'candle_begin_time'), 'now']
            if frame is None or (ofSeTime and ofSeTime != seTime):
                if not ofSeTime or diff_Pdtime(ofSeTime[0]) >= timeFrame2Float(kKlineTimeframe):
                    frame = await self._fetchKline(exchange, symbol, ofSeTime, 0, '交易所未返回OF增量K线')

        ofDf = None
        if frame is not None and not frame.empty:
            ofCols = [c for c in ("candle_begin_time", "quote_vol", "taker_buy_vol", "taker_buy_quote_vol") if c in frame.columns]
            ofDf = frame[ofCols].copy()

        cacheFrame = ofCache.raw()
        baseFirst = cacheFrame['candle_begin_time'].iloc[0] if not ofCache.empty() else (
            ofDf['candle_begin_time'].iloc[0] if ofDf is not None else None)
        if baseFirst is not None:
            # OI与CVD使用同一请求起点(交易所OI仅保留30天, 会自动截断), 并补齐已有缓存缺失的OI
            try:
                oiFrame = await threadCall(exchange, exchange.getOiHist, symbol, [baseFirst, 'now'], kKlineTimeframe, 0)
            except ccxt.BaseError as exception:
                warn(f"[subscribe] OI历史获取失败: {exchange.get('id')}/{symbol} {exception}")
                oiFrame = None
            try:
                depthRaw = await threadCall(exchange, exchange.depth, symbol, kDepthLevels)
            except ccxt.BaseError as exception:
                warn(f"[subscribe] 深度快照获取失败: {exchange.get('id')}/{symbol} {exception}")
                depthRaw = None
            bidsJson, asksJson = _compressDepth(depthRaw)
            log(f"[depth] init {canonical}/{symbol} raw={'yes' if depthRaw else 'no'} "
                f"bids={len((depthRaw or {}).get('bids') or [])} asks={len((depthRaw or {}).get('asks') or [])} "
                f"buckets={len(json.loads(bidsJson))}/{len(json.loads(asksJson))} "
                f"json={len(bidsJson)} target={'ofDf' if ofDf is not None else 'cache'}")
            if ofDf is not None:
                if oiFrame is not None and not oiFrame.empty:
                    ofDf = pd.merge(ofDf, oiFrame, on='candle_begin_time', how='left')
                target = ofDf
            else:
                target = ofCache.raw() if not ofCache.empty() else None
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
        # 取limit=2防止整点刚开盘1秒的残缺K线覆盖历史, 若已开启OrderFlow则顺带采集OI与Depth
        frame = await self._fetchKline(exchange, symbol, [], 2, '交易所未返回最新K线')
        if frame is None:
            return
        closedFrame = frame.iloc[:-1] if len(frame) > 1 else frame
        if closedFrame.empty:
            return
        lastRow = closedFrame.iloc[-1]
        beginTime = lastRow['candle_begin_time']
        funding = await self._fetchFunding(exchange, symbol,
                                           [beginTime - pd.Timedelta(hours=8), 'now'])
        klineFrame = closedFrame[list(kKlineHead)]
        if funding is not None and not funding.empty:
            klineFrame = pd.merge(klineFrame, funding, on='candle_begin_time', how='left')
        slot['kLine'].pfConcat(klineFrame)
        self._applyFunding(slot['kLine'], funding, beginTime - pd.Timedelta(hours=8))

        if not slot['enableOf']:
            return
        oiVal, oiUsdt = np.nan, np.nan
        oiFrame = await threadCall(exchange, exchange.getOiHist, symbol, [], kKlineTimeframe, 2)
        if oiFrame is not None and not oiFrame.empty:
            matched = oiFrame[oiFrame['candle_begin_time'] == beginTime]
            targetOi = matched.iloc[-1] if not matched.empty else oiFrame.iloc[-1]
            oiVal, oiUsdt = float(targetOi['oi']), float(targetOi['oi_val'])

        depthRaw = await threadCall(exchange, exchange.depth, symbol, kDepthLevels)
        bidsJson, asksJson = _compressDepth(depthRaw)
        log(f"[depth] fallback {canonical}/{symbol} raw={'yes' if depthRaw else 'no'} "
            f"bids={len((depthRaw or {}).get('bids') or [])} asks={len((depthRaw or {}).get('asks') or [])} "
            f"buckets={len(json.loads(bidsJson))}/{len(json.loads(asksJson))} json={len(bidsJson)}")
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
            # 缓存落后超过3根K线时走完整增量补齐, 避免_fallback只补最后2根造成中间断档
            stale = diff_Pdtime(slot['kLine'].raw(-1, 'candle_begin_time'))
            if stale >= 3 * timeFrame2Float(kKlineTimeframe):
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

    async def _updateHeatAll(self) -> None:
        # 1m 深度/清算热力采样: 不依赖任何WS, 只用REST(K线/深度/OI)
        await asyncio.gather(*(
            self._updateHeatExchange(canonical, symbols)
            for canonical, symbols in list(self._buffer.items())
        ), return_exceptions=True)

    async def _updateHeatExchange(self, canonical: str, symbols: dict[str, dict[str, Any]]) -> None:
        exchange = self._exchanges.get(canonical)
        if exchange is None:
            return
        for symbol, slot in list(symbols.items()):
            if not slot['enableOf']:
                continue
            try:
                await self._updateHeatSymbol(canonical, exchange, symbol, slot)
            except asyncio.CancelledError:
                raise
            except Exception as exception:
                warn(f"[heat] 1m采样异常 {canonical}/{symbol}: {exception}")

    async def _updateHeatSymbol(self, canonical: str, exchange: baseExchange,
                                symbol: str, slot: dict[str, Any]) -> None:
        heat: pdData | None = slot.get('heat')
        if heat is None:
            heat = await asyncio.to_thread(
                pdData, head=kHeatHead, read=f"{canonical}_{symbol}{kHeatSuffix}")
            slot['heat'] = heat
        lastTime = heat.raw(-1, 'candle_begin_time') if not heat.empty() else None
        try:
            frame = await threadCall(exchange, exchange.getKline, symbol, [], kHeatTimeframe, 3)
        except ccxt.BaseError as exception:
            warn(f"[heat] 1m K线获取失败: {exchange.get('id')}/{symbol} {exception}")
            return
        if frame is None or frame.empty:
            return
        closed = frame.iloc[:-1] if len(frame) > 1 else frame.iloc[0:0]
        if lastTime is not None:
            closed = closed[closed['candle_begin_time'] > lastTime]
        if closed.empty:
            return
        try:
            depthRaw = await threadCall(exchange, exchange.depth, symbol, kDepthLevels)
        except ccxt.BaseError as exception:
            warn(f"[heat] 深度快照获取失败: {exchange.get('id')}/{symbol} {exception}")
            depthRaw = None
        bidsJson, asksJson = _compressDepth(depthRaw)
        liveOi = await self._liveOi(exchange, symbol)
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
                # 盘口只挂在本分钟最新一根, 历史积压行留空由网格前向填充
                'ob_bids': bidsJson if index == lastIndex else np.nan,
                'ob_asks': asksJson if index == lastIndex else np.nan,
            })
        heat.pfConcat(pd.DataFrame(rows))
        slot['heatEnd'] = heat.raw(-1, 'candle_begin_time')
        slot['heatReady'].set()
        log(f"[heat] {canonical}/{symbol} +{len(rows)}bars end={slot['heatEnd']} "
            f"oi={'live' if liveOi is not None else 'carry'} "
            f"ob={'yes' if bidsJson != '{}' or asksJson != '{}' else 'no'}")

    @staticmethod
    async def _liveOi(exchange: baseExchange, symbol: str) -> float | None:
        # 历史OI接口最小5m, 1m热度用实时持仓量快照; 现货/不支持时返回None由上一行沿用
        try:
            return await threadCall(exchange, exchange.openInterest, symbol)
        except ccxt.BaseError:
            return None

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
        canonical, exchange = self._canonicalExchange(exName)
        head = ("candle_begin_time", "funding_bps")
        frame = await self._fetchFunding(exchange, symbol, seTime)
        if frame is None or frame.empty:
            return pdData(head=head)
        return pdData(head=head, data=frame, style='copy')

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
                if slot['enableOf'] and slot['heatReady'].is_set() and not slot['heat'].empty():
                    snapHeat = pdData(head=kHeatHead, data=slot['heat'].raw(), style='copy')
                    snapshots.append((snapHeat, f"{canonical}_{symbol}{kHeatSuffix}{kFileType}"))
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
        if self._heatTask is not None:
            tasks.append(self._heatTask)
        if self._saveTask is not None:
            tasks.append(self._saveTask)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        exchanges: list[baseExchange] = list({id(ex): ex for ex in self._exchanges.values()}.values())
        await asyncio.gather(*(exchange.closeKlineWs() for exchange in exchanges), return_exceptions=True)