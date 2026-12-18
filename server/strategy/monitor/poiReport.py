from __future__ import annotations

from server.indicators.trend.liquidityPool import LiquidityPool
from server.strategy.monitor.poiModels import CandleTag, LiquidityEvent, PoiScript
from server.strategy.monitor.poiScript import breakoutTrigger, entryBand, entryZones


def scriptGenerationText(scripts: tuple[PoiScript, ...], warnings: tuple[str, ...],
                         price: float, newCount: int = 0) -> str:
    '一个1H周期只返回一个字符串; 每张剧本一行, 告警同一次输出'
    targets = sum(1 for script in scripts if script.targetPoi is not None)
    lines = [f'[POI生成] close1h={price:.2f} scripts={len(scripts)} '
             f'targets={targets} new={newCount}']
    for script in scripts:
        pair = script.pair
        tier = '次级' if pair.tier == 'SECONDARY' else '1D'
        direction = '多' if pair.side == 'LONG' else '空'
        location = '支撑' if pair.reaction.side == 'S' else '阻力'
        lines.append(
            f'{pair.side:<5} {location}→{direction} {pair.mode:<8} {tier:<2} '
            f'poi={pair.reaction.low:.1f}~{pair.reaction.high:.1f} '
            f'{readinessText(pair)} liq={poolText(pair.entryLiquidity)} '
            f'band={bandText(pair)} stop={script.stopPrice:.1f} '
            f'target={targetText(script)}')
        first = pair.targetPois[0] if pair.targetPois else None
        if first is not None and script.targetPoi is not None and first.key != script.targetPoi.key:
            lines.append(
                f'TARGET_FALLBACK {pair.side} first={first.low:.1f}~{first.high:.1f} '
                f'selected={script.targetPoi.low:.1f}~{script.targetPoi.high:.1f}')
    lines.extend(f'SKIP {warning}' for warning in warnings)
    return '\n'.join(lines)


def monitorEventText(events: tuple[LiquidityEvent, ...], price: float) -> str:
    if not events:
        return ''
    lines = [f'[流动性] price={price:.2f} events={len(events)}']
    lines.extend(_eventLine(event) for event in events)
    return '\n'.join(lines)


def candleTagText(tags: tuple[CandleTag, ...], price: float) -> str:
    lines = [f'[K线观察] price={price:.2f} tags={len(tags)}']
    lines.extend(f'{tag.tf} {tag.name} at={tag.at:.0f} low={tag.low:.2f} high={tag.high:.2f}'
                 for tag in tags)
    return '\n'.join(lines)


def _eventLine(event: LiquidityEvent) -> str:
    if event.kind == 'WALL_PULL':
        return (f'WALL_PULL {event.side} price={event.price:.2f} '
                f'{event.previous:.0f}->{event.current:.0f} ({event.changePct:.0%})')
    if event.kind == 'DEPTH_DROP':
        return f'DEPTH_DROP ratio={event.current:.2f} drop={event.changePct:.0%} {event.detail}'
    if event.kind == 'IMBALANCE_SHIFT':
        return f'IMBALANCE_SHIFT side={event.side} imbalance={event.current:+.2f} {event.detail}'
    if event.kind == 'LIQ_SPIKE':
        return f'LIQ_SPIKE ratio={event.current:.2f} {event.detail}'
    if event.kind == 'POOL_SWEPT':
        return (f'POOL_SWEPT {event.side} pool={event.poolId} level={event.price:.2f} '
                f'extreme={event.current:.2f} {event.detail}')
    if event.kind == 'DATA_BLIND':
        return f'DATA_BLIND {event.detail}'
    return f'{event.kind} {event.detail}'


def readyText(pair) -> str:
    '有效入场区按价格从低到高列出, 不再用单个流动性池冒充整个 ready 区'
    zones = sorted(entryZones(pair))
    return ','.join(f'{low:.1f}~{high:.1f}' for low, high in zones) if zones else 'none'


def readinessText(pair) -> str:
    '区间剧本列 ready 区, 突破剧本列 1H 确认触发条件'
    if pair.mode != 'BREAKOUT':
        return f'ready={readyText(pair)}'
    operator = '>' if pair.side == 'LONG' else '<'
    return f'trigger=close1h{operator}{breakoutTrigger(pair):.1f}'


def poolText(pool: LiquidityPool | None) -> str:
    return 'none' if pool is None else f'{pool.low:.1f}~{pool.high:.1f}'


def bandText(pair) -> str:
    low, high = entryBand(pair)
    return f'{low:.1f}~{high:.1f}'


def targetText(script: PoiScript) -> str:
    if script.targetPoi is None or script.targetPrice is None:
        return 'none'
    return f'{script.targetPrice:.1f}'
