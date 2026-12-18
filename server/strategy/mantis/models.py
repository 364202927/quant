from __future__ import annotations

from dataclasses import dataclass, field

from server.market import kLong
from server.strategy.mantis.qualityScore import QualityResult
from server.strategy.monitor.poiModels import PoiScript


@dataclass
class TrackedScript:
    '执行层对冻结剧本的本地观察状态; 不改剧本几何'

    script: PoiScript
    inside: bool = False
    lastInsideLogAt: float = 0.0
    used: bool = False
    entered: bool = False
    breakoutConfirmed: bool = False
    quality: QualityResult | None = None
    scoreAt: float = 0.0
    reason: str = ''


@dataclass
class HoldingPos:
    script: PoiScript
    entryPrice: float
    stopPrice: float
    targetPrice: float
    riskUnit: float
    openedAt: float
    notional: float
    margin: float
    initialRisk: float
    totalRisk: float
    leverage: int
    marginBudget: float = 0.0
    riskBudget: float = 0.0
    realized: float = 0.0
    addCount: int = 0
    tp1Done: bool = False
    stressReduced: bool = False
    usedScripts: set[str] = field(default_factory=set)

    @property
    def side(self) -> str:
        return self.script.side

    @property
    def isLong(self) -> bool:
        return self.side == kLong

    def rMult(self, price: float) -> float:
        diff = price - self.entryPrice if self.isLong else self.entryPrice - price
        return diff / self.riskUnit if self.riskUnit > 0 else 0.0

    def inProfit(self, price: float) -> bool:
        return price > self.entryPrice if self.isLong else price < self.entryPrice

    def atTarget(self, price: float) -> bool:
        return price >= self.targetPrice if self.isLong else price <= self.targetPrice


@dataclass(frozen=True)
class PositionAction:
    kind: str
    scriptId: str = ''
    fraction: float = 0.0
    stopPrice: float = 0.0
    reason: str = ''
