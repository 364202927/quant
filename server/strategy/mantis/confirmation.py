from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from server.indicators.other.orderbookEvidence import DepthFeatures
from server.market import kLong
from server.strategy.mantis.planState import PlanState

kWallPullVeto = 0.5


@dataclass(frozen=True)
class EvidenceResult:
    positive: bool
    kind: str
    age: float
    reason: str


def confirm(plan: PlanState, depth: DepthFeatures | None, row: pd.Series, now: float) -> EvidenceResult:
    '1m 收盘行 + 原始盘口证据匹配; 吸收/真空至少一项, 撤墙则否决'
    if depth is None or not depth.valid:
        return EvidenceResult(False, '', 0.0, '盘口数据缺失')
    age = now - depth.snapshotAt
    if age > plan.limits.evidenceMaxAge:
        return EvidenceResult(False, '', age, '证据超过90s')
    if depth.wallPull >= kWallPullVeto:
        return EvidenceResult(False, 'WALL_PULL', age, '撤墙否决')
    absorption = float(row.get('absorption', 0.0) or 0.0)
    long = plan.side == kLong
    absorbed = absorption > 0 if long else absorption < 0
    vacuum = depth.depthDrop >= 0.35 and abs(depth.imbalance) >= 0.15
    if absorbed:
        return EvidenceResult(True, 'ABSORPTION', age, '')
    if vacuum:
        return EvidenceResult(True, 'VACUUM', age, '')
    return EvidenceResult(False, '', age, '无吸收/真空证据')
