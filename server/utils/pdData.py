import glob, os, json, re
from functools import reduce
from typing import Any

import numpy as np
import pandas as pd

from server.utils import eSampleTs
from server.utils.common import switchFn, readFile as loadFile, writeFile, utc_now
from server.utils.fileConfig import g_config
from server.utils.logger import err

pd.set_option('expand_frame_repr', False)
pd.set_option('display.float_format', '{:.3f}'.format)


def _mergeObBuckets(series: pd.Series) -> str:
    """将大周期(如1h/1d)内所有5m的盘口JSON分桶合并(同价格桶取最大挂单量, 过滤空JSON)"""
    merged: dict[str, float] = {}
    for val in series.dropna():
        if not isinstance(val, str) or len(val) <= 2 or not val.startswith('{'):
            continue
        for k, v in json.loads(val).items():
            if v > merged.get(k, 0.0):
                merged[k] = v
    return json.dumps(merged, separators=(',', ':')) if merged else np.nan


def _fileName(name: str) -> str:
    """行情文件名: 统一symbol去掉结算后缀(':USDT'等)和'/'后就是交易所symbol,
    与历史落盘文件同名; 其余文件系统非法字符换成'_'"""
    return re.sub(r'[\\*?"<>|]', '_', re.sub(r':[^_.]*', '', name).replace('/', ''))


class pdData:
    "pd时间类型数据处理和格式化: 内部(raw)统一存无时区UTC0, 对外 get()/resample() 才转本地时区字符串"

    _timeKey = 'candle_begin_time'
    _extraCols = {
        'funding_bps': 'last',
        'quote_vol': 'sum',
        'taker_buy_vol': 'sum',
        'taker_buy_quote_vol': 'sum',
        'oi': 'last',
        'oi_val': 'last',
        'liq_long_vol': 'sum',
        'liq_short_vol': 'sum',
        'ob_bids': _mergeObBuckets,
        'ob_asks': _mergeObBuckets,
    }
    _ohlcvAgg = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'vol': 'sum'}

    def __init__(self, head=("candle_begin_time", "open", "high", "low", "close", "vol"),
                 read='', style='', data=None):
        self._pf: pd.DataFrame | None = None
        self._head: list[str] = []
        self.setHead(head)
        if read:
            self.readFile(read)
        elif style and data is not None:
            self.format(data, style=style)
        if self._pf is None:
            self._pf = pd.DataFrame(columns=self._head)

    def setHead(self, headTab):
        self._head = list(headTab)

    @property
    def _timeCol(self) -> str:
        return self._head[0]

    @staticmethod
    def _unwrap(obj: Any) -> Any:
        return obj.raw() if isinstance(obj, pdData) else obj

    def asType(self, tabLabel, tabType):
        for label, typ in zip(tabLabel, tabType):
            col = self._pf[label]
            self._pf[label] = self._normalizeTime(col) if typ == 'time' else col.astype(typ)

    def format(self, dataOrTab: Any, style: str = 'candle') -> pd.DataFrame:
        def candle():
            if dataOrTab is None or len(dataOrTab) == 0:
                self._pf = pd.DataFrame(columns=self._head)
                return
            df = pd.DataFrame(dataOrTab).rename(columns=dict(enumerate(self._head)))
            for col in df.columns:
                if col != self._timeCol and col not in ('ob_bids', 'ob_asks'):
                    df[col] = pd.to_numeric(df[col], errors='coerce')
            self._pf = df
            self._pf[self._timeCol] = self._normalizeTime(self._pf[self._timeCol])
            self._resetFormat()

        def xml():
            if dataOrTab is None or len(dataOrTab) == 0:
                self._pf = pd.DataFrame(columns=self._head)
                return
            self._pf = self._normalizeFrame(pd.DataFrame(dataOrTab, columns=self._head))
            self._resetFormat()

        def concat():
            valid = [f for f in dataOrTab if f is not None and not f.empty]
            if not valid:
                self._pf = pd.DataFrame(columns=self._head)
                return
            self._pf = pd.concat(valid, ignore_index=True)
            self._pf[self._timeCol] = self._normalizeTime(self._pf[self._timeCol])
            self._resetFormat()

        def copy():
            unwrapped = self._unwrap(dataOrTab)
            if unwrapped is None or unwrapped.empty:
                self._pf = pd.DataFrame(columns=self._head)
                return
            self._pf = self._normalizeFrame(unwrapped)
            self.setHead(self._pf.columns.tolist())

        switchFn({'candle': candle, 'concat': concat, 'xml': xml, 'copy': copy}, key=style)
        return self._pf

    @staticmethod
    def _normalizeTime(values: Any) -> Any:
        isMs = isinstance(values, (int, float, np.integer, np.floating))
        if isinstance(values, pd.Series):
            if pd.api.types.is_object_dtype(values) or isinstance(values.dtype, pd.StringDtype):
                numeric = pd.to_numeric(values, errors='coerce')
                if len(values) and numeric.notna().all() and (numeric.abs() >= 10 ** 11).all():
                    values = numeric
            isMs = pd.api.types.is_numeric_dtype(values)
        elif isinstance(values, str) and values.strip().isdigit() and len(values.strip()) >= 11:
            values, isMs = int(values), True
        converted = pd.to_datetime(values, unit='ms' if isMs else None, errors='coerce', utc=True)
        if isinstance(converted, pd.Series):
            return converted.dt.tz_localize(None)
        return converted.tz_localize(None) if hasattr(converted, 'tz_localize') else converted

    @classmethod
    def _normalizeFrame(cls, frame: pd.DataFrame) -> pd.DataFrame:
        result = frame.copy()
        if cls._timeKey in result.columns:
            result[cls._timeKey] = cls._normalizeTime(result[cls._timeKey])
        return result

    @classmethod
    def _toLocalTime(cls, values: Any) -> Any:
        converted = cls._normalizeTime(values)
        hours = utc_now()
        offset = pd.Timedelta(hours=hours)
        if isinstance(converted, pd.Series):
            return ((converted + offset).dt.strftime('%Y-%m-%d %H:%M:%S') + f'{hours:+g}').fillna('')
        if converted is pd.NaT:
            return ''
        if isinstance(converted, pd.Timestamp):
            return f'{converted + offset:%Y-%m-%d %H:%M:%S}{hours:+g}'
        return converted

    def _resetFormat(self):
        t = self._timeCol
        for col in self._head:
            if col not in self._pf.columns:
                self._pf[col] = np.nan
        cols = self._head + [c for c in self._extraCols if c in self._pf.columns and c not in self._head]
        self._pf = (self._pf.dropna(subset=[t]).drop_duplicates(subset=[t], keep='last')
                    .sort_values(t).reset_index(drop=True)[cols])

    def raw(self, cols: int | str = '', key: str = '') -> Any:
        if self._pf is None:
            self._pf = pd.DataFrame(columns=self._head)
        data = self._pf if isinstance(cols, str) else self._pf.iloc[cols]
        return data[key] if key else data

    def get(self, cols: int | str = '', key: str = '', offsetUtc: bool = True) -> Any:
        data = self.raw(cols, key)
        result = data.copy() if hasattr(data, 'copy') else data
        if not offsetUtc or result is None:
            return result
        timeKey = self._timeKey
        if isinstance(result, pd.DataFrame) and timeKey in result.columns:
            result[timeKey] = self._toLocalTime(result[timeKey])
        elif isinstance(result, pd.Series) and result.name == timeKey:
            result = self._toLocalTime(result)
        elif isinstance(result, pd.Series) and timeKey in result.index:
            result[timeKey] = self._toLocalTime(result[timeKey])
        elif key == timeKey:
            result = self._toLocalTime(result)
        return result

    def copy(self):
        return self.raw().copy()

    def size(self):
        return 0 if self._pf is None else len(self._pf)

    def empty(self):
        return self.size() == 0

    def set(self, key, value, cols=''):
        if cols == '':
            self._pf[key] = value
            return
        self._pf.at[cols, key] = value

    def getHead(self, cols):
        return self._pf.head(cols)

    def filter(self, *prefixes: str):
        return self._pf[[c for c in self._pf.columns if c.startswith(prefixes)]]

    def pfConcat(self, pfData, reset=True):
        if self._pf is None:
            self._pf = pd.DataFrame(columns=self._head)
        frames = [self._normalizeFrame(f) for f in (self._pf, self._unwrap(pfData))
                  if f is not None and not f.empty]
        if not frames:
            return
        self._pf = pd.concat(frames, ignore_index=reset)
        if reset:
            self._resetFormat()

    def dataConcat(self, dic):
        self.pfConcat(pd.DataFrame([dic]))

    def pfMerge(self, dataTab, key="merage"):
        frames = [self._normalizeFrame(self._unwrap(item)) for item in dataTab if item is not None]

        def compared():
            left, right = frames[:2]
            if right.empty:
                return left.copy()
            tKey = left.columns[0]
            rightClean = right.drop(columns=[c for c in right.columns if c in left.columns and c != tKey])
            return pd.merge(left, rightClean, left_on=tKey, right_on=rightClean.columns[0], how='left')

        def leftJoin():
            merged = compared()
            self._pf = merged
            self.setHead(self._pf.columns.tolist())
            return self._pf

        def merge():
            self._pf = reduce(lambda l, r: pd.merge(l, r, on=self._timeKey, how='inner'), frames)
            self.setHead(self._pf.columns.tolist())
            return self._pf

        return switchFn({'compared': compared, 'left': leftJoin, 'merage': merge}, key=key)

    def resample(self, timeframe: str, seTime: list | None = None,
                 offsetUtc: bool = True, utcLocal: bool = True) -> pd.DataFrame:
        """重采样K线: utcLocal=True 保持本地时区日切; utcLocal=False 按UTC0日切"""
        t = self._timeCol
        offset = pd.Timedelta(hours=utc_now())
        pf = self.raw()
        if pf.empty:
            return pf.copy()
        if seTime and len(seTime) >= 2:
            start, end = [pd.to_datetime(x) - (offset if isinstance(x, str) else pd.Timedelta(0))
                          for x in seTime[:2]]
            pf = pf[pf[t].between(start, end)]

        def finish(frame):
            if offsetUtc and not frame.empty:
                frame[t] = self._toLocalTime(frame[t])
            return frame

        if pf.empty:
            return finish(pf.copy())
        isAlready5m = timeframe == '5m' and (len(pf) < 2 or (pf[t].iloc[-1] - pf[t].iloc[-2]) >= pd.Timedelta(minutes=5))
        if isAlready5m:
            return finish(pf.copy())

        rule = '5min' if timeframe == '5m' else eSampleTs.get(timeframe)
        if not rule:
            raise ValueError(f'不支持的周期: {timeframe}')
        isLocal = utcLocal and timeframe in ('1D', '1W', '1M')
        pf = pf.assign(**{t: pf[t] + offset}) if isLocal else pf
        agg = {col: self._ohlcvAgg.get(col) or self._extraCols.get(col, 'last')
               for col in pf.columns if col != t}

        sampled = pf.resample(rule, on=t, closed='left', label='left').agg(agg)
        if isLocal:
            sampled.index -= offset
        # 空桶不是K线: OHLC 为 NaN 而 vol 被 sum 成 0, dropna(how='all') 会放过它, 必须按 OHLC 丢
        return finish(sampled.dropna(subset=[col for col in self._ohlcvAgg if col in sampled.columns]).reset_index())

    def save2File(self, fileName: str) -> None:
        if self.empty():
            return
        pf = self._normalizeFrame(self._pf)
        path = g_config.fils('marketsPath')
        for year, yearData in pf.groupby(pf[self._timeCol].dt.year):
            yearPath = os.path.join(path, str(year))
            os.makedirs(yearPath, exist_ok=True)
            if not writeFile(yearData, os.path.join(yearPath, _fileName(fileName))):
                err("保存失败:", year, fileName)

    def readFile(self, fileName: str, isFull: bool = False) -> bool:
        cleanName = _fileName(fileName[:-8] if fileName.endswith('.parquet') else fileName)
        pattern = os.path.join(glob.escape(g_config.fils('marketsPath')), '[0-9][0-9][0-9][0-9]',
                               glob.escape(cleanName) + '.parquet')
        filePaths = sorted(glob.glob(pattern), reverse=True)
        frames = [pf for pf in map(self._readParquet, filePaths if isFull else filePaths[:1])
                  if pf is not None and not pf.empty]
        if not frames:
            return False
        self.format(frames, style='concat')
        return True

    @staticmethod
    def _readParquet(path: str, columns: list[str] | None = None) -> pd.DataFrame | None:
        if columns:
            try:
                return pd.read_parquet(path, columns=list(columns))
            except (ValueError, KeyError, OSError):
                pass
        try:
            return loadFile(path)
        except (ValueError, KeyError, OSError) as exception:
            err(f"[pdData] 读取损坏文件失败, 已跳过: {path}: {exception}")
            return None

    def readRange(self, fileName: str, start=None, end=None, columns: list[str] | None = None) -> bool:
        if start is None and end is None:
            return self.readFile(fileName, isFull=True)

        def _rangeTime(value):
            if value is None:
                return None
            parsed = pd.to_datetime(value)
            if pd.isna(parsed):
                return None
            if getattr(parsed, 'tzinfo', None) is not None:
                parsed = parsed.tz_convert('UTC').tz_localize(None)
            return parsed - pd.Timedelta(hours=utc_now()) if isinstance(value, str) else parsed

        startTime, endTime = _rangeTime(start), _rangeTime(end)
        cleanName = _fileName(fileName[:-8] if fileName.endswith('.parquet') else fileName)
        pattern = os.path.join(glob.escape(g_config.fils('marketsPath')), '[0-9][0-9][0-9][0-9]',
                               glob.escape(cleanName) + '.parquet')
        filePaths = [(int(os.path.basename(os.path.dirname(path))), path) for path in glob.glob(pattern)]
        filePaths = [(year, path) for year, path in filePaths
                     if (startTime is None or year >= startTime.year)
                     and (endTime is None or year <= endTime.year)]
        if columns is not None and self._timeCol not in columns:
            columns = [self._timeCol, *columns]
        frames = []
        for _, path in sorted(filePaths):
            frame = self._readParquet(path, columns)
            if frame is None or frame.empty:
                continue
            frame = self._normalizeFrame(frame)
            if self._timeCol not in frame.columns:
                continue
            if startTime is not None:
                frame = frame[frame[self._timeCol] >= startTime]
            if endTime is not None:
                frame = frame[frame[self._timeCol] <= endTime]
            if not frame.empty:
                frames.append(frame)
        if not frames:
            return False
        self.format(frames, style='concat')
        return True

    def getIndicators(self, *indicators: "baseIndicators") -> "pdData":
        '依次串接指标 calculateTa, 返回 pdData(取 DataFrame 用 baseIndicators.toFrame)'
        return reduce(lambda pf, indicator: indicator.calculateTa(pf), indicators, self._pf.copy())