from __future__ import annotations

from dataclasses import dataclass, field

from server.market import kLong, kShort
from server.strategy.monitor.poiModels import PoiPair

kCandidate, kInReaction = 'CANDIDATE_1D_PAIR', 'IN_REACTION_1S'
kSwept, kReclaimPending, kReclaimed = 'SWEPT_LIQUIDITY', 'RECLAIM_PENDING_1H', 'RECLAIMED'
kGateConfirmed, kTriggered, kEvidence = '4H_GATE_CONFIRMED', '1H_ENTRY_TRIGGER', 'EVIDENCE_MATCH_1M'
kWarning, kInvalidated, kEntered, kClosed = 'WARNING', 'INVALIDATED', 'ENTERED', 'CLOSED'
kBreakPending, kBreakReady, kBreakCancelled = 'BREAK_PENDING', 'BREAK_READY', 'BREAK_CANCELLED'


@dataclass(frozen=True)
class PlanLimits:
    '计划 TTL 与证据年龄; 具体数值回测校准'

    armed1h: int = 12
    reclaim1h: int = 12
    gate4h: int = 6
    entry1h: int = 4
    break1h: int = 6
    maxWarning: int = 2
    evidenceMaxAge: float = 90.0


@dataclass
class PlanState:
    '单笔反转剧本的纯状态机; 时间戳顺序与 WARNING/INVALIDATED 都在这里判'

    pair: PoiPair
    stopPrice: float
    targetPrice: float
    limits: PlanLimits = field(default_factory=PlanLimits)
    state: str = kCandidate
    armedAt: float = 0.0
    sweptAt: float = 0.0
    reclaimAt: float = 0.0
    gateAt: float = 0.0
    triggerAt: float = 0.0
    evidenceAt: float = 0.0
    enteredAt: float = 0.0
    invalidatedAt: float = 0.0
    sweepExtreme: float = 0.0
    sweepHigh: float = 0.0
    sweepLow: float = 0.0
    preSweepHigh: float = 0.0
    preSweepLow: float = 0.0
    warning: int = 0
    armedBars: int = 0
    reclaimBars: int = 0
    gateBars: int = 0
    entryBars: int = 0
    reclaimed: bool = False
    gateConfirmed: bool = False
    triggered: bool = False
    obValid: bool = False
    reason: str = ''

    @property
    def side(self) -> str:
        return self.pair.side

    @property
    def isLong(self) -> bool:
        return self.side == kLong

    @property
    def reclaimPrice(self) -> float:
        return self.pair.reclaimPrice

    @property
    def invalidatePrice(self) -> float:
        return self.pair.invalidatePrice

    @property
    def reactionMid(self) -> float:
        return self.pair.reaction.mid

    def arm(self, ts: float) -> None:
        if self.state != kCandidate:
            return
        self.armedAt, self.armedBars = ts, 0
        self.state = kInReaction

    def markSweep(self, ts: float, extreme: float, sweepHigh: float = 0.0, sweepLow: float = 0.0) -> None:
        if self.state in (kInvalidated, kEntered, kClosed) or not self.armedAt:
            return
        self.sweptAt, self.sweepExtreme = ts, extreme
        self.sweepHigh, self.sweepLow = sweepHigh or extreme, sweepLow or extreme
        self.preSweepHigh, self.preSweepLow = self.pair.reaction.high, self.pair.reaction.low
        self.warning, self.reclaimBars, self.gateBars, self.entryBars = 0, 0, 0, 0
        self.reclaimed = self.gateConfirmed = self.triggered = False
        self._refresh()

    def markGate(self, ts: float, barStart: float = 0.0) -> None:
        if not self._postSweep(barStart):
            return
        if not self.gateConfirmed:
            self.gateConfirmed, self.gateAt = True, ts
        self._refresh()

    def on4hClose(self, ts: float, gate: bool, reverse: bool, barStart: float = 0.0) -> None:
        if not self._postSweep(barStart) or self.state in (kInvalidated, kEntered, kClosed):
            return
        if reverse:
            self._invalidate('4H_REVERSE', ts)
            return
        if gate:
            self.markGate(ts, barStart)
            return
        if self.gateConfirmed:
            return
        self.gateBars += 1
        if self.gateBars >= self.limits.gate4h:
            self._invalidate('GATE_TTL', ts)

    def on1hClose(self, ts: float, close: float, barStart: float = 0.0) -> None:
        if self.state in (kInvalidated, kEntered, kClosed) or not self.armedAt:
            return
        if not self.sweptAt:
            self.armedBars += 1
            if self.armedBars >= self.limits.armed1h:
                self._invalidate('ARMED_TTL', ts)
            return
        if barStart and barStart < self.sweptAt:
            return
        if self.triggered:
            self.entryBars += 1
            if self.entryBars >= self.limits.entry1h:
                self._invalidate('ENTRY_TTL', ts)
                return
        if not self.reclaimed:
            self.reclaimBars += 1
        self._reclaimUpdate(ts, close)
        if not self.reclaimed and self.reclaimBars >= self.limits.reclaim1h:
            self._invalidate('RECLAIM_TTL', ts)
            return
        self._refresh()

    def markTrigger(self, ts: float, barStart: float = 0.0) -> None:
        if not (self.reclaimed and self.gateConfirmed) or self.state in (kInvalidated, kEntered, kClosed):
            return
        if barStart and (barStart < self.sweptAt or barStart < max(self.gateAt, self.reclaimAt)):
            return
        if ts < max(self.sweptAt, self.reclaimAt, self.gateAt):
            return
        self.triggered, self.triggerAt = True, ts
        self.entryBars = 0
        self._refresh()

    def markEvidence(self, ts: float, age: float, positive: bool) -> None:
        if not self.triggered or not positive or age > self.limits.evidenceMaxAge:
            return
        self.evidenceAt = ts
        self._refresh()

    def canEnter(self, now: float, age: float, obValid: bool, targetOk: bool,
                 rrOk: bool, riskFactor: float) -> str:
        if self.state in (kInvalidated, kEntered, kClosed):
            return '计划已失效/已入场'
        if not self.triggered or not self.evidenceAt:
            return '缺少1H trigger或1m证据'
        if self.warning:
            return '存在WARNING'
        if not self.reclaimed or not self.gateConfirmed:
            return '缺少reclaim或4H gate'
        if age > self.limits.evidenceMaxAge:
            return '证据超过90s'
        if now <= max(self.sweptAt, self.reclaimAt, self.gateAt, self.triggerAt):
            return '入场时间戳顺序不成立'
        if not obValid:
            return '4H OB无效或已破坏'
        if not targetOk:
            return '目标未消耗/不在前方'
        if not rrOk:
            return 'RR不通过'
        if riskFactor <= 0:
            return '风险系数拦截'
        return ''

    def markEntered(self, ts: float) -> None:
        self.enteredAt = ts
        self.state = kEntered

    def markClosed(self, ts: float, reason: str = 'CLOSED') -> None:
        if self.state in (kInvalidated, kClosed):
            return
        self.state, self.reason = kClosed, reason

    def onHolding1hClose(self, ts: float, close: float) -> None:
        '持仓后的 1H 结构失效/WARNING; 不再处理入场 TTL'
        if self.state in (kInvalidated, kClosed) or not self.enteredAt:
            return
        self._reclaimUpdate(ts, close)
        if self.state != kInvalidated:
            self.state = kWarning if self.warning else kEntered

    def markReverse(self, ts: float, reason: str = '4H_REVERSE') -> None:
        if self.state in (kInvalidated, kClosed):
            return
        self._invalidate(reason, ts)

    def toBreak(self, stopPrice: float, targetPrice: float) -> 'BreakState':
        return BreakState(self.pair, stopPrice, targetPrice, self.limits)

    def _postSweep(self, barStart: float) -> bool:
        if not self.sweptAt or self.state in (kInvalidated, kEntered, kClosed):
            return False
        if barStart and barStart < self.sweptAt:
            return False
        return True

    def _reclaimUpdate(self, ts: float, close: float) -> None:
        if self._isReclaim(close):
            if not self.reclaimed:
                self.reclaimAt = ts
            self.reclaimed, self.warning = True, 0
            return
        if not self.reclaimed:
            self.warning = 0 if self._inside(close) else self.warning + 1
        elif self._outside(close):
            self.reclaimed, self.warning = False, self.warning + 1
        if self.warning >= self.limits.maxWarning:
            self._invalidate('STRUCTURE_INVALIDATED', ts)

    def _inside(self, close: float) -> bool:
        return (self.invalidatePrice < close < self.reclaimPrice if self.isLong
                else self.reclaimPrice < close < self.invalidatePrice)

    def _isReclaim(self, close: float) -> bool:
        return close >= self.reclaimPrice if self.isLong else close <= self.reclaimPrice

    def _outside(self, close: float) -> bool:
        return close <= self.invalidatePrice if self.isLong else close >= self.invalidatePrice

    def _invalidate(self, reason: str, ts: float = 0.0) -> None:
        self.state, self.reason = kInvalidated, reason
        self.invalidatedAt = self.invalidatedAt or ts

    def _refresh(self) -> None:
        if self.state in (kInvalidated, kEntered, kClosed):
            return
        if self.evidenceAt:
            self.state = kEvidence
        elif self.triggered:
            self.state = kTriggered
        elif self.gateConfirmed and self.reclaimed:
            self.state = kGateConfirmed
        elif self.reclaimed:
            self.state = kReclaimed
        elif self.sweptAt:
            self.state = kWarning if self.warning else kReclaimPending
        elif self.armedAt:
            self.state = kInReaction
        else:
            self.state = kCandidate


@dataclass
class BreakState:
    '反转失效后的独立延续剧本; 不自动下单, 必须单独确认'

    pair: PoiPair
    stopPrice: float
    targetPrice: float
    limits: PlanLimits = field(default_factory=PlanLimits)
    state: str = kBreakPending
    outsideBars: int = 0
    breakoutAt: float = 0.0
    retestAt: float = 0.0
    reason: str = ''
    confirmed: bool = False
    retestHeld: bool = False
    warning: int = 0

    @property
    def side(self) -> str:
        return kShort if self.pair.side == kLong else kLong

    def on1hClose(self, ts: float, close: float, beyondLiquidity: bool,
                  bos: bool, evidence: bool) -> None:
        if self.state in (kBreakCancelled, kBreakReady):
            return
        if self._reclaimed(close):
            self.state, self.reason = kBreakCancelled, 'RECLAIMED'
            return
        if self._outsideReaction(close):
            self.outsideBars += 1
        else:
            self.outsideBars = 0
        if self.outsideBars >= 2 and beyondLiquidity and bos and evidence:
            self.confirmed, self.breakoutAt = True, self.breakoutAt or ts
            self.reason = 'BREAKOUT_CONFIRMED'

    def markRetest(self, ts: float, held: bool) -> None:
        if self.confirmed and held and self.state != kBreakCancelled:
            self.retestAt, self.retestHeld = ts, True
            self.state = kBreakReady
        elif not held:
            self.reason = 'RETEST_FAILED'

    def markEntered(self, ts: float) -> None:
        self.state = kEntered

    def markClosed(self, ts: float, reason: str = 'CLOSED') -> None:
        if self.state not in (kBreakCancelled, kClosed):
            self.state, self.reason = kClosed, reason

    def onHolding1hClose(self, ts: float, close: float) -> None:
        if self.state in (kBreakCancelled, kClosed):
            return
        if self._reclaimed(close):
            self.state, self.reason = kBreakCancelled, 'RECLAIMED'
            return
        if self._insideReaction(close):
            self.warning = 0
        elif self.warning < 1:
            self.warning = 1

    def canEnter(self, now: float, evidenceAge: float, riskFactor: float) -> str:
        if self.state != kBreakReady:
            return 'BREAK未回踩确认'
        if self.reason in ('RECLAIMED', 'RETEST_FAILED'):
            return self.reason
        if evidenceAge > self.limits.evidenceMaxAge:
            return '证据超过90s'
        if riskFactor <= 0:
            return '风险系数拦截'
        if not self.breakoutAt or now <= self.retestAt:
            return '时间戳顺序不成立'
        return ''

    def _outsideReaction(self, close: float) -> bool:
        return close < self.pair.reaction.low if self.side == kShort else close > self.pair.reaction.high

    def _reclaimed(self, close: float) -> bool:
        return close >= self.pair.reclaimPrice if self.pair.side == kLong else close <= self.pair.reclaimPrice

    def _insideReaction(self, close: float) -> bool:
        return self.pair.reaction.low <= close <= self.pair.reaction.high
