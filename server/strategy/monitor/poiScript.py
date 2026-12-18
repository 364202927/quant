from __future__ import annotations

from server.market import kLong
from server.strategy.monitor.poiModels import PoiPair, PoiScript

kStopBufferAtr = 0.3
kStopBufferPct = 0.0005
kMinRRFloor = 1.5


def buildScript(pair: PoiPair, atr: float, createdAt: float = 0.0) -> tuple[PoiScript | None, str]:
    '把候选对转成冻结几何; 4H OB 只参与评分, 这里不做硬过滤'
    if atr <= 0:
        return None, 'ATR非法'
    if not pair.targetPois:
        return None, '无对侧POI目标'
    buffer = max(atr * kStopBufferAtr, pair.entryLiquidity.mid * kStopBufferPct)
    long = pair.side == kLong
    low, high = entryBand(pair)
    stop = low - buffer if long else high + buffer
    if (long and not stop < pair.reclaimPrice) or (not long and not stop > pair.reclaimPrice):
        return None, '止损方向错误'
    targetPoi = _selectTarget(pair, stop, long)
    if targetPoi is None:
        return None, '无满足RR的目标'
    target = targetPoi.low if long else targetPoi.high
    if (long and target <= stop) or (not long and target >= stop):
        return None, '目标方向错误'
    return PoiScript(pair=pair, stopPrice=stop, targetPrice=target,
                     targetPoi=targetPoi, atr=atr, createdAt=createdAt), ''


def _selectTarget(pair: PoiPair, stop: float, long: bool):
    '目标按距离顺序取第一条在最差入场价仍满足 RR 下限的对侧POI'
    low, high = entryBand(pair)
    worst = high if long else low
    for target in pair.targetPois:
        targetPrice = target.low if long else target.high
        risk = abs(worst - stop)
        reward = (targetPrice - worst) if long else (worst - targetPrice)
        if risk > 0 and reward > 0 and reward / risk >= kMinRRFloor:
            return target
    return None


def nextTargetPrice(script: PoiScript) -> float:
    '主目标完成后的剩余目标: 下一层对侧POI近端; 没有下一层则用当前目标区远端'
    target = script.targetPoi
    if target is None:
        return script.targetPrice
    long = script.side == kLong
    zones = script.pair.targetPois
    pos = next((index for index, zone in enumerate(zones) if zone.key == target.key), -1)
    if pos >= 0 and pos + 1 < len(zones):
        following = zones[pos + 1]
        return following.low if long else following.high
    return target.high if long else target.low


def buildScripts(pairs: tuple[PoiPair, ...], atr: float,
                 createdAt: float = 0.0) -> tuple[tuple[PoiScript, ...], tuple[str, ...]]:
    scripts, warnings = [], []
    for pair in pairs:
        script, reason = buildScript(pair, atr, createdAt)
        if script is None:
            warnings.append(f'{pair.side}:{reason}')
            continue
        scripts.append(script)
    return tuple(scripts), tuple(warnings)


def entryContains(script: PoiScript, price: float) -> bool:
    '顺势剧本入场区是 reaction 与 entryLiquidity 的并集; 反向剧本只在 POI 本身 ready'
    return any(low <= price <= high for low, high in entryZones(script.pair))


def breakoutTrigger(pair: PoiPair) -> float:
    '突破方向: 多单看阻力上沿, 空单看支撑下沿'
    return pair.reaction.high if pair.side == kLong else pair.reaction.low


def breakoutConfirmed(script: PoiScript, close1h: float) -> bool:
    '突破确认: 1H 收盘穿出 reaction 外沿; 收盘回到区间内不撤销已确认状态'
    if close1h <= 0:
        return False
    trigger = breakoutTrigger(script.pair)
    return close1h > trigger if script.side == kLong else close1h < trigger


def breakoutReady(script: PoiScript, price: float) -> bool:
    '确认后等待突破延续或回踩; 价格回到原 POI 的反侧则不可入场'
    reaction = script.pair.reaction
    return price >= reaction.low if script.side == kLong else price <= reaction.high


def rrAt(script: PoiScript, price: float) -> float:
    risk = abs(price - script.stopPrice)
    if risk <= 0 or price <= 0:
        return 0.0
    reward = (script.targetPrice - price) if script.side == kLong else (price - script.targetPrice)
    return reward / risk if reward > 0 else 0.0


def reactionStop(script: PoiScript) -> float:
    '持仓上移止损时使用反应 POI 外沿, 与剧本初始 entryLiquidity 止损分开'
    reaction = script.pair.reaction
    buffer = max(script.atr * kStopBufferAtr, reaction.mid * kStopBufferPct)
    return reaction.low - buffer if script.side == kLong else reaction.high + buffer


def entryBand(pair: PoiPair) -> tuple[float, float]:
    '顺势剧本合并 POI 与入场流动性; 同一 POI 的反向剧本只在 POI 区间内 ready'
    zones = entryZones(pair)
    return min(zone[0] for zone in zones), max(zone[1] for zone in zones)


def entryZones(pair: PoiPair) -> tuple[tuple[float, float], ...]:
    '剧本有效入场区; 同一 POI 的反向剧本只保留 reaction, 不把流动性池当反向入场区'
    reaction = pair.reaction
    if not _isNatural(pair):
        return ((reaction.low, reaction.high),)
    entry = pair.entryLiquidity
    return ((reaction.low, reaction.high), (entry.low, entry.high))


def _isNatural(pair: PoiPair) -> bool:
    return pair.mode == 'RANGE'
