import abc,talib,ta
import numpy as np
import pandas as pd
from server.utils import pdData,logFormat,logJson,err
from server.utils.science import *


def toFrame(data) -> pd.DataFrame:
    'pdData 取 raw, DataFrame 原样返回(pdData.getIndicators 的返回值也走这里)'
    return data.raw() if isinstance(data, pdData) else data


def lastValue(df: pd.DataFrame, col: str) -> float:
    '取末行指标值; 列缺失/空表/非有限数直接抛错, 不做回退'
    if col not in df.columns:
        raise KeyError(f'缺少列: {col}')
    if df.empty:
        raise ValueError(f'空表无法取 {col}')
    value = float(df[col].iloc[-1])
    if not np.isfinite(value):
        raise ValueError(f'列 {col} 末值非有限数: {value}')
    return value


class baseIndicators(metaclass=abc.ABCMeta):
    """指标基类

    约定: 每个指标实例归策略私有(多策略各自创建, 不共享可变状态);
    计算 = calculate/calculateTa(data) -> pdData; 特征 = 指标.特征名(data, ...) -> 值, 全部显式传 data, 不保存"上次结果"。
    """

    def __init__(self):
        self._pd = pdData()
        self.init()

    @abc.abstractmethod
    def init(self):pass
    @abc.abstractmethod
    def delimit(self, **kWargs):pass #指标参数设置
    @abc.abstractmethod
    def calculate(self, pd:pdData):pass
    @abc.abstractmethod
    def calculateTa(self, pd:pdData):pass

    # ── 子类公共操作(无状态) ──
    lastValue = staticmethod(lastValue)

    @staticmethod
    def _frame(data) -> pd.DataFrame:
        'DataFrame 副本, OHLCV 转数值'
        frame = pd.DataFrame(toFrame(data)).copy()
        for col in ('open', 'high', 'low', 'close', 'vol'):
            if col in frame.columns:
                frame[col] = pd.to_numeric(frame[col], errors='coerce')
        return frame

    @staticmethod
    def _wrap(frame: pd.DataFrame) -> pdData:
        return pdData(data=frame, style='copy')

    @staticmethod
    def _require(frame: pd.DataFrame, cols) -> None:
        missing = [col for col in cols if col not in frame.columns]
        if missing:
            raise KeyError(f'缺少必要列: {missing}')

    @staticmethod
    def barSeconds(frame: pd.DataFrame) -> float:
        'K线周期(秒): candle_begin_time 间隔中位数'
        diffs = pd.to_datetime(frame['candle_begin_time']).diff().dropna().dt.total_seconds()
        if diffs.empty:
            raise ValueError('K线不足 2 根, 无法推断周期')
        return float(diffs.median())