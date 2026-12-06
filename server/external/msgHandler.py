import asyncio
import os
import random
import pandas as pd
from server.core.engine import engine
from server.indicators.other.kLine import kLine
from server.indicators.other.orderFlow import orderFlow
from server.indicators.volume.cvd import cvd
from server.indicators.volume.openInterest import openInterest
from server.market import eMarketId, kOfHead
from server.utils import switchFn,evtConnect, evtReturn, rtWeb,evtFire,kEvt_Web,kEvt_Engine,kEvt_Market,log,pdData
from server.utils.fileConfig import g_config

eMsgId = {
    #set数据,内部通知
    'sPage':10,

    #get数据，获取信息
    'eWebInit':1000, #web初始化
    'ePage_k':1001,  #行情page 
    'ePage_cta':1002, #策略管理page
    'ePage_test':1003, #回测page
    'ePage_order':1004, #订单管理
    #save数据，设置信息
    'eSaveFile':10000, #保存
    'eStartBackTest':11000,#开启回测
}

class msgHandler:
    "消息事件处理器"

    BACKTEST_TIMEOUT = 600  # 隔离回测最长等待秒数, 仅防策略回调异常导致的永久挂起
    SAMPLE_BARS = 365 * 24 * 12  # 模拟回测随机截取约 1 年的 5m K线
    MARKET_READ_TIMEOUT = 10.0  # 订阅缓存读取超时, 超时回退本地文件
    INITIAL_READ_TIMEOUT = 60.0  # 首次加载等待订阅缓存补齐(冷启动需从交易所分页拉取, 可能数十秒)
    INITIAL_FLOW_TIMEOUT = 30.0  # 首次加载等待OrderFlow就绪
    YEAR_SECONDS = 365 * 86400  # 行情页每次加载的一年
    DEPTH_WINDOW = 1500  # 深度热力只算尾部约5天
    LIQ_WINDOW = 2000   # 清算池只算尾部约7天
    LATEST_BARS = 288   # 轮询最多返回的重叠+新增根数(约1天, 兼容页面长时间未激活后的追帧)
    GRID_BUCKETS_DEFAULT = 800   # 可见区热力网格默认列数
    GRID_WARMUP_DAYS = 7         # 热力网格回放清算池的热身窗口(天)
    MAX_GRID_COLUMNS = 1200      # 热力网格列数上限
    GRID_TOP_ROWS = 30           # 每列保留的清算档位数
    DEPTH_TOP_ROWS = 30          # 每列/每侧保留的深度档位数
    HEAT_INTERVAL_MIN = 60       # 1m热力数据对应的网格列宽下限(秒)
    FAR_FUTURE = pd.Timestamp('2100-01-01')
    KLINE_COLUMNS = ('candle_begin_time', 'open', 'high', 'low', 'close', 'vol')
    FLOW_COLUMNS = ('funding_bps', 'oi', 'oi_val', 'cvd', 'oi_chg', 'oi_pct', 'delta')

    def __init__(self):
        self.__page = 0
        self._minTimes: dict[str, pd.Timestamp | None] = {}
        evtConnect(kEvt_Web, self)
    
    def idTransform(self, id, msg):
        def initWeb():
            info = g_config.info()
            external = g_config.external() 
            user = {
                "userName": info.get("userName", ""),
                "ccxtRetry": info.get("ccxtRetry", 3),
                "console_e": bool(external.get("console", {}).get("enable", 0)),
                "tg_e": bool(external.get("tg", {}).get("enable", 0)),
                "feishu_e": bool(external.get("feishu", {}).get("enable", 0)),
                'page': self.__page
            }
            apiKey = {
                "market": g_config.marketsApi(),
                "newsletter": g_config.newsletterApi(),
                "ai": g_config.aiApi()
            }
            # print("~~~~~~~initWeb~~~~~~~~",user,apiKey)
            # 返回数据: user配置 + apiKey配置+start文件
            return {"user": user, "apiKey": apiKey} #todo:还有start文件
        async def initMarketTrends():
            args = msg[0] if msg else []
            if not args or not str(args[0]).strip():
                return await asyncio.to_thread(self._marketCoins)
            coin = str(args[0]).strip()
            opts = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
            return await self._marketPage(coin, opts)
        def initStartFile():
            return
        def initBacktesting():
            return self.callTask('main','getActiveTasks')
        def initOrders():
            return
        def saveConfig():#保存设置
            g_config.setConfig(msg[0])
            g_config.saveFile()
            #todo:是否重启服务器
            return
        async def startBackTest():#开启回测: id 0=数据隔离, 1=快速回测, 其他=模拟回测取数(symbol)
            args = msg[0][0] if msg and msg[0] else {}
            return await self._runBackTest(args.get('id'), args.get('selectedTask'))
        return switchFn({eMsgId['eWebInit']: initWeb,
                        eMsgId['ePage_k']: initMarketTrends,
                        eMsgId['ePage_cta']:initStartFile,
                        eMsgId['ePage_test']:initBacktesting,
                        eMsgId['ePage_order']:initOrders,
                        eMsgId['eSaveFile']:saveConfig,
                        eMsgId['eStartBackTest']:startBackTest},
                        key=id)
    
    async def _runBackTest(self, id, taskName: str | None = None) -> dict:
        if id == 1:  # 快速回测: 全量一次算完
            return self.callTask(taskName, 'startStrategy')
        if id == 0:  # 数据隔离: 定时器逐段揭示K线
            evtFire(kEvt_Engine, taskName, 'beginTest')
            await self._waitBackTest(taskName)
            return self.callTask(taskName, 'getBacktestResult')
        return await asyncio.to_thread(self._sampleKline, str(id))  # 模拟回测: id 即 symbol

    # 模拟回测取数: 随机截取约 1 年 5m K线, 由前端按所选周期聚合回放
    def _sampleKline(self, symbol: str) -> dict:
        if not symbol or os.path.basename(symbol) != symbol or symbol not in self._marketCoins():
            return {"error": f"未知symbol: {symbol}"}
        data = pdData()
        if not data.readFile(symbol, isFull=True):
            return {"error": f"未找到K线数据: {symbol}"}
        frame = data.raw()
        if len(frame) > self.SAMPLE_BARS:
            start = random.randint(0, len(frame) - self.SAMPLE_BARS)
            frame = frame.iloc[start:start + self.SAMPLE_BARS]
        columns = ['candle_begin_time', 'open', 'high', 'low', 'close', 'vol']
        if 'funding_bps' in frame.columns:
            columns.append('funding_bps')
        frame = frame[columns]
        return {"kLine": rtWeb({'kLine': frame})['kLine']}

    # 隔离回放由定时器推进, 轮询到结束后再取结果; 上限避免策略回调异常导致请求永久挂起
    async def _waitBackTest(self, taskName: str) -> None:
        deadline = asyncio.get_running_loop().time() + self.BACKTEST_TIMEOUT
        while True:
            state = evtFire(kEvt_Engine, taskName, 'testState')
            if not state:
                raise RuntimeError(f"任务 {taskName} 不支持数据隔离回测")
            if not state.get('testing'):
                return
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError(f"回测超时(>{self.BACKTEST_TIMEOUT}s)")
            await asyncio.sleep(0.1)

    # 调用engine功能
    def callTask(self, taskName, fnName):
        rt = evtFire(kEvt_Engine, taskName, fnName)
        if taskName =='main':
            return rt
        return rtWeb(rt)
    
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

    # 1001 行情页: 首次/历史/latest 统一返回 K线合并 OrderFlow + 可选 depth/liq
    async def _marketPage(self, coin: str, opts: dict) -> dict:
        if not coin or os.path.basename(coin) != coin:
            return self._emptyPage()
        coins = await asyncio.to_thread(self._marketCoins)
        if coin not in coins:
            return self._emptyPage()
        gridOpts = opts.get('grid')
        if isinstance(gridOpts, dict):
            return await self._gridPage(coin, gridOpts)
        latest = bool(opts.get('latest'))
        after = self._toUtcTime(opts.get('after'))
        start = self._toUtcTime(opts.get('start'))
        end = self._toUtcTime(opts.get('end'))
        initial = not latest and start is None and end is None
        exName, symbol = coin.split('_', 1)
        kl = kLine()
        self._safeDelimit(kl, exName, [symbol])
        of = orderFlow()
        self._safeDelimit(of, exName, [symbol],
                          depthWindow=self.DEPTH_WINDOW, liqWindow=self.LIQ_WINDOW)
        candles, isHistory = await self._loadCandles(kl, symbol, start, end, latest, after)
        if candles.empty():
            return self._emptyPage()
        funding = await self._tryFunding(kl, symbol, candles)
        if funding is not None:
            candles = self._overlayFunding(candles, funding)
        readTimeout = self.INITIAL_FLOW_TIMEOUT if initial else self.MARKET_READ_TIMEOUT
        await self._loadOrderFlow(of, symbol, candles, isHistory, readTimeout)
        hasMore = await self._pageHasMore(coin, candles, latest, isHistory)
        page = await asyncio.to_thread(self._finishPage, of, candles, latest, after, isHistory, hasMore, False)
        if latest:
            page['heatUpdated'], page['heatEnd'] = self._heatStatus(exName, symbol, opts.get('heatAfter'))
        self._logDepth(coin, page, of)
        self._logLiq(coin, page)
        return page

    @staticmethod
    def _safeDelimit(indicator, exName: str, symbols: list[str], **kwargs) -> None:
        indicator.delimit(exName, symbols, **kwargs)

    # 订阅缓存优先, 失败/超时回退本地文件
    async def _tryCandles(self, kl, symbol: str, seTime: list, fallbackSeTime: list,
                          timeout: float = MARKET_READ_TIMEOUT) -> pdData:
        candles = await asyncio.wait_for(kl.getCandles(symbol, seTime), timeout=timeout)
        if not candles.empty():
            return candles
        log(f"[msgHandler] K线缓存为空, 回退历史文件 {symbol}")
        return await asyncio.to_thread(kl.historyCandles, symbol, fallbackSeTime)

    async def _tryFunding(self, kl, symbol: str, candles: pdData) -> pd.DataFrame | None:
        frame = candles.raw()
        if frame.empty:
            return None
        timeCol = frame.columns[0]
        seTime = [frame[timeCol].iloc[0], frame[timeCol].iloc[-1]]
        funding = await asyncio.wait_for(kl.getFunding(symbol, seTime), timeout=self.MARKET_READ_TIMEOUT)
        return funding.raw()

    @staticmethod
    def _overlayFunding(candles: pdData, funding: pd.DataFrame) -> pdData:
        if funding is None or funding.empty:
            return candles
        frame = candles.raw().drop(columns=['funding_bps'], errors='ignore')
        frame = frame.merge(funding, on='candle_begin_time', how='left')
        return pdData(head=frame.columns.tolist(), data=frame, style='copy')

    async def _loadCandles(self, kl, symbol: str, start, end, latest: bool, after):
        if latest:
            fallback = [after - pd.Timedelta(seconds=self.LIQ_WINDOW * 300), self.FAR_FUTURE] \
                if after is not None else []
            candles = await self._tryCandles(kl, symbol, [], fallback)
            frame = candles.raw()
            if frame.empty:
                return pdData(), False
            endTime = after if after is not None else frame['candle_begin_time'].iloc[-1]
            startTime = endTime - pd.Timedelta(seconds=self.LIQ_WINDOW * 300)
            return self._slicePd(candles, startTime, None), False
        if start is not None and end is not None:
            return await asyncio.to_thread(kl.historyCandles, symbol, [start, end]), True
        candles = await self._tryCandles(kl, symbol, [], [], self.INITIAL_READ_TIMEOUT)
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
            older = await asyncio.to_thread(kl.historyCandles, symbol, [startTime, firstTime])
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

    async def _loadOrderFlow(self, of, symbol: str, candles: pdData, isHistory: bool,
                             timeout: float = MARKET_READ_TIMEOUT) -> None:
        frame = candles.raw()
        seTime = [frame[frame.columns[0]].iloc[0], frame[frame.columns[0]].iloc[-1]]
        if not isHistory:
            await asyncio.wait_for(of.getOrderFlow(symbol, klinePd=candles), timeout=timeout)
            return
        await asyncio.to_thread(of.historyOrderFlow, symbol, seTime, '5m', candles, True)

    # 可见区热力网格: 按图表当前时间窗计算, 返回清算/深度网格(不含K线)
    async def _gridPage(self, coin: str, grid: dict) -> dict:
        start = self._toUtcTime(grid.get('start'))
        end = self._toUtcTime(grid.get('end'))
        if start is None or end is None or end <= start:
            return self._emptyGrid()
        buckets = int(grid.get('buckets') or self.GRID_BUCKETS_DEFAULT)
        buckets = min(max(buckets, 120), self.MAX_GRID_COLUMNS)
        span = (end - start).total_seconds()
        interval = max(self.HEAT_INTERVAL_MIN,
                       int(round(span / buckets / self.HEAT_INTERVAL_MIN)) * self.HEAT_INTERVAL_MIN)
        warmStart = start - pd.Timedelta(days=self.GRID_WARMUP_DAYS)
        exName, symbol = coin.split('_', 1)
        kl = kLine()
        self._safeDelimit(kl, exName, [symbol])
        of = orderFlow()
        self._safeDelimit(of, exName, [symbol],
                          depthWindow=0, liqWindow=0,
                          gridStart=int(start.value // 10 ** 9),
                          gridInterval=interval,
                          gridTopRows=self.GRID_TOP_ROWS,
                          depthTopRows=self.DEPTH_TOP_ROWS)
        try:
            cacheKl = await asyncio.wait_for(kl.getCandles(symbol), timeout=self.MARKET_READ_TIMEOUT)
        except (asyncio.TimeoutError, RuntimeError) as exception:
            log(f"[grid] K线缓存不可用: {exception}")
            cacheKl = pdData()
        try:
            cacheOf = await asyncio.wait_for(of.getOrderFlow(symbol), timeout=self.MARKET_READ_TIMEOUT)
        except (asyncio.TimeoutError, RuntimeError) as exception:
            log(f"[grid] OrderFlow缓存不可用: {exception}")
            cacheOf = pdData()
        try:
            cacheHeat = await asyncio.wait_for(of.getHeat(symbol), timeout=self.MARKET_READ_TIMEOUT)
        except (asyncio.TimeoutError, RuntimeError) as exception:
            log(f"[grid] 1m热力缓存不可用: {exception}")
            cacheHeat = pdData()
        frame = await asyncio.to_thread(self._gridFrame, kl, of, symbol, warmStart, end,
                                        cacheKl, cacheOf, cacheHeat)
        if frame is None or frame.empty():
            return self._emptyGrid()
        await asyncio.to_thread(self._gridCalculate, of, frame)
        liq, depth = of.liqGrid(), of.depthGrid()
        if not liq and not depth:
            return self._emptyGrid()
        heatEnd = self._heatStatus(exName, symbol, None)[1]
        log(f"[grid] {coin} start={start} end={end} interval={interval}s heatEnd={heatEnd} "
            f"liqCells={len(liq['cells']) if liq else 0} depthCells={len(depth['bid']) + len(depth['ask']) if depth else 0}")
        return {'grid': True, 'start': int(start.value // 10 ** 9), 'end': int(end.value // 10 ** 9),
                'liq': liq, 'depth': depth, 'heatEnd': heatEnd}

    # 读取 [warmStart, end] 的K线+OrderFlow(5m) 与 1m 热力帧; 5m帧只保留1m热力覆盖之前的部分
    @staticmethod
    def _gridFrame(kl, of, symbol: str, warmStart, end, cacheKl: pdData, cacheOf: pdData,
                   cacheHeat: pdData) -> pdData | None:
        try:
            histKl = kl.historyCandles(symbol, [warmStart, end])
        except (ValueError, OSError) as exception:
            log(f"[grid] K线历史读取失败: {exception}")
            histKl = pdData()
        klineFrame = msgHandler._concatFrames([
            histKl.raw(),
            msgHandler._sliceFrame(cacheKl.raw(), warmStart, end) if not cacheKl.empty() else None,
        ])
        if klineFrame.empty:
            return None
        try:
            histOf = of.historyOrderFlow(symbol, [warmStart, end], '5m', None, False)
            histOfFrame = histOf.raw()
        except (ValueError, OSError) as exception:
            log(f"[grid] OrderFlow历史读取失败: {exception}")
            histOfFrame = None
        ofFrame = msgHandler._concatFrames([
            histOfFrame,
            msgHandler._sliceFrame(cacheOf.raw(), warmStart, end) if not cacheOf.empty() else None,
        ])
        candlesPd = pdData(head=klineFrame.columns.tolist(), data=klineFrame, style='copy')
        if ofFrame.empty:
            baseFrame = klineFrame
        else:
            baseFrame = candlesPd.pfMerge([candlesPd, ofFrame], key='compared')
        try:
            histHeat = of.historyHeat(symbol, [warmStart, end])
            histHeatFrame = histHeat.raw()
        except (ValueError, OSError) as exception:
            log(f"[grid] 1m热力历史读取失败: {exception}")
            histHeatFrame = None
        heatFrame = msgHandler._concatFrames([
            histHeatFrame,
            msgHandler._sliceFrame(cacheHeat.raw(), warmStart, end) if not cacheHeat.empty() else None,
        ])
        if heatFrame.empty:
            return pdData(head=baseFrame.columns.tolist(), data=baseFrame, style='copy')
        timeCol = heatFrame.columns[0]
        heatFirst = heatFrame[timeCol].min()
        preFrame = baseFrame[baseFrame[timeCol] < heatFirst] if timeCol in baseFrame.columns else baseFrame
        merged = msgHandler._concatFrames([preFrame, heatFrame])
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

    @staticmethod
    def _gridCalculate(of, frame: pdData) -> None:
        msgHandler._applyFlow(frame)
        of._pd = frame
        of.calculate(frame)

    # orderFlow只消费cvd/oi指标列, 行情页在计算前补齐(阻塞计算, 调用方放线程池)
    @staticmethod
    def _applyFlow(frame: pdData) -> None:
        raw = frame.raw()
        if raw.empty or not {'taker_buy_vol', 'vol', 'oi'}.issubset(raw.columns):
            return
        cvd().apply(raw, useTa=True)
        openInterest().apply(raw)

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

    @staticmethod
    def _emptyGrid() -> dict:
        return {'grid': True, 'start': None, 'end': None, 'liq': None, 'depth': None}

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

    # 合并帧裁剪 + 深度/清算数据组装 (阻塞计算, 调用方放线程池)
    def _finishPage(self, of, candles: pdData, latest: bool, after, isHistory: bool, hasMore: bool,
                    grids: bool = False) -> dict:
        source = candles if of._pd.empty() else of._pd
        self._applyFlow(source)
        mergedPd = of.calculate(source, grids)
        frame = mergedPd.raw()
        if frame.empty:
            return self._emptyPage()
        columns = [col for col in (*self.KLINE_COLUMNS, *self.FLOW_COLUMNS) if col in frame.columns]
        frame = frame[columns]
        if latest:
            timeCol = 'candle_begin_time'
            if after is None:
                frame = frame.tail(self.LATEST_BARS)
            else:
                # 页面落后较多时直接返回最新一段, 由前端检测缺口后整体重载, 避免每次只追一天
                frame = frame[frame[timeCol] >= after].tail(self.LATEST_BARS)
        depth = of.depthGrid() if grids else None
        liq = None if isHistory or not grids else of.liqGrid()
        if frame.empty:
            return {'kLine': [], 'start': None, 'end': None, 'hasMore': False, 'depth': depth, 'liq': liq}
        start = int(frame['candle_begin_time'].iloc[0].value // 10 ** 9)
        end = int(frame['candle_begin_time'].iloc[-1].value // 10 ** 9)
        return rtWeb({'kLine': frame, 'start': start, 'end': end, 'hasMore': hasMore,
                      'depth': depth, 'liq': liq})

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

    @staticmethod
    def _logDepth(coin: str, page: dict, of) -> None:
        depth = page.get('depth')
        matrixRows = len(of.getDepthHeatmapMatrix())
        if not depth:
            log(f"[depth] response {coin}: depth=None matrixRows={matrixRows}")
            return
        log(f"[depth] response {coin}: start={depth['start']} end={depth['end']} "
            f"step={depth['step']:g} rows={depth['rows']} bid={len(depth['bid'])} ask={len(depth['ask'])} "
            f"priceMin={depth['priceMin']} matrixRows={matrixRows} kLine={len(page.get('kLine') or [])}")

    @staticmethod
    def _logLiq(coin: str, page: dict) -> None:
        liq = page.get('liq')
        if not liq:
            log(f"[liq] response {coin}: liq=None")
            return
        log(f"[liq] response {coin}: start={liq['start']} end={liq['end']} step={liq['step']:g} "
            f"rows={liq['rows']} cells={len(liq['cells'])} interval={liq['interval']}s "
            f"max={liq['max']:.0f} priceMin={liq['priceMin']}")

    @staticmethod
    def _emptyPage() -> dict:
        return {'kLine': [], 'start': None, 'end': None, 'hasMore': False, 'depth': None, 'liq': None}

    # 处理web id
    def process(self, id, msg):
        print(f"~~~~~~~~~~[消息处理]~~~~~~~~ 消息ID: {id}, 参数: {msg}")
        rt = self.idTransform(id,msg)
        return rt

    #evt消息
    def evtProcess(self, key, *args):
        id = args[0]
        msg = list(args[1:]) if len(args) > 1 else []
        def setPage():
            self.__page = msg[0] if msg else 0
        if id == eMsgId['sPage']:
            setPage()
            return None
        return self.idTransform(id, msg)