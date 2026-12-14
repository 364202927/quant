from dataclasses import dataclass, replace
import time
from server.indicators.baseIndicators import lastValue, toFrame
from server.indicators.trend.poi import PoiZone
from server.market import eMarketId
from server.strategy.base.contractCTA import contractCTA
from server.utils import ctaSignal, ctaErr, evtReturn, kEvt_Market, spot, swapU

# 更新组: 触发周期 -> 本次要重新提取的 K线周期
kGroups = {'1d': ('1W', '1D'), '4h': ('4h',), '1h': ('1h',)}
kTfs = tuple(tf for group in kGroups.values() for tf in group)
kFetch = {'1W': 1825, '1D': 1825, '4h': 730, '1h': 180}   # 本地 5m 重采样后按天裁剪
kMinBars = {'1W': 30, '1D': 30, '4h': 20, '1h': 20}
kMaxShow = 4          # 每个方向最多保留几个位: 一个周期取最近的一条, 覆盖 1W/1D/4h/1h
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
    supports: tuple[PoiZone, ...]      # 现价下方/所在的支撑, 由近到远
    resistances: tuple[PoiZone, ...]   # 现价上方/所在的阻力, 由近到远
    updatedAt: float
    revision: int = 0
    trend4h: int = 0
    price: float = 0.0
    ladder: tuple[PoiZone, ...] = ()   # 全部位(未截断), 供 mantis 盘中破位后找下一个 S/R
    zones: tuple[PoiZone, ...] = ()    # web 展示用: 各周期近价位, 带 startAt
    coin: str = ''                     # 行情页币种键, 如 binance_swap_BTCUSDT


class poiSentinel(contractCTA):
    """水平位哨兵: 每个周期提取平行高低点, 只发布现价最近的一圈 S/R

    角色由本周期收盘价决定, 只有收盘穿出区间(新低/新高)才翻转, 盘中价格穿越不改角色;
    结构位不够时再用 Fib 外推补一条。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        self._coin = f'{self.EX_NAME}_swap_{self.BASE_COIN.replace("/", "")}'
        self.regTime(*kGroups)
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'poi': 'trend.poi',
            'vpvr': 'volume.vpvr',
            'cvd': 'volume.cvd',
            'funding': 'other.fundingBasis'})
        self.poi.delimit()
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)
        self.vpvr.delimit(days=90, rolling=False)
        self.cvd.delimit(days=90)

        self._levels: dict[str, list[PoiZone]] = {}
        self._barTs: dict[str, object] = {}          # 每个周期最后一次重算的已收盘K线
        self._ladder: tuple[PoiZone, ...] = ()       # 全部合并位(未截断), 供快照/盘中扩展
        self._atr: dict[str, float] = {}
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
        '取本地 5m 重采样 K线 -> 提取本组水平位 ->(1d)宏观/趋势/Fib -> 资金费率 -> 发布'
        await self.kLine.refresh(self.perpSym)
        frames = {}
        for tf in kGroups[key]:
            pdObj = await self.kLine.getLocal(self.perpSym, timeFrame=tf, days=kFetch[tf])
            if pdObj.size() < kMinBars[tf]:
                ctaErr(f'[poiSentinel] {tf} K线不足: {pdObj.size()}<{kMinBars[tf]}, 跳过本轮')
                return
            frame = toFrame(pdObj.getIndicators(self.atr, self.ms))
            frames[tf] = frame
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
            else:
                ctaErr('[poiSentinel] 资金费率数据为空, 沿用上一值')
        except Exception as exception:
            ctaErr(f'[poiSentinel] 资金费率更新失败, 沿用上一值: {exception}')

        if len(self._levels) < len(kTfs):
            return
        price = self._latestPrice()
        if price is None:
            price = lastValue(frames[kGroups[key][-1]], 'close')
        supports, resistances = self._select(price)
        content = self._signature(supports, resistances)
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
            ladder=self._ladder, zones=self._zones(price), coin=self._coin))
        if changed:
            self._log(price, supports, resistances)

    def _signature(self, supports: tuple[PoiZone, ...], resistances: tuple[PoiZone, ...]):
        '只把"位本身变了"算作新 POI: 价格波动/排序变化/区间内角色不变都不触发重编'
        zones = tuple(sorted((z.key, round(z.low, 6), round(z.high, 6), z.touches)
                             for z in (*resistances, *supports)))
        return (zones, self._macro, self._trend4h, tuple(round(v, 6) for v in self._vp),
                self._fibUp, self._fibDown)

    def _fib(self, df1d) -> tuple[tuple[float, ...], tuple[float, ...]]:
        '取最后一组已确认的日线摆动高低点做 Fib 外推'
        swingHigh, swingLow = df1d['swing_high'].dropna(), df1d['swing_low'].dropna()
        if swingHigh.empty or swingLow.empty:
            return (), ()
        hi, lo = float(swingHigh.iloc[-1]), float(swingLow.iloc[-1])
        return self.poi.fibExtensions(lo, hi) if hi > lo else ((), ())

    def _select(self, price: float) -> tuple[tuple[PoiZone, ...], tuple[PoiZone, ...]]:
        '每个周期各取最近的一条 S/R(取合并前, 保证 4 个周期都看得到), 再按距现价排序; 缺一侧才用 Fib 补'
        raw = [z for zones in self._levels.values() for z in zones]
        self._ladder = tuple(self._merge(raw))       # 合并后的全量位表, 供盘中破位扩展
        bestS: dict[str, tuple[float, PoiZone]] = {}
        bestR: dict[str, tuple[float, PoiZone]] = {}
        for zone in raw:
            if zone.side == 'S' and zone.low <= price:
                dist = max(0.0, price - zone.high)
                if zone.tf not in bestS or dist < bestS[zone.tf][0]:
                    bestS[zone.tf] = (dist, zone)
            elif zone.side == 'R' and zone.high >= price:
                dist = max(0.0, zone.low - price)
                if zone.tf not in bestR or dist < bestR[zone.tf][0]:
                    bestR[zone.tf] = (dist, zone)
        supports = [z for _, z in sorted(bestS.values(), key=lambda item: item[0])]
        resistances = [z for _, z in sorted(bestR.values(), key=lambda item: item[0])]
        supports = list(self._fill(supports[:kMaxShow], self._fibDown, price, 'S'))
        resistances = list(self._fill(resistances[:kMaxShow], self._fibUp, price, 'R'))
        return tuple(supports), tuple(resistances)

    def _zones(self, price: float) -> tuple[PoiZone, ...]:
        'web 展示用: 每个周期按方向取距现价最近的 kShowZones 条'
        picked = []
        for tf in kTfs:
            levels = self._levels.get(tf, [])
            for side in ('S', 'R'):
                nearest = sorted((z for z in levels if z.side == side), key=lambda z: abs(z.mid - price))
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

    def _fill(self, levels: list[PoiZone], fib: tuple[float, ...], price: float, side: str) -> list[PoiZone]:
        '结构位为空(新高/新低)时用最近一条 Fib 外推位补上'
        if levels or not fib:
            return levels[:kMaxShow]
        values = [value for value in fib if (value < price if side == 'S' else value > price)]
        if not values:
            return levels[:kMaxShow]
        mid = max(values) if side == 'S' else min(values)
        atr = self._atr.get('4h') or mid * 0.01
        half = 0.15 * atr
        zone = PoiZone(low=mid - half, high=mid + half, mid=mid, weight=2, side=side,
                       kind='L' if side == 'S' else 'H', tf='Fib', state='fresh', touches=1,
                       sources=(('Fib', 'L' if side == 'S' else 'H', mid),), atr=atr)
        return [zone]

    def _log(self, price: float, supports: tuple[PoiZone, ...], resistances: tuple[PoiZone, ...]) -> None:
        atr1h = self._atr.get('1h', 0.0)
        ctaSignal(f"[POI rev{self._rev}] price={price:.1f} ATR1h={atr1h:.0f} ATR4h={self._atr.get('4h', 0.0):.0f} "
            f"macro={self._macro} trend4h={self._trend4h} funding={self._funding:.2f} "
            f"VP={self._vp[0]:.0f}/{self._vp[1]:.0f}/{self._vp[2]:.0f}")
        for tag, zones in (('阻力', resistances), ('支撑', supports)):
            for i, zone in enumerate(zones):
                flip = ' 翻' if zone.side != ('S' if zone.kind == 'L' else 'R') else ''
                ctaSignal(f"  {tag}{'*' if i == 0 else ' '} {zone.side}[{zone.tf}] "
                    f"{zone.low:.1f}~{zone.high:.1f} 中{zone.mid:.1f} 触{zone.touches} w{zone.weight:g} "
                    f"{'新' if zone.state == 'fresh' else '破'}{flip} 距{(zone.mid - price) / price:+.2%}")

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
