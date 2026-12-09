import math
from dataclasses import dataclass
from typing import Mapping

kNegInf = float('-inf')


@dataclass(frozen=True)
class Factor:
    """一个打分因子: 从 rows[frame][col] 取值 -> (可按方向折算) -> 阶梯得分(-1~1) × 权重

    ladder: ((下限, 得分), ...) 按下限降序, 取第一个 value >= 下限的得分; 得分可为负(反向扣分);
            空 = 值本身就是得分(已在 -1~1)
    signed: True 时 value 乘方向符号(多 +1 / 空 -1), 即折算成"顺向为正"
    modes:  只在这些模式下参与, 空 = 所有模式
    """

    name: str
    frame: str
    col: str
    weight: float
    ladder: tuple[tuple[float, float], ...] = ()
    signed: bool = False
    modes: tuple[str, ...] = ()


def ladder(value: float, table: tuple[tuple[float, float], ...]) -> float:
    '阶梯取分: 第一个 value >= 下限; 表末尾应放 (-inf, 兜底分), 否则无匹配直接抛错'
    for floor, score in table:
        if value >= floor:
            return score
    raise ValueError(f'阶梯表未覆盖 value={value}, 末行应为 (-inf, 得分)')


def checkWeights(factors: tuple[Factor, ...], modes: tuple[str, ...]) -> None:
    '启动期自检: 每个模式下生效因子的权重之和必须为 1, 保证各模式总分同一量纲'
    for mode in modes:
        total = sum(f.weight for f in factors if not f.modes or mode in f.modes)
        if not math.isclose(total, 1.0, abs_tol=1e-9):
            raise ValueError(f'模式 {mode} 的权重之和 {total} != 1')


def scoreSignal(factors: tuple[Factor, ...], rows: Mapping[str, Mapping], sign: int,
                mode: str = '') -> tuple[float, dict[str, float]]:
    """加权求和打分, 返回 (总分, 各因子贡献明细); 总分范围 -1~1, 因子可正可负
    rows: {帧名: 该帧末行(Series/dict)}; 取不到列(KeyError)或值为 NaN 直接抛错, 不回退"""
    parts: dict[str, float] = {}
    for factor in factors:
        if factor.modes and mode not in factor.modes:
            continue
        value = float(rows[factor.frame][factor.col])
        if math.isnan(value):
            raise ValueError(f'评分因子 {factor.name}: {factor.frame}.{factor.col} 为 NaN')
        value *= sign if factor.signed else 1
        score = ladder(value, factor.ladder) if factor.ladder else max(-1.0, min(1.0, value))
        parts[factor.name] = round(factor.weight * score, 4)
    return round(sum(parts.values()), 4), parts
