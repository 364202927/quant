from dataclasses import dataclass, field, replace
import asyncio
import time
import pandas as pd
from server.indicators.baseIndicators import lastValue, toFrame
from server.indicators.trend.poi import PoiZone
from server.indicators.trend.liquidityPool import LiquidityPool
from server.indicators.trend.marketStructure import StructureEvent
from server.indicators.trend.orderBlock import OrderBlock
from server.market import eMarketId
from server.strategy.base.contractCTA import contractCTA
from server.strategy.monitor.candlePattern import detectClosedPatterns
from server.strategy.monitor.liquidityMonitor import (LiquidityInput,
                                                       liquidityMonitor)
from server.strategy.monitor.poiModels import (CandleTag, LiquidityEvent, PoiPair,
                                               PoiScript, PoolSweep, RiskContext,
                                               VpContext)
from server.strategy.monitor.poiAssembler import reactionLists
from server.strategy.monitor.poiReport import (candleTagText, monitorEventText,
                                               scriptGenerationText)
from server.strategy.monitor.poiScript import buildScript, entryBand
from server.strategy.monitor.structureBuilder import StructureData, structureBuilder
from server.strategy.monitor.vpContext import buildVpContext
from server.utils import ctaSignal, ctaLog, ctaErr, evtReturn, kEvt_Market, pdData, spot, swapU, warn

# 更新组: 触发周期 -> 本次要重新提取的 K线周期
kGroups = {'1d': ('1W', '1D'), '4h': ('4h',), '1h': ('1h',)}
kTfs = tuple(tf for group in kGroups.values() for tf in group)
kFetch = {'1W': 1825, '1D': 1825, '4h': 730, '1h': 180}   # 本地 5m 重采样后按天裁剪
kMinBars = {'1W': 30, '1D': 30, '4h': 20, '1h': 20}
kIntervalSeconds = {'1W': 604800, '1D': 86400, '4h': 14400, '1h': 3600, '5m': 300}
kShowZones = 2        # web 展示: 每个周期每个方向取距现价最近的条数


@dataclass(frozen=True)
class PoiSnapshot:
    symbol: str
    macroState: str
    atr1d: float
    atr4h: float
    vpPoc: float
    vpVah: float
    vpVal: float
    fundingPct: float
    fibUp: tuple[float, ...]
    fibDown: tuple[float, ...]
    supports: tuple[PoiZone, ...]      # 合格1D/次级支撑, 按到现价边缘距离排序
    resistances: tuple[PoiZone, ...]   # 合格1D/次级阻力, 按到现价边缘距离排序
    updatedAt: float
    revision: int = 0
    trend4h: int = 0
    price: float = 0.0
    ladder: tuple[PoiZone, ...] = ()   # 全部位(未截断), 供 mantis 盘中破位后找下一个 S/R
    zones: tuple[PoiZone, ...] = ()    # web 展示用: 各周期近价位, 带 startAt
    coin: str = ''                     # 行情页币种键, 如 binance_swap_BTCUSDT
    reactions: tuple[PoiZone, ...] = ()   # 全部合格 POI: 1D 父级 + 次级, 供 Web 选择展示
    activeReactions: tuple[PoiZone, ...] = ()   # 当前 active: 多空各一个反应端
    warnings: tuple[str, ...] = ()               # 1H 生成剧本失败原因
    pairs: tuple[PoiPair, ...] = ()
    pools: tuple[LiquidityPool, ...] = ()
    blocks: tuple[OrderBlock, ...] = ()
    events: tuple[StructureEvent, ...] = ()
    risk: RiskContext = field(default_factory=RiskContext)
    trend1d: str = ''
    generationState: str = ''
    lastGenerationAt: float = 0.0
    close1h: float = 0.0
    close1hAt: float = 0.0
    scripts: tuple[PoiScript, ...] = ()
    liquidityEvents: tuple[LiquidityEvent, ...] = ()
    sweeps: tuple[PoolSweep, ...] = ()
    vp4h: VpContext = field(default_factory=VpContext)
    candleTags: tuple[CandleTag, ...] = ()


class poiSentinel(contractCTA):
    """水平位哨兵: 1D/4H/1H 提取平行高低点, 只发布合格1D/次级POI

    1H 收盘对现价两侧最近支撑/阻力各生成多空两张剧本, 共四张; 由执行层按条件二选一;
    目标取当前方向上的下一层POI; 生成失败必须 warn;
    角色由本周期收盘价决定, 盘中价格穿越不改角色。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        self._coin = f'{self.EX_NAME}_swap_{self.BASE_COIN.replace("/", "")}'
        self.regTime('1m', *kGroups)
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'poi': 'trend.poi',
            'vpvr': 'volume.vpvr',
            'cvd': 'volume.cvd',
            'funding': 'other.fundingBasis',
            'orderFlow': 'other.orderFlow',
            'oi': 'volume.openInterest'})
        self.poi.delimit()
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)
        self.orderFlow.delimit(self.EX_NAME, [self.perpSym])
        self.vpvr.delimit(days=90, rolling=False)
        self.cvd.delimit(days=90)

        self.structure = structureBuilder()
        self._levels: dict[str, list[PoiZone]] = {}
        self._frames: dict[str, object] = {}
        self._structure = StructureData((), (), (), (), (), 'range', 0.0)
        self._risk = RiskContext()
        self._fundingAt = 0.0
        self._barTs: dict[str, object] = {}          # 每个周期最后一次重算的已收盘K线
        self._ladder: tuple[PoiZone, ...] = ()       # 全部合并位(未截断), 供快照/盘中扩展
        self._atr: dict[str, float] = {}
        self._content = None
        self._rev = 0
        self._trend4h = 0
        self._consumed: set[str] = set()
        self._generationState = ''
        self._lastGenerationAt = 0.0
        self._macro, self._vp, self._fibUp, self._fibDown = 'RANGE', (0.0, 0.0, 0.0), (), ()
        self._funding = 0.5
        self._monitor = liquidityMonitor()
        self._scripts: tuple[PoiScript, ...] = ()
        self._scriptCache: dict[tuple, PoiScript] = {}
        self._liquidityEvents: tuple[LiquidityEvent, ...] = ()
        self._sweeps: tuple[PoolSweep, ...] = ()
        self._vp4h = VpContext()
        self._candleTags: tuple[CandleTag, ...] = ()
        self._candleSignature: tuple = ()
        for key in kGroups:
            await getattr(self, f'update_{key}')('load', key)

    async def update_1d(self, tabId: str, timeKey: str) -> None:
        await self._update('1d')

    async def update_4h(self, tabId: str, timeKey: str) -> None:
        await self._update('4h')

    async def update_1h(self, tabId: str, timeKey: str) -> None:
        await self._update('1h')

    async def update_1m(self, tabId: str, timeKey: str) -> None:
        await self._refreshRisk()
        price = self._latestPrice()
        if price is not None:
            self._publish(price)

    async def _refreshRisk(self) -> None:
        '1m 风险/流动性监控: 5m OI/强平 + 1m 盘口/池扫; 不修改结构/不产生入场信号'
        price = self._latestPrice()
        if price is None:
            self._risk = RiskContext(trend1d=self._structure.trend1d, riskState='DATA_BLIND',
                                     fundingPct=self._funding, dataOk=False, snapshotAt=time.time())
            self._liquidityEvents = ()
            self._sweeps = ()
            ctaLog('[流动性] DATA_BLIND 最新价缺失')
            return
        try:
            of5 = await self.kLine.getOrderFlow(self.perpSym, timeFrame='5m')
            heat = await self.orderFlow.getHeat(self.perpSym)
            candles = await self.kLine.getCandles(self.perpSym, timeFrame='1m')
        except (RuntimeError, OSError, asyncio.TimeoutError) as exception:
            ctaErr(f'[poiSentinel] 风险数据读取失败 price={price:.2f}: {exception}')
            self._risk = RiskContext(trend1d=self._structure.trend1d, riskState='DATA_BLIND',
                                     fundingPct=self._funding, dataOk=False, snapshotAt=time.time())
            self._liquidityEvents = ()
            self._sweeps = ()
            return
        raw5 = self._dropForming(toFrame(of5), '5m')
        if raw5.empty:
            self._risk = RiskContext(trend1d=self._structure.trend1d, riskState='DATA_BLIND',
                                     fundingPct=self._funding, dataOk=False, snapshotAt=time.time())
            self._liquidityEvents = ()
            self._sweeps = ()
            ctaLog(f'[流动性] DATA_BLIND 5m已收盘数据为空 price={price:.2f}')
            return
        df5 = toFrame(pdData(data=raw5, style='copy').getIndicators(self.atr))
        self.oi.apply(df5)
        frame1m = self._closed1m(candles)
        scan = self._monitor.scan(LiquidityInput(
            frame5=df5, heat=toFrame(heat), frame1m=frame1m,
            pools=self._structure.pools, price=price, atr=self._atr.get('1h', 0.0),
            fundingPct=self._funding,
            fundingAge=time.time() - self._fundingAt if self._fundingAt else 0.0,
            trend1d=self._structure.trend1d, now=time.time()))
        self._risk = scan.risk
        self._liquidityEvents = scan.events
        self._sweeps = scan.sweeps
        # if scan.events:
        #     ctaLog(monitorEventText(scan.events, price))

    @staticmethod
    def _closed1m(pdObj) -> pd.DataFrame:
        frame = toFrame(pdObj)
        if frame.empty or 'candle_begin_time' not in frame.columns:
            return frame
        last = pd.Timestamp(frame['candle_begin_time'].iloc[-1])
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        if last + pd.Timedelta(seconds=60) > now:
            return frame.iloc[:-1].reset_index(drop=True)
        return frame

    @staticmethod
    def _dropForming(frame: pd.DataFrame, tf: str) -> pd.DataFrame:
        seconds = kIntervalSeconds.get(tf)
        if frame.empty or not seconds or 'candle_begin_time' not in frame.columns:
            return frame
        last = pd.Timestamp(frame['candle_begin_time'].iloc[-1])
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        if last + pd.Timedelta(seconds=seconds) > now:
            return frame.iloc[:-1].reset_index(drop=True)
        return frame

    async def _update(self, key: str) -> None:
        '取本地 5m 重采样 K线 -> 提取本组水平位 ->(1d)宏观/趋势/Fib -> 资金费率 -> 发布'
        await self.kLine.refresh(self.perpSym)
        frames = {}
        for tf in kGroups[key]:
            pdObj = await self.kLine.getLocal(self.perpSym, timeFrame=tf, days=kFetch[tf])
            if pdObj.size() < kMinBars[tf]:
                if key == '1h':
                    self._lastGenerationAt = time.time()
                    self._generationState = f'WARN:KLINE_SHORT:{tf}'
                    warn(f'[POI] 1H生成跳过: {tf} K线不足 {pdObj.size()}<{kMinBars[tf]}')
                ctaErr(f'[poiSentinel] {tf} K线不足: {pdObj.size()}<{kMinBars[tf]}, 跳过本轮')
                return
            raw = self._dropForming(toFrame(pdObj), tf)
            if raw.empty:
                if key == '1h':
                    self._lastGenerationAt = time.time()
                    self._generationState = f'WARN:KLINE_SHORT:{tf}'
                    warn(f'[POI] 1H生成跳过: {tf} 去掉未收盘后无数据')
                return
            frame = toFrame(pdData(data=raw, style='copy').getIndicators(self.atr, self.ms))
            frames[tf] = frame
            self._frames[tf] = frame
            barTs = frame['candle_begin_time'].iloc[-1]
            if self._barTs.get(tf) == barTs and self._levels.get(tf):
                continue          # 同一根已收盘K线: 位不重算, 避免每次触发都改价
            self._levels[tf] = self.poi.levels(frame, tf)
            self._barTs[tf] = barTs
            self._atr[tf] = lastValue(frame, 'atr')
        if key == '4h':
            self._trend4h = self._calcTrend(frames['4h'])

        if key == '1d':
            # 宏观态: 创365日新高=价格发现; 站上VAH且现货CVD上行=多头; 跌破VAL且下行=空头; 其余震荡
            df1d = frames['1D']
            vp = toFrame(self.vpvr.calculateTa(df1d))
            poc, vah, val, close = (lastValue(vp, col) for col in ('poc', 'vah', 'val', 'close'))
            await self.kLine.refresh(self.spotSym)
            spot1d = await self.kLine.getLocal(self.spotSym, timeFrame='1D', days=120, withFlow=True)
            if spot1d.empty():
                ctaErr('[poiSentinel] 现货 1D K线为空, 跳过宏观更新')
                return
            slope = lastValue(toFrame(self.cvd.calculateTa(spot1d)), 'cvd_slope')
            self._macro = next((name for name, hit in (
                ('PRICE_DISCOVERY', bool(vp['is_price_discovery'].iloc[-1])),
                ('BULLISH', close > vah and slope > 0),
                ('BEARISH', close < val and slope < 0)) if hit), 'RANGE')
            self._vp = (poc, vah, val)
            self._fibUp, self._fibDown = self._fib(df1d)

        try:
            req = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcFunding'], self.EX_NAME, self.perpSym, [])
            pdFund = await req if req is not None else None
            if pdFund is not None and not pdFund.empty():
                self._funding = lastValue(toFrame(self.funding.calculateTa(pdFund)), 'funding_pct')
                self._fundingAt = time.time()
            else:
                ctaErr('[poiSentinel] 资金费率数据为空, 沿用上一值')
        except Exception as exception:
            ctaErr(f'[poiSentinel] 资金费率更新失败, 沿用上一值: {exception}')

        if len(self._levels) < len(kTfs):
            if key == '1h':
                self._lastGenerationAt = time.time()
                self._generationState = 'WARN:LEVELS_NOT_READY'
                warn(f'[POI] 1H生成跳过: 周期位未就绪 {sorted(self._levels)} price={self._latestPrice()}')
            return
        price = self._latestPrice()
        if price is None:
            price = lastValue(frames[kGroups[key][-1]], 'close')
        if '1D' in self._frames and '4h' in self._frames:
            generate = key == '1h'
            scriptPrice = lastValue(self._frames.get('1h'), 'close') if generate else price
            structure = self.structure.build(
                self._frames['1D'], self._frames['4h'], self._frames.get('1h'),
                scriptPrice, generate=generate, consumed=self._consumed, reeval=key == '4h')
            if key in ('1h', '4h'):
                self._consumed = {zone.key for zone in structure.secondaries
                                  if zone.state == 'consumed'}
            if generate:
                structure = self._applyGeneration(structure, scriptPrice)
            else:
                structure = replace(
                    structure, pairs=self._structure.pairs,
                    activeReactions=self._structure.activeReactions,
                    warnings=() if self._structure.pairs else self._structure.warnings)
            self._structure = structure
            if key in ('1h', '4h'):
                atr4h = self._atr.get('4h') or self._atr.get('1D') or 0.0
                self._vp4h = buildVpContext(self._frames.get('4h'), price, atr4h, time.time())
                self._candleTags = self._candleTagsFor()
                signature = tuple((tag.tf, tag.name, round(tag.at, 3)) for tag in self._candleTags)
                if signature != self._candleSignature:
                    self._candleSignature = signature
                    if self._candleTags:
                        ctaLog(candleTagText(self._candleTags, price))
        elif key == '1h':
            self._lastGenerationAt = time.time()
            self._generationState = 'WARN:STRUCTURE_NOT_READY'
            warn(f'[POI] 1H生成跳过: 1D/4H结构未就绪 price={price}')
        self._publish(price)

    def _applyGeneration(self, structure: StructureData, price: float) -> StructureData:
        self._lastGenerationAt = time.time()
        previousIds = {script.id for script in self._scripts}
        atr = self._atr.get('4h') or self._atr.get('1D') or 0.0
        activeKeys = {self._scriptKey(pair) for pair in structure.pairs}
        for key in list(self._scriptCache):
            if key not in activeKeys:
                self._scriptCache.pop(key, None)
        scriptWarnings = []
        validScripts = []
        for pair in structure.pairs:
            key = self._scriptKey(pair)
            script = self._scriptCache.get(key)
            if script is None:
                script, reason = buildScript(pair, atr, time.time())
                if script is None:
                    low, high = entryBand(pair)
                    scriptWarnings.append(
                        f'{pair.side}:{reason} band=[{low:.2f},{high:.2f}] '
                        f'targets={len(pair.targetPois)}')
                    continue
                self._scriptCache[key] = script
            validScripts.append(script)
        scripts = tuple(validScripts)
        newIds = {script.id for script in scripts} - previousIds
        removed = previousIds - {script.id for script in scripts}
        warnings = tuple(structure.warnings) + tuple(scriptWarnings)
        warnings += tuple(f'REMOVED:{scriptId[:16]}' for scriptId in sorted(removed))
        structure = replace(structure, warnings=warnings)
        self._scripts = scripts
        if not scripts:
            reasons = warnings or ('NO_PAIR',)
            self._generationState = 'WARN:' + ','.join(reasons)
        else:
            self._generationState = 'GENERATED' if newIds else 'ACTIVE'
        ctaSignal(scriptGenerationText(scripts, warnings, price, len(newIds)))
        return structure

    @staticmethod
    def _scriptKey(pair: PoiPair) -> tuple:
        '缓存键包含完整入场几何和对侧目标, 目标变化必须重新生成剧本'
        targets = tuple((zone.key, round(zone.low, 6), round(zone.high, 6))
                        for zone in pair.targetPois)
        return (pair.id, round(pair.reaction.low, 6), round(pair.reaction.high, 6),
                round(pair.entryLiquidity.low, 6), round(pair.entryLiquidity.high, 6),
                targets)

    def _candleTagsFor(self) -> tuple[CandleTag, ...]:
        zones = tuple(self._structure.reactions) + tuple(self._structure.pools)
        tags = []
        for tf in ('4h', '1h'):
            frame = self._frames.get(tf)
            if frame is not None:
                tags.extend(detectClosedPatterns(frame, tf, zones, time.time()))
        return tuple(tags)

    def _publish(self, price: float) -> None:
        '发布同一份共享快照; 风险刷新不改变结构 revision'
        supports, resistances = self._select(price)
        reactions = self._structure.reactions
        active = self._structure.activeReactions
        content = self._signature(active)
        changed = content != self._content
        if changed:
            self._content = content
            self._rev += 1
        frame1h = self._frames.get('1h')
        close1h, close1hAt = 0.0, 0.0
        if isinstance(frame1h, pd.DataFrame) and not frame1h.empty:
            close1h = lastValue(frame1h, 'close')
            close1hAt = float(pd.Timestamp(frame1h['candle_begin_time'].iloc[-1]).timestamp())
        self.publishState('poiSnapshot', PoiSnapshot(
            symbol=self.BASE_COIN, macroState=self._macro,
            atr1d=self._atr.get('1D', 0.0), atr4h=self._atr.get('4h', 0.0), vpPoc=self._vp[0],
            vpVah=self._vp[1], vpVal=self._vp[2], fundingPct=self._funding,
            fibUp=self._fibUp, fibDown=self._fibDown, supports=supports, resistances=resistances,
            updatedAt=time.time(), revision=self._rev, trend4h=self._trend4h, price=price,
            ladder=self._ladder, zones=self._zones(price), coin=self._coin,
            reactions=reactions, activeReactions=active, warnings=self._structure.warnings,
            pairs=self._structure.pairs, pools=self._structure.pools,
            blocks=self._structure.blocks, events=self._structure.events,
            risk=self._risk, trend1d=self._structure.trend1d,
            generationState=self._generationState, lastGenerationAt=self._lastGenerationAt,
            close1h=close1h, close1hAt=close1hAt,
            scripts=self._scripts, liquidityEvents=self._liquidityEvents, sweeps=self._sweeps,
            vp4h=self._vp4h, candleTags=self._candleTags))
        if changed:
            self._log(price, reactions)

    def _signature(self, reactions: tuple[PoiZone, ...]):
        '只把"位本身变了"算作新 POI: 价格波动/排序变化/区间内角色不变都不触发重编'
        zones = tuple(sorted((z.key, round(z.low, 6), round(z.high, 6), z.touches)
                             for z in reactions))
        return (zones, self._macro, self._trend4h, tuple(round(v, 6) for v in self._vp),
                self._fibUp, self._fibDown, tuple(p.id for p in self._structure.pairs),
                tuple(script.id for script in self._scripts), self._structure.trend1d)

    def _fib(self, df1d) -> tuple[tuple[float, ...], tuple[float, ...]]:
        '取最后一组已确认的日线摆动高低点做 Fib 外推'
        swingHigh, swingLow = df1d['swing_high'].dropna(), df1d['swing_low'].dropna()
        if swingHigh.empty or swingLow.empty:
            return (), ()
        hi, lo = float(swingHigh.iloc[-1]), float(swingLow.iloc[-1])
        return self.poi.fibExtensions(lo, hi) if hi > lo else ((), ())

    def _select(self, price: float) -> tuple[tuple[PoiZone, ...], tuple[PoiZone, ...]]:
        '快照支撑/阻力只收合格1D父级和次级, 按现价到区间边缘的距离排序'
        raw = [z for zones in self._levels.values() for z in zones]
        self._ladder = tuple(self._merge(raw))       # 合并后的全量位表, 供盘中破位扩展
        return reactionLists(self._structure.reactions, price)

    def _zones(self, price: float) -> tuple[PoiZone, ...]:
        'web 展示用: 每个周期按方向取距现价最近的 kShowZones 条'
        picked = []
        for tf in kTfs:
            levels = self._levels.get(tf, [])
            for side in ('S', 'R'):
                nearest = sorted((z for z in levels if z.side == side and z.state == 'fresh'),
                                 key=lambda z: abs(z.mid - price))
                picked.extend(nearest[:kShowZones])
        return tuple(picked)

    def _merge(self, levels: list[PoiZone]) -> list[PoiZone]:
        '同角色且价位几乎重合的跨周期位只留权重大的那个(不扩宽区间)'
        levels = sorted(levels, key=lambda z: (z.side, z.mid))
        merged: list[PoiZone] = []
        for zone in levels:
            prev = merged[-1] if merged else None
            if prev and prev.side == zone.side and abs(prev.mid - zone.mid) <= 0.15 * max(prev.atr, zone.atr):
                keep = prev if prev.weight >= zone.weight else zone
                merged[-1] = replace(keep, touches=prev.touches + zone.touches,
                                     weight=prev.weight + zone.weight,
                                     sources=prev.sources + zone.sources)
                continue
            merged.append(zone)
        return merged

    def _log(self, price: float, reactions: tuple[PoiZone, ...]) -> None:
        supports, resistances = reactionLists(reactions, price)
        parts = []
        for tag, zones in (('支撑', supports), ('阻力', resistances)):
            zone = zones[0] if zones else None
            if zone is None:
                parts.append(f'{tag} -')
                continue
            tier = '次级' if zone.tier == 'SECONDARY' else '1D'
            parts.append(f'{tag}[{tier}] {zone.low:.1f}~{zone.high:.1f} '
                         f'中{zone.mid:.1f} 触{zone.touches}')
        ctaSignal(f"[POI rev{self._rev}] last={price:.1f} {' | '.join(parts)}")

    @staticmethod
    def _calcTrend(frame) -> int:
        '4h 自身趋势: 收盘/EMA20/EMA50 排列 + EMA20 斜率'
        if len(frame) < 60:
            return 0
        close = frame['close'].astype(float)
        ema20 = close.ewm(span=20, adjust=False).mean()
        ema50 = close.ewm(span=50, adjust=False).mean()
        slope = float(ema20.iloc[-1] - ema20.iloc[-6])
        last = float(close.iloc[-1])
        if last > ema20.iloc[-1] > ema50.iloc[-1] and slope > 0:
            return 1
        if last < ema20.iloc[-1] < ema50.iloc[-1] and slope < 0:
            return -1
        return 0

    def _latestPrice(self) -> float | None:
        return evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcLatestPrice'], self.EX_NAME, self.perpSym)
