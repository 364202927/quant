import asyncio,time
import json
import math
from typing import Any, Coroutine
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

kWsKlineTimeframe = '1m'
kLatestPriceMaxAgeSec = 5.0
kWsKlineTimeout = 90.0      # 1m K线推送远快于此, 超时视为连接僵死(兜住永不返回的 await)
kLiqWatchTimeout = 120.0    # 强平流按事件推送, 静默属正常, 这里只兜底"永不返回"的僵死
kLiqRebuildWarnSec = 600.0  # 静默重建订阅的日志限频: 同一交易所最多每10min一条
kPriceStaleWarnSec = 120.0  # 1m WS 超过该秒数无新价 => _latestPrice 失效, 策略会静默空转

kFileType = '.parquet'
kOfSuffix = '_of'
kHeatSuffix = '_ht'
kCheckOrderTime = '5s'
kKlineTimeframe = '5m'
kSaveTimeframe = '1h'
kHeatTimeframe = '1m'
kFundingBackfillDays = 30   # 资金费率每轮最多向前回补的天数: 单页可容1000条(8h结算≈333天), 30天仍是1页但能限住阻塞时长
kDepthLevels = 1000
kDepthStepRatio = 5
kColdStartOfBars = 1500
kMergeTimeframes = ('1W', '1M')  # 周/月线由本地原始5m合并, 不向交易所单独取周期


def _mergeRawHistory(baseFile: str, timeframe: str) -> pdData:
    """用本地落盘的全量原始数据合并周/月线(交易所不提供该周期的增量边界)"""
    raw = pdData(head=kFullKlineHead)
    raw.readFile(baseFile, isFull=True)
    if raw.empty():
        warn(f"[subscribe] 本地无原始数据, 无法合并{timeframe}: {baseFile}")
        return pdData(head=kFullKlineHead)
    return pdData(head=kFullKlineHead, data=raw.resample(timeframe, offsetUtc=False), style='copy')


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
        # self._latest: dict[tuple[str, str], pd.DataFrame] = {}
        self._latestPriceSlot: dict[tuple[str, str], tuple[float, float]] = {}  # (price, ts)
        self._watchSymbols: dict[tuple[str, str], set[str]] = {}
        self._watchOfSymbols: dict[str, set[str]] = {}
        self._watchTasks: dict[tuple[str, str], asyncio.Task] = {}
        self._liqTasks: dict[str, asyncio.Task] = {}
        self._heatTask: asyncio.Task | None = None
        self._refreshTasks: dict[tuple[str, str], asyncio.Task] = {}
        self._saveTask: asyncio.Task | None = None
        self._wsFailSince: dict[str, float] = {}   # WS通道 -> 首次异常时刻(恢复日志据此算中断时长)
        self._priceStale: set[str] = set()         # 已告警"无新价"的通道, 避免每分钟刷屏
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
            eMarketId['scKline']: lambda: self._subscribe(args[1], enableOf=False),
            eMarketId['scOrderFlow']: lambda: self._subscribe(args[1], enableOf=True),
            eMarketId['gcKline']: lambda: self._waitData(args[1], args[2], isOf=False),
            eMarketId['gcOrderFlow']: lambda: self._waitData(args[1], args[2], isOf=True),
            eMarketId['gcFunding']: lambda: self._fundingData(args[1], args[2], args[3]),
            eMarketId['gcHeat']: lambda: self._waitHeatData(args[1], args[2]),
            eMarketId['gcHeatInfo']: lambda: self._heatInfo(args[1], args[2]),
            eMarketId['gcHistory']: lambda: self._historyData(
                args[1], args[2], args[3], args[4] if len(args) > 4 else 0
            ),
            eMarketId['gcLatestPrice']: lambda: self._latestPrice(args[1], args[2]),
            eMarketId['gcRefresh']: lambda: self._refreshData(args[1], args[2]),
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
        elif id == kHeatTimeframe:
            self._checkPriceLiveness()
            if self._heatTask is None or self._heatTask.done():
                self._heatTask = self._startTask(self._updateHeatAll(), '1分钟热力更新')
        return None

    def _markWsFail(self, name: str) -> None:
        '记录通道首次失败时刻, 只记第一次, 恢复日志据此算中断时长'
        self._wsFailSince.setdefault(name, time.time())

    def _markWsOk(self, name: str, detail: str = '') -> None:
        '通道恢复: 只有中断过才打恢复日志, 正常运行保持静默'
        since = self._wsFailSince.pop(name, None)
        if since is None:
            return
        log(f"[subscribe] {name}已恢复, 中断 {(time.time() - since) / 60:.1f}min{detail}")

    def _checkPriceLiveness(self) -> None:
        '1m WS 断流时 _latestPrice 返回 None, 策略随之静默空转, 这里补一条可观测告警'
        nowTs = time.time()
        for (canonical, _), symbols in list(self._watchSymbols.items()):
            for symbol in symbols:
                slot = self._latestPriceSlot.get((canonical, symbol))
                if slot is None:
                    continue    # 从未推送的情况由 _watchLoop 的超时告警覆盖
                name = f"K线WS {canonical}/{symbol}"
                age = nowTs - slot[1]
                if age > kPriceStaleWarnSec:
                    if name not in self._priceStale:
                        self._priceStale.add(name)
                        warn(f"[subscribe] {name} 已 {age:.0f}s 无新价, 最新价失效(策略拿不到价格)")
                    continue
                if name in self._priceStale:
                    self._priceStale.discard(name)
                    log(f"[subscribe] {name} 价格已恢复: {slot[0]:.6g}")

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
                f"强平WS监听 {canonical}")
    #订阅1m的币价更新
    async def _watchLoop(self, canonical: str, exchange: baseExchange, category: str, symbols: list[str]) -> None:
        name = f"K线WS {canonical}/{category}"
        delay = 5.0
        while True:
            updates = None
            try:
                updates = await asyncio.wait_for(
                    exchange.watchKlines(category, symbols, kWsKlineTimeframe), timeout=kWsKlineTimeout)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                warn(f"[subscribe] {name} {kWsKlineTimeout:.0f}s 无推送, 重建订阅")
            except Exception as exception:   # 兜底: 非网络异常不能让监听协程静默死掉(死了没人重启)
                warn(f"[subscribe] {name} 异常: {exception}")
            if updates is None:              # exchange 已 warn; None=失败, 与"正常空推送"区分开
                self._markWsFail(name)
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 60.0)
                continue
            delay = 5.0
            self._markWsOk(name, f", 本批 {len(updates)} 个交易对")
            nowTs = time.time()
            for symbol, candle in updates.items():
                self._latestPriceSlot[(canonical, symbol)] = (float(candle[4]), nowTs)
            if not updates:
                await asyncio.sleep(0.1)

    async def _watchLiqLoop(self, canonical: str, exchange: baseExchange, symbols: list[str]) -> None:
        name = f"强平WS {canonical}"
        delay = 5.0
        rebuilds, lastWarn = 0, 0.0
        while True:
            liqs = None
            stalled = False
            try:
                liqs = await asyncio.wait_for(
                    exchange.watchLiquidations(symbols), timeout=kLiqWatchTimeout)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                # 强平流静默不等于故障; 无强平的项目会每2min命中一次, 这里限频只留一条可观测线索
                stalled = True
                rebuilds += 1
                if time.time() - lastWarn >= kLiqRebuildWarnSec:
                    lastWarn = time.time()
                    # warn(f"[subscribe] {name} {kLiqWatchTimeout / 60:.0f}min 无强平推送, 重建订阅"
                    #      f"(累计 {rebuilds} 次)")
            except Exception as exception:
                warn(f"[subscribe] {name} 异常: {exception}")
            if liqs is None:
                if not stalled:
                    self._markWsFail(name)
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 60.0)
                continue
            delay = 5.0
            self._markWsOk(name, f", 本批 {len(liqs)} 笔")
            for item in liqs:
                slot = self._buffer.get(canonical, {}).get(item['symbol'])
                if slot is not None:
                    slot['liqBuffer']['long'] += item['liq_long']
                    slot['liqBuffer']['short'] += item['liq_short']
            if not liqs:
                # 交易所未实现强平流时基类立即返回[], 不睡就会把事件循环空转成100%CPU
                await asyncio.sleep(1.0)

    def _scheduleRefresh(self, canonical: str, exchange: baseExchange, symbol: str, initial: bool) -> None:
        key = (canonical, symbol)
        current = self._refreshTasks.get(key)
        if current is not None and not current.done():
            return
        op = self._initialize(canonical, exchange, symbol) if initial else self._fallback(canonical, exchange, symbol)
        task = self._startTask(op, f"数据REST更新 {canonical}/{symbol}")
        self._refreshTasks[key] = task
        task.add_done_callback(lambda t: self._refreshTasks.pop(key, None) if self._refreshTasks.get(key) is t else None)

    async def _fetchKline(self, exchange: baseExchange, symbol: str, seTime: list,
                          limit: int, timeframe: str = kKlineTimeframe) -> pd.DataFrame | None:
        frame = await threadCall(exchange, exchange.getKline, symbol, seTime, timeframe, limit)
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
            # 5m 基准库必须读全部年份, 否则 1D/1W 只能重采样到最近一年, 2024 的 50k 位会丢失
            cache = await asyncio.to_thread(pdData, head=kKlineHead)
            await asyncio.to_thread(cache.readFile, baseFile, True)
            slot['kLine'] = cache

        needInc = not cache.empty()
        seTime = [cache.raw(-1, 'candle_begin_time'), 'now'] if needInc else []
        frame = None
        if not needInc or diff_Pdtime(seTime[0]) >= timeFrame2Float(kKlineTimeframe):
            frame = await self._fetchKline(exchange, symbol, seTime, 0)
        baseFirst = cache.raw()['candle_begin_time'].iloc[0] if not cache.empty() else (
            frame['candle_begin_time'].iloc[0] if frame is not None else None)
        funding = await threadCall(exchange, exchange.fundingHistory, symbol, [baseFirst, 'now']) if baseFirst else None

        if frame is not None:
            klineFrame = frame[list(kKlineHead)]
            if funding is not None and not funding.empty:
                klineFrame = pd.merge(klineFrame, funding, on='candle_begin_time', how='left')
            cache.pfConcat(klineFrame)
        elif cache.empty():
            err(f"[subscribe] K线初始化无数据, 等待重试: {canonical}/{symbol}")
            return
        # 中间空档(历史补数失败留下的洞)只能在这里补: 尾巴是否掉队由调用方判断, 相邻间隔 > 1.5 根即为洞
        step = pd.Timedelta(seconds=timeFrame2Float(kKlineTimeframe))
        times = pd.to_datetime(cache.raw()['candle_begin_time']).sort_values()
        for index in np.flatnonzero(times.diff() > step * 1.5):
            start, end = times.iloc[index - 1], times.iloc[index]
            fill = await self._fetchKline(exchange, symbol, [start + step, end], 0)
            if fill is None:
                warn(f"[subscribe] K线缺口补取失败 {canonical}/{symbol}: {start} ~ {end}")
                continue
            cache.pfConcat(fill[list(kKlineHead)])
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
            oiFrame = await threadCall(exchange, exchange.getOiHist, symbol, [baseFirst, 'now'], kKlineTimeframe, 0)
            depthRaw = await threadCall(exchange, exchange.depth, symbol, kDepthLevels)
            bidsJson, asksJson = _compressDepth(depthRaw)
            if ofDf is not None and oiFrame is not None and not oiFrame.empty:
                ofDf = pd.merge(ofDf, oiFrame, on='candle_begin_time', how='left')
            target = ofDf if ofDf is not None else (ofCache.raw() if not ofCache.empty() else None)
            if target is not None and (bidsJson != '{}' or asksJson != '{}'):
                for col, value in (('ob_bids', bidsJson), ('ob_asks', asksJson)):
                    # 缺列/被pdData用np.nan补成float64时先转object, 否则写入JSON字符串会抛TypeError
                    if col not in target.columns or pd.api.types.is_numeric_dtype(target[col]):
                        target[col] = pd.Series(np.nan, index=target.index, dtype=object)
                    target.loc[target.index[-1], col] = value
            if ofDf is not None:
                ofCache.pfConcat(ofDf)
            self._applyOi(ofCache, oiFrame)
        slot['ofReady'].set()
        if bigCatchUp:
            self._scheduleSave()

    async def _fallback(self, canonical: str, exchange: baseExchange, symbol: str) -> None:
        slot = self._buffer[canonical][symbol]
        # 从缓存最后一根往后取, 而不是"只要最新一根": 掉队 1~2 根时也能连续接上, 不会跨过空档
        lastTime = slot['kLine'].raw(-1, 'candle_begin_time')
        frame = await self._fetchKline(exchange, symbol, [lastTime, 'now'], 0)
        if frame is None:
            return
        closedFrame = frame.iloc[:-1] if len(frame) > 1 else frame
        if closedFrame.empty:
            return
        lastRow = closedFrame.iloc[-1]
        beginTime = lastRow['candle_begin_time']
        # 资金费率从最后一个已结算点续传: 全量抓取失败留下的尾部空洞会随之后每轮向前补齐, 每轮最多 kFundingBackfillDays
        kLineRaw = slot['kLine'].raw()
        lastSettle = kLineRaw['funding_bps'].last_valid_index() if 'funding_bps' in kLineRaw.columns else None
        fundingStart = (kLineRaw.at[lastSettle, 'candle_begin_time'] if lastSettle is not None
                        else kLineRaw['candle_begin_time'].iloc[0]) - pd.Timedelta(hours=8)
        fundingEnd = min(fundingStart + pd.Timedelta(days=kFundingBackfillDays),
                         pd.Timestamp.now(tz='UTC').tz_localize(None))
        funding = await threadCall(exchange, exchange.fundingHistory, symbol, [fundingStart, fundingEnd])
        klineFrame = closedFrame[list(kKlineHead)]
        if funding is not None and not funding.empty:
            klineFrame = pd.merge(klineFrame, funding, on='candle_begin_time', how='left')
        slot['kLine'].pfConcat(klineFrame)
        self._applyFunding(slot['kLine'], funding, fundingStart)

        if not slot['enableOf']:
            return
        oiVal, oiUsdt = np.nan, np.nan
        oiFrame = await threadCall(exchange, exchange.getOiHist, symbol, [], kKlineTimeframe, 2)
        if oiFrame is not None and not oiFrame.empty:
            matched = oiFrame[oiFrame['candle_begin_time'] == beginTime]
            targetOi = matched.iloc[-1] if not matched.empty else oiFrame.iloc[-1]
            oiVal, oiUsdt = float(targetOi['oi']), float(targetOi['oi_val'])

        bidsJson, asksJson = _compressDepth(await threadCall(exchange, exchange.depth, symbol, kDepthLevels))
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

        bidsJson, asksJson = _compressDepth(await threadCall(exchange, exchange.depth, symbol, kDepthLevels))
        liveOi = await threadCall(exchange, exchange.openInterest, symbol)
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

    async def _historyData(self, exName: str, symbol: str, timeframe: str, days: int = 0) -> pdData:
        """长周期历史数据: 周/月线由本地原始数据合并; 其余周期 a.读本地全量 -> b.无旧数据拉交易所最大量(或days天) -> c.本地+增量合并"""
        canonical, exchange = self._canonicalExchange(exName)
        if timeframe in kMergeTimeframes:
            return await asyncio.to_thread(_mergeRawHistory, f"{canonical}_{symbol}", timeframe)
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

    async def _refreshData(self, exName: str, symbol: str) -> bool:
        '策略读 5m/1h 前的显式刷新: 只拉该交易对, 避免同批次里策略先于定时刷新读到旧缓存'
        canonical, exchange = self._canonicalExchange(exName)
        slot = self._buffer.get(canonical, {}).get(symbol)
        if slot is None:
            return False
        if not slot['ready'].is_set() or (slot['enableOf'] and not slot['ofReady'].is_set()):
            self._scheduleRefresh(canonical, exchange, symbol, initial=True)
            return False
        try:
            await self._updateExchange(canonical, {symbol: slot})
        except Exception as exception:
            warn(f"[subscribe] 刷新失败 {canonical}/{symbol}: {exception}")
            return False
        return True

    def _latestPrice(self, exName: str, symbol: str) -> float | None:
        canonical, _ = self._canonicalExchange(exName)
        slot = self._latestPriceSlot.get((canonical, symbol))
        if slot is None:
            return None
        price, ts = slot
        return price if (time.time() - ts) <= kLatestPriceMaxAgeSec else None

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
        frame = await threadCall(exchange, exchange.fundingHistory, symbol, seTime)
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