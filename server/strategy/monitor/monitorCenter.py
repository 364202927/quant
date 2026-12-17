import asyncio
import os
import random
import time
from dataclasses import asdict
import pandas as pd
from server.market import eMarketId
from server.strategy.base.baseCTA import baseCTA
from server.utils import evtReturn, kEvt_Engine, kEvt_Market, log, pdData, warn
from server.utils.fileConfig import g_config

kPoiTask = 'poiSentinel'


class monitorCenter(baseCTA):
    """web 数据聚合门面: 策略状态与交易所行情只从这里取

    调用方一次发 query(items), 各项取齐后一并返回; 单项失败给 None, 由调用方兜空结构。
    """

    HEARTBEAT = '1m'
    POI_MAX_AGE = 6 * 3600          # poi快照超过该年龄视为失效(哨兵1h刷新一次)
    BACKTEST_SAMPLE_BARS = 365 * 24 * 12   # 模拟回测随机截取约1年的5m K线
    READ_TIMEOUT = 10.0             # 内存态取数的外层兜底
    HEAVY_TIMEOUT = {'market': 180.0, 'backtestSample': 60.0}   # 含多段订阅等待的项
    MARKET_READ_TIMEOUT = 10.0      # 订阅缓存读取超时, 超时回退本地文件
    INITIAL_READ_TIMEOUT = 60.0     # 首次加载等待订阅缓存补齐(冷启动要从交易所分页拉取)
    INITIAL_FLOW_TIMEOUT = 30.0     # 首次加载等待OrderFlow就绪
    YEAR_SECONDS = 365 * 86400      # 行情页每次加载的一年
    LIQ_WINDOW = 2000               # 最新一段的回看根数(约7天)
    LATEST_BARS = 288               # 轮询最多返回的重叠+新增根数
    GRID_BUCKETS_DEFAULT = 800      # 可见区热力网格默认列数
    GRID_WARMUP_DAYS = 7            # 热力网格回放清算池的热身窗口(天)
    MAX_GRID_COLUMNS = 1200         # 热力网格列数上限
    HEAT_INTERVAL_MIN = 60          # 1m热力数据对应的网格列宽下限(秒)
    FAR_FUTURE = pd.Timestamp('2100-01-01')
    KLINE_COLUMNS = ('candle_begin_time', 'open', 'high', 'low', 'close', 'vol')
    FLOW_COLUMNS = ('funding_bps', 'oi', 'oi_val', 'cvd', 'oi_chg', 'oi_pct', 'delta')

    def __init__(self) -> None:
        super().__init__()
        self._minTimes: dict[str, pd.Timestamp | None] = {}
        self._warned: set[str] = set()
        self._marketLock = asyncio.Lock()   # 指标实例全类共享, 行情计算必须串行

    async def load(self) -> None:
        self.regTime(self.HEARTBEAT)
        self.regIndicators({'kLine': 'other.kLine', 'orderFlow': 'other.orderFlow',
                            'cvd': 'volume.cvd', 'oi': 'volume.openInterest'})
        log(f'[monitorCenter] 数据聚合入口就绪, 心跳 {self.HEARTBEAT}')

    def update_1m(self, tabId: str, timeKey: str) -> None:
        '心跳占位: 数据都在 query 时现取, 不落第二份缓存'
        pass

    # ── 统一入口 ──
    async def query(self, payload: dict) -> dict:
        'payload: {items: [...], args: {...}} -> {item: {ok, ts, data}}'
        payload = payload or {}
        items = payload.get('items') or []
        args = payload.get('args') or {}
        providers = self._providers()
        values = await asyncio.gather(*(
            self._item(providers.get(name), name, args) for name in items), return_exceptions=True)
        return {name: self._record(name, value) for name, value in zip(items, values)}

    async def _item(self, provider, name: str, args: dict):
        if not callable(provider):
            return None
        timeout = self.HEAVY_TIMEOUT.get(name, self.READ_TIMEOUT)
        return await asyncio.wait_for(provider(args), timeout=timeout)

    def _record(self, name: str, value) -> dict:
        if isinstance(value, BaseException):
            if name not in self._warned:
                self._warned.add(name)
                warn(f'[monitorCenter] {name} 取数失败, 返回空: {value!r}')
            return {'ok': False, 'ts': time.time(), 'data': None}
        self._warned.discard(name)
        return {'ok': value is not None, 'ts': time.time(), 'data': value}

    def _providers(self) -> dict:
        return {'strategies': self._strategies, 'poi': self._poi, 'coins': self._coins,
                'market': self._market, 'backtestSample': self._backtestSample}

    # ── 策略态 ──
    async def _strategies(self, args: dict) -> list[dict]:
        return evtReturn(kEvt_Engine, 'engine', 'main', 'getTasks') or []

    async def _poi(self, args: dict) -> dict | None:
        snapshot = self.readState(kPoiTask, 'poiSnapshot', maxAgeSec=self.POI_MAX_AGE)
        return asdict(snapshot) if snapshot is not None else None

    # ── 交易所行情 ──
    async def _coins(self, args: dict) -> list[str]:
        return await asyncio.to_thread(self._marketCoins)

    async def _backtestSample(self, args: dict) -> dict:
        return await asyncio.to_thread(self._sampleKline, str(args.get('symbol') or ''))

    # 行情页: 首次/历史/latest 统一返回K线合并OrderFlow; 传 grid 时走热力网格
    async def _market(self, args: dict) -> dict | None:
        coin = str(args.get('coin') or '').strip()
        opts = args.get('opts') if isinstance(args.get('opts'), dict) else {}
        if not coin or os.path.basename(coin) != coin:
            return None
        coins = await asyncio.to_thread(self._marketCoins)
        if coin not in coins:
            return None
        async with self._marketLock:   # kLine/orderFlow 是实例指标, 同一时刻只算一个请求
            if isinstance(opts.get('grid'), dict):
                return await self._gridPage(coin, opts['grid'])
            return await self._marketPage(coin, opts)

    async def _marketPage(self, coin: str, opts: dict) -> dict | None:
        latest = bool(opts.get('latest'))
        after = self._toUtcTime(opts.get('after'))
        start = self._toUtcTime(opts.get('start'))
        end = self._toUtcTime(opts.get('end'))
        initial = not latest and start is None and end is None
        exName, symbol = coin.split('_', 1)
        self.kLine.delimit(exName, [symbol])
        self.orderFlow.delimit(exName, [symbol])
        candles, isHistory = await self._loadCandles(symbol, start, end, latest, after)
        if candles.empty():
            return None
        readTimeout = self.INITIAL_FLOW_TIMEOUT if initial else self.MARKET_READ_TIMEOUT
        flow = await self._loadOrderFlow(symbol, candles, isHistory, readTimeout)
        hasMore = await self._pageHasMore(coin, candles, latest, isHistory)
        page = await asyncio.to_thread(self._finishPage, candles, flow, latest, after, hasMore)
        if latest:
            page['heatUpdated'], page['heatEnd'] = self._heatStatus(exName, symbol, opts.get('heatAfter'))
        return page

    # 订阅缓存优先, 失败/超时回退本地文件
    async def _tryCandles(self, symbol: str, seTime: list, fallbackSeTime: list,
                          timeout: float = MARKET_READ_TIMEOUT) -> pdData:
        candles = await asyncio.wait_for(self.kLine.getCandles(symbol, seTime), timeout=timeout)
        if not candles.empty():
            return candles
        log(f"[monitorCenter] K线缓存为空, 回退历史文件 {symbol}")
        return await asyncio.to_thread(self.kLine.historyCandles, symbol, fallbackSeTime)

    async def _loadCandles(self, symbol: str, start, end, latest: bool, after):
        if latest:
            fallback = [after - pd.Timedelta(seconds=self.LIQ_WINDOW * 300), self.FAR_FUTURE] \
                if after is not None else []
            candles = await self._tryCandles(symbol, [], fallback)
            frame = candles.raw()
            if frame.empty:
                return pdData(), False
            endTime = after if after is not None else frame['candle_begin_time'].iloc[-1]
            startTime = endTime - pd.Timedelta(seconds=self.LIQ_WINDOW * 300)
            return self._slicePd(candles, startTime, None), False
        if start is not None and end is not None:
            return await asyncio.to_thread(self.kLine.historyCandles, symbol, [start, end]), True
        candles = await self._tryCandles(symbol, [], [], self.INITIAL_READ_TIMEOUT)
        frame = candles.raw()
        if frame.empty:
            return pdData(), False
        endTime = frame['candle_begin_time'].iloc[-1]
        startTime = endTime - pd.Timedelta(seconds=self.YEAR_SECONDS)
        sliced = self._slicePd(candles, startTime, None)
        slicedFrame = sliced.raw()
        if slicedFrame.empty:
            return pdData(), False
        # 订阅缓存只有最新一年文件, 年初时最近365天会跨年, 用历史文件补齐前段
        firstTime = slicedFrame['candle_begin_time'].iloc[0]
        if firstTime > startTime:
            older = await asyncio.to_thread(self.kLine.historyCandles, symbol, [startTime, firstTime])
            sliced = self._mergePd(sliced, older)
        return sliced, False

    @staticmethod
    def _mergePd(recent: pdData, older: pdData) -> pdData:
        recentFrame, olderFrame = recent.raw(), older.raw()
        if olderFrame.empty:
            return recent
        if recentFrame.empty:
            return older
        frame = pd.concat([olderFrame, recentFrame], ignore_index=True)
        frame = (frame.drop_duplicates(subset=['candle_begin_time'], keep='last')
                 .sort_values('candle_begin_time').reset_index(drop=True))
        return pdData(head=frame.columns.tolist(), data=frame, style='copy')

    @staticmethod
    def _slicePd(pdObj: pdData, start=None, end=None) -> pdData:
        frame = pdObj.raw()
        if frame.empty:
            return pdData()
        timeCol = frame.columns[0]
        if start is not None:
            frame = frame[frame[timeCol] >= start]
        if end is not None:
            frame = frame[frame[timeCol] <= end]
        frame = frame.reset_index(drop=True)
        return pdData(head=frame.columns.tolist(), data=frame, style='copy')

    async def _loadOrderFlow(self, symbol: str, candles: pdData, isHistory: bool,
                             timeout: float = MARKET_READ_TIMEOUT) -> pdData:
        '取本请求对应的OrderFlow帧: 实时走订阅缓存(覆盖self.orderFlow._pd), 历史段走文件'
        frame = candles.raw()
        seTime = [frame[frame.columns[0]].iloc[0], frame[frame.columns[0]].iloc[-1]]
        if not isHistory:
            return await asyncio.wait_for(self.orderFlow.getOrderFlow(symbol, klinePd=candles),
                                          timeout=timeout)
        return await asyncio.to_thread(self.orderFlow.historyOrderFlow, symbol, seTime, '5m', candles, True)

    # 可见区热力网格: 按图表当前时间窗计算, 返回清算/深度网格(不含K线)
    async def _gridPage(self, coin: str, grid: dict) -> dict | None:
        start = self._toUtcTime(grid.get('start'))
        end = self._toUtcTime(grid.get('end'))
        if start is None or end is None or end <= start:
            return None
        buckets = int(grid.get('buckets') or self.GRID_BUCKETS_DEFAULT)
        buckets = min(max(buckets, 120), self.MAX_GRID_COLUMNS)
        span = (end - start).total_seconds()
        interval = max(self.HEAT_INTERVAL_MIN,
                       int(round(span / buckets / self.HEAT_INTERVAL_MIN)) * self.HEAT_INTERVAL_MIN)
        warmStart = start - pd.Timedelta(days=self.GRID_WARMUP_DAYS)
        exName, symbol = coin.split('_', 1)
        self.kLine.delimit(exName, [symbol])
        self.orderFlow.delimit(exName, [symbol], gridStart=int(start.value // 10 ** 9),
                               gridInterval=interval)
        cacheKl = await self._optionalRead(self.kLine.getCandles(symbol), 'K线')
        cacheOf = await self._optionalRead(self.orderFlow.getOrderFlow(symbol), 'OrderFlow')
        cacheHeat = await self._optionalRead(self.orderFlow.getHeat(symbol), '1m热力')
        frame = await asyncio.to_thread(self._gridFrame, symbol, warmStart, end,
                                        cacheKl, cacheOf, cacheHeat)
        if frame is None or frame.empty():
            return None
        await asyncio.to_thread(self._gridCalculate, frame)
        liq, depth = self.orderFlow.liqGrid(), self.orderFlow.depthGrid()
        if not liq and not depth:
            return None
        heatEnd = self._heatStatus(exName, symbol, None)[1]
        # log(f"[grid] {coin} start={start} end={end} interval={interval}s heatEnd={heatEnd} "
        #     f"liqCells={len(liq['cells']) if liq else 0} "
        #     f"depthCells={len(depth['bid']) + len(depth['ask']) if depth else 0}")
        return {'grid': True, 'start': int(start.value // 10 ** 9), 'end': int(end.value // 10 ** 9),
                'liq': liq, 'depth': depth, 'heatEnd': heatEnd}

    async def _optionalRead(self, request, label: str) -> pdData:
        try:
            return await asyncio.wait_for(request, timeout=self.MARKET_READ_TIMEOUT)
        except (asyncio.TimeoutError, RuntimeError) as exception:
            log(f"[grid] {label}缓存不可用: {exception}")
            return pdData()

    # 读取 [warmStart, end] 的K线+OrderFlow(5m) 与 1m 热力帧; 5m帧只保留1m热力覆盖之前的部分
    def _gridFrame(self, symbol: str, warmStart, end, cacheKl: pdData, cacheOf: pdData,
                   cacheHeat: pdData) -> pdData | None:
        try:
            histKl = self.kLine.historyCandles(symbol, [warmStart, end])
        except (ValueError, OSError) as exception:
            log(f"[grid] K线历史读取失败: {exception}")
            histKl = pdData()
        klineFrame = self._concatFrames([
            histKl.raw(),
            self._sliceFrame(cacheKl.raw(), warmStart, end) if not cacheKl.empty() else None,
        ])
        if klineFrame.empty:
            return None
        try:
            histOf = self.orderFlow.historyOrderFlow(symbol, [warmStart, end], '5m', None, False)
            histOfFrame = histOf.raw()
        except (ValueError, OSError) as exception:
            log(f"[grid] OrderFlow历史读取失败: {exception}")
            histOfFrame = None
        ofFrame = self._concatFrames([
            histOfFrame,
            self._sliceFrame(cacheOf.raw(), warmStart, end) if not cacheOf.empty() else None,
        ])
        candlesPd = pdData(head=klineFrame.columns.tolist(), data=klineFrame, style='copy')
        if ofFrame.empty:
            baseFrame = klineFrame
        else:
            baseFrame = candlesPd.pfMerge([candlesPd, ofFrame], key='compared')
        try:
            histHeat = self.orderFlow.historyHeat(symbol, [warmStart, end])
            histHeatFrame = histHeat.raw()
        except (ValueError, OSError) as exception:
            log(f"[grid] 1m热力历史读取失败: {exception}")
            histHeatFrame = None
        heatFrame = self._concatFrames([
            histHeatFrame,
            self._sliceFrame(cacheHeat.raw(), warmStart, end) if not cacheHeat.empty() else None,
        ])
        if heatFrame.empty:
            return pdData(head=baseFrame.columns.tolist(), data=baseFrame, style='copy')
        timeCol = heatFrame.columns[0]
        heatFirst = heatFrame[timeCol].min()
        preFrame = baseFrame[baseFrame[timeCol] < heatFirst] if timeCol in baseFrame.columns else baseFrame
        merged = self._concatFrames([preFrame, heatFrame])
        return pdData(head=merged.columns.tolist(), data=merged, style='copy')

    @staticmethod
    def _heatStatus(exName: str, symbol: str, heatAfter) -> tuple[bool, int | None]:
        """时间戳校验: 返回(后端是否已写入比heatAfter更新的1m热力, 最新写入时间)"""
        info = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcHeatInfo'], exName, symbol)
        if not isinstance(info, dict):
            return False, None
        end = info.get('end')
        if end is None:
            return False, None
        try:
            after = int(heatAfter) if heatAfter is not None and heatAfter != '' else None
        except (TypeError, ValueError):
            after = None
        return after is not None and end > after, end

    def _gridCalculate(self, frame: pdData) -> None:
        '热力网格: 先补cvd/oi列, 再让orderFlow按网格参数计算(阻塞计算, 调用方放线程池)'
        self._applyFlow(frame)
        self.orderFlow.calculate(frame)

    # orderFlow只消费cvd/oi指标列, 行情页在计算前补齐(阻塞计算, 调用方放线程池)
    def _applyFlow(self, frame: pdData) -> None:
        raw = frame.raw()
        if raw.empty or not {'taker_buy_vol', 'vol', 'oi'}.issubset(raw.columns):
            return
        self.cvd.apply(raw, useTa=True)
        self.oi.apply(raw)

    @staticmethod
    def _sliceFrame(frame: pd.DataFrame, start, end) -> pd.DataFrame:
        if frame is None or frame.empty:
            return pd.DataFrame()
        timeCol = frame.columns[0]
        sliced = frame[(frame[timeCol] >= start) & (frame[timeCol] <= end)]
        return sliced.reset_index(drop=True)

    @staticmethod
    def _concatFrames(frames: list[pd.DataFrame | None]) -> pd.DataFrame:
        valid = [frame for frame in frames if frame is not None and not frame.empty]
        if not valid:
            return pd.DataFrame()
        merged = pd.concat(valid, ignore_index=True)
        timeCol = merged.columns[0]
        return (merged.drop_duplicates(subset=[timeCol], keep='last')
                .sort_values(timeCol).reset_index(drop=True))

    async def _pageHasMore(self, coin: str, candles: pdData, latest: bool, isHistory: bool) -> bool:
        if latest:
            return False
        if isHistory:
            return not candles.empty()
        minTime = await asyncio.to_thread(self._marketMinTime, coin)
        frame = candles.raw()
        if minTime is None or frame.empty:
            return False
        return minTime.value < frame['candle_begin_time'].iloc[0].value

    # 合并帧裁剪 (阻塞计算, 调用方放线程池); 热力网格走 _gridPage, 这里固定不算网格
    def _finishPage(self, candles: pdData, flow: pdData, latest: bool, after, hasMore: bool) -> dict:
        source = candles if flow.empty() else flow
        self._applyFlow(source)
        mergedPd = self.orderFlow.calculate(source, False)
        frame = mergedPd.raw()
        if frame.empty:
            return {'kLine': [], 'start': None, 'end': None, 'hasMore': False}
        columns = [col for col in (*self.KLINE_COLUMNS, *self.FLOW_COLUMNS) if col in frame.columns]
        frame = frame[columns]
        if latest:
            timeCol = 'candle_begin_time'
            if after is None:
                frame = frame.tail(self.LATEST_BARS)
            else:
                # 页面落后较多时直接返回最新一段, 由前端检测缺口后整体重载, 避免每次只追一天
                frame = frame[frame[timeCol] >= after].tail(self.LATEST_BARS)
        if frame.empty:
            return {'kLine': [], 'start': None, 'end': None, 'hasMore': False, 'depth': None, 'liq': None}
        start = int(frame['candle_begin_time'].iloc[0].value // 10 ** 9)
        end = int(frame['candle_begin_time'].iloc[-1].value // 10 ** 9)
        return {'kLine': frame, 'start': start, 'end': end, 'hasMore': hasMore,
                'depth': None, 'liq': None}

    @staticmethod
    def _toUtcTime(value) -> pd.Timestamp | None:
        if value is None or value == '':
            return None
        if isinstance(value, (int, float)) or str(value).isdigit():
            timestamp = pd.to_datetime(int(value), unit='s')
        else:
            timestamp = pd.to_datetime(value, errors='coerce')
        if pd.isna(timestamp):
            return None
        if getattr(timestamp, 'tzinfo', None) is not None:
            timestamp = timestamp.tz_convert('UTC').tz_localize(None)
        return timestamp

    # ── 本地文件 ──
    # 历史行情文件中的全部币种名, 排除 OrderFlow 落盘文件(<canonical>_<symbol>_of.parquet)
    def _marketCoins(self) -> list[str]:
        root = g_config.fils('marketsPath')
        if not os.path.isdir(root):
            return []
        names = set()
        for year in os.listdir(root):
            yearPath = os.path.join(root, year)
            if not (year.isdigit() and len(year) == 4 and os.path.isdir(yearPath)):
                continue
            for fileName in os.listdir(yearPath):
                if fileName.endswith('.parquet') and not fileName.endswith('_of.parquet'):
                    names.add(os.path.splitext(fileName)[0])
        return sorted(names)

    # 最早年份K线文件的首行时间, 只读K线文件(不带_of), 结果缓存
    def _marketMinTime(self, coin: str) -> pd.Timestamp | None:
        if coin in self._minTimes:
            return self._minTimes[coin]
        root = g_config.fils('marketsPath')
        value = None
        if os.path.isdir(root):
            years = sorted(item for item in os.listdir(root)
                           if item.isdigit() and len(item) == 4
                           and os.path.isdir(os.path.join(root, item)))
            for year in years:
                path = os.path.join(root, year, f"{coin}.parquet")
                if not os.path.isfile(path):
                    continue
                frame = pd.read_parquet(path, columns=['candle_begin_time'])
                if frame.empty:
                    continue
                value = pdData._normalizeTime(frame['candle_begin_time'].iloc[0])
                break
        self._minTimes[coin] = value
        return value

    # 模拟回测取数: 随机截取约 1 年 5m K线, 由前端按所选周期聚合回放
    def _sampleKline(self, symbol: str) -> dict:
        if not symbol or os.path.basename(symbol) != symbol or symbol not in self._marketCoins():
            return {"error": f"未知symbol: {symbol}"}
        data = pdData()
        if not data.readFile(symbol, isFull=True):
            return {"error": f"未找到K线数据: {symbol}"}
        frame = data.raw()
        if len(frame) > self.BACKTEST_SAMPLE_BARS:
            start = random.randint(0, len(frame) - self.BACKTEST_SAMPLE_BARS)
            frame = frame.iloc[start:start + self.BACKTEST_SAMPLE_BARS]
        columns = ['candle_begin_time', 'open', 'high', 'low', 'close', 'vol']
        if 'funding_bps' in frame.columns:
            columns.append('funding_bps')
        return {"kLine": frame[columns]}
