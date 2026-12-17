from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pandas as pd

from server.indicators.baseIndicators import toFrame
from server.market import eMarketId, kLong, kShort
from server.strategy.base.contractCTA import contractCTA, orderPlan
from server.strategy.base.riskPolicy import kDataBlind, kStress, stressReduce, trendFactor
from server.strategy.base.testTrade import testTrade
from server.strategy.mantis.confirmation import confirm
from server.strategy.mantis.models import HoldingPos
from server.strategy.mantis.planState import BreakState, PlanState
from server.strategy.mantis.report import closeText, openText, planText
from server.strategy.mantis.scriptBuilder import buildBreak, buildPlan
from server.utils import ctaErr, ctaOrder, ctaSignal, evtReturn, kEvt_Market, spot, swapU
from server.utils.science import kRoundTripRate

if TYPE_CHECKING:
    from server.strategy.monitor.poiSentinel import PoiSnapshot


class mantisCTA(contractCTA, testTrade):
    """Mantis V3: 1D 结构 -> 4H gate -> 1H reclaim/trigger -> 1m 证据 -> 1s 执行

    共享快照只有结构/候选池, 本类只做执行与持仓管理; 不再重算 POI, 不再用旧加权评分入场。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    RISK_STYLE = 'medium'
    SNAP_MAX_AGE = 300
    PAPER_EQUITY = 1000.0
    COOLDOWN_SEC = 3600.0
    MAX_ADDS = 2
    ADD_RISK_MULT = 0.5
    MAX_TOTAL_RISK_MULT = 2.0

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        self.settingContract(self.EX_NAME, self.perpSym)
        self.regTime('1h', '4h', '5m', '1m', '15s', '5s', '1s')
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'struct': 'trend.marketStructure',
            'cvd': 'volume.cvd',
            'oi': 'volume.openInterest'})
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)

        self._paperEquity = self._realEquity() or self.PAPER_EQUITY
        self.initPaper(self._paperEquity)

        self.snap: PoiSnapshot | None = None
        self.plans: dict[str, PlanState] = {}
        self.breaks: dict[str, BreakState] = {}
        self.activeKey = ''
        self.holding: HoldingPos | None = None
        self._currentIds: set[str] = set()
        self._planErrors: set[str] = set()
        self._last1hTs = 0.0
        self._last4hTs = 0.0
        self._last1mTs = 0.0
        self._last1mRow: pd.Series | None = None
        self._lastEntryLog = 0.0
        self._cooldownUntil = 0.0
        self.df5m = pd.DataFrame()
        self.atr5m = 0.0
        self.move3m = 0.0
        await self.update_1h('load', '1h')

    # ── 共享快照与计划 ──
    def _syncSnapshot(self) -> None:
        snap = self.readState('poiSentinel', 'poiSnapshot', maxAgeSec=self.SNAP_MAX_AGE)
        if snap is None:
            if self.snap is not None:
                ctaErr('[mantis] poiSentinel 快照缺失或过期, 暂停新计划')
            self.snap = None
            self.activeKey = ''
            return
        self.snap = snap
        self._currentIds = {pair.id for pair in snap.pairs}
        self._ensurePlans(snap)
        self._applyGates(snap)
        price = self._latestPrice() or snap.price
        self._selectActive(price)
        self._afterInvalidations(snap)

    def _ensurePlans(self, snap) -> None:
        for pair in snap.pairs:
            if pair.id in self.plans:
                continue
            plan, reason = buildPlan(pair, snap.atr4h or snap.atr1d)
            if plan is None:
                key = f'{pair.id}:{reason}'
                if key not in self._planErrors:
                    self._planErrors.add(key)
                    ctaSignal(f'[mantis SKIP] {pair.id[:24]} 不可执行: {reason}')
                continue
            plan.arm(time.time())
            self.plans[pair.id] = plan
            price = snap.price
            ctaSignal(f'[剧本] {planText(plan, price)}')

    def _applyGates(self, snap) -> None:
        events = tuple(e for e in snap.events if e.tf == '4h')
        for plan in list(self.plans.values()):
            if not plan.sweptAt or plan.state in ('INVALIDATED', 'ENTERED', 'CLOSED'):
                continue
            for event in sorted(events, key=lambda item: item.barStart):
                if event.barStart < plan.sweptAt:
                    continue
                if event.side == (1 if plan.side == kLong else -1):
                    plan.markGate(event.at, event.barStart)
                else:
                    plan.markReverse(event.at, '4H_REVERSE')

    def _selectActive(self, price: float) -> None:
        if self.holding is not None:
            self.activeKey = self.holding.plan.pair.id
            return
        candidates = [p for p in self.plans.values()
                      if p.pair.id in self._currentIds and p.state not in ('INVALIDATED', 'CLOSED')]
        if not candidates:
            self.activeKey = ''
            return
        chosen = max(candidates, key=lambda p: (
            self._priority(p), p.sweptAt, -abs(p.reactionMid - price)))
        self.activeKey = chosen.pair.id

    @staticmethod
    def _priority(plan: PlanState) -> int:
        if plan.evidenceAt:
            return 4
        if plan.triggered:
            return 3
        if plan.gateConfirmed or plan.reclaimed:
            return 2
        if plan.sweptAt:
            return 1
        return 0

    def _afterInvalidations(self, snap) -> None:
        for plan in list(self.plans.values()):
            if plan.state != 'INVALIDATED' or plan.pair.id in self.breaks:
                continue
            if self.holding is not None and self.holding.plan.pair.id == plan.pair.id:
                continue
            self._ensureBreak(plan, snap)

    def _ensureBreak(self, plan: PlanState, snap) -> None:
        if plan.state != 'INVALIDATED' or plan.pair.id in self.breaks:
            return
        state, reason = buildBreak(plan, tuple(snap.pools), snap.atr4h or snap.atr1d)
        if state is None:
            ctaSignal(f'[mantis BREAK] {plan.pair.id[:24]} 暂不成立: {reason}')
            return
        self.breaks[plan.pair.id] = state
        ctaSignal(f'[mantis BREAK] {plan.pair.id[:24]} 待确认 side={state.side}')

    # ── 4H: gate TTL 与 gate 事件 ──
    async def update_4h(self, tabId: str, timeKey: str) -> None:
        await self.kLine.refresh(self.perpSym)
        raw = await self.kLine.getLocal(self.perpSym, timeFrame='4h', days=730)
        if raw.empty():
            return
        frame = self._dropForming(toFrame(raw.getIndicators(self.atr, self.ms)), 14400.0)
        if frame.empty:
            return
        barStart = self._barStart(frame)
        if barStart <= self._last4hTs:
            return
        self._last4hTs = barStart
        closeTime = self._barClose(frame, 14400.0)
        events = self.struct.scan(frame, '4h').events
        current = [e for e in events if e.barStart == barStart]
        self._syncSnapshot()
        for plan in self.plans.values():
            if plan.state in ('INVALIDATED', 'CLOSED'):
                continue
            if self.holding is not None and self.holding.plan.pair.id == plan.pair.id:
                reverse = any(e.side == (-1 if plan.side == kLong else 1) for e in current)
                if reverse:
                    plan.markReverse(closeTime, '4H_REVERSE')
            elif plan.sweptAt:
                gate = any(e.side == (1 if plan.side == kLong else -1) for e in current)
                reverse = any(e.side == (-1 if plan.side == kLong else 1) for e in current)
                plan.on4hClose(closeTime, gate, reverse, barStart)
        if self.holding is not None and self.holding.plan.state == 'INVALIDATED':
            self._closeHolding('4H_REVERSE')
        if self.holding is not None:
            self._markAddSignal(current)
            self._trailBy4hBlock()
        if self.snap is not None:
            self._afterInvalidations(self.snap)

    # ── 1H: reclaim / warning / trigger ──
    async def update_1h(self, tabId: str, timeKey: str) -> None:
        await self.kLine.refresh(self.perpSym)
        raw = await self.kLine.getLocal(self.perpSym, timeFrame='1h', days=180)
        if raw.empty():
            return
        frame = self._dropForming(toFrame(raw.getIndicators(self.atr, self.ms)), 3600.0)
        if frame.empty:
            return
        barStart = self._barStart(frame)
        if barStart <= self._last1hTs:
            return
        self._last1hTs = barStart
        close = float(frame['close'].iloc[-1])
        closeTime = self._barClose(frame, 3600.0)
        events = self.struct.scan(frame, '1h').events
        self._syncSnapshot()
        for plan in list(self.plans.values()):
            if plan.state in ('INVALIDATED', 'CLOSED'):
                continue
            holdingPlan = self.holding is not None and self.holding.plan.pair.id == plan.pair.id
            if holdingPlan:
                plan.onHolding1hClose(closeTime, close)
                if plan.state == 'INVALIDATED':
                    self._closeHolding(plan.reason or '1H_STRUCTURE')
                continue
            if plan.armedAt:
                plan.on1hClose(closeTime, close, barStart)
            if plan.state in ('INVALIDATED', 'CLOSED'):
                continue
            if plan.reclaimed and plan.gateConfirmed and not plan.triggered:
                matching = [e for e in events
                            if e.side == (1 if plan.side == kLong else -1)
                            and e.barStart >= max(plan.gateAt, plan.reclaimAt, plan.sweptAt)]
                if matching:
                    event = matching[-1]
                    plan.markTrigger(event.at, event.barStart)
        if self.holding is not None and isinstance(self.holding.plan, BreakState):
            self.holding.plan.onHolding1hClose(closeTime, close)
            if self.holding.plan.state == 'BREAK_CANCELLED':
                self._closeHolding('BREAK_RECLAIM')
        self._processBreaks(events, closeTime, close, barStart)
        if self.holding is not None:
            self._markAddSignal(events)
        if self.snap is not None:
            self._afterInvalidations(self.snap)
        price = self._latestPrice()
        if price is not None:
            self._selectActive(price)

    # ── 5m: 级联/波动与快照同步 ──
    async def update_5m(self, tabId: str, timeKey: str) -> None:
        await self.kLine.refresh(self.perpSym)
        raw = await self.kLine.getOrderFlow(self.perpSym, timeFrame='5m')
        if raw.empty():
            return
        df = toFrame(raw.getIndicators(self.atr))
        self.oi.apply(df)
        self.df5m = df.tail(200).reset_index(drop=True)
        self.atr5m = self._lastNumber(self.df5m, 'atr')
        self._syncSnapshot()

    # ── 1m: 扫荡确认、1m 证据、BREAK 回踩 ──
    async def update_1m(self, tabId: str, timeKey: str) -> None:
        raw = await self.kLine.getCandles(self.perpSym, timeFrame='1m')
        if raw.empty():
            return
        frame = self._dropForming(toFrame(raw), 60.0)
        if frame.empty:
            return
        self.ms.applyVolAnomaly(frame)
        self.cvd.apply(frame, useTa=True)
        barStart = self._barStart(frame)
        if barStart <= self._last1mTs:
            return
        self._last1mTs = barStart
        row = frame.iloc[-1]
        self._last1mRow = row
        self.move3m = self._move3m(frame)
        closeTime = self._barClose(frame, 60.0)
        self._syncSnapshot()
        snap = self.snap
        if snap is None:
            return
        self._detectSweeps(snap, row, closeTime)
        self._markEvidence(snap, row, time.time())
        self._detectBreakRetest(row, closeTime)
        price = float(row['close'])
        self._selectActive(price)

    def _detectSweeps(self, snap, row: pd.Series, closeTime: float) -> None:
        high, low, close = float(row['high']), float(row['low']), float(row['close'])
        rvol = float(row.get('rvol_pct', 0.0) or 0.0)
        depth = snap.risk.depth
        depthEvidence = bool(depth and depth.valid and (depth.depthDrop >= 0.35 or depth.wallPull >= 0.5))
        for plan in list(self.plans.values()):
            if not plan.armedAt or plan.sweptAt or plan.state in ('INVALIDATED', 'ENTERED', 'CLOSED'):
                continue
            pool = plan.pair.entryLiquidity
            long = plan.side == kLong
            pierced = low <= pool.low if long else high >= pool.high
            if not pierced:
                continue
            reclaimed = close >= plan.pair.reaction.low if long else close <= plan.pair.reaction.high
            if not (rvol >= 0.95 or reclaimed or depthEvidence):
                continue
            extreme = low if long else high
            plan.markSweep(closeTime, extreme, high, low)
            ctaSignal(f'[扫荡] {plan.pair.id[:24]} side={plan.side} extreme={extreme:.1f} '
                      f'H={high:.1f} L={low:.1f} reaction=[{plan.pair.reaction.low:.1f},'
                      f'{plan.pair.reaction.high:.1f}] EV={rvol:.2f} reclaim={reclaimed} depth={depthEvidence}')
            if self.holding is not None and plan.side != self.holding.plan.side and reclaimed:
                self._protectHolding(close, 'OPPOSITE_SWEEP')

    def _markEvidence(self, snap, row: pd.Series, now: float) -> None:
        depth = snap.risk.depth
        for plan in self.plans.values():
            if not plan.triggered or plan.evidenceAt or plan.state in ('INVALIDATED', 'ENTERED', 'CLOSED'):
                continue
            result = confirm(plan, depth, row, now)
            if not result.positive:
                continue
            plan.markEvidence(now, result.age, True)
            ctaSignal(f'[证据] {plan.pair.id[:24]} {result.kind} age={result.age:.0f}s')

    def _detectBreakRetest(self, row: pd.Series, now: float) -> None:
        high, low, close = float(row['high']), float(row['low']), float(row['close'])
        for state in self.breaks.values():
            if not state.confirmed or state.state != 'BREAK_PENDING':
                continue
            pool = state.pair.entryLiquidity
            if state.side == kShort:
                held = high >= pool.low and close < pool.low
            else:
                held = low <= pool.high and close > pool.high
            if held:
                state.markRetest(now, True)

    def _processBreaks(self, events, closeTime: float, close: float, barStart: float) -> None:
        if not self.breaks:
            return
        absorption = float(self._last1mRow.get('absorption', 0.0) or 0.0) if self._last1mRow is not None else 0.0
        for state in self.breaks.values():
            if self.holding is not None and self.holding.plan is state:
                continue
            if self._currentIds and state.pair.id not in self._currentIds:
                continue
            if state.state in ('BREAK_CANCELLED', 'BREAK_READY', 'ENTERED', 'CLOSED'):
                continue
            beyond = close < state.pair.entryLiquidity.low if state.side == kShort else close > state.pair.entryLiquidity.high
            bos = any(e.side == (-1 if state.side == kShort else 1) and e.barStart == barStart for e in events)
            evidence = absorption <= 0 if state.side == kShort else absorption >= 0
            state.on1hClose(closeTime, close, beyond, bos, evidence)

    # ── 1s: 最终入场与持仓 ──
    def update_1s(self, tabId: str, timeKey: str) -> None:
        if self.snap is None:
            self._syncSnapshot()
        price = self._latestPrice()
        if price is None:
            return
        self._feedPaper(price)
        if self.holding is not None:
            if self.checkStops(price):
                pos = self.holding
                pos.realized += self._lastProfit()
                self._finishPos(pos, price, '结构止损')
                return
            self._tryAdd(price)
            self._onHolding1s(price)
            return
        self._tryEnter(price)
        if self.holding is None:
            self._tryBreak(price)

    def _tryEnter(self, price: float) -> None:
        snap = self.snap
        if snap is None or self.holding is not None:
            return
        if time.time() < self._cooldownUntil:
            return
        plan = self.plans.get(self.activeKey)
        if plan is None or not plan.evidenceAt or plan.state in ('INVALIDATED', 'ENTERED', 'CLOSED'):
            return
        risk = snap.risk
        if risk.riskState in (kStress, kDataBlind):
            return
        factor = trendFactor(self.style, risk.trend1d or snap.trend1d, plan.side)
        if factor <= 0:
            return
        depth = risk.depth
        if depth is None or not depth.valid:
            return
        age = time.time() - depth.snapshotAt
        obValid = self._obValid(plan)
        targetOk = self._targetOk(plan, price)
        rr = self._rr(plan, price)
        reason = plan.canEnter(time.time(), age, obValid, targetOk, rr >= self.minRR, factor)
        if reason:
            if reason in ('RR不通过', '目标未消耗/不在前方', '4H OB无效或已破坏'):
                plan.markReverse(time.time(), reason)
                self._afterInvalidations(snap)
            self._logEntryWait(plan, reason)
            return
        self._open(plan, price, factor, age)

    def _open(self, plan: PlanState, price: float, factor: float, age: float) -> None:
        order = self.openByRisk(orderPlan(plan.side, price, plan.stopPrice, plan.targetPrice, factor))
        if order is None:
            ctaErr(f'[mantis BLOCK] {plan.pair.id[:24]} 风控拦截: {self.blockReason}')
            return
        stages = tuple(self._stagePrices(plan))
        notional = order['notional']
        totalRisk = notional * abs(price - plan.stopPrice) / price if price else 0.0
        self.holding = HoldingPos(
            plan, price, plan.stopPrice, order['riskUnit'], time.time(),
            stages=stages, notional=notional, riskFactor=factor,
            totalRisk=totalRisk, initialRisk=totalRisk)
        plan.markEntered(time.time())
        self.activeKey = plan.pair.id
        ctaOrder(openText(plan, price, order, factor))
        ctaSignal(f'[证据匹配] {plan.pair.id[:24]} age={age:.0f}s factor={factor:.2f}')

    def _tryBreak(self, price: float) -> None:
        snap = self.snap
        if snap is None or self.holding is not None:
            return
        if time.time() < self._cooldownUntil:
            return
        risk = snap.risk
        if risk.riskState in (kStress, kDataBlind):
            return
        depth = risk.depth
        if depth is None or not depth.valid:
            return
        age = time.time() - depth.snapshotAt
        absorption = float(self._last1mRow.get('absorption', 0.0) or 0.0) if self._last1mRow is not None else 0.0
        for state in self.breaks.values():
            if state.state != 'BREAK_READY':
                continue
            if self._currentIds and state.pair.id not in self._currentIds:
                continue
            if (state.side == kLong and absorption < 0) or (state.side == kShort and absorption > 0):
                continue
            factor = trendFactor(self.style, risk.trend1d or snap.trend1d, state.side)
            if factor <= 0:
                continue
            ahead = price < state.targetPrice if state.side == kLong else price > state.targetPrice
            riskUnit = abs(price - state.stopPrice)
            reward = (state.targetPrice - price) if state.side == kLong else (price - state.targetPrice)
            if not ahead or riskUnit <= 0 or reward / riskUnit < self.minRR:
                continue
            if state.canEnter(time.time(), age, factor):
                continue
            order = self.openByRisk(orderPlan(state.side, price, state.stopPrice, state.targetPrice, factor))
            if order is None:
                ctaErr(f'[mantis BLOCK] BREAK {state.pair.id[:24]}: {self.blockReason}')
                continue
            totalRisk = order['notional'] * riskUnit / price
            self.holding = HoldingPos(
                state, price, state.stopPrice, order['riskUnit'], time.time(),
                stages=(state.targetPrice,), notional=order['notional'],
                riskFactor=factor, totalRisk=totalRisk, initialRisk=totalRisk)
            state.markEntered(time.time())
            ctaOrder(openText(state, price, order, factor))
            return

    @staticmethod
    def _stagePrices(plan: PlanState) -> list[float]:
        prices = [plan.targetPrice]
        for zone in plan.pair.targetPois[1:3]:
            prices.append(zone.low if plan.side == kLong else zone.high)
        return prices

    def _rr(self, plan: PlanState, entry: float) -> float:
        risk = abs(entry - plan.stopPrice)
        reward = (plan.targetPrice - entry) if plan.side == kLong else (entry - plan.targetPrice)
        return reward / risk if risk > 0 else 0.0

    def _targetOk(self, plan: PlanState, price: float) -> bool:
        if not plan.pair.targetPois:
            return False
        primary = plan.pair.targetPois[0]
        current = next((zone for zone in (self.snap.reactions if self.snap else ())
                        if zone.key == primary.key and zone.state == 'fresh'), None)
        if current is None:
            return False
        return price < plan.targetPrice if plan.side == kLong else price > plan.targetPrice

    def _obValid(self, plan: PlanState) -> bool:
        blocks = self.snap.blocks if self.snap else ()
        sign = 1 if plan.side == kLong else -1
        reaction = plan.pair.reaction
        return any(ob.side == sign and ob.state in ('fresh', 'mitigated')
                   and min(ob.high, reaction.high) > max(ob.low, reaction.low)
                   for ob in blocks)

    def _logEntryWait(self, plan: PlanState, reason: str) -> None:
        now = time.time()
        if now - self._lastEntryLog < 60:
            return
        self._lastEntryLog = now
        ctaSignal(f'[mantis WAIT] {plan.pair.id[:24]} {plan.state} {reason}')

    def _markAddSignal(self, events) -> None:
        pos = self.holding
        if pos is None or pos.addSignalAt or pos.addCount >= self.MAX_ADDS or pos.stressReduced:
            return
        if pos.plan.state in ('WARNING', 'INVALIDATED', 'CLOSED'):
            return
        sign = 1 if pos.plan.side == kLong else -1
        matches = [e for e in events if e.side == sign and e.at > max(pos.openedAt, pos.lastAddAt)]
        if matches:
            pos.addSignalAt = max(e.at for e in matches)

    def _tryAdd(self, price: float) -> None:
        pos = self.holding
        if pos is None or not pos.addSignalAt or pos.addCount >= self.MAX_ADDS:
            return
        if pos.stressReduced or self.snap is None:
            return
        if self.snap.risk.riskState != 'NORMAL':
            return
        factor = trendFactor(self.style, self.snap.risk.trend1d or self.snap.trend1d, pos.plan.side)
        if factor < 1.0:
            return
        long = pos.plan.side == kLong
        target = pos.plan.targetPrice
        if (long and price >= target) or (not long and price <= target):
            return
        if (long and price <= pos.entryPrice) or (not long and price >= pos.entryPrice):
            return
        riskUnit = abs(price - pos.stopPrice)
        if riskUnit <= 0:
            return
        spec = orderPlan(pos.plan.side, price, pos.stopPrice, target, self.ADD_RISK_MULT)
        preview = self.calcSizing(spec)
        if preview is None:
            return
        addRisk = preview['notional'] * riskUnit / price
        if pos.totalRisk + addRisk > pos.initialRisk * self.MAX_TOTAL_RISK_MULT:
            return
        order = self.openByRisk(spec)
        if order is None:
            ctaErr(f'[mantis ADD] {pos.plan.pair.id[:24]} 被拦截: {self.blockReason}')
            return
        oldNotional = pos.notional
        totalNotional = oldNotional + order['notional']
        pos.entryPrice = (oldNotional * pos.entryPrice + order['notional'] * price) / totalNotional
        pos.notional = totalNotional
        pos.totalRisk += addRisk
        pos.addCount += 1
        pos.lastAddAt = time.time()
        pos.addSignalAt = 0.0
        ctaSignal(f'[加仓] {pos.plan.pair.id[:24]} #{pos.addCount} {price:.1f} '
                  f'总风险{pos.totalRisk:.1f}U 止损={pos.stopPrice:.1f}')

    def _trailBy4hBlock(self) -> None:
        pos = self.holding
        if pos is None or self.snap is None or pos.plan.state in ('WARNING', 'INVALIDATED', 'CLOSED'):
            return
        price = self._latestPrice()
        if price is None:
            return
        sign = 1 if pos.plan.side == kLong else -1
        blocks = [ob for ob in self.snap.blocks
                  if ob.side == sign and ob.createdAt > pos.openedAt
                  and ob.state in ('fresh', 'mitigated')]
        if not blocks:
            return
        block = max(blocks, key=lambda ob: ob.createdAt)
        buffer = (self.snap.atr4h or self.snap.atr1d) * 0.2
        candidate = block.low - buffer if sign > 0 else block.high + buffer
        if sign > 0 and pos.stopPrice < candidate < price:
            self._moveStop(pos, candidate)
        elif sign < 0 and price < candidate < pos.stopPrice:
            self._moveStop(pos, candidate)

    # ── 持仓管理 ──
    def _onHolding1s(self, price: float) -> None:
        pos = self.holding
        if pos is None or not pos.stages or pos.stage >= len(pos.stages):
            return
        target = pos.stages[pos.stage]
        hit = price >= target if pos.plan.side == kLong else price <= target
        if not hit:
            return
        if pos.stage == len(pos.stages) - 1:
            self._close(pos, 1.0, price)
            self._finishPos(pos, price, f'止盈{pos.stage + 1}/{len(pos.stages)}')
            return
        self._close(pos, 0.5, price)
        be = pos.entryPrice + (pos.entryPrice * kRoundTripRate if pos.plan.side == kLong else -pos.entryPrice * kRoundTripRate)
        self._moveStop(pos, pos.stages[pos.stage - 1] if pos.stage else be)
        pos.stage += 1
        ctaOrder(f"[止盈] 阶段{pos.stage}/{len(pos.stages)} {pos.plan.side} "
                 f"开{pos.entryPrice:.1f} 平{price:.1f} 50% 止损→{pos.stopPrice:.1f}")

    def update_15s(self, tabId: str, timeKey: str) -> None:
        if self.holding is None or self.snap is None:
            return
        price = self._latestPrice()
        if price is None:
            return
        self._checkStress(price)

    def _checkStress(self, price: float) -> None:
        pos = self.holding
        if pos is None or pos.stressReduced or self.snap is None:
            return
        if self.snap.risk.riskState != kStress:
            return
        adverse = self.move3m < 0 if pos.plan.side == kLong else self.move3m > 0
        if not adverse:
            return
        fraction = stressReduce(self.style)
        if fraction >= 0.99:
            self._close(pos, 1.0, price)
            self._finishPos(pos, price, 'STRESS_REDUCE')
            return
        self._close(pos, fraction, price)
        pos.stressReduced = True
        ctaSignal(f"[STRESS] {pos.plan.pair.id[:24]} 减仓{fraction:.0%} 剩余风险{pos.totalRisk:.1f}U")

    def _protectHolding(self, price: float, reason: str) -> None:
        pos = self.holding
        if pos is None or pos.stressReduced:
            return
        fraction = stressReduce(self.style)
        if fraction >= 0.99:
            self._close(pos, 1.0, price)
            self._finishPos(pos, price, reason)
            return
        self._close(pos, fraction, price)
        pos.stressReduced = True
        ctaSignal(f'[{reason}] {pos.plan.pair.id[:24]} 减仓{fraction:.0%} '
                  f'剩余风险{pos.totalRisk:.1f}U')

    def update_5s(self, tabId: str, timeKey: str) -> None:
        if self.holding is None or self.df5m.empty or self.atr5m <= 0:
            return
        if 'oi_cascade' not in self.df5m.columns or not bool(self.df5m['oi_cascade'].iloc[-1]):
            return
        adverse = self.move3m < 0 if self.holding.plan.side == kLong else self.move3m > 0
        if adverse and abs(self.move3m) > 1.5 * self.atr5m:
            price = self._latestPrice()
            if price is not None:
                self._closeHolding('OI_CASCADE')

    def _closeHolding(self, reason: str) -> None:
        pos = self.holding
        if pos is None:
            return
        price = self._latestPrice()
        if price is None:
            return
        self._close(pos, 1.0, price)
        self._finishPos(pos, price, reason)

    def _close(self, pos: HoldingPos, frac: float, price: float) -> float:
        self._feedPaper(price)
        self.closePos(self.perpSym, pos.plan.side, f'bet:{min(frac, 1.0) * 100:g}', orderBook=-1, lv=self.leverage)
        realized = self._lastProfit()
        pos.realized += realized
        remain = max(0.0, 1.0 - min(frac, 1.0))
        pos.notional *= remain
        pos.totalRisk *= remain
        return realized

    def _moveStop(self, pos: HoldingPos, price: float) -> None:
        pos.stopPrice = max(pos.stopPrice, price) if pos.plan.side == kLong else min(pos.stopPrice, price)
        self.amendStop(self.perpSym, pos.plan.side, pos.stopPrice)

    def _finishPos(self, pos: HoldingPos, price: float, reason: str) -> None:
        pnl = pos.realized or self._netPnl(pos, price)
        fill = self._lastFill() or price
        self.onTradeClosed(pnl < 0)
        ctaOrder(closeText(reason, pos, fill, pos.rMult(fill), pnl, time.time() - pos.openedAt))
        self.holding = None
        if isinstance(pos.plan, PlanState) and pos.plan.state == 'INVALIDATED' and self.snap is not None:
            self._ensureBreak(pos.plan, self.snap)
        pos.plan.markClosed(time.time(), reason)
        if isinstance(pos.plan, BreakState):
            self.breaks.pop(pos.plan.pair.id, None)
        else:
            self.plans.pop(pos.plan.pair.id, None)
        self.activeKey = ''
        self._cooldownUntil = time.time() + self.COOLDOWN_SEC
        self._selectActive(price)

    @staticmethod
    def _netPnl(pos: HoldingPos, price: float) -> float:
        move = (price - pos.entryPrice) / pos.entryPrice * (1 if pos.plan.side == kLong else -1)
        return pos.notional * (move - kRoundTripRate)

    def _lastProfit(self) -> float:
        records = self.getRecords()
        return float(records[-1].get('profit', 0.0) or 0.0) if records else 0.0

    def _lastFill(self) -> float:
        for record in reversed(self.getRecords()):
            if record.get('kind') in ('close', 'stop') and record.get('average'):
                return float(record['average'])
        return 0.0

    @staticmethod
    def _barStart(frame: pd.DataFrame) -> float:
        return float(pd.Timestamp(frame['candle_begin_time'].iloc[-1]).timestamp())

    @staticmethod
    def _barClose(frame: pd.DataFrame, seconds: float) -> float:
        start = mantisCTA._barStart(frame)
        if len(frame) < 2:
            return start + seconds
        diffs = pd.to_datetime(frame['candle_begin_time']).diff().dropna().dt.total_seconds()
        interval = float(diffs.median()) if not diffs.empty else seconds
        return start + interval

    @staticmethod
    def _dropForming(frame: pd.DataFrame, seconds: float) -> pd.DataFrame:
        if frame.empty:
            return frame
        last = pd.Timestamp(frame['candle_begin_time'].iloc[-1])
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        if last + pd.Timedelta(seconds=seconds) > now:
            return frame.iloc[:-1].reset_index(drop=True)
        return frame

    @staticmethod
    def _lastNumber(frame: pd.DataFrame, col: str) -> float:
        if frame.empty or col not in frame.columns:
            return 0.0
        value = float(pd.to_numeric(frame[col], errors='coerce').iloc[-1])
        return value if pd.notna(value) and value > 0 else 0.0

    @staticmethod
    def _move3m(frame: pd.DataFrame) -> float:
        if len(frame) < 4:
            return 0.0
        return float(frame['close'].iloc[-1]) - float(frame['close'].iloc[-4])

    def _feedPaper(self, price: float) -> None:
        '模拟载体喂价: testTrade 按该价即时成交(接口与 realTrade 一致)'
        self.feed(price, int(time.time() // 60))

    def _realEquity(self) -> float:
        return contractCTA.equity(self)

    def equity(self) -> float:
        return self._realEquity() or self._paperEquity

    def _latestPrice(self) -> float | None:
        return evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcLatestPrice'], self.EX_NAME, self.perpSym)
