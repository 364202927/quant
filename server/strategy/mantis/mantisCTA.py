from __future__ import annotations

import math
import time

import pandas as pd

from server.indicators.baseIndicators import toFrame
from server.market import eMarketId, kLong, kMaxMarginUse
from server.strategy.base.contractCTA import contractCTA, orderPlan
from server.strategy.base.riskPolicy import kFragile, kStress, stressReduce
from server.strategy.base.testTrade import testTrade
from server.strategy.mantis.budgetSizer import SizingContext, sizeByQuality
from server.strategy.mantis.models import HoldingPos, PositionAction, TrackedScript
from server.strategy.mantis.positionRules import (PositionContext, kAddRiskMult,
                                                   kMaxTotalRiskMult, planActions)
from server.strategy.mantis.qualityScore import QualityContext, QualityResult, scoreScript
from server.strategy.mantis.report import (actionText, blockedText, closeText,
                                           entryText, openText)
from server.strategy.monitor.poiModels import PoiScript
from server.strategy.monitor.poiScript import (breakoutConfirmed, breakoutReady,
                                                breakoutTrigger, entryContains,
                                                nextTargetPrice)
from server.utils import ctaErr, ctaOrder, ctaSignal, evtReturn, kEvt_Market, swapU
from server.utils.science import kRoundTripRate


class mantisCTA(contractCTA, testTrade):
    """Mantis: POI 剧本 -> Q 评分 -> 本金预算 -> 1s 执行/持仓管理

    1H 剧本由 poiSentinel 生成并冻结; 本类不重算 POI, 不沿用旧 4H gate,
    1H trigger, 1m 证据顺序链和固定 TTL。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    RISK_STYLE = 'medium'
    SNAP_MAX_AGE = 300.0
    PAPER_EQUITY = 1000.0

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.settingContract(self.EX_NAME, self.perpSym)
        self.regTime('5m', '1m', '1s')
        self.regIndicators({
            'kLine': 'other.kLine',
            'cvd': 'volume.cvd',
            'oi': 'volume.openInterest'})
        self.kLine.delimit(self.EX_NAME, [self.perpSym], enableOf=True)
        self.setRiskStyle(self.RISK_STYLE)

        self._paperEquity = self._realEquity() or self.PAPER_EQUITY
        self.initPaper(self._paperEquity)
        self.snap = None
        self.holding: HoldingPos | None = None
        self._tracked: dict[str, TrackedScript] = {}
        self._consumedIds: set[str] = set()
        self._blockedLog: dict[str, float] = {}
        self._frame1m = pd.DataFrame()
        self._frame5m = pd.DataFrame()
        self._lastSnapWarn = 0.0

    # ── 数据更新 ──
    async def update_5m(self, tabId: str, timeKey: str) -> None:
        await self.kLine.refresh(self.perpSym)
        raw = await self.kLine.getOrderFlow(self.perpSym, timeFrame='5m')
        if raw.empty():
            return
        frame = self._dropForming(toFrame(raw), 300.0)
        if frame.empty:
            return
        if 'oi' in frame.columns:
            self.oi.apply(frame)
        self._frame5m = frame.tail(300).reset_index(drop=True)
        self._syncSnapshot()

    async def update_1m(self, tabId: str, timeKey: str) -> None:
        raw = await self.kLine.getCandles(self.perpSym, timeFrame='1m')
        if raw.empty():
            return
        frame = self._dropForming(toFrame(raw), 60.0)
        if frame.empty:
            return
        if {'taker_buy_vol', 'vol'}.issubset(frame.columns):
            self.cvd.apply(frame, useTa=True)
        self._frame1m = frame.tail(300).reset_index(drop=True)
        self._syncSnapshot()

    def update_1s(self, tabId: str, timeKey: str) -> None:
        self._syncSnapshot()
        price = self._latestPrice()
        if price is None:
            return
        self._feedPaper(price)
        now = time.time()
        self._observeScripts(price, now)
        if self.holding is not None:
            self._manageHolding(price, now)
        else:
            self._tryEnter(price, now)

    # ── 快照与剧本状态 ──
    def _syncSnapshot(self) -> None:
        snap = self.readState('poiSentinel', 'poiSnapshot', maxAgeSec=self.SNAP_MAX_AGE)
        if snap is None:
            now = time.time()
            if self.snap is not None and now - self._lastSnapWarn >= 60.0:
                self._lastSnapWarn = now
                ctaErr('[mantis] poiSentinel 快照缺失或过期, 暂停新开仓')
            self.snap = None
            return
        self.snap = snap
        self._syncScripts(snap)

    def _syncScripts(self, snap) -> None:
        current = {script.id: script for script in snap.scripts}
        for scriptId, script in current.items():
            if scriptId in self._consumedIds:
                continue
            tracked = self._tracked.get(scriptId)
            if tracked is None:
                self._tracked[scriptId] = TrackedScript(script=script)
            else:
                tracked.script = script
        for scriptId in list(self._tracked):
            if scriptId in current:
                continue
            tracked = self._tracked.pop(scriptId, None)
            if tracked is not None and (tracked.used or tracked.entered):
                self._consumedIds.add(scriptId)

    def _observeScripts(self, price: float, now: float) -> None:
        if self.snap is None:
            return
        entries = []
        for tracked in list(self._tracked.values()):
            if tracked.used:
                continue
            script = tracked.script
            if script.pair.mode == 'BREAKOUT':
                if not tracked.breakoutConfirmed and breakoutConfirmed(script, self.snap.close1h):
                    tracked.breakoutConfirmed = True
                    ctaSignal(f'[突破确认] {script.side} close1h={self.snap.close1h:.2f} '
                              f'trigger={breakoutTrigger(script.pair):.2f}')
                inside = tracked.breakoutConfirmed and breakoutReady(script, price)
            else:
                inside = entryContains(script, price)
            if inside and not tracked.inside:
                tracked.inside = True
                if now - tracked.lastInsideLogAt >= 60.0:
                    tracked.lastInsideLogAt = now
                    entries.append(script)
            elif not inside:
                tracked.inside = False
            tracked.quality = self._quality(script, price) if inside else None
            tracked.scoreAt = now if inside else 0.0
        if entries:
            ctaSignal(entryText(tuple(entries), price))

    def _quality(self, script: PoiScript, price: float) -> QualityResult | None:
        if self.snap is None:
            return None
        risk = self.snap.risk
        return scoreScript(script, QualityContext(
            frame1m=self._frame1m, frame5m=self._frame5m, depth=risk.depth,
            sweeps=self.snap.sweeps, trend4h=self.snap.trend4h,
            fundingPct=risk.fundingPct, price=price, now=time.time(),
            blocks=self.snap.blocks, vp=self.snap.vp4h, atr4h=self.snap.atr4h))

    # ── 开仓 ──
    def _tryEnter(self, price: float, now: float) -> None:
        if self.holding is not None or self.snap is None:
            return
        candidates = []
        for tracked in self._tracked.values():
            if tracked.used or tracked.entered or not tracked.inside:
                continue
            quality = tracked.quality
            if quality is None:
                continue
            prepared = self._prepareOpen(tracked.script, quality, price)
            if isinstance(prepared, str):
                self._noteBlocked(tracked.script, prepared, now, price)
                continue
            candidates.append((quality.quality, tracked, quality, prepared))
        if not candidates:
            return
        _, tracked, quality, sizing = max(candidates, key=lambda item: item[0])
        self._openScript(tracked.script, quality, sizing, price, now)

    def _prepareOpen(self, script: PoiScript, quality: QualityResult, price: float):
        if self.snap is None:
            return '快照缺失'
        risk = self.snap.risk
        context = SizingContext(
            equity=self.equity(), price=price,
            trend1d=risk.trend1d or self.snap.trend1d,
            riskState=risk.riskState, halfRisk=self.halfRiskNext,
            leverageCap=self.leverage)
        result = sizeByQuality(script, quality, self.style, context)
        if isinstance(result, str):
            return f'{result} Q={quality.quality:.1%} raw={quality.raw:g}/{quality.total:g}'
        return result

    def _openScript(self, script: PoiScript, quality: QualityResult, sizing,
                    price: float, now: float) -> bool:
        if self.holding is not None:
            return False
        order = self.openBySize(
            orderPlan(script.side, price, script.stopPrice, script.targetPrice),
            sizing.notional, sizing.leverage)
        if order is None:
            self._noteBlocked(script, self.blockReason or '风控拦截', now, price)
            return False
        self.holding = HoldingPos(
            script=script, entryPrice=price, stopPrice=script.stopPrice,
            targetPrice=script.targetPrice, riskUnit=abs(price - script.stopPrice),
            openedAt=now, notional=order['notional'],
            margin=order['notional'] / order['lv'], initialRisk=sizing.maxLoss,
            totalRisk=sizing.maxLoss, leverage=order['lv'],
            marginBudget=sizing.marginBudget, riskBudget=sizing.riskBudget,
            usedScripts={script.id})
        tracked = self._tracked.get(script.id)
        if tracked is not None:
            tracked.used = True
            tracked.entered = True
        self._consumedIds.add(script.id)
        risk = self.snap.risk if self.snap is not None else None
        ctaOrder(openText(
            script, quality, sizing, price, self.style,
            riskState=risk.riskState if risk is not None else '',
            trend1d=risk.trend1d if risk is not None else '',
            atr4h=self.snap.atr4h if self.snap is not None else 0.0))
        return True

    def _noteBlocked(self, script: PoiScript, reason: str, now: float, price: float = 0.0) -> None:
        last = self._blockedLog.get(script.id, 0.0)
        if now - last < 60.0:
            return
        self._blockedLog[script.id] = now
        ctaSignal(blockedText(script, reason, price))

    # ── 持仓管理 ──
    def _manageHolding(self, price: float, now: float) -> None:
        pos = self.holding
        if pos is None:
            return
        if self.checkStops(price):
            pos.realized += self._lastProfit()
            self._finishHolding(pos, price, '结构止损')
            return
        if self._reduceOnStress(pos, price):
            return
        actions = ()
        if self.snap is not None:
            context = PositionContext(
                style=self.style, price=price, riskState=self.snap.risk.riskState)
            actions = planActions(pos, tuple(self._tracked.values()), context)
        if self._handleTarget(pos, price, now, actions):
            return
        action = self._pickAction(actions)
        if action is not None:
            self._executeAction(pos, action, price, now)

    def _reduceOnStress(self, pos: HoldingPos, price: float) -> bool:
        '风险状态 STRESS: 按风格比例减仓一次, 避免每 tick 重复减'
        snap = self.snap
        if snap is None or pos.stressReduced or snap.risk.riskState != kStress:
            return False
        fraction = stressReduce(self.style)
        if fraction <= 0:
            return False
        self._close(pos, fraction, price)
        if fraction >= 0.99:
            self._finishHolding(pos, price, 'STRESS减仓')
            return True
        pos.stressReduced = True
        ctaOrder(f'[STRESS] {pos.side} 减仓={fraction:.0%} price={price:.2f} '
                 f'stop={pos.stopPrice:.2f} riskState={snap.risk.riskState} '
                 f'remainingRisk={pos.totalRisk:.2f}U')
        return True

    def _handleTarget(self, pos: HoldingPos, price: float, now: float, actions) -> bool:
        '目标区: 先看反手; 否则 TP1 平 50% 并把剩余目标推进到下一层/远端'
        if not pos.atTarget(price):
            return False
        reverse = next((action for action in actions if action.kind == 'REVERSE'), None)
        if reverse is not None:
            self._executeAction(pos, reverse, price, now)
            return True
        if pos.tp1Done:
            self._close(pos, 1.0, price)
            self._finishHolding(pos, price, '目标')
            return True
        self._takePartialTarget(pos, price)
        return True

    def _takePartialTarget(self, pos: HoldingPos, price: float) -> None:
        target = pos.targetPrice
        self._close(pos, 0.5, price)
        pos.tp1Done = True
        be = self._breakEvenPrice(pos)
        self._moveStop(pos, be, price)
        following = nextTargetPrice(pos.script)
        beyond = following > target if pos.isLong else following < target
        if not beyond or (pos.isLong and following <= price) or (
                not pos.isLong and following >= price):
            following = target
        if following != target:
            pos.targetPrice = following
        ctaOrder(f'[止盈] {pos.side} TP1={target:.2f} price={price:.2f} '
                 f'平=50% 剩余目标={pos.targetPrice:.2f} stop={pos.stopPrice:.2f} '
                 f'remainingRisk={pos.totalRisk:.2f}U')

    @staticmethod
    def _breakEvenPrice(pos: HoldingPos) -> float:
        if pos.isLong:
            return pos.entryPrice * (1 + kRoundTripRate)
        return pos.entryPrice * (1 - kRoundTripRate)

    @staticmethod
    def _pickAction(actions: tuple[PositionAction, ...]) -> PositionAction | None:
        if not actions:
            return None
        order = {'REVERSE': 0, 'REDUCE': 1, 'ADD': 2, 'TRAIL_STOP': 3}
        return min(actions, key=lambda action: order.get(action.kind, 9))

    def _executeAction(self, pos: HoldingPos, action: PositionAction,
                       price: float, now: float) -> None:
        tracked = self._tracked.get(action.scriptId)
        if tracked is None:
            return
        if action.kind == 'TRAIL_STOP':
            if self._moveStop(pos, action.stopPrice, price):
                self._markUsed(action.scriptId)
                ctaOrder(actionText(pos, action, price))
            return
        if action.kind == 'REDUCE':
            self._close(pos, action.fraction, price)
            if action.stopPrice > 0:
                self._moveStop(pos, action.stopPrice, price)
            self._markUsed(action.scriptId)
            ctaOrder(actionText(pos, action, price))
            return
        if action.kind == 'ADD':
            if action.stopPrice > 0 and not self._moveStop(pos, action.stopPrice, price):
                return
            if self._addPosition(pos, tracked, price, now):
                self._markUsed(action.scriptId)
            return
        if action.kind == 'REVERSE':
            self._close(pos, 1.0, price)
            self._finishHolding(pos, price, '反手')
            quality = tracked.quality
            if quality is None:
                return
            prepared = self._prepareOpen(tracked.script, quality, price)
            if isinstance(prepared, str):
                self._noteBlocked(tracked.script, prepared, now, price)
                return
            self._openScript(tracked.script, quality, prepared, price, now)

    def _addPosition(self, pos: HoldingPos, tracked: TrackedScript,
                     price: float, now: float) -> bool:
        split = abs(price - pos.stopPrice) / price
        if split <= 0:
            return False
        leverage = min(pos.leverage, int(math.floor(kMaxMarginUse / split)))
        if leverage < 1:
            return False
        remaining = pos.initialRisk * kMaxTotalRiskMult.get(self.style, 1.0) - pos.totalRisk
        allowed = min(pos.initialRisk * kAddRiskMult, remaining)
        if self.snap is not None and self.snap.risk.riskState == kFragile:
            allowed *= 0.5
        availableMargin = max(0.0, pos.marginBudget - pos.margin)
        allowed = min(allowed, availableMargin * leverage * (split + kRoundTripRate))
        if allowed <= 0:
            return False
        riskUnitPct = split + kRoundTripRate
        notional = allowed / riskUnitPct
        order = self.openBySize(
            orderPlan(pos.side, price, pos.stopPrice, pos.targetPrice), notional, leverage)
        if order is None:
            self._noteBlocked(tracked.script, self.blockReason or '加仓风控拦截', now, price)
            return False
        total = pos.notional + order['notional']
        if total > 0:
            pos.entryPrice = (pos.notional * pos.entryPrice + order['notional'] * price) / total
        pos.notional = total
        pos.margin += order['notional'] / leverage
        pos.totalRisk += order['notional'] * riskUnitPct
        pos.addCount += 1
        quality = tracked.quality.quality if tracked.quality else 0.0
        ctaOrder(f'[加仓] {pos.side} price={price:.2f} 名义={order["notional"]:.2f} '
                 f'保证金={pos.margin:.2f} 杠杆={leverage}x 总风险={pos.totalRisk:.2f}U '
                 f'止损={pos.stopPrice:.2f} Q={quality:.1%}')
        return True

    def _markUsed(self, scriptId: str) -> None:
        tracked = self._tracked.get(scriptId)
        if tracked is not None:
            tracked.used = True
        self._consumedIds.add(scriptId)
        if self.holding is not None:
            self.holding.usedScripts.add(scriptId)

    def _moveStop(self, pos: HoldingPos, newStop: float, price: float) -> bool:
        if pos.isLong:
            if not pos.stopPrice < newStop < price:
                return False
        elif not price < newStop < pos.stopPrice:
            return False
        pos.stopPrice = newStop
        self.amendStop(self.perpSym, pos.side, newStop)
        return True

    def _close(self, pos: HoldingPos, fraction: float, price: float) -> float:
        self._feedPaper(price)
        self.closePos(self.perpSym, pos.side, f'bet:{min(fraction, 1.0) * 100:g}',
                      orderBook=-1, lv=pos.leverage)
        realized = self._lastProfit()
        pos.realized += realized
        remain = max(0.0, 1.0 - min(fraction, 1.0))
        pos.notional *= remain
        pos.margin *= remain
        pos.totalRisk *= remain
        return realized

    def _finishHolding(self, pos: HoldingPos, price: float, reason: str) -> None:
        pnl = pos.realized or self._netPnl(pos, price)
        fill = self._lastFill() or price
        self.onTradeClosed(pnl < 0)
        ctaOrder(closeText(reason, pos, fill, pos.rMult(fill), pnl, time.time() - pos.openedAt))
        self._consumedIds.add(pos.script.id)
        self.holding = None

    @staticmethod
    def _netPnl(pos: HoldingPos, price: float) -> float:
        move = (price - pos.entryPrice) / pos.entryPrice * (1 if pos.side == kLong else -1)
        return pos.notional * (move - kRoundTripRate)

    def _lastProfit(self) -> float:
        records = self.getRecords()
        return float(records[-1].get('profit', 0.0) or 0.0) if records else 0.0

    def _lastFill(self) -> float:
        for record in reversed(self.getRecords()):
            if record.get('kind') in ('close', 'stop') and record.get('average'):
                return float(record['average'])
        return 0.0

    # ── 基础数据 ──
    @staticmethod
    def _dropForming(frame: pd.DataFrame, seconds: float) -> pd.DataFrame:
        if frame.empty:
            return frame
        last = pd.Timestamp(frame['candle_begin_time'].iloc[-1])
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        if last + pd.Timedelta(seconds=seconds) > now:
            return frame.iloc[:-1].reset_index(drop=True)
        return frame

    def _feedPaper(self, price: float) -> None:
        self.feed(price, int(time.time() // 60))

    def _realEquity(self) -> float:
        return contractCTA.equity(self)

    def equity(self) -> float:
        return self._realEquity() or self._paperEquity

    def _latestPrice(self) -> float | None:
        return evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcLatestPrice'],
                         self.EX_NAME, self.perpSym)
