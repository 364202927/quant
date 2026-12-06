from __future__ import annotations
from dataclasses import dataclass
import time
import pandas as pd
from server.market import eMarketId
from server.strategy.base.contractCTA import contractCTA
from server.utils import evtReturn, kEvt_Market, log, spot, swapU


@dataclass(frozen=True)
class PoiZone:
    poiId: str
    low: float
    high: float
    mid: float
    weight: int
    kind: str  # DEFENSE_WALL / LIQUIDITY_MAGNET
    sources: tuple[tuple[str, str, float], ...]  # ((tf, srcType, center), ...)
    crowdedSide: str = ''  # LONG / SHORT / ''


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
    fibUp: tuple[float, ...]    # 向上 Fib 扩展(多头止盈候选)
    fibDown: tuple[float, ...]  # 向下 Fib 扩展(空头止盈候选)
    activePois: tuple[PoiZone, ...]
    updatedAt: float


def _classifyMacro(last, vah: float, val: float, slope: float) -> str:
    '宏观态: 创365日新高=价格发现; 站上VAH且现货CVD上行=多头; 跌破VAL且下行=空头; 其余震荡'
    if bool(last['is_price_discovery']):
        return 'PRICE_DISCOVERY'
    close = float(last['close'])
    if close > vah and slope > 0:
        return 'BULLISH'
    if close < val and slope < 0:
        return 'BEARISH'
    return 'RANGE'


class poiSentinel(contractCTA):
    """币 长中周期 POI 引擎: 1M(5)+1W(4)+1D(3) 骨架 + 可配置 4H(2)/1H(1) 合并去重

    POI 只由结构位(摆动点/巨量K/等高低)构成; VP 与 Fib 属于可插入层,
    只用于宏观判定与持仓后止盈, 不参与空仓选位。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    MERGE_TIMEFRAMES = ('1h', '4h')
    # 权重=周期可信度, 合并后累加; 总权重 >= MIN_WEIGHT 才可交易
    WEIGHTS = {'1M': 5, '1W': 4, '1D': 3, '4h': 2, '1h': 1}
    # 各周期 POI 半宽 = 自身周期 ATR × 系数(周期越长给越宽)
    HALF_ATR = {'1M': 0.20, '1W': 0.25, '1D': 0.30, '4h': 0.20, '1h': 0.25}
    MIN_WEIGHT = 3
    TOL_1D, TOL_4H = 0.30, 0.40
    BAN_TOL = 0.20        # 禁用区间的匹配容差(ATR 倍数)
    BAN_HOLD = 30 * 60    # 最短禁用时长: 价格仍在区间内时不立刻恢复(开仓瞬间必然如此)

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        # 1D 重建骨架(宏观态+主 POI), 1H/4H 只增量刷新短周期 POI
        self.regTime('1d', *self.MERGE_TIMEFRAMES)
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'vpvr': 'volume.vpvr',
            'cvd': 'volume.cvd',
            'funding': 'other.fundingBasis'})
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)
        self.vpvr.delimit(days=90, rolling=False)  # 90 天全局价值区(非滚动)
        self.cvd.delimit(days=90)

        self._macroState = 'RANGE'
        self._atr1d = 0.0
        self._vp = (0.0, 0.0, 0.0)
        self._fibUp: tuple[float, ...] = ()
        self._fibDown: tuple[float, ...] = ()
        self._poiMaster: list[PoiZone] = []
        self._banned: list[tuple[float, float, str, float]] = []  # 失效区间: (low, high, 原因, 禁用时刻)

        await self._rebuildSkeleton()
        await self._refreshActivePois()

    async def update_1d(self, tabId: str, timeKey: str) -> None:
        await self._rebuildSkeleton()

    async def update_4h(self, tabId: str, timeKey: str) -> None:
        await self._refreshActivePois()

    async def update_1h(self, tabId: str, timeKey: str) -> None:
        await self._refreshActivePois()

    # ── 1D 骨架重建 ──
    async def _rebuildSkeleton(self) -> None:
        '重扫 1M/1W/1D 结构位, 刷新宏观态/Fib/骨架; 击穿与被消费的位不再入库'
        p1m = await self.kLine.getHistory(self.perpSym, timeFrame='1M', days=750)
        p1w = await self.kLine.getHistory(self.perpSym, timeFrame='1W', days=450)
        p1d = await self.kLine.getHistory(self.perpSym, timeFrame='1D', days=365)
        spot1d = await self.kLine.getHistory(self.spotSym, timeFrame='1D', days=120)
        if p1d.empty() or len(p1d.raw()) < 30:
            return

        df1d = self._calcBase(p1d, withVp=True)
        last = df1d.iloc[-1]
        atr1d = float(last['atr'])
        poc, vah, val = float(last['poc']), float(last['vah']), float(last['val'])
        spotCvd = self.cvd.calculateTa(spot1d).raw() if not spot1d.empty() else pd.DataFrame()
        slope = float(spotCvd['cvd_slope'].iloc[-1]) if 'cvd_slope' in spotCvd else 0.0
        macro = _classifyMacro(last, vah, val, slope)

        # 各周期摆动点/巨量K转 POI, 半宽统一按各自周期 ATR(不再用 1D ATR 一刀切)
        rawZones: list[PoiZone] = []
        for tf, pdObj, bars in (('1M', p1m, 24), ('1W', p1w, 60), ('1D', p1d, 365)):
            if pdObj.empty():
                continue
            subDf = self._calcBase(pdObj).tail(bars)
            halfW = float(subDf['atr'].iloc[-1]) * self.HALF_ATR[tf]
            rawZones.extend(self._extractZones(subDf, tf, halfW, self.WEIGHTS[tf]))

        merged = self._mergeZones(rawZones, tol=self.TOL_1D * atr1d, dedupTol=0.15 * atr1d)
        before = {round(z.mid, 4) for z in self._poiMaster}
        merged = self._dropBreached(merged, df1d, atr1d, '1D')
        merged = [z for z in merged if not self._isBanned(z.mid, atr1d)]
        added = [z for z in merged if round(z.mid, 4) not in before]

        fibUp, fibDown = self._fibTargets(df1d, macro)
        self._macroState, self._atr1d = macro, atr1d
        self._vp, self._fibUp, self._fibDown = (poc, vah, val), fibUp, fibDown
        self._poiMaster = merged
        log(f"[poiSentinel 1D] macro={macro} POI={len(merged)}(新增{len(added)}) atr1d={atr1d:.2f} "
            f"禁用={len(self._banned)} vp={poc:.2f}/{vah:.2f}/{val:.2f} "
            f"新增位={[(round(z.low, 1), round(z.high, 1), z.weight) for z in added[:5]]}")

    # ── 4H/1H 增量合并与快照发布 ──
    async def _refreshActivePois(self) -> None:
        '4H: 合并 4H(可选 1H) 增量区并发布快照; 无 POI 可交易时立即重扫骨架'
        p4h = await self.kLine.getOrderFlow(self.perpSym, timeFrame='4h')
        if p4h.empty() or len(p4h.raw()) < 20:
            return
        df4h = self._calcBase(p4h)
        atr4h = float(df4h['atr'].iloc[-1])
        lastClose = float(df4h['close'].iloc[-1])
        self._consumeDeletes(atr4h)
        self._releaseBanned(lastClose)

        extra: list[PoiZone] = []
        if '4h' in self.MERGE_TIMEFRAMES:
            extra.extend(self._extractZones(df4h.tail(50), '4h', atr4h * self.HALF_ATR['4h'], self.WEIGHTS['4h']))
        if '1h' in self.MERGE_TIMEFRAMES:
            p1h = await self.kLine.getOrderFlow(self.perpSym, timeFrame='1h')
            if not p1h.empty():
                df1h = self._calcBase(p1h)
                halfW = float(df1h['atr'].iloc[-1]) * self.HALF_ATR['1h']
                extra.extend(self._extractZones(df1h.tail(48), '1h', halfW, self.WEIGHTS['1h']))

        fundingPct, crowdSide = await self._readFundingCrowd()
        merged = self._mergeZones(list(self._poiMaster) + extra, tol=self.TOL_4H * atr4h,
                                  dedupTol=0.15 * atr4h, crowdSide=crowdSide)
        merged = self._dropBreached(merged, df4h, atr4h, '4H')
        active = tuple(z for z in merged if z.weight >= self.MIN_WEIGHT and not self._isBanned(z.mid, atr4h))
        if not active:
            log(f"[poiSentinel] 4H 无可用 POI(骨架={len(self._poiMaster)}), 立即重扫骨架")
            await self._rebuildSkeleton()
            active = tuple(z for z in self._poiMaster if z.weight >= self.MIN_WEIGHT
                           and not self._isBanned(z.mid, atr4h))

        self.publishState('poiSnapshot', PoiSnapshot(
            symbol=self.BASE_COIN, macroState=self._macroState,
            atr1d=self._atr1d, atr4h=atr4h,
            vpPoc=self._vp[0], vpVah=self._vp[1], vpVal=self._vp[2],
            fundingPct=fundingPct, fibUp=self._fibUp, fibDown=self._fibDown,
            activePois=active, updatedAt=time.time()))
        log(f"[poiSentinel 4H] active={len(active)} 区间={[(round(z.low, 1), round(z.high, 1), z.weight) for z in active[:6]]} "
            f"funding={fundingPct:.2f} crowd={crowdSide}")

    # ── 失效位管理: 击穿 / 被下游消费 / 价格回到区间恢复 ──
    def _dropBreached(self, zones: list[PoiZone], df, atr: float, tf: str) -> list[PoiZone]:
        '上一根收盘在区间内、本根收盘穿出 => 该位失效(记入禁用名单), 影线刺穿不算'
        if len(df) < 2:
            return zones
        prevClose = float(df['close'].iloc[-2])
        lastClose = float(df['close'].iloc[-1])
        kept: list[PoiZone] = []
        for z in zones:
            if z.low <= prevClose <= z.high and not (z.low <= lastClose <= z.high):
                direction = '跌破' if lastClose < z.low else '涨破'
                self._ban(z.low, z.high, f'{tf}收盘{direction}(prev={prevClose:.2f} now={lastClose:.2f})', z.poiId)
                continue
            kept.append(z)
        return kept

    def _consumeDeletes(self, atr: float) -> None:
        '消费下游提交的删除请求: 骨架里能匹配到就删骨架位, 否则直接按请求区间禁用'
        req = self.readState('main', 'poiDeleteQueue') or {}
        tol = max(atr * self.BAN_TOL, 1e-9)
        for item in req.values():
            reason = item.get('reason', '下游消费')
            mid = float(item.get('mid', 0.0))
            hits = [z for z in self._poiMaster if abs(z.mid - mid) <= tol]
            if hits:
                for z in hits:
                    self._ban(z.low, z.high, reason, z.poiId)
                continue
            self._ban(float(item.get('low', mid)), float(item.get('high', mid)), reason, '下游区间')

    def _releaseBanned(self, price: float) -> None:
        '价格重新回到被禁用区间且已过最短禁用时长 => 该位恢复有效'
        now = time.time()
        for low, high, reason, bannedAt in [b for b in self._banned
                                            if b[0] <= price <= b[1] and now - b[3] >= self.BAN_HOLD]:
            self._banned.remove((low, high, reason, bannedAt))
            log(f"[poiSentinel +POI] 恢复 [{low:.2f},{high:.2f}] 原因=价格回到区间(原失效:{reason})")

    def _ban(self, low: float, high: float, reason: str, tag: str = '') -> None:
        '登记失效区间(去重)并打印原因, 供后续扫描过滤与恢复'
        if any(abs(low - old[0]) < 1e-9 and abs(high - old[1]) < 1e-9 for old in self._banned):
            return
        self._banned.append((low, high, reason, time.time()))
        log(f"[poiSentinel -POI] {tag or '区间'} [{low:.2f},{high:.2f}] 原因={reason}")

    def _isBanned(self, mid: float, atr: float) -> bool:
        '中心价落在任一禁用区间内(含容差)即视为失效'
        tol = max(atr * self.BAN_TOL, 1e-9)
        return any(low - tol <= mid <= high + tol for low, high, _, _ in self._banned)

    # ── 指标与快照辅助 ──
    def _calcBase(self, pdObj, withVp: bool = False) -> pd.DataFrame:
        '基础列: ATR + 结构(摆动/等高低/新高) + 量能分位(rvol)'
        df = self.atr.calculateTa(pdObj).raw()
        df = self.ms.calculateTa(df).raw()
        df = self.ms.volAnomalyTa(df).raw()
        return self.vpvr.calculateTa(df).raw() if withVp else df

    @staticmethod
    def _fibTargets(df1d: pd.DataFrame, macro: str) -> tuple[tuple[float, ...], tuple[float, ...]]:
        '仅在价格发现阶段生成双向 Fib: 向上扩展给多头止盈, 向下回撤给空头止盈'
        if macro != 'PRICE_DISCOVERY':
            return (), ()
        sh, sl = df1d['swing_high'].dropna(), df1d['swing_low'].dropna()
        if sh.empty or sl.empty:
            return (), ()
        hi, lo = float(sh.iloc[-1]), float(sl.iloc[-1])
        span = hi - lo
        if span <= 0:
            return (), ()
        up = tuple(lo + span * ratio for ratio in (1.272, 1.618, 2.0))
        down = tuple(hi - span * ratio for ratio in (0.618, 1.0, 1.272))
        return up, down

    async def _readFundingCrowd(self) -> tuple[float, str]:
        '资金费率分位 => (拥挤度分位, 拥挤方向)'
        req = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcFunding'], self.EX_NAME, self.perpSym, [])
        pdFund = await req if req is not None else None
        if pdFund is None or pdFund.empty():
            return 0.5, ''
        df = self.funding.calculateTa(pdFund).raw()
        pct = float(df['funding_pct'].iloc[-1])
        crowd = 'LONG' if bool(df['crowd_long'].iloc[-1]) else ('SHORT' if bool(df['crowd_short'].iloc[-1]) else '')
        return pct, crowd

    @staticmethod
    def _extractZones(df: pd.DataFrame, tf: str, halfW: float, weight: int) -> list[PoiZone]:
        zones: list[PoiZone] = []
        for _, row in df.iterrows():
            # 等高/等低=流动性磁铁(易被扫), 其余摆动点为防御墙
            if pd.notna(row.get('swing_high')):
                px = float(row['swing_high'])
                kind = 'LIQUIDITY_MAGNET' if row.get('is_eqh') else 'DEFENSE_WALL'
                zones.append(PoiZone(f"{tf}_SH", px - halfW, px + halfW, px, weight, kind, ((tf, 'SH', px),)))
            if pd.notna(row.get('swing_low')):
                px = float(row['swing_low'])
                kind = 'LIQUIDITY_MAGNET' if row.get('is_eql') else 'DEFENSE_WALL'
                zones.append(PoiZone(f"{tf}_SL", px - halfW, px + halfW, px, weight, kind, ((tf, 'SL', px),)))
            if row.get('is_huge_vol'):
                mid = float(row['huge_mid'])
                zones.append(PoiZone(f"{tf}_HV", float(row['huge_low']), float(row['huge_high']),
                                     mid, weight, 'DEFENSE_WALL', ((tf, 'HV', mid),)))
        return zones

    @staticmethod
    def _mergeZones(zones: list[PoiZone], tol: float, dedupTol: float,crowdSide: str = '') -> list[PoiZone]:
        if not zones or tol <= 0:
            return []
        buckets: list[dict] = []
        for z in sorted(zones, key=lambda x: x.mid):
            # 中心距超过 tol 就开新桶(单向聚桶, 不做全局最优聚类)
            if not buckets or abs(z.mid - buckets[-1]['mid']) >= tol:
                buckets.append({
                    'low': z.low, 'high': z.high, 'mid': z.mid,
                    'weight': z.weight, 'kind': z.kind, 'sources': list(z.sources)})
                continue
            cur = buckets[-1]
            # 同周期同类型且中心价差 < dedupTol 跳过不叠加权重
            newSrcs = [s for s in z.sources if not any(
                e[0] == s[0] and e[1] == s[1] and abs(e[2] - s[2]) < dedupTol for e in cur['sources'])]
            if not newSrcs:
                continue
            cur['low'] = min(cur['low'], z.low)
            cur['high'] = max(cur['high'], z.high)
            cur['mid'] = (cur['low'] + cur['high']) * 0.5
            cur['weight'] += z.weight
            cur['sources'].extend(newSrcs)
            # 合并档内只要含流动性磁铁, 整档按磁铁处理
            if z.kind == 'LIQUIDITY_MAGNET':
                cur['kind'] = 'LIQUIDITY_MAGNET'

        return [PoiZone(poiId=f"poi_{i}", low=b['low'], high=b['high'], mid=b['mid'],
                        weight=b['weight'], kind=b['kind'], sources=tuple(b['sources']),
                        crowdedSide=crowdSide) 
                    for i, b in enumerate(buckets)]
