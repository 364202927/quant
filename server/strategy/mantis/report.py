from __future__ import annotations

from server.market import kLong
from server.strategy.mantis.models import HoldingPos, PositionAction
from server.strategy.mantis.qualityScore import QualityResult, kFactorMax
from server.strategy.mantis.budgetSizer import SizingResult
from server.strategy.monitor.poiModels import PoiScript
from server.strategy.monitor.poiReport import (poolText, readinessText, targetText)

kFactorLabels = {
    'poiTier': 'POI', 'trend4h': '4H', 'absorption': '吸收', 'cvd': 'CVD',
    'book': '盘口', 'funding': '资金', 'ob': 'OB', 'liquidity': '流动',
    'oi': 'OI', 'rr': 'RR', 'poc': 'POC',
}


def entryText(scripts: tuple[PoiScript, ...], price: float) -> str:
    lines = [f'[进入POI] price={price:.2f} scripts={len(scripts)}']
    for script in scripts:
        lines.append(_scriptLine(script, price))
    return '\n'.join(lines)


def openText(script: PoiScript, quality: QualityResult, sizing: SizingResult,
             price: float, style: str, riskState: str = '',
             trend1d: str = '', atr4h: float = 0.0) -> str:
    factors = ' | '.join(
        f'{kFactorLabels.get(name, name)}={quality.parts.get(name, 0):g}'
        if maxScore == 0 else
        f'{kFactorLabels.get(name, name)}={quality.parts.get(name, 0):g}/{maxScore:g}'
        for name, maxScore in kFactorMax.items())
    return '\n'.join((
        f'[开单] {script.side} 入场={price:.2f} 止损={script.stopPrice:.2f} '
        f'目标={targetText(script)} RR={quality.rr:.2f} 风格={style} '
        f'风险状态={riskState} 1D趋势={trend1d} ATR4h={atr4h:.2f}',
        f'评分: Q={quality.raw:g}/{quality.total:g}={quality.quality:.1%} {factors}',
        f'资金: 本金预算={sizing.marginBudget:.2f}U ({sizing.marginBudgetPct:.2%}) '
        f'亏损帽={sizing.lossCapPct:.0%} 风险预算={sizing.riskBudget:.2f}U '
        f'名义={sizing.notional:.2f} 保证金={sizing.marginUsed:.2f} '
        f'杠杆={sizing.leverage}x 最大亏损={sizing.maxLoss:.2f}U'))


def blockedText(script: PoiScript, reason: str, price: float = 0.0) -> str:
    pair = script.pair
    return (f'[未开仓] {script.side} {script.id[:24]} price={price:.2f} '
            f'poi={pair.reaction.low:.2f}~{pair.reaction.high:.2f} '
            f'mode={pair.mode} {readinessText(pair)} liq={poolText(pair.entryLiquidity)} '
            f'stop={script.stopPrice:.2f} target={targetText(script)} reason={reason}')


def actionText(pos: HoldingPos, action: PositionAction, price: float) -> str:
    return (f'[{action.kind}] {pos.side} {action.scriptId[:24]} price={price:.2f} '
            f'{action.reason} stop={pos.stopPrice:.2f} target={pos.targetPrice:.2f} '
            f'frac={action.fraction:.0%}')


def closeText(reason: str, pos: HoldingPos, price: float, r: float,
              pnl: float, heldSec: float, detail: str = '') -> str:
    held = f'{heldSec / 3600:.1f}h' if heldSec >= 3600 else f'{heldSec / 60:.0f}min'
    move = (price - pos.entryPrice) * (1 if pos.side == kLong else -1)
    return (f'[平仓] {reason} {pos.side} 开{pos.entryPrice:.2f}→平{price:.2f} '
            f'价差{move:+.2f} R={r:+.2f} 净={pnl:+.2f}U 持仓={held}'
            + (f' | {detail}' if detail else ''))


def _scriptLine(script: PoiScript, price: float) -> str:
    pair = script.pair
    tier = '次级' if pair.tier == 'SECONDARY' else '1D'
    location = '支撑' if pair.reaction.side == 'S' else '阻力'
    direction = '多' if pair.side == kLong else '空'
    return (f'{pair.side:<5} {location}→{direction} {pair.mode:<8} {tier:<2} '
            f'poi={pair.reaction.low:.2f}~{pair.reaction.high:.2f} '
            f'{readinessText(pair)} liq={poolText(pair.entryLiquidity)} '
            f'stop={script.stopPrice:.2f} target={targetText(script)} '
            f'price={price:.2f}')
