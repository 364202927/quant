from dataclasses import dataclass, replace
import time
from server.indicators.baseIndicators import lastValue, toFrame
from server.indicators.trend.poi import PoiZone
from server.market import eMarketId
from server.strategy.base.contractCTA import contractCTA
from server.utils import evtReturn, kEvt_Market, log, spot, swapU, warn

# 更新组: 触发周期 -> 本次要重新提取的 K线周期; 1M 只做背景, 不入 near 列表
kGroups = {'1d': ('1W', '1D'), '4h': ('4h',), '1h': ('1h',)}
kTfs = tuple(tf for group in kGroups.values() for tf in group)
kNearTfs = ('1W', '1D', '4h', '1h')   # 每周期取最近 2 个, 最多 8 个
kFetch = {'1W': 1095, '1D': 1095, '4h': 365, '1h': 90}   # 本地 5m 重采样后按天裁剪
kMinBars = {'1W': 30, '1D': 30, '4h': 20, '1h': 20}
# 离现价太远的位不进入 near(下次价格回来时会重新被选中); 1D 15% 能覆盖 50k 这类 6~7% 的日线位
kMaxNearPct = {'1W': 0.30, '1D': 0.10, '4h': 0.08, '1h': 0.04}
kMaxHalfPct = {'1W': 0.015, '1D': 0.0075, '4h': 0.005, '1h': 0.0035}
kKeepBrokenDays = {'1W': 730, '1D': 365, '4h': 180, '1h': 180}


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
    activePois: tuple[PoiZone, ...]   # 每周期最近 S/R, 不合并
    updatedAt: float
    revision: int = 0                # 只在 POI 内容变化时 +1
    trend4h: int = 0                 # -1/0/1, 4h 自身趋势(只做小权重)
    contextPois: tuple[PoiZone, ...] = ()   # 合并簇, 仅背景/止盈; MERGE=False 时为空


class poiSentinel(contractCTA):
    """币 长中周期 POI: 每个周期只更新自己的区间缓存, 发布时取每周期最近 S/R

    1d 更新 1W/1D 区间 + 宏观/VP/Fib; 4h、1h 只更新各自周期。
    POI 不合并(MERGE=False), broken 位保留观察期并由策略决定是否交易。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    MERGE = False              # 保留 merge 功能, 默认关闭

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        self.regTime(*kGroups)
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'poi': 'trend.poi',
            'vpvr': 'volume.vpvr',
            'cvd': 'volume.cvd',
            'funding': 'other.fundingBasis'})
        self.poi.delimit(volume=False, maxHalfPct=kMaxHalfPct, keepBrokenDays=kKeepBrokenDays)
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)
        self.vpvr.delimit(days=90, rolling=False)
        self.cvd.delimit(days=90)

        self._zones: dict[str, list[PoiZone]] = {}
        self._atr: dict[str, float] = {}
        self._active: dict[str, PoiZone] = {}
        self._content = None
        self._rev = 0
        self._trend4h = 0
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

    async def _update(self, key: str) -> None:
        '取本地 5m 重采样 K线 → 提取本组周期 POI →(1d)宏观/趋势 → 资金费率 → 发布'
        await self.kLine.refresh(self.perpSym)
        frames = {}
        for tf in kGroups[key]:
            pdObj = await self.kLine.getLocal(self.perpSym, timeFrame=tf, days=kFetch[tf])
            if pdObj.size() < kMinBars[tf]:
                warn(f'[poiSentinel] {tf} K线不足: {pdObj.size()}<{kMinBars[tf]}, 跳过本轮')
                return
            frames[tf] = toFrame(pdObj.getIndicators(self.atr, self.ms))
            self._zones[tf] = self.poi.zones(frames[tf], tf)
            self._atr[tf] = lastValue(frames[tf], 'atr')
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
                warn('[poiSentinel] 现货 1D K线为空, 跳过宏观更新')
                return
            slope = lastValue(toFrame(self.cvd.calculateTa(spot1d)), 'cvd_slope')
            self._macro = next((name for name, hit in (
                ('PRICE_DISCOVERY', bool(vp['is_price_discovery'].iloc[-1])),
                ('BULLISH', close > vah and slope > 0),
                ('BEARISH', close < val and slope < 0)) if hit), 'RANGE')
            self._vp = (poc, vah, val)
            swingHigh, swingLow = df1d['swing_high'].dropna(), df1d['swing_low'].dropna()
            self._fibUp, self._fibDown = (), ()
            if self._macro == 'PRICE_DISCOVERY' and not swingHigh.empty and not swingLow.empty \
                    and swingHigh.iloc[-1] > swingLow.iloc[-1]:
                hi, lo = float(swingHigh.iloc[-1]), float(swingLow.iloc[-1])
                self._fibUp = tuple(self.ms.fibTargets(lo, hi).values())
                self._fibDown = tuple(hi - (hi - lo) * ratio for ratio in (0.618, 1.0, 1.272))

        try:
            req = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcFunding'], self.EX_NAME, self.perpSym, [])
            pdFund = await req if req is not None else None
            if pdFund is not None and not pdFund.empty():
                self._funding = lastValue(toFrame(self.funding.calculateTa(pdFund)), 'funding_pct')
            else:
                warn('[poiSentinel] 资金费率数据为空, 沿用上一值')
        except Exception as exception:
            warn(f'[poiSentinel] 资金费率更新失败, 沿用上一值: {exception}')

        if len(self._zones) < len(kTfs):
            return
        price = self._latestPrice()
        if price is None:
            price = lastValue(frames[kGroups[key][-1]], 'close')
        near = self._selectNear(price)
        context = self._mergeContext() if self.MERGE else ()
        content = (near, context, self._macro, self._trend4h, self._vp, self._fibUp, self._fibDown)
        changed = content != self._content
        if changed:
            self._content = content
            self._rev += 1
        self.publishState('poiSnapshot', PoiSnapshot(
            symbol=self.BASE_COIN, macroState=self._macro,
            atr1d=self._atr['1D'], atr4h=self._atr['4h'],
            vpPoc=self._vp[0], vpVah=self._vp[1], vpVal=self._vp[2],
            fundingPct=self._funding, fibUp=self._fibUp, fibDown=self._fibDown,
            activePois=near, updatedAt=time.time(), revision=self._rev,
            trend4h=self._trend4h, contextPois=context))
        if not changed:
            return
        now = {zone.key: zone for zone in near}
        fmt = lambda z: f"{z.side}[{z.tf or ','.join(z.cycles)}] {z.low:.6g}~{z.high:.6g} " \
                        f"core={z.coreLow:.6g}~{z.coreHigh:.6g} w{z.weight:g} {z.state}"
        added = [fmt(z) for k, z in now.items() if k not in self._active]
        removed = [fmt(z) for k, z in self._active.items() if k not in now]
        updated = [f"{fmt(now[k])} <- {fmt(old)}" for k, old in self._active.items()
                   if k in now and now[k] != old]
        self._active = now
        log(f"[poiSentinel rev{self._rev} cycle[{key}]] macro={self._macro} trend4h={self._trend4h} "
            f"funding={self._funding:.2f} near={len(near)} +{added} -{removed} ~{updated}")

    def _selectNear(self, price: float) -> tuple[PoiZone, ...]:
        '每周期取最近支撑/阻力, 最多 2 个; 离现价超过该周期阈值的位不进入观察'
        out: list[PoiZone] = []
        for tf in kNearTfs:
            zones = self._zones.get(tf) or []
            if not zones:
                continue
            picked: list[PoiZone] = []
            inside = [z for z in zones if z.coreLow <= price <= z.coreHigh]
            if inside:
                picked.append(max(inside, key=lambda z: z.weight))
            below = [z for z in zones if z.coreHigh < price]
            above = [z for z in zones if z.coreLow > price]
            if below:
                z = max(below, key=lambda z: z.coreHigh)
                if abs(z.mid - price) / price <= kMaxNearPct[tf]:
                    picked.append(z)
            if above:
                z = min(above, key=lambda z: z.coreLow)
                if abs(z.mid - price) / price <= kMaxNearPct[tf]:
                    picked.append(z)
            unique = {z.key: z for z in picked}
            for z in sorted(unique.values(), key=lambda z: abs(z.mid - price))[:2]:
                out.append(replace(z, side='S' if z.mid <= price else 'R'))
        return tuple(out)

    def _mergeContext(self) -> tuple[PoiZone, ...]:
        '可选: 合并所有 fresh 位, 仅做背景/止盈; MERGE=False 时不计算'
        fresh = [z for zones in self._zones.values() for z in zones if z.state == 'fresh']
        return tuple(self.poi.merge(fresh))

    @staticmethod
    def _calcTrend(frame) -> int:
        '4h 自身趋势: 收盘/EMA20/EMA50 排列 + EMA20 斜率, 只做小权重'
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
