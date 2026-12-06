from __future__ import annotations
from dataclasses import dataclass
from typing import TYPE_CHECKING
import time
import pandas as pd
from server.market import eMarketId, kLong, kShort
from server.strategy.base.contractCTA import contractCTA, orderPlan
from server.strategy.base.testTrade import testTrade
from server.strategy.mantis.confidence import Flow, Trigger, calcConfidence, kMinConfidence
from server.utils import evtReturn, kEvt_Market, log, spot, swapU

if TYPE_CHECKING:  # 仅类型标注: POI 全部由 poiSentinel 产出, 运行期不依赖其模块
    from server.strategy.monitor.poiSentinel import PoiSnapshot, PoiZone


@dataclass(frozen=True)
class TpTarget:
    '止盈目标: mid=来源 POI 中心价(0 表示 Fib/VP/ATR 外推), 持仓后按 mid 跟随 POI 刷新'
    price: float
    mid: float = 0.0
    source: str = 'POI'


@dataclass
class Playbook:
    '1H 剧本: 到价后由 1m 价格行为扣扳机'
    planId: str
    side: str       # LONG / SHORT
    mode: str       # REVERSAL(扫损/拒绝) / BREAK(突破回踩)
    poi: PoiZone
    tp1: TpTarget
    tp2: TpTarget
    riskMult: float


@dataclass
class HoldingPos:
    plan: Playbook
    entryPrice: float
    stopPrice: float
    riskUnit: float
    openedAt: float
    tp1Px: float = 0.0
    tp2Px: float = 0.0
    movedBreakeven: bool = False
    cascadeLocked: bool = False
    tp1Handled: bool = False
    tp1Peak: float = 0.0
    invalid1hCount: int = 0


# (方向, 模式) => 剧本 ID
kPlanIds = {
    (kLong, 'REVERSAL'): 'LONG_AT_S1',
    (kShort, 'BREAK'): 'SHORT_BREAK_S1',
    (kShort, 'REVERSAL'): 'SHORT_AT_R1',
    (kLong, 'BREAK'): 'LONG_BREAK_R1',
}


def _breakFlowOk(side: str, pImb: float, sImb: float) -> bool:
    '突破单 1m 硬门槛: 永续主动失衡顺势, 现货不明确反向'
    if side == kLong:
        return pImb > 0.15 and sImb >= -0.10
    return pImb < -0.15 and sImb <= 0.10


def _poiKey(poi: PoiZone) -> str:
    'POI 稳定键: 用中心价而非 poiId(poiId 每次合并重排, 不能跨刷新追踪同一个位)'
    return f"{poi.mid:.2f}"


class main(contractCTA, testTrade):
    """Mantis V1.5: 1H 剧本编译 + 盘整钝化 + 三态执行机(IDLE/READY/HOLDING)

    POI(含 1H 层)几何全部来自 poiSentinel 快照, 本类只做剧本/触发/持仓管理, 不修改 POI。
    继承 testTrade 做模拟下单: 接口与 realTrade 一致, 成交直接进 testTrade 订单记录。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    RISK_STYLE = 'medium'
    SNAP_MAX_AGE = 5 * 3600
    PAPER_EQUITY = 1000.0          # 交易所未激活(取不到净值)时的模拟本金
    MIN_CONFIDENCE = kMinConfidence
    LOW_CONF_WAIT = 15 * 60        # 低置信反复触碰的等待上限, 到期判定该位失效
    READY_TIMEOUT = 35 * 60        # 到价后一直无任何信号 => 本轮钝化(不删位)

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        self.settingContract(self.EX_NAME, self.perpSym)
        # 1h 编译剧本 / 5m 基础指标 / 1m 触发 / 15s 巡检 / 5s 级联 / 1s 盯盘
        self.regTime('1h', '5m', '1m', '15s', '5s', '1s')
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'cvd': 'volume.cvd',
            'oi': 'volume.openInterest',
            'pa': 'other.priceAction'})
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)

        # 模拟下单: 有交易所净值就用真实净值, 交易所未激活才用配置本金
        self._paperEquity = self._realEquity() or self.PAPER_EQUITY
        self.initPaper(self._paperEquity)

        self.state = 'IDLE'  # IDLE(巡航) / READY(到价待触发) / HOLDING(持仓)
        self.snap: PoiSnapshot | None = None
        self.playbooks: list[Playbook] = []
        self.activePoiKey = ''
        self.readySince = 0.0
        self.lowConfSince = 0.0
        self.holding: HoldingPos | None = None

        self.exhaustedPois: set[str] = set()
        self.deletedPois: dict[str, dict] = {}
        self.zoneCooldown: dict[str, float] = {}
        self.cascadeSide = ''
        self.cascadeUntil = 0.0

        self.atr1h = 0.0
        self.atr5m = 0.0
        self.move3m = 0.0
        self.df5m = pd.DataFrame()
        self.last1mTs = None
        self.new1hFlag = False
        self.lastMacroFlowOk = True
        self._coldStarted = False

    # ── 1H 剧本编译 ──
    async def update_1h(self, tabId: str, timeKey: str) -> None:
        '读快照 + 1H 量价, 编译 4 个方向的剧本, 并复核持仓前提是否仍成立'
        snap = self.readState('poiSentinel', 'poiSnapshot', maxAgeSec=self.SNAP_MAX_AGE)
        if snap is None:
            log('[mantis] 未取到 poiSentinel 快照, 本轮不编译剧本')
            return
        perp1h = await self.kLine.getOrderFlow(self.perpSym, timeFrame='1h')
        spot1h = await self.kLine.getOrderFlow(self.spotSym, timeFrame='1h')
        if perp1h.empty() or spot1h.empty():
            return

        df = self.atr.calculateTa(perp1h).raw()
        self.cvd.apply(df, useTa=True)
        sDf = self.cvd.calculateTa(spot1h).raw()

        self.atr1h = float(df['atr'].iloc[-1])
        self.snap = snap
        price = float(df['close'].iloc[-1])
        # pImb=永续主动失衡, sImb=现货失衡(现货不反向才算顺势), dOi=持仓量变化(取 5m 基准帧的 1h 口径)
        flow = Flow(pImb=float(df['delta_imb'].iloc[-1]),
                    sImb=float(sDf['delta_imb'].iloc[-1]), dOi=self._dOi('1h'))

        # 新 1H 重置钝化: 只放开重新进场的资格, POI 区间本身不动(几何归 poiSentinel)
        self.exhaustedPois.clear()
        self.playbooks = self._buildPlaybooks(snap, snap.activePois, flow, price)
        self._refreshHoldingTps(snap)
        self._coldStarted = True
        self.new1hFlag = True

        if self.holding is not None:
            side, mode = self.holding.plan.side, self.holding.plan.mode
            self.lastMacroFlowOk = bool(self._macroGate(side, mode, snap)) and self._flowOk(side, mode, flow)
        elif self.state == 'READY' and not any(_poiKey(p.poi) == self.activePoiKey for p in self.playbooks):
            self._toIdle()
        log(f"[mantis 1H] 剧本={[(p.planId, round(p.poi.mid, 1)) for p in self.playbooks]} "
            f"macro={snap.macroState} atr1h={self.atr1h:.2f} price={price:.2f}")

    def _buildPlaybooks(self, snap: PoiSnapshot, pois: tuple[PoiZone, ...],
                        flow: Flow, price: float) -> list[Playbook]:
        '选价 => 为 S1/R1 各生成 反转/突破 两个剧本 => 过宏观与资金流闸门 => 消解双向模糊'
        if not pois or price <= 0:
            return []
        # 现价落在 POI 内则以其为基准(上半部当支撑, 下半部当阻力), 否则取上下最近位
        inside = [p for p in pois if p.low <= price <= p.high]
        s1 = max((p for p in pois if p.high < price), key=lambda p: p.high, default=None)
        r1 = min((p for p in pois if p.low > price), key=lambda p: p.low, default=None)
        if inside:
            mainPoi = max(inside, key=lambda p: p.weight)
            s1 = mainPoi if price >= mainPoi.mid else s1
            r1 = mainPoi if price < mainPoi.mid else r1

        cands: list[tuple[str, str, PoiZone]] = []
        if s1 is not None:
            cands.extend([(kLong, 'REVERSAL', s1), (kShort, 'BREAK', s1)])
        if r1 is not None:
            cands.extend([(kShort, 'REVERSAL', r1), (kLong, 'BREAK', r1)])

        byPoi: dict[str, list[Playbook]] = {}
        for side, mode, poi in cands:
            riskMult = self._macroGate(side, mode, snap)
            if not riskMult or not self._flowOk(side, mode, flow):
                continue
            tp1, tp2 = self._targets(side, poi, pois, snap, price)
            planId = kPlanIds[(side, mode)]
            byPoi.setdefault(poi.poiId, []).append(
                Playbook(planId, side, mode, poi, tp1, tp2, riskMult))

        # 同一 POI 上多空两个方向同时成立, 且 CVD 与 OI 背离(平仓驱动) => 整组撤销
        diverged = abs(flow.pImb) > 0.10 and flow.dOi < -0.005
        result: list[Playbook] = []
        for items in byPoi.values():
            if len({p.side for p in items}) == 2 and diverged:
                log(f"[mantis] POI {items[0].poi.mid:.2f} 双向成立且量价背离, 撤销 "
                    f"{[p.planId for p in items]}")
                continue
            result.extend(items)
        return result

    def _targets(self, side: str, base: PoiZone, pois: tuple[PoiZone, ...],
                 snap: PoiSnapshot, price: float) -> tuple[TpTarget, TpTarget]:
        '止盈候选: 现价与 POI 之外的前方位(结构 POI 边界 ∪ Fib 双向扩展 ∪ VP 三线), 不足按 ATR4H 外推'
        isLong = side == kLong
        # 目标必须在"现价之外且 POI 之外", 否则会算出低于入场价的 TP1
        refHigh = max(base.high, price)
        refLow = min(base.low, price)
        extras = (*snap.fibUp, *snap.fibDown, snap.vpPoc, snap.vpVah, snap.vpVal)
        if isLong:
            rows = [(z.low, z.mid) for z in pois if z.low > refHigh]
            rows += [(f, 0.0) for f in extras if f > refHigh]
        else:
            rows = [(z.high, z.mid) for z in pois if z.high < refLow]
            rows += [(f, 0.0) for f in extras if 0 < f < refLow]
        rows.sort(reverse=not isLong)
        if not rows:
            edge, sign = (refHigh, 1.0) if isLong else (refLow, -1.0)
            return (TpTarget(edge + sign * snap.atr4h * 2.5, 0.0, 'ATR'),
                    TpTarget(edge + sign * snap.atr4h * 4.5, 0.0, 'ATR'))
        tp1 = TpTarget(rows[0][0], rows[0][1], 'POI' if rows[0][1] else 'EXT')
        if len(rows) > 1:
            return tp1, TpTarget(rows[1][0], rows[1][1], 'POI' if rows[1][1] else 'EXT')
        sign = 1.0 if isLong else -1.0
        return tp1, TpTarget(tp1.price + sign * snap.atr4h * 2.0, 0.0, 'ATR')

    def _macroGate(self, side: str, mode: str, snap: PoiSnapshot) -> float:
        '宏观闸门: 震荡不追突破, 价格发现不摸顶空, 费率极端不追同向拥挤; 返回风险倍数, 0=禁用'
        macro, funding = snap.macroState, snap.fundingPct
        if macro == 'RANGE' and mode == 'BREAK':
            return 0.0
        if macro == 'PRICE_DISCOVERY' and side == kShort and mode == 'REVERSAL':
            return 0.0
        if mode == 'BREAK' and side == kShort and funding < 0.05:
            return 0.0
        if mode == 'BREAK' and side == kLong and funding > 0.95:
            return 0.0
        if (macro in ('BULLISH', 'PRICE_DISCOVERY') and side == kLong) or (macro == 'BEARISH' and side == kShort):
            return 1.2
        return 1.0 if macro == 'RANGE' else 0.5

    @staticmethod
    def _flowOk(side: str, mode: str, flow: Flow) -> bool:
        '资金流闸门: 突破单需主动失衡顺势+现货不反向+增仓; 反转单只排除对手方巨量增仓推进'
        if mode == 'BREAK':
            if side == kLong:
                return flow.pImb > 0.10 and flow.sImb >= -0.10 and flow.dOi >= 0
            return flow.pImb < -0.10 and flow.sImb <= 0.10 and flow.dOi >= 0
        if side == kLong:
            return not (flow.pImb < -0.35 and flow.dOi > 0.01)
        return not (flow.pImb > 0.35 and flow.dOi > 0.01)

    def _refreshHoldingTps(self, snap: PoiSnapshot) -> None:
        '持仓止盈锚定 POI: 来源 POI 仍在则跟随其边界, 且只允许向有利方向移动'
        pos = self.holding
        if pos is None:
            return
        isLong = pos.plan.side == kLong
        tol = max(snap.atr4h * 0.2, 1e-9)
        for attr, target in (('tp1Px', pos.plan.tp1), ('tp2Px', pos.plan.tp2)):
            if not target.mid:
                continue
            zone = next((z for z in snap.activePois if abs(z.mid - target.mid) <= tol), None)
            if zone is None:
                continue
            edge = zone.low if isLong else zone.high
            cur = getattr(pos, attr)
            setattr(pos, attr, max(cur, edge) if isLong else min(cur, edge))

    # ── 5m 基础指标 / 5s 级联 ──
    async def update_5m(self, tabId: str, timeKey: str) -> None:
        perp5m = await self.kLine.getOrderFlow(self.perpSym, timeFrame='5m')
        if perp5m.empty():
            return
        df = self.atr.calculateTa(perp5m).raw()
        self.oi.apply(df)
        self.df5m = df
        self.atr5m = float(df['atr'].iloc[-1])

    async def update_5s(self, tabId: str, timeKey: str) -> None:
        if not self._coldStarted:
            await self.update_1h('cold', '1h')
        if self.df5m.empty or self.atr5m <= 0:
            return
        # 级联探测: 5m 内 OI 骤降 >1.5% 且 3m 位移 >2 ATR5m => 去杠杆踩踏, 记录 3 分钟方向
        now = time.time()
        if self._dOi('5m') < -0.015 and abs(self.move3m) > 2.0 * self.atr5m:
            self.cascadeSide = kLong if self.move3m > 0 else kShort
            self.cascadeUntil = now + 180.0
            log(f"[mantis CASCADE] side={self.cascadeSide} move3m={self.move3m:.2f} dOi5m={self._dOi('5m'):.3f}")
            return
        if now >= self.cascadeUntil:
            self.cascadeSide = ''

    def _dOi(self, label: str) -> float:
        '从 5m 基准帧取持仓量变化(1h=12根5m, 5m=1根); 未就绪返回 0'
        col = f'delta_oi_{label}'
        if self.df5m.empty or col not in self.df5m.columns:
            return 0.0
        value = self.df5m[col].iloc[-1]
        return float(value) if pd.notna(value) else 0.0

    # ── 1m 触发与置信闸门 ──
    async def update_1m(self, tabId: str, timeKey: str) -> None:
        '仅在 READY 态按 1m 收盘找信号: 亚型匹配 => 级联/流硬门槛 => 置信度 => 下单'
        if self.state != 'READY' or self.df5m.empty or self.snap is None or self.isSleeping():
            return
        perp1m = await self.kLine.getCandles(self.perpSym, timeFrame='1m')
        spot1m = await self.kLine.getCandles(self.spotSym, timeFrame='1m')
        if perp1m.empty() or spot1m.empty():
            return

        barTs = perp1m.raw()['candle_begin_time'].iloc[-1]
        if barTs == self.last1mTs:
            return  # Bar 级去重
        self.last1mTs = barTs

        df1m = self.ms.volAnomalyTa(perp1m).raw()
        df1m = self.pa.calculateTa(df1m).raw()
        self.cvd.apply(df1m, useTa=True)
        sDf1m = self.cvd.calculateTa(spot1m).raw()
        self.move3m = float(df1m['move_3m'].iloc[-1]) if pd.notna(df1m['move_3m'].iloc[-1]) else 0.0

        plans = [p for p in self.playbooks if _poiKey(p.poi) == self.activePoiKey]
        trigger = self._matchSubtype(plans, df1m)
        if trigger is None:
            return
        if self.cascadeSide and self.cascadeSide != trigger.plan.side:
            log(f"[mantis SKIP] {trigger.plan.planId} 级联反向 cascade={self.cascadeSide}")
            return
        if trigger.plan.mode == 'BREAK':
            pImb = float(df1m['delta_imb'].iloc[-1])
            sImb = float(sDf1m['delta_imb'].iloc[-1])
            if not _breakFlowOk(trigger.plan.side, pImb, sImb):
                log(f"[mantis SKIP] {trigger.plan.planId} 1m突破流出局 pImb={pImb:.2f} sImb={sImb:.2f}")
                return

        flow = Flow(pImb=float(df1m['delta_imb'].iloc[-1]),
                    sImb=float(sDf1m['delta_imb'].iloc[-1]), dOi=self._dOi('5m'))
        conf, parts = calcConfidence(trigger, flow, trigger.plan.poi, self.snap.macroState)
        now = time.time()

        if conf < self.MIN_CONFIDENCE:
            self.lowConfSince = self.lowConfSince or now
            log(f"[mantis WEAK] {trigger.plan.planId} 亚型={trigger.subtype} 置信={conf:.0%} "
                f"{parts} 已等={(now - self.lowConfSince) / 60:.0f}min")
            if now - self.lowConfSince >= self.LOW_CONF_WAIT:
                self._retirePoi(trigger.plan.poi, f'低置信 {conf:.0%} 反复触碰')
                self._toIdle()
            return

        entry = float(df1m['close'].iloc[-1])
        stopPx = self._calcStopPrice(trigger, self.atr5m)
        self._feedPaper(entry)
        order = self.openByRisk(orderPlan(trigger.plan.side, entry, stopPx,
                                          trigger.plan.tp1.price, trigger.plan.riskMult))
        if order is None:
            log(f"[mantis BLOCK] {trigger.plan.planId} 风控拦截 entry={entry:.2f} stop={stopPx:.2f} "
                f"tp1={trigger.plan.tp1.price:.2f} rr不足或仓位为0")
            return
        self.holding = HoldingPos(trigger.plan, entry, stopPx, order['riskUnit'], now,
                                  tp1Px=trigger.plan.tp1.price, tp2Px=trigger.plan.tp2.price)
        self.state = 'HOLDING'
        self.lowConfSince = 0.0
        log(f"[mantis OPEN] {trigger.plan.planId} 亚型={trigger.subtype} 置信={conf:.0%} {parts} "
            f"entry={entry:.2f} stop={stopPx:.2f} tp1={trigger.plan.tp1.price:.2f} "
            f"tp2={trigger.plan.tp2.price:.2f} rr={order['rr']:.2f} lv={order['lv']} "
            f"notional={order['notional']:.2f}")
        # 剧本已被触发 => 该位消费掉, 避免同位置反复开仓
        self._retirePoi(trigger.plan.poi, '已触发消费')

    def _matchSubtype(self, plans: list[Playbook], df1m: pd.DataFrame) -> Trigger | None:
        '按剧本模式匹配 1m 亚型: 突破用回踩站稳, 反转用扫损收回/未触即转'
        last = df1m.iloc[-1]
        rvolPct = float(last.get('rvol_pct') or 0.0)
        for plan in plans:
            rng = (plan.poi.low, plan.poi.high)
            if plan.mode == 'BREAK':
                if self.pa.checkBreakRetest(df1m, self.df5m, rng, self.atr5m, plan.side):
                    return Trigger(plan, 'BREAK', 0.0, rvolPct)
                continue
            swept, extreme = self.pa.checkSweep(df1m, rng, self.atr5m, plan.side)
            if swept:
                return Trigger(plan, 'SWEEP', extreme, rvolPct)
            # 未触即转只允许防御墙, 流动性磁铁必须走扫损
            if plan.poi.kind == 'DEFENSE_WALL' and self.pa.checkReject(df1m, rng, plan.side):
                return Trigger(plan, 'REJECT', 0.0, rvolPct)
        return None

    @staticmethod
    def _calcStopPrice(trigger: Trigger, atr5m: float) -> float:
        '结构止损: 扫过极值挂极值外侧, 否则挂 POI 边界外侧'
        isLong = trigger.plan.side == kLong
        if trigger.extreme > 0:
            return trigger.extreme - 0.3 * atr5m if isLong else trigger.extreme + 0.3 * atr5m
        return trigger.plan.poi.low - 0.5 * atr5m if isLong else trigger.plan.poi.high + 0.5 * atr5m

    # ── 15s 持仓巡检 ──
    async def update_15s(self, tabId: str, timeKey: str) -> None:
        pos = self.holding
        if pos is None:
            return
        price = self._latestPrice()
        if price is None:
            return

        rMult = self._rMult(pos, price)
        elapsed = time.time() - pos.openedAt

        # 2) 首次达 1.5R 推保本(+双边手续费缓冲)
        if not pos.movedBreakeven and rMult >= 1.5:
            pos.movedBreakeven = True
            pad = pos.entryPrice * 0.0012
            pos.stopPrice = (pos.entryPrice + pad) if pos.plan.side == kLong else (pos.entryPrice - pad)
            self.amendStop(self.perpSym, pos.plan.side, pos.stopPrice)
            log(f"[mantis 保本] {pos.plan.planId} R={rMult:.2f} stop={pos.stopPrice:.2f}")

        # 3) 8H 死水时间止损
        if elapsed >= 8 * 3600 and abs(rMult) <= 0.5:
            self._feedPaper(price)
            self.closePos(self.perpSym, pos.plan.side, 'bet:100', orderBook=-1, lv=self.leverage)
            log(f"[mantis 死水平仓] {pos.plan.planId} 持仓={elapsed / 3600:.1f}h R={rMult:.2f}")
            self._finishPos(rMult < 0)
            return

        # 4) 连续 2 根 1H 前提失效减仓 50%(每根 1H 只判一次)
        if self.new1hFlag:
            self.new1hFlag = False
            pos.invalid1hCount = 0 if self.lastMacroFlowOk else (pos.invalid1hCount + 1)
            if pos.invalid1hCount >= 2:
                self._feedPaper(price)
                self.closePos(self.perpSym, pos.plan.side, 'bet:50', orderBook=-1, lv=self.leverage)
                log(f"[mantis 前提失效减仓] {pos.plan.planId} 连续2根1H失效, 减仓50%")
                pos.invalid1hCount = 0

    # ── 1s 巡航 / 接近带 / 持仓守卫 ──
    def update_1s(self, tabId: str, timeKey: str) -> None:
        price = self._latestPrice()
        if price is None or self.atr1h <= 0:
            return
        self._feedPaper(price)
        if self.state == 'HOLDING':
            self._guardStops(price)
            return
        if self.isSleeping():
            return
        if self.state == 'IDLE':
            self._scanIdle(price)
            return
        self._scanReady(price)

    def _scanIdle(self, price: float) -> None:
        '巡航: 价格进入任一未钝化 POI 的接近带 => 转 READY 并锁定该位(按中心价)'
        band = 0.5 * self.atr1h
        now = time.time()
        for plan in self.playbooks:
            key = _poiKey(plan.poi)
            if key in self.exhaustedPois or now < self.zoneCooldown.get(key, 0.0):
                continue
            if (plan.poi.low - band) <= price <= (plan.poi.high + band):
                self.state = 'READY'
                self.activePoiKey = key
                self.readySince = now
                self.lowConfSince = 0.0
                log(f"[mantis READY] poi={plan.poi.poiId} 区间=[{plan.poi.low:.2f},{plan.poi.high:.2f}] "
                    f"price={price:.2f} 剧本={[p.planId for p in self.playbooks if _poiKey(p.poi) == key]}")
                return

    def _scanReady(self, price: float) -> None:
        'READY: 离开接近带退出 / 滞留满 READY_TIMEOUT 钝化该位'
        plans = [p for p in self.playbooks if _poiKey(p.poi) == self.activePoiKey]
        if not plans:
            self._toIdle()
            return
        poi = plans[0].poi
        band = 0.5 * self.atr1h
        if price < (poi.low - band) or price > (poi.high + band):
            self.exhaustedPois.discard(self.activePoiKey)
            self._toIdle()
            return
        if (time.time() - self.readySince) >= self.READY_TIMEOUT:
            self.exhaustedPois.add(self.activePoiKey)
            log(f"[mantis 钝化] poi={poi.poiId} 停留{(time.time() - self.readySince) / 60:.0f}min 无信号")
            self._toIdle()

    def _guardStops(self, price: float) -> None:
        '1s 止损守卫: testTrade.checkStops 模拟交易所 STOP_MARKET, 被触发即收尾'
        pos = self.holding
        if pos is None:
            return
        if not self.checkStops(price):
            self._onHolding1s(price)
            return
        rMult = self._rMult(pos, price)
        log(f"[mantis STOP] {pos.plan.planId} price={price:.2f} stop={pos.stopPrice:.2f} R={rMult:.2f}")
        self._finishPos(rMult < 0)

    def _onHolding1s(self, price: float) -> None:
        '持仓盯盘: 反向级联应急 > 顺向级联锁利 > TP1 处理'
        pos = self.holding
        if pos is None or self.atr5m <= 0:
            return
        side = pos.plan.side
        rMult = self._rMult(pos, price)

        # 1) 反向级联应急: 平 50% + 推保本(只做一次)
        if self.cascadeSide and self.cascadeSide != side and abs(self.move3m) > 1.5 * self.atr5m:
            if not pos.movedBreakeven:
                pos.movedBreakeven = True
                pos.stopPrice = pos.entryPrice
                self.closePos(self.perpSym, side, 'bet:50', orderBook=-1, lv=self.leverage)
                self.amendStop(self.perpSym, side, pos.stopPrice)
                log(f"[mantis 反向级联] {pos.plan.planId} R={rMult:.2f} 平50% 推保本 {pos.stopPrice:.2f}")
                return

        # 2) 顺向级联锁利(防重入): 浮盈 >= 1.5R -> 平 40% + 止损推至 1.0R
        if self.cascadeSide == side and rMult >= 1.5 and not pos.cascadeLocked:
            pos.cascadeLocked = True
            lockPx = (pos.entryPrice + 1.0 * pos.riskUnit) if side == kLong else (pos.entryPrice - 1.0 * pos.riskUnit)
            pos.stopPrice = lockPx
            self.closePos(self.perpSym, side, 'bet:40', orderBook=-1, lv=self.leverage)
            self.amendStop(self.perpSym, side, lockPx)
            log(f"[mantis 顺向级联锁利] {pos.plan.planId} R={rMult:.2f} 平40% 锁1.0R {lockPx:.2f}")
            return

        # 3) 触及 TP1 分支: 未到过 TP1 且无峰值记录则继续持有
        hitTp1 = (price >= pos.tp1Px) if side == kLong else (price <= pos.tp1Px)
        if not hitTp1 and pos.tp1Peak == 0.0:
            return
        pos.tp1Peak = max(pos.tp1Peak, price) if side == kLong else (min(pos.tp1Peak, price) if pos.tp1Peak else price)
        pullback = (pos.tp1Peak - price) if side == kLong else (price - pos.tp1Peak)

        # 丝滑击穿 TP1 超 0.5*ATR_5m -> 不止盈, 止损推至 TP1 边界锁利
        brokeClean = ((price - pos.tp1Px) > 0.5 * self.atr5m) if side == kLong else ((pos.tp1Px - price) > 0.5 * self.atr5m)
        if brokeClean and not pos.tp1Handled:
            pos.tp1Handled = True
            pos.stopPrice = pos.tp1Px
            self.amendStop(self.perpSym, side, pos.stopPrice)
            log(f"[mantis 丝滑击穿] {pos.plan.planId} 止损推至TP1 {pos.stopPrice:.2f}")
            return
        # 刺穿后反包收回超 0.6*ATR_5m -> 全平 + 45 分钟同区间冷却
        if pullback > 0.6 * self.atr5m and not hitTp1:
            self.closePos(self.perpSym, side, 'bet:100', orderBook=-1, lv=self.leverage)
            log(f"[mantis 反包全平] {pos.plan.planId} 回吐={pullback:.2f} R={rMult:.2f}")
            self._finishPos(rMult < 0, cooldownKey=_poiKey(pos.plan.poi))
            return
        # 遇阻回撤超 0.3*ATR_5m -> 平 50% 留底仓博弈 TP2
        if not pos.tp1Handled and pullback > 0.3 * self.atr5m:
            pos.tp1Handled = True
            self.closePos(self.perpSym, side, 'bet:50', orderBook=-1, lv=self.leverage)
            log(f"[mantis TP1减仓] {pos.plan.planId} 回撤={pullback:.2f} 平50%")

    # ── 收尾与辅助 ──
    def _retirePoi(self, poi: PoiZone, reason: str) -> None:
        '请求下游删除该 POI(进入 poiSentinel 禁用名单), 并本地钝化避免重复武装'
        self.exhaustedPois.add(_poiKey(poi))
        self.deletedPois[f"{poi.mid:.2f}"] = {'mid': poi.mid, 'low': poi.low, 'high': poi.high,
                                              'reason': reason, 'at': time.time()}
        self.publishState('poiDeleteQueue', dict(self.deletedPois))
        log(f"[mantis DELETE-REQ] poi={poi.poiId} 区间=[{poi.low:.2f},{poi.high:.2f}] 原因={reason}")

    def _finishPos(self, isLoss: bool, cooldownKey: str = '') -> None:
        '平仓收尾: 可选同区间冷却 + 连亏结算 + 回到巡航'
        if cooldownKey:
            self.zoneCooldown[cooldownKey] = time.time() + 45 * 60
        self.onTradeClosed(isLoss)
        self.holding = None
        self._toIdle()

    def _toIdle(self) -> None:
        self.state = 'IDLE'
        self.activePoiKey = ''
        self.lowConfSince = 0.0

    def _feedPaper(self, price: float) -> None:
        '模拟载体喂价: testTrade 按该价即时成交(接口与 realTrade 一致)'
        self.feed(price, int(time.time() // 60))

    def _realEquity(self) -> float:
        '交易所真实净值(未激活/无数据时为 0)'
        return contractCTA.equity(self)

    def equity(self) -> float:
        '以损定仓的净值口径: 优先交易所真实净值, 未激活才用模拟本金'
        return self._realEquity() or self._paperEquity

    def _latestPrice(self) -> float | None:
        return evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcLatestPrice'], self.EX_NAME, self.perpSym)

    @staticmethod
    def _rMult(pos: HoldingPos, price: float) -> float:
        '当前浮盈折算成 R 倍数(1R = 开仓时的止损距离)'
        diff = (price - pos.entryPrice) if pos.plan.side == kLong else (pos.entryPrice - price)
        return diff / pos.riskUnit if pos.riskUnit > 0 else 0.0
