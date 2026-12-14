from __future__ import annotations
from typing import TYPE_CHECKING
import time
import pandas as pd
from server.indicators.baseIndicators import lastValue, toFrame
from server.indicators.trend.poi import PoiZone
from server.market import eMarketId, kLong, kShort
from server.strategy.base.contractCTA import contractCTA, orderPlan
from server.strategy.base.testTrade import testTrade
from server.strategy.mantis.confidence import Flow, calcScore, flowOk, kMinScore, macroAlign, makeFlow
from server.strategy.mantis.models import HoldingPos, Playbook, TpTarget, Trigger
from server.strategy.mantis.report import closeText, openText, planText, triggerText, zoneText
from server.utils import ctaSignal, ctaOrder, ctaErr, evtReturn, kEvt_Market, spot, swapU
from server.utils.science import kRoundTripRate

if TYPE_CHECKING:  # 类型标注: 快照来自 poiSentinel
    from server.strategy.monitor.poiSentinel import PoiSnapshot

kRiskMult = {1: 1.2, 0: 1.0, -1: 0.5}   # 宏观一致度 => 风险倍数
kDropSec = 90 * 60                      # 消费/突破/低分丢弃的同区间冷却, 到期后价格回来可重新观察


def _sameZone(low: float, high: float, poi: PoiZone) -> bool:
    '两个区间重叠超过较窄者一半 => 判为同一个位(边界随ATR微调不算换了位)'
    overlap = min(high, poi.high) - max(low, poi.low)
    return overlap > 0.5 * min(high - low, poi.width)


class mantisCTA(contractCTA, testTrade):
    """Mantis V2: 水平位 -> 交易计划(方向/止损/下个POI止盈) -> 1m触发 -> 大胆持仓

    剧本只取"现价最近的支撑/阻力": 每个位给两张计划(位内反转 + 穿越回踩), 方向由位的角色决定,
    止损放位外侧, 止盈是交易方向上的下一个位。持仓只认结构止损/TP/极端事件, 不再 1.5R 归零。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    RISK_STYLE = 'medium'
    SNAP_MAX_AGE = 5 * 3600
    PAPER_EQUITY = 1000.0          # 交易所未激活(取不到净值)时的模拟本金
    MIN_SCORE = kMinScore
    LOW_CONF_WAIT = 15 * 60        # 低分反复触碰的等待上限, 到期丢弃该位
    READY_TIMEOUT = 35 * 60        # 到价后一直无任何信号 => 本轮钝化(不丢位)
    FUNDING_HOT, FUNDING_COLD = 0.95, 0.05   # 资金费率分位极端: 反向持仓离场

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        self.settingContract(self.EX_NAME, self.perpSym)
        # 1h 资金流+剧本 / 5m 基础指标 / 1m 触发 / 15s 特殊离场 / 5s 级联 / 1s 盯盘
        self.regTime('1h', '5m', '1m', '15s', '5s', '1s')
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'poi': 'trend.poi',
            'cvd': 'volume.cvd',
            'oi': 'volume.openInterest',
            'pa': 'other.priceAction'})
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)

        # 模拟下单: 有交易所净值就用真实净值, 交易所未激活才用配置本金
        self._paperEquity = self._realEquity() or self.PAPER_EQUITY
        self.initPaper(self._paperEquity)

        self.state = 'IDLE'  # IDLE(巡航) / READY(到价待触发) / HOLDING(持仓)
        self.snap: PoiSnapshot | None = None
        self.flow1h: Flow | None = None
        self.pois: list[PoiZone] = []      # 本地位表: 新快照时重置, 盘中破位只追加不删除
        self.playbooks: list[Playbook] = []
        self.dirty = False
        self.compiledPrice = 0.0
        self.pendingSnap: PoiSnapshot | None = None
        self.activePoiKey = ''
        self.readyFrom = ''
        self.readySince = 0.0
        self.lowConfSince = 0.0
        self.holding: HoldingPos | None = None

        self.droppedPois: list[tuple[float, float, float]] = []     # (low, high, 丢弃时刻)
        self.cascadeSide = ''
        self.cascadeUntil = 0.0

        self.atr1h = 0.0
        self.atr5m = 0.0
        self.move3m = 0.0
        self.df5m = pd.DataFrame()
        self.last1mTs = None
        await self.update_1h('load', '1h')

    # ── 快照同步与剧本编译 ──
    def _syncSnapshot(self) -> None:
        '读 poiSentinel 快照; revision 变化才是新 POI, funding-only 更新不重编/不复活丢弃'
        snap = self.readState('poiSentinel', 'poiSnapshot', maxAgeSec=self.SNAP_MAX_AGE)
        if snap is None:
            if self.snap is not None:
                ctaErr('[mantis] poiSentinel 快照缺失或过期, 不再编译新剧本')
            self.snap, self.dirty = None, True
            return
        if self.snap is not None and snap.revision == self.snap.revision:
            self.snap = snap
            return
        if self.state != 'IDLE':
            self.pendingSnap = snap
            self.snap = snap   # 宏观/资金费等附属字段要最新, 持仓离场判断用
            if self.state == 'READY' and self.activePoiKey:
                old = next((p.poi for p in self.playbooks if p.poi.key == self.activePoiKey), None)
                new = next((z for z in (*snap.supports, *snap.resistances) if z.key == self.activePoiKey), None)
                if old is None or new is None or (new.low, new.high) != (old.low, old.high):
                    ctaSignal(f"[mantis] READY 位已被新快照移除/改价: {self.activePoiKey}")
                    self._toIdle()
            return
        self._applySnapshot(snap)

    def _applySnapshot(self, snap: PoiSnapshot) -> None:
        'IDLE 时应用新快照: 重置本地位表(盘中追加的位到此为止), 标记待编译'
        self.snap, self.pendingSnap, self.dirty = snap, None, True
        self.pois = [*snap.supports, *snap.resistances]
        zones = ' | '.join(f"{z.side}[{z.tf}]{'翻' if z.side != ('S' if z.kind == 'L' else 'R') else ''}"
                          f"{z.low:.1f}~{z.high:.1f}({z.touches}{'新' if z.state == 'fresh' else '破'})"
                          for z in (*snap.resistances[:2], *snap.supports[:2]))
        ctaSignal(f"[mantis] 新快照 rev{snap.revision} price={snap.price:.1f} macro={snap.macroState} "
            f"trend4h={snap.trend4h} 资金费率={snap.fundingPct:.2f} POI: {zones or '无'}")

    def _tryCompile(self) -> None:
        '待编译且 IDLE 才编译: READY/HOLDING 期间(价格没走出来)不更新剧本; 无价格时顺延'
        price = self._latestPrice()
        if not self.dirty or self.state != 'IDLE' or price is None:
            return
        self.dirty = False
        snap = self.snap
        if snap is None:
            self.playbooks = []
            return
        self.playbooks = self._buildPlaybooks(snap, price)
        self.compiledPrice = price
        ctaSignal(f"[剧本] price={price:.1f} ATR1h={self.atr1h:.0f} macro={snap.macroState} trend4h={snap.trend4h} "
            f"资金费率={snap.fundingPct:.2f} 计划={len(self.playbooks)}")
        for plan in self.playbooks:
            ctaSignal(f"  {planText(plan, price)}")

    def _isDropped(self, poi: PoiZone) -> bool:
        '该价格区间是否仍在丢弃冷却期(到期清理, 价格回来后允许重新观察)'
        now = time.time()
        self.droppedPois = [d for d in self.droppedPois if now - d[2] < kDropSec]
        return any(_sameZone(low, high, poi) for low, high, _ in self.droppedPois)

    def _buildPlaybooks(self, snap: PoiSnapshot, price: float) -> list[Playbook]:
        '只给本地位表里最近的支撑/阻力各生成 2 张计划: 位内反转 + 穿越回踩'
        levels = [z for z in self.pois if not self._isDropped(z)]
        supports = sorted((z for z in levels if z.side == 'S' and z.low <= price),
                          key=lambda z: max(0.0, price - z.high))
        resistances = sorted((z for z in levels if z.side == 'R' and z.high >= price),
                             key=lambda z: max(0.0, z.low - price))
        plans = []
        if supports:
            plans += self._plansAt(supports[0], 'S', supports, resistances, snap)
        if resistances:
            plans += self._plansAt(resistances[0], 'R', supports, resistances, snap)
        return [plan for plan in plans if plan]

    def _plansAt(self, zone: PoiZone, role: str, supports: list[PoiZone],
                 resistances: list[PoiZone], snap: PoiSnapshot) -> list[Playbook]:
        '位内反转止损在位外; 穿越回踩止损在位的另一侧; 止盈是从位出发的多阶段阶梯'
        buffer = 0.3 * zone.atr
        if role == 'S':
            return [
                self._plan('LONG_AT_S1', kLong, 'REVERSAL', zone, zone.mid, zone.low - buffer,
                           self._stages(kLong, zone.mid, resistances, snap), snap),
                self._plan('SHORT_BREAK_S1', kShort, 'BREAK', zone, zone.low, zone.low + buffer,
                           self._stages(kShort, zone.low, supports[1:], snap), snap)]
        return [
            self._plan('SHORT_AT_R1', kShort, 'REVERSAL', zone, zone.mid, zone.high + buffer,
                       self._stages(kShort, zone.mid, supports, snap), snap),
            self._plan('LONG_BREAK_R1', kLong, 'BREAK', zone, zone.high, zone.high - buffer,
                       self._stages(kLong, zone.high, resistances[1:], snap), snap)]

    def _plan(self, planId: str, side: str, mode: str, zone: PoiZone, entry: float,
              stop: float, stages: tuple[TpTarget, ...], snap: PoiSnapshot) -> Playbook | None:
        '方向/止损/首段止盈必须同向, 否则这张计划不成立(不让风控去兜底)'
        if side == kLong and not (stop < entry < stages[0].price):
            return None
        if side == kShort and not (stages[0].price < entry < stop):
            return None
        riskMult = self._macroGate(side, mode, snap)
        if not riskMult:
            return None
        return Playbook(planId, side, mode, zone, entry, stop, stages, riskMult, snap.macroState)

    def _stages(self, side: str, entry: float, levels: list[PoiZone], snap: PoiSnapshot) -> tuple[TpTarget, ...]:
        '第一段必须是下一个 POI; 之后用 下一个POI / VP / Fib 由近到远铺开, 最多 3 段'
        isLong = side == kLong
        levels = [z for z in levels if (z.low > entry if isLong else z.high < entry)]
        atr = snap.atr4h or entry * 0.01
        stages = [self._tp(levels, 0, side, snap, entry)]
        extras = [TpTarget(z.low if isLong else z.high, z.mid, z.tf) for z in levels[1:3]]
        extras += [TpTarget(value, 0.0, 'VP') for value in (snap.vpVal, snap.vpPoc, snap.vpVah) if value > 0]
        extras += [TpTarget(value, 0.0, 'FIB') for value in (snap.fibUp if isLong else snap.fibDown) if value > 0]
        ref = stages[0].price
        extras = [target for target in extras if (target.price > ref if isLong else target.price < ref)]
        extras.sort(key=lambda target: abs(target.price - ref))
        for target in extras:
            if len(stages) >= 3:
                break
            if abs(target.price - stages[-1].price) > 0.15 * atr:
                stages.append(target)
        return tuple(stages)

    @staticmethod
    def _tp(levels: list[PoiZone], index: int, side: str, snap: PoiSnapshot, ref: float) -> TpTarget:
        '下个 POI: 结构位优先, 没有就用 Fib 外推, 再没有按 ATR 外推(封顶 10%, 不生成负数/离谱目标)'
        if index < len(levels):
            zone = levels[index]
            return TpTarget(zone.high if side == kShort else zone.low, zone.mid, zone.tf)
        fib = snap.fibDown if side == kShort else snap.fibUp
        values = [value for value in fib if value > 0 and (value < ref if side == kShort else value > ref)]
        if values:
            return TpTarget(max(values) if side == kShort else min(values), 0.0, 'FIB')
        sign = -1.0 if side == kShort else 1.0
        step = min((snap.atr4h or ref * 0.01) * 2.5, ref * 0.10)
        return TpTarget(ref + sign * step, 0.0, 'ATR')

    def _macroGate(self, side: str, mode: str, snap: PoiSnapshot) -> float:
        '风险倍数: 只硬禁极端场景; 4h 趋势只做 0.9/1.1 小权重'
        macro, funding = snap.macroState, snap.fundingPct
        blocked = ((macro == 'PRICE_DISCOVERY' and side == kShort and mode == 'REVERSAL')
                   or (mode == 'BREAK' and side == kShort and funding < 0.05)
                   or (mode == 'BREAK' and side == kLong and funding > 0.95))
        if blocked:
            return 0.0
        risk = kRiskMult[macroAlign(macro, side)]
        aligned = (snap.trend4h > 0 and side == kLong) or (snap.trend4h < 0 and side == kShort)
        against = (snap.trend4h > 0 and side == kShort) or (snap.trend4h < 0 and side == kLong)
        if aligned:
            risk *= 1.1
        elif against:
            risk *= 0.9
        return risk

    # ── 1h: 资金流 ──
    async def update_1h(self, tabId: str, timeKey: str) -> None:
        '刷新 5m/1h 数据与资金流, 最后只编译一次'
        await self.update_5m(tabId, timeKey, compile=False)   # 先刷新 5m 基准帧, 避免 dOi 少一根
        await self.kLine.refresh(self.spotSym)
        perp1h = await self.kLine.getOrderFlow(self.perpSym, timeFrame='1h')
        spot1h = await self.kLine.getOrderFlow(self.spotSym, timeFrame='1h')
        if perp1h.empty() or spot1h.empty():
            ctaErr('[mantis] 1h K线为空(行情断流?), 跳过本轮')
            return
        df = toFrame(perp1h.getIndicators(self.atr, self.cvd))
        sDf = toFrame(self.cvd.calculateTa(spot1h))
        self.atr1h = lastValue(df, 'atr')
        # pImb=永续主动失衡, sImb=现货失衡, dOi=持仓量变化(5m 基准帧的 1h 口径)
        self.flow1h = makeFlow(df, sDf, lastValue(self.df5m, 'delta_oi_1h'))
        self._tryCompile()

    async def update_5m(self, tabId: str, timeKey: str, compile: bool = True) -> None:
        await self.kLine.refresh(self.perpSym)
        perp5m = await self.kLine.getOrderFlow(self.perpSym, timeFrame='5m')
        if perp5m.empty():
            ctaErr('[mantis] 5m K线为空(行情断流?), 跳过本轮')
            return
        df = toFrame(perp5m.getIndicators(self.atr))
        self.oi.apply(df)
        self.df5m = df.tail(200).reset_index(drop=True)
        self.atr5m = lastValue(df, 'atr')
        self._syncSnapshot()
        if compile:
            self._tryCompile()

    def update_5s(self, tabId: str, timeKey: str) -> None:
        '级联探测: 5m 内 OI 骤降(oi_cascade) 且 3m 位移 >2 ATR5m => 去杠杆踩踏, 记录 3 分钟方向'
        if self.df5m.empty or self.atr5m <= 0:
            return
        now = time.time()
        if bool(self.df5m['oi_cascade'].iloc[-1]) and abs(self.move3m) > 2.0 * self.atr5m:
            if now >= self.cascadeUntil:
                ctaSignal(f"[mantis CASCADE] move3m={self.move3m:.2f} dOi5m={lastValue(self.df5m, 'delta_oi_5m'):.3f}")
            self.cascadeSide = kLong if self.move3m > 0 else kShort
            self.cascadeUntil = now + 180.0
            return
        if now >= self.cascadeUntil:
            self.cascadeSide = ''

    # ── 1m: 触发与打分闸门 ──
    async def update_1m(self, tabId: str, timeKey: str) -> None:
        '每分钟更新 3m 位移(级联用); 仅 READY 态继续: 形态匹配 => 流/分闸门 => 下单'
        perp1m = await self.kLine.getCandles(self.perpSym, timeFrame='1m')
        if perp1m.empty():
            ctaErr('[mantis] 1m K线为空(行情断流?), 跳过本轮')
            return
        df1m = self._dropForming1m(toFrame(self.pa.calculateTa(perp1m)))
        if df1m.empty:
            ctaErr('[mantis] 1m 已收盘 K线不足, 跳过本轮')
            return
        self.move3m = lastValue(df1m, 'move_3m')
        if self.state != 'READY' or self.isSleeping():
            return
        barTs = df1m['candle_begin_time'].iloc[-1]
        if barTs == self.last1mTs:
            return  # Bar 级去重
        self.last1mTs = barTs
        spot1m = await self.kLine.getCandles(self.spotSym, timeFrame='1m')
        if spot1m.empty():
            ctaErr('[mantis] 现货 1m K线为空(行情断流?), 跳过本轮')
            return
        if self.state != 'READY':
            return  # await 期间 1s 盯盘可能已改状态
        self.ms.applyVolAnomaly(df1m)
        self.cvd.apply(df1m, useTa=True)
        sDf1m = self._dropForming1m(toFrame(self.cvd.calculateTa(spot1m)))
        if sDf1m.empty:
            ctaErr('[mantis] 现货 1m 已收盘 K线不足, 跳过本轮')
            return

        trigger = self._trigger(df1m, [p for p in self.playbooks if p.poi.key == self.activePoiKey])
        if trigger is None:
            return
        plan = trigger.plan
        if self.cascadeSide and self.cascadeSide != plan.side:
            ctaSignal(f"[mantis SKIP] {plan.planId} 级联反向 cascade={self.cascadeSide}")
            return
        flow1m = makeFlow(df1m, sDf1m, lastValue(self.df5m, 'delta_oi_5m'))
        if not flowOk(plan.side, plan.mode, flow1m, pMin=0.15, needOi=False):
            ctaSignal(f"[mantis SKIP] {plan.planId} 资金流不配合 pImb={flow1m.pImb:.2f} sImb={flow1m.sImb:.2f}")
            return
        score, parts = calcScore(trigger, {'perp1m': df1m.iloc[-1], 'spot1m': sDf1m.iloc[-1],
                                           'perp5m': self.df5m.iloc[-1]})
        ctaSignal(triggerText(plan, trigger.subtype, df1m.iloc[-1], df1m.iloc[-2], score, parts))
        now = time.time()
        if score < self.MIN_SCORE:
            self.lowConfSince = self.lowConfSince or now
            ctaSignal(f"[mantis WEAK] {plan.planId} 得分{score:.2f} < {self.MIN_SCORE:.2f} "
                f"已等={(now - self.lowConfSince) / 60:.0f}min")
            if now - self.lowConfSince >= self.LOW_CONF_WAIT:
                self._retirePoi(plan.poi, f'低分 {score:.2f} 反复触碰')
                self._toIdle()
            return

        stop = self._stopPrice(plan, trigger)
        entry = lastValue(df1m, 'close')
        self._feedPaper(entry)
        order = self.openByRisk(orderPlan(plan.side, entry, stop, plan.stages[0].price, plan.riskMult))
        if order is None:
            ctaSignal(f"[mantis BLOCK] {plan.planId} 风控拦截: {self.blockReason} entry={entry:.2f} "
                f"stop={stop:.2f} tp1={plan.stages[0].price:.2f}")
            return
        self.holding = HoldingPos(plan, entry, stop, order['riskUnit'], now,
                                  stages=tuple(target.price for target in plan.stages),
                                  notional=order['notional'],
                                  entryMacro=(self.snap.macroState if self.snap else plan.macro),
                                  entryFunding=(self.snap.fundingPct if self.snap else 0.5),
                                  entryPImb=(self.flow1h.signed(plan.side).pImb if self.flow1h else 0.0),
                                  entryDOi=(self.flow1h.dOi if self.flow1h else 0.0))
        self.state = 'HOLDING'
        self.lowConfSince = 0.0
        ctaOrder(openText(plan, entry, stop, order, score))
        self._retirePoi(plan.poi, '已触发消费')   # 该位消费掉, 避免同位置反复开仓

    def _trigger(self, df1m: pd.DataFrame, plans: list[Playbook]) -> Trigger | None:
        '形态触发: 反转看扫损收回/未触即转; 突破看 5m 穿越 + 1m 回踩站稳'
        for plan in plans:
            rng = (plan.poi.low, plan.poi.high)
            if plan.mode == 'BREAK':
                if self.pa.checkBreakRetest(df1m, self.df5m, rng, self.atr5m, plan.side):
                    return Trigger(plan, 'BREAK')
                continue
            swept, extreme = self.pa.checkSweep(df1m, rng, self.atr5m, plan.side)
            if swept:
                return Trigger(plan, 'SWEEP', extreme)
            if self.pa.checkReject(df1m, rng, plan.side):
                return Trigger(plan, 'REJECT')
        return None

    def _stopPrice(self, plan: Playbook, trigger: Trigger) -> float:
        '结构止损为底; 有扫损极值时放到极值外侧(只放宽不收紧)'
        if trigger.extreme <= 0:
            return plan.stopPrice
        pad = 0.3 * self.atr5m
        return (min(plan.stopPrice, trigger.extreme - pad) if plan.side == kLong
                else max(plan.stopPrice, trigger.extreme + pad))

    @staticmethod
    def _dropForming1m(frame: pd.DataFrame) -> pd.DataFrame:
        '1m REST 的最后一根是当前未收盘 bar, 必须丢掉; 成交/EV/评分都要用已收盘 bar'
        if frame.empty:
            return frame
        last = pd.Timestamp(frame['candle_begin_time'].iloc[-1])
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        if last + pd.Timedelta(minutes=1) > now:
            return frame.iloc[:-1].reset_index(drop=True)
        return frame

    # ── 15s 特殊离场 ──
    def update_15s(self, tabId: str, timeKey: str) -> None:
        '只处理"开仓后新出现"的极端事件(反向增仓/宏观转向/费率转向); 其余交给止损与止盈'
        pos = self.holding
        if pos is None or self.snap is None:
            return
        price = self._latestPrice()
        if price is None:
            return
        reason = self._specialExit(pos)
        if reason is None:
            return
        self._close(pos, 1.0, price)
        self._finishPos(pos, price, reason)

    def _specialExit(self, pos: HoldingPos) -> str | None:
        '只在"开仓后新出现"的极端事件离场: 开仓时就存在的条件已由开仓闸门处理, 不能当离场理由'
        side = pos.plan.side
        if self.flow1h is not None:
            pImb, dOi = self.flow1h.signed(side).pImb, self.flow1h.dOi
            wasBad = pos.entryPImb < -0.35 and pos.entryDOi > 0.01
            if pImb < -0.35 and dOi > 0.01 and not wasBad:
                return f'1h反向增仓 顺向失衡={pImb:.2f} dOi={dOi:.3f}'
        macro = self.snap.macroState
        if macroAlign(macro, side) < 0 and macroAlign(pos.entryMacro, side) >= 0:
            return f'宏观转向{macro}'
        funding = self.snap.fundingPct
        if side == kLong and pos.entryFunding < self.FUNDING_HOT <= funding:
            return f'资金费率过热 {pos.entryFunding:.2f}->{funding:.2f}'
        if side == kShort and funding <= self.FUNDING_COLD < pos.entryFunding:
            return f'资金费率过冷 {pos.entryFunding:.2f}->{funding:.2f}'
        return None

    # ── 1s 巡航 / 接近带 / 持仓 ──
    def update_1s(self, tabId: str, timeKey: str) -> None:
        price = self._latestPrice()
        if price is None or self.atr1h <= 0:
            return
        self._feedPaper(price)
        if self.state == 'HOLDING':
            if self.checkStops(price):   # testTrade.checkStops 模拟交易所 STOP_MARKET
                pos = self.holding
                pos.realized += self._lastProfit()
                self._finishPos(pos, price, '结构止损')
                return
            self._onHolding1s(price)
            return
        if self.isSleeping():
            return
        if self.state == 'IDLE':
            self._tryCompile()   # 价格晚到/快照晚到时的补编
            self._extendPoi(price)
            self._scanIdle(price)
            return
        self._extendPoi(price)
        self._scanReady(price)

    def _scanIdle(self, price: float) -> None:
        '巡航: 只在最近一圈位里武装离现价最近的那一个'
        band = 0.5 * self.atr1h
        if self.compiledPrice and abs(price - self.compiledPrice) > 0.75 * self.atr1h:
            self.dirty = True
            self._tryCompile()
        best = None
        for plan in self.playbooks:
            zone = plan.poi
            if self._isDropped(zone):
                continue
            if not (zone.low - band) <= price <= (zone.high + band):
                continue
            dist = max(zone.low - price, price - zone.high, 0.0)
            rank = (round(dist / max(self.atr1h, 1e-9), 2), 0 if zone.state == 'fresh' else 1, -zone.weight)
            if best is None or rank < best[0]:
                best = (rank, plan)
        if best is None:
            return
        zone = best[1].poi
        self.state, self.activePoiKey = 'READY', zone.key
        self.readySince, self.lowConfSince = time.time(), 0.0
        self.readyFrom = 'above' if price >= zone.mid else 'below'
        plans = [plan.planId for plan in self.playbooks if plan.poi.key == zone.key]
        ctaSignal(f"[就位] {zoneText(zone)} price={price:.1f} 距{(zone.mid - price) / price:+.2%} 剧本={plans}")

    def _scanReady(self, price: float) -> None:
        'READY: 从区间内走开=保留; 穿过远端=突破(有 BREAK 计划时不丢位, 回踩再武装) / 超时钝化'
        plans = [p for p in self.playbooks if p.poi.key == self.activePoiKey]
        if not plans:
            self._toIdle()
            return
        zone = plans[0].poi
        band = 0.5 * self.atr1h
        farBand = band * 1.5 if any(p.mode == 'BREAK' for p in plans) else band
        beyondFar = price < (zone.low - farBand) if self.readyFrom == 'above' else price > (zone.high + farBand)
        if beyondFar:
            if any(p.mode == 'BREAK' for p in plans):
                self._toIdle()   # 没等到 1m 回踩, 不删位, 下次回踩还能再武装
            else:
                self._retirePoi(zone, '被突破, 结构大概率已变')
                self._toIdle()
            return
        if price < (zone.low - band) or price > (zone.high + band):
            self._toIdle()
            return
        if (time.time() - self.readySince) >= self.READY_TIMEOUT:
            ctaSignal(f"[钝化] {zoneText(zone)} 停留{(time.time() - self.readySince) / 60:.0f}min 无信号")
            self._retirePoi(zone, '钝化')
            self._toIdle()

    # ── 盘中破位: 追加下一个位, 不删原位 ──
    def _extendPoi(self, price: float) -> None:
        '盘中新高/新低: 从全量位表追加现价之外的最近 S/R; 原有位保留(可能收回), 等新快照再整理'
        if self.snap is None or not self.pois:
            return
        added = []
        if not any(z.side == 'R' and z.high >= price for z in self.pois):
            nxt = self._nextLevel(price, 'R')
            if nxt is not None:
                self.pois.append(nxt)
                added.append(nxt)
        if not any(z.side == 'S' and z.low <= price for z in self.pois):
            nxt = self._nextLevel(price, 'S')
            if nxt is not None:
                self.pois.append(nxt)
                added.append(nxt)
        if not added:
            return
        ctaSignal(f"[mantis 扩展] price={price:.1f} 盘中破位 追加 {[zoneText(z) for z in added]} "
            f"原{len(self.pois) - len(added)}个位保留")
        self.dirty = True
        self._tryCompile()

    def _nextLevel(self, price: float, side: str) -> PoiZone | None:
        '全量位表里现价之外最近的一个同角色位(跳过已丢弃); 没有就 Fib 外推'
        isR = side == 'R'
        cands = [z for z in self.snap.ladder
                 if z.side == side and (z.low >= price if isR else z.high <= price)
                 and not self._isDropped(z)
                 and not any(_sameZone(z.low, z.high, p) for p in self.pois)]
        if cands:
            return min(cands, key=lambda z: z.low) if isR else max(cands, key=lambda z: z.high)
        values = [v for v in (self.snap.fibUp if isR else self.snap.fibDown)
                  if v > 0 and (v > price if isR else v < price)]
        if not values:
            return None
        mid = min(values) if isR else max(values)
        atr = self.snap.atr4h or price * 0.01
        half = 0.15 * atr
        return PoiZone(low=mid - half, high=mid + half, mid=mid, weight=1, side=side,
                       kind='H' if isR else 'L', tf='Fib', state='fresh', touches=1,
                       sources=(('Fib', 'H' if isR else 'L', mid),), atr=atr)

    def _onHolding1s(self, price: float) -> None:
        '持仓: 反向级联应急 > 止盈阶梯(到一段平50%并上移止损, 最后一段全平); 不做 1.5R 归零'
        pos = self.holding
        if self.atr5m <= 0:
            return
        side, isLong = pos.plan.side, pos.plan.side == kLong
        r = pos.rMult(price)

        # 1) 反向级联: 对手方去杠杆踩踏, 平掉全部
        if self.cascadeSide and self.cascadeSide != side and abs(self.move3m) > 1.5 * self.atr5m:
            self._close(pos, 1.0, price)
            self._finishPos(pos, price, f'反向级联 move3m={self.move3m:.0f}')
            return

        # 2) 止盈阶梯: 到一段平 50% 并把止损上移到上一段(第一段上移到入场价)
        if pos.stage >= len(pos.stages):
            return
        target = pos.stages[pos.stage]
        if not ((price >= target) if isLong else (price <= target)):
            return
        if pos.stage == len(pos.stages) - 1:
            self._close(pos, 1.0, price)
            self._finishPos(pos, price, f'止盈{pos.stage + 1}/{len(pos.stages)}')
            return
        realized = self._close(pos, 0.5, price)
        pad = pos.entryPrice * kRoundTripRate
        be = pos.entryPrice + pad if isLong else pos.entryPrice - pad
        self._moveStop(pos, pos.stages[pos.stage - 1] if pos.stage else be)
        fill = self._lastFill() or price
        ctaOrder(f"[止盈] 阶段{pos.stage + 1}/{len(pos.stages)} {side} "
            f"开{pos.entryPrice:.1f}→平{fill:.1f} 平50% 本笔{realized:+.1f}U "
            f"止损→{pos.stopPrice:.1f} R={r:+.2f}")
        pos.stage += 1

    # ── 收尾与辅助 ──
    def _moveStop(self, pos: HoldingPos, price: float) -> None:
        '止损只向有利方向移动(不会放松), 并同步交易所'
        pos.stopPrice = max(pos.stopPrice, price) if pos.plan.side == kLong else min(pos.stopPrice, price)
        self.amendStop(self.perpSym, pos.plan.side, pos.stopPrice)

    def _close(self, pos: HoldingPos, frac: float, price: float) -> float:
        '按比例平仓并把已实现盈亏累计到持仓上(实盘取不到记录时返回 0)'
        self._feedPaper(price)
        self.closePos(self.perpSym, pos.plan.side, f'bet:{frac * 100:g}', orderBook=-1, lv=self.leverage)
        realized = self._lastProfit()
        pos.realized += realized
        return realized

    def _lastProfit(self) -> float:
        records = getattr(self, 'getRecords', lambda: [])()
        return float(records[-1].get('profit', 0.0) or 0.0) if records else 0.0

    def _lastFill(self) -> float:
        '最近一笔平仓的实际成交价(模拟载体); 取不到返回 0'
        records = getattr(self, 'getRecords', lambda: [])()
        for record in reversed(records):
            if record.get('kind') in ('close', 'stop') and record.get('average'):
                return float(record['average'])
        return 0.0

    def _retirePoi(self, poi: PoiZone, reason: str) -> None:
        '本地丢弃该位(按价格区间记, 新快照发布前不再武装)'
        self.droppedPois.append((poi.low, poi.high, time.time()))
        ctaSignal(f"[mantis DROP] {zoneText(poi)} 原因={reason}")

    @staticmethod
    def _netPnl(pos: HoldingPos, price: float) -> float:
        '按双边成本折算的净额(实盘无成交记录时的兜底)'
        move = (price - pos.entryPrice) / pos.entryPrice * (1 if pos.plan.side == kLong else -1)
        return pos.notional * (move - kRoundTripRate)

    def _finishPos(self, pos: HoldingPos, price: float, reason: str) -> None:
        '平仓收尾: 用已实现净额判胜负(不再用触发瞬间价格), 回到巡航并补编待编译剧本'
        pnl = pos.realized or self._netPnl(pos, price)
        fill = self._lastFill() or price
        self.onTradeClosed(pnl < 0)
        ctaOrder(closeText(reason, pos, fill, pos.rMult(fill), pnl, time.time() - pos.openedAt))
        self.holding = None
        self._toIdle()

    def _toIdle(self) -> None:
        self.state = 'IDLE'
        self.activePoiKey = ''
        self.readyFrom = ''
        self.lowConfSince = 0.0
        pending, self.pendingSnap = self.pendingSnap, None
        if pending is not None:
            self._applySnapshot(pending)
        self._tryCompile()

    def _feedPaper(self, price: float) -> None:
        '模拟载体喂价: testTrade 按该价即时成交(接口与 realTrade 一致)'
        self.feed(price, int(time.time() // 60))

    def _realEquity(self) -> float:
        return contractCTA.equity(self)

    def equity(self) -> float:
        '以损定仓的净值口径: 优先交易所真实净值, 未激活才用模拟本金'
        return self._realEquity() or self._paperEquity

    def _latestPrice(self) -> float | None:
        return evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcLatestPrice'], self.EX_NAME, self.perpSym)
