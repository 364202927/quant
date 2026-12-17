from dataclasses import dataclass, field, replace
import asyncio
import math
import time
from server.indicators.baseIndicators import lastValue, toFrame
from server.indicators.trend.poi import PoiZone
from server.indicators.trend.liquidityPool import LiquidityPool
from server.indicators.trend.marketStructure import StructureEvent
from server.indicators.trend.orderBlock import OrderBlock
from server.market import eMarketId
from server.strategy.base.riskPolicy import RiskSignals, classifyRisk
from server.strategy.base.contractCTA import contractCTA
from server.strategy.monitor.poiModels import PoiPair, RiskContext
from server.strategy.monitor.poiAssembler import reactionLists
from server.strategy.monitor.structureBuilder import StructureData, structureBuilder
from server.utils import ctaSignal, ctaErr, evtReturn, kEvt_Market, spot, swapU, warn

# 更新组: 触发周期 -> 本次要重新提取的 K线周期
kGroups = {'1d': ('1W', '1D'), '4h': ('4h',), '1h': ('1h',)}
kTfs = tuple(tf for group in kGroups.values() for tf in group)
kFetch = {'1W': 1825, '1D': 1825, '4h': 730, '1h': 180}   # 本地 5m 重采样后按天裁剪
kMinBars = {'1W': 30, '1D': 30, '4h': 20, '1h': 20}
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


class poiSentinel(contractCTA):
    """水平位哨兵: 1D/4H/1H 提取平行高低点, 只发布合格1D/次级POI

    1H 收盘按现价两侧最近支撑/阻力各生成一张剧本(多/空), 对侧取最近POI目标; 生成失败必须 warn;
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
            'orderbook': 'other.orderbookEvidence',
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
        '1m 风险上下文: 5m OI/真实强平 + 1m 原始盘口; 不修改结构/不产生入场信号'
        price = self._latestPrice()
        if price is None:
            self._risk = RiskContext(trend1d=self._structure.trend1d, riskState='DATA_BLIND',
                                     fundingPct=self._funding, dataOk=False, snapshotAt=time.time())
            return
        try:
            of5 = await self.kLine.getOrderFlow(self.perpSym, timeFrame='5m')
            heat = await self.orderFlow.getHeat(self.perpSym)
        except (RuntimeError, OSError, asyncio.TimeoutError) as exception:
            ctaErr(f'[poiSentinel] 风险数据读取失败: {exception}')
            self._risk = RiskContext(trend1d=self._structure.trend1d, riskState='DATA_BLIND',
                                     fundingPct=self._funding, dataOk=False, snapshotAt=time.time())
            return
        if of5.empty() or heat.empty():
            self._risk = RiskContext(trend1d=self._structure.trend1d, riskState='DATA_BLIND',
                                     fundingPct=self._funding, dataOk=False, snapshotAt=time.time())
            return
        df5 = toFrame(of5.getIndicators(self.atr))
        self.oi.apply(df5)
        atr5m = self._num(df5, 'atr')
        close = df5['close'].astype(float)
        moveAtr = abs(close.iloc[-1] - close.shift(3).iloc[-1]) / atr5m if atr5m > 0 and len(close) > 3 else 0.0
        oiCascade = bool(df5.get('oi_cascade', False).iloc[-1]) if 'oi_cascade' in df5 else False
        liqLong, liqShort = self._last(df5, 'liq_long_vol'), self._last(df5, 'liq_short_vol')
        liqRatio = self._liqRatio(df5, liqLong + liqShort)
        depth = self.orderbook.features(toFrame(heat), self._atr.get('1h', 0.0))
        dataOk = depth.valid and not df5.empty
        riskState = classifyRisk(RiskSignals(
            fundingPct=self._funding, oiCascade=oiCascade, moveAtr=moveAtr,
            liqRatio=liqRatio, depthDrop=depth.depthDrop, dataOk=dataOk))
        alerts = tuple(name for name, hit in (
            ('FUNDING_EXTREME', self._funding >= 0.95 or self._funding <= 0.05),
            ('OI_CASCADE', oiCascade), ('DEPTH_DROP', depth.depthDrop >= 0.35),
            ('WALL_PULL', depth.wallPull >= 0.5), ('LIQ_SPIKE', liqRatio >= 2.0)) if hit)
        self._risk = RiskContext(
            trend1d=self._structure.trend1d, riskState=riskState, fundingPct=self._funding,
            fundingAge=time.time() - self._fundingAt if self._fundingAt else 0.0,
            oiCascade=oiCascade, actualLiqLong=liqLong, actualLiqShort=liqShort,
            depth=depth, alerts=alerts, snapshotAt=time.time(), dataOk=dataOk)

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
            frame = toFrame(pdObj.getIndicators(self.atr, self.ms))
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
        elif key == '1h':
            self._lastGenerationAt = time.time()
            self._generationState = 'WARN:STRUCTURE_NOT_READY'
            warn(f'[POI] 1H生成跳过: 1D/4H结构未就绪 price={price}')
        self._publish(price)

    def _applyGeneration(self, structure: StructureData, price: float) -> StructureData:
        oldIds = {pair.id for pair in self._structure.pairs}
        structure = self._mergeActive(structure)
        self._lastGenerationAt = time.time()
        if not structure.pairs:
            reasons = structure.warnings or ('NO_PAIR',)
            self._generationState = 'WARN:' + ','.join(reasons)
            for reason in reasons:
                warn(f'[POI] 1H无可用POI {reason} price={price:.1f}')
            return structure
        newPairs = tuple(pair for pair in structure.pairs if pair.id not in oldIds)
        self._generationState = 'GENERATED' if newPairs else 'ACTIVE'
        for pair in newPairs:
            ctaSignal(f'[POI] 1H剧本 {self._scriptText(pair, price)}')
        return structure

    def _mergeActive(self, structure: StructureData) -> StructureData:
        '多空各自延续: 反应端仍有效的方向保留旧剧本, 失效/消耗后才切到新目标'
        if not self._structure.pairs:
            return structure
        live = {zone.key for zone in structure.reactions}
        kept = tuple(pair for pair in self._structure.pairs if pair.reaction.key in live)
        if not kept:
            return structure
        keptSides = {pair.side for pair in kept}
        added = tuple(pair for pair in structure.pairs if pair.side not in keptSides)
        pairs = kept + added
        return replace(structure, pairs=pairs,
                       activeReactions=tuple(pair.reaction for pair in pairs), warnings=())

    @staticmethod
    def _scriptText(pair: PoiPair, price: float) -> str:
        tier = '次级' if pair.tier == 'SECONDARY' else '1D'
        target = pair.targetPois[0]
        return (f'{pair.side} 反应[{tier}] {pair.reaction.low:.1f}~{pair.reaction.high:.1f} '
                f'目标 {target.low:.1f}~{target.high:.1f} '
                f'流动性 {pair.entryLiquidity.low:.1f}~{pair.entryLiquidity.high:.1f} '
                f'price={price:.1f}')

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
            generationState=self._generationState, lastGenerationAt=self._lastGenerationAt))
        if changed:
            self._log(price, reactions)

    def _signature(self, reactions: tuple[PoiZone, ...]):
        '只把"位本身变了"算作新 POI: 价格波动/排序变化/区间内角色不变都不触发重编'
        zones = tuple(sorted((z.key, round(z.low, 6), round(z.high, 6), z.touches)
                             for z in reactions))
        return (zones, self._macro, self._trend4h, tuple(round(v, 6) for v in self._vp),
                self._fibUp, self._fibDown, tuple(p.id for p in self._structure.pairs),
                self._structure.trend1d)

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
        ctaSignal(f"[POI rev{self._rev}] price={price:.1f} {' | '.join(parts)}")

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

    @staticmethod
    def _num(frame, col: str) -> float:
        if col not in frame.columns or frame.empty:
            return 0.0
        value = float(frame[col].iloc[-1])
        return value if math.isfinite(value) else 0.0

    @staticmethod
    def _last(frame, col: str) -> float:
        return poiSentinel._num(frame, col)

    @staticmethod
    def _liqRatio(frame, current: float) -> float:
        if current <= 0:
            return 0.0
        if 'liq_long_vol' not in frame.columns or 'liq_short_vol' not in frame.columns:
            return 0.0
        values = (frame['liq_long_vol'].fillna(0.0) + frame['liq_short_vol'].fillna(0.0)).astype(float)
        base = values.iloc[-21:-1].median() if len(values) > 1 else 0.0
        return current / base if base > 0 else 0.0

    def _latestPrice(self) -> float | None:
        return evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcLatestPrice'], self.EX_NAME, self.perpSym)
