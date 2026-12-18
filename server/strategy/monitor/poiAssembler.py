from __future__ import annotations

from dataclasses import replace

from server.indicators.trend.liquidityPool import LiquidityPool
from server.indicators.trend.orderBlock import OrderBlock
from server.indicators.trend.poi import PoiZone
from server.market import kLong, kShort
from server.strategy.monitor.poiModels import PoiPair

kMaxLiquidityAtr = 8.0
kLocalLiquidityAtr = 3.0
kMaxSecondaryWidthAtr = 1.0
kSecondaryRoles = ('RETEST', 'FIRST_EXCHANGE', 'PARTIAL_TARGET')


def buildReactionPairs(parents: tuple[PoiZone, ...], secondaries: tuple[PoiZone, ...],
                       pools1d: tuple[LiquidityPool, ...],
                       lowerPools: tuple[LiquidityPool, ...],
                       blocks: tuple[OrderBlock, ...], price: float,
                       atr1d: float, atr4h: float) -> tuple[tuple[PoiPair, ...], tuple[PoiZone, ...], tuple[str, ...]]:
    '现价两侧最近的支撑/阻力各生成多空两张剧本; 目标取当前方向上的下一层POI'
    reactions = tuple(zone for zone in (*parents, *secondaries) if zone.state == 'fresh')
    if not any(zone.tier == 'PRIMARY' for zone in parents):
        return (), (), ('NO_1D_POI',)
    supports, resistances = reactionLists(reactions, price)
    pairs, active, warnings = [], [], []
    selected = [zones[0] for zones in (supports, resistances) if zones]
    activeKeys = set()
    for reaction in selected:
        for side, targetZones in ((kLong, resistances), (kShort, supports)):
            parent, targets, reason = _selectReaction(reaction, parents, targetZones, side == kLong)
            if reason:
                warnings.append(f'{side}:{reason}')
                continue
            pair = _buildPair(reaction, parent, targets, pools1d, lowerPools, blocks,
                              atr1d, atr4h, side)
            if isinstance(pair, str):
                warnings.append(f'{side}:{pair}')
                continue
            pairs.append(pair)
            if reaction.key not in activeKeys:
                active.append(reaction)
                activeKeys.add(reaction.key)
    return tuple(pairs), tuple(active), tuple(warnings)


def reactionLists(reactions: tuple[PoiZone, ...],
                  price: float) -> tuple[tuple[PoiZone, ...], tuple[PoiZone, ...]]:
    '合格支撑/阻力各一张表; 只按现价到区间边缘的距离排序, 不按1D/次级优先级'
    return (_sortedSide(reactions, price, 'S'), _sortedSide(reactions, price, 'R'))


def _selectReaction(selected: PoiZone, parents: tuple[PoiZone, ...],
                    candidates: tuple[PoiZone, ...], long: bool) -> tuple[
                        PoiZone | None, tuple[PoiZone, ...], str]:
    parent = _parentOf(selected, parents)
    if parent is None:
        return None, (), 'NO_1D_PARENT'
    targets = tuple(zone for zone in candidates
                    if (zone.low > selected.high if long else zone.high < selected.low))
    if not targets:
        return None, (), 'NO_TARGET_POI'
    return parent, targets, ''


def _parentOf(selected: PoiZone, parents: tuple[PoiZone, ...]) -> PoiZone | None:
    if selected.tier != 'SECONDARY':
        return selected
    return next((zone for zone in parents
                 if zone.key == selected.parentId and zone.state == 'fresh'), None)


def _sortedSide(reactions: tuple[PoiZone, ...], price: float, side: str) -> tuple[PoiZone, ...]:
    valid = [zone for zone in reactions if zone.side == side and zone.state == 'fresh']
    if side == 'S':
        valid = [zone for zone in valid if zone.low <= price]
    else:
        valid = [zone for zone in valid if zone.high >= price]
    return tuple(sorted(valid, key=lambda zone: (_edgeDistance(zone, price),
                                                 abs(zone.mid - price), zone.key)))


def _edgeDistance(zone: PoiZone, price: float) -> float:
    if zone.low <= price <= zone.high:
        return 0.0
    return price - zone.high if zone.side == 'S' else zone.low - price


def buildSecondary(parent: PoiZone, candidates: tuple[PoiZone, ...], price: float,
                   atr: float, pools: tuple[LiquidityPool, ...],
                   close1h: float = 0.0, close4h: float = 0.0,
                   consumed: set[str] | None = None, reeval: bool = False) -> PoiZone | None:
    '从父腿内 4H/1H 实体候选里选离现价最近的一条; 1H消耗后只有4H复核能恢复'
    if parent.state != 'fresh' or parent.tier != 'PRIMARY' or atr <= 0:
        return None
    origin = parent.lastAt or parent.startAt
    valid = [zone for zone in candidates
             if _secondaryCandidate(parent, zone, price, atr, pools, origin)]
    if not valid:
        return None
    zone = min(valid, key=lambda item: abs(item.mid - price))
    secondary = replace(zone, side=parent.side, tier='SECONDARY', parentId=parent.key,
                        weight=parent.weight * 0.6, roles=kSecondaryRoles,
                        state='fresh', consumedAt=0.0)
    consumedSet = consumed or set()
    if secondary.key in consumedSet:
        return (secondary if reeval and _backBy4h(parent, zone, close4h)
                else replace(secondary, state='consumed'))
    if _crossedBy1h(parent, zone, close1h):
        return replace(secondary, state='consumed')
    return secondary


def nearestReactions(reactions: tuple[PoiZone, ...], price: float) -> tuple[PoiZone, ...]:
    '兼容调用: 两侧各取最近的有效 reaction; broken 只代表已失效, 不进入候选'
    supports, resistances = reactionLists(reactions, price)
    picked = []
    if supports:
        picked.append(supports[0])
    if resistances:
        picked.append(resistances[0])
    return tuple(picked)


def validateReactions(reactions: tuple[PoiZone, ...],
                      confirmations: tuple[PoiZone, ...]) -> tuple[PoiZone, ...]:
    '用同向且 fresh 的 4H 区间验证 1D reaction, 取重叠最大的确认区间收窄'
    result = []
    for zone in reactions:
        if zone.state != 'fresh':
            continue
        best = None
        for confirm in confirmations:
            if confirm.side != zone.side or confirm.state != 'fresh':
                continue
            low, high = max(zone.low, confirm.low), min(zone.high, confirm.high)
            overlap = high - low
            if overlap <= 0 or (best is not None and overlap <= best[0]):
                continue
            best = (overlap, low, high, confirm)
        if best is None:
            continue
        _, low, high, confirm = best
        result.append(replace(zone, low=low, high=high, mid=(low + high) * 0.5,
                              startAt=max(zone.startAt, confirm.startAt)))
    return tuple(result)


def buildPairs(reactions: tuple[PoiZone, ...], pools: tuple[LiquidityPool, ...],
               blocks: tuple[OrderBlock, ...], price: float, atr: float) -> tuple[PoiPair, ...]:
    '兼容旧调用: 只使用 1D 父级, 不生成次级'
    pairs, _, _ = buildReactionPairs(nearestReactions(reactions, price), (), pools, (), blocks,
                                     price, atr, 0.0)
    return pairs


def nextTargets(pools: tuple[LiquidityPool, ...], side: str, price: float,
                skipId: str = '') -> tuple[LiquidityPool, ...]:
    '目标只取结构流动性且未消耗; 不生成 Fib/ATR 兜底'
    if price <= 0:
        return ()
    valid = [p for p in pools if p.id != skipId and p.state in ('fresh', 'active')]
    if side == kLong:
        result = sorted((p for p in valid if p.low > price), key=lambda p: p.low)
    else:
        result = sorted((p for p in valid if p.high < price), key=lambda p: p.high, reverse=True)
    return tuple(result)


def _buildPair(selected: PoiZone, parent: PoiZone, targetPois: tuple[PoiZone, ...],
               pools1d: tuple[LiquidityPool, ...], lowerPools: tuple[LiquidityPool, ...],
               blocks: tuple[OrderBlock, ...], atr1d: float, atr4h: float,
               side: str) -> PoiPair | str:
    entrySide = kLong if selected.side == 'S' else kShort
    useLower = selected.tier == 'SECONDARY'
    pools = lowerPools if useLower else pools1d
    atr = (atr4h or atr1d) if useLower else atr1d
    entry = _entryLiquidity(selected, pools, entrySide,
                            atr * (kLocalLiquidityAtr if useLower else kMaxLiquidityAtr))
    if entry is None:
        return 'NO_LOCAL_LIQUIDITY' if useLower else 'NO_LIQUIDITY'
    obs = tuple(ob for ob in blocks
                if ob.side == (1 if side == kLong else -1)
                and ob.state != 'broken'
                and min(ob.high, selected.high) > max(ob.low, selected.low))
    return PoiPair(
        id=f'{side}:{selected.tf}:{selected.startAt:.0f}:{selected.mid:.6g}:{entry.id}',
        side=side, reaction=selected, entryLiquidity=entry,
        targetPois=targetPois, orderBlocks=obs,
        sessionId=f'{selected.tf}:{selected.startAt:.0f}',
        parentReaction=parent, secondaryReaction=selected if useLower else None,
        tier=selected.tier)


def _secondaryCandidate(parent: PoiZone, zone: PoiZone, price: float, atr: float,
                        pools: tuple[LiquidityPool, ...], origin: float) -> bool:
    if zone.state != 'fresh':
        return False
    if zone.side != parent.side:
        return False
    if (zone.lastAt or zone.startAt) <= origin:
        return False
    if zone.width > min(parent.width, atr):
        return False
    if not _inParentLeg(parent, zone, price):
        return False
    if any(_overlaps(zone, pool) for pool in pools if pool.state in ('fresh', 'active')):
        return False
    return True


def _inParentLeg(parent: PoiZone, zone: PoiZone, price: float) -> bool:
    if parent.side == 'S':
        return (price >= parent.low and zone.low >= parent.low
                and zone.low <= price and zone.mid >= parent.mid)
    return (price <= parent.high and zone.high <= parent.high
            and zone.high >= price and zone.mid <= parent.mid)


def _crossedBy1h(parent: PoiZone, zone: PoiZone, close1h: float) -> bool:
    if close1h <= 0:
        return False
    return close1h < zone.low if parent.side == 'S' else close1h > zone.high


def _backBy4h(parent: PoiZone, zone: PoiZone, close4h: float) -> bool:
    if close4h <= 0:
        return False
    return close4h >= zone.low if parent.side == 'S' else close4h <= zone.high


def _overlaps(zone: PoiZone, pool: LiquidityPool) -> bool:
    return min(zone.high, pool.high) > max(zone.low, pool.low)


def _entryLiquidity(zone: PoiZone, pools: tuple[LiquidityPool, ...],
                    side: str, maxDistance: float) -> LiquidityPool | None:
    valid = [p for p in pools if p.state == 'fresh' and not p.estimated]
    if side == kLong:
        candidates = [p for p in valid if p.high <= zone.low and zone.low - p.high <= maxDistance]
    else:
        candidates = [p for p in valid if p.low >= zone.high and p.low - zone.high <= maxDistance]
    if not candidates:
        return None
    return min(candidates, key=lambda p: abs(p.mid - zone.mid))
