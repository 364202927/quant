from dataclasses import dataclass
import time
from server.indicators.baseIndicators import lastValue, toFrame
from server.indicators.trend.poi import PoiZone
from server.market import eMarketId
from server.strategy.base.contractCTA import contractCTA
from server.utils import evtReturn, kEvt_Market, log, spot, swapU

# 更新组: 触发周期 -> 本次要重新提取的 K线周期(1d 一次性带上月/周, 4h/1h 只管自己)
kGroups = {'1d': ('1M', '1W', '1D'), '4h': ('4h',), '1h': ('1h',)}
kTfs = tuple(tf for group in kGroups.values() for tf in group)
kFetch = {'1M': 750, '1W': 450, '1D': 365, '4h': 0, '1h': 0}   # >0: getHistory(days); 0: getOrderFlow
kMinBars = {'1M': 12, '1W': 30, '1D': 30, '4h': 20, '1h': 20}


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


class poiSentinel(contractCTA):
    """币 长中周期 POI: 每个周期只更新自己的区间缓存, 发布时统一合并

    1d 更新 1M/1W/1D 区间 + 宏观/VP/Fib; 4h、1h 只更新各自周期。
    load 依次调用 update_1d → update_4h → update_1h(与定时器大→小的触发顺序一致)。
    失效位由 poi 指标按"收盘穿出"无状态剔除(突破后不保留), 这里没有名单。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    MIN_WEIGHT = 3    # 合并后权重 >= 该值才发布(1D 单独即可, 4h+1h 也可)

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
        self.poi.delimit(volume=False)  # 巨量K柱暂不参与POI, 恢复时删掉这一行
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)
        self.vpvr.delimit(days=90, rolling=False)  # 90 天全局价值区(非滚动)
        self.cvd.delimit(days=90)

        self._zones: dict[str, list[PoiZone]] = {}      # 周期 -> 该周期未合并区间
        self._atr: dict[str, float] = {}                # 周期 -> 最新 ATR
        self._active: dict[str, PoiZone] = {}           # 上次发布的区间(仅日志对比)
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
        '取 K线 → 提取本组周期的 POI 缓存 →(1d)宏观 → 资金费率 → 合并发布'
        frames = {}
        for tf in kGroups[key]:
            pdObj = await (self.kLine.getHistory(self.perpSym, timeFrame=tf, days=kFetch[tf]) if kFetch[tf]
                           else self.kLine.getOrderFlow(self.perpSym, timeFrame=tf))
            if pdObj.size() < kMinBars[tf]:
                raise ValueError(f'[poiSentinel] {tf} K线不足: {pdObj.size()}<{kMinBars[tf]}')
            # 巨量K柱暂不参与: 恢复时解开下面一行, 并删掉 load 中的 volume=False
            # frames[tf] = self.ms.volAnomalyTa(pdObj.getIndicators(self.atr, self.ms)).raw()
            frames[tf] = toFrame(pdObj.getIndicators(self.atr, self.ms))   # getIndicators 返回 pdData, 下游要 DataFrame
            self._zones[tf] = self.poi.zones(frames[tf], tf)
            self._atr[tf] = lastValue(frames[tf], 'atr')

        if key == '1d':
            # 宏观态: 创365日新高=价格发现; 站上VAH且现货CVD上行=多头; 跌破VAL且下行=空头; 其余震荡
            df1d = frames['1D']
            vp = toFrame(self.vpvr.calculateTa(df1d))
            poc, vah, val, close = (lastValue(vp, col) for col in ('poc', 'vah', 'val', 'close'))
            spot1d = await self.kLine.getHistory(self.spotSym, timeFrame='1D', days=120)
            if spot1d.empty():
                raise ValueError('[poiSentinel] 现货 1D K线为空')
            slope = lastValue(toFrame(self.cvd.calculateTa(spot1d)), 'cvd_slope')
            self._macro = next((name for name, hit in (
                ('PRICE_DISCOVERY', bool(vp['is_price_discovery'].iloc[-1])),
                ('BULLISH', close > vah and slope > 0),
                ('BEARISH', close < val and slope < 0)) if hit), 'RANGE')
            self._vp = (poc, vah, val)
            # 仅价格发现阶段生成双向 Fib: 向上扩展给多头止盈, 向下回撤给空头止盈
            swingHigh, swingLow = df1d['swing_high'].dropna(), df1d['swing_low'].dropna()
            self._fibUp, self._fibDown = (), ()
            if self._macro == 'PRICE_DISCOVERY' and not swingHigh.empty and not swingLow.empty \
                    and swingHigh.iloc[-1] > swingLow.iloc[-1]:
                hi, lo = float(swingHigh.iloc[-1]), float(swingLow.iloc[-1])
                self._fibUp = tuple(self.ms.fibTargets(lo, hi).values())
                self._fibDown = tuple(hi - (hi - lo) * ratio for ratio in (0.618, 1.0, 1.272))

        req = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcFunding'], self.EX_NAME, self.perpSym, [])
        if req is None:
            raise ValueError('[poiSentinel] 资金费率订阅无返回')
        pdFund = await req
        if pdFund is None or pdFund.empty():
            raise ValueError('[poiSentinel] 资金费率数据为空')
        self._funding = lastValue(toFrame(self.funding.calculateTa(pdFund)), 'funding_pct')

        if len(self._zones) < len(kTfs):
            return  # load 首轮: 各周期还没取全, 不发布
        merged = self.poi.merge(zone for zones in self._zones.values() for zone in zones)
        active = tuple(zone for zone in merged if zone.weight >= self.MIN_WEIGHT)
        self.publishState('poiSnapshot', PoiSnapshot(
            symbol=self.BASE_COIN, macroState=self._macro,
            atr1d=self._atr['1D'], atr4h=self._atr['4h'],
            vpPoc=self._vp[0], vpVah=self._vp[1], vpVal=self._vp[2],
            fundingPct=self._funding, fibUp=self._fibUp, fibDown=self._fibDown,
            activePois=active, updatedAt=time.time()))
        # 日志: S/R 标识 + 合并周期, 如 +S[1D,4h] 64210~64480 w5; 数据结构见 PoiZone, 此处只是打印
        now = {zone.key: zone for zone in active}
        fmt = lambda z: f"{z.side}[{','.join(z.cycles)}] {z.low:.6g}~{z.high:.6g} w{z.weight}"
        added = [fmt(z) for k, z in now.items() if k not in self._active]
        removed = [fmt(z) for k, z in self._active.items() if k not in now]
        self._active = now
        log(f"[poiSentinel cycle[{key}]] macro={self._macro} funding={self._funding:.2f} active={len(active)} "
            f"+{added} -{removed}")