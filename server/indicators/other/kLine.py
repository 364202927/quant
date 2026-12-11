from server.indicators.baseIndicators import *
from server.utils import kEvt_Market, evtFire, evtReturn
from server.market import eMarketId


class kLine(baseIndicators):

    def init(self):
        self._exName = None
        self._localCache: dict[tuple[str, str, bool], tuple[object, pdData]] = {}

    def delimit(self, exName: str, symbols: list[str], enableOf: bool = False):
        self._exName = exName
        evtId = eMarketId['scOrderFlow'] if enableOf else eMarketId['scKline']
        evtFire(kEvt_Market, evtId, {exName: symbols})

    def calculate(self, *args: baseIndicators) -> pdData | None:
        if self._pd is None or self._pd.raw() is None:
            return None
        pdResults: pdData | pd.DataFrame = self._pd.raw()
        for indicator in args:
            pdResults = indicator.calculateTa(pdResults)
        return pdResults if isinstance(pdResults, pdData) else pdData(data=pdResults, style='copy')

    def calculateTa(self, *args: baseIndicators) -> pdData | None:
        return self.calculate(*args)

    def _request(self, evtId: int, *params):
        request = evtReturn(kEvt_Market, 'storageSubscribe', evtId, *params)
        if request is None:
            raise RuntimeError('K线缓存服务未启动')
        return request

    async def getCandles(self, symbol: str, seTime: list | None = None, timeFrame: str = '5m', cover: bool = True, utcLocal: bool = True) -> pdData:
        if timeFrame == '1m':
            limit = 0 if seTime else 300
            req = evtReturn(kEvt_Market, 'marketMgr', eMarketId['gMarketKline'],
                            self._exName, symbol, '1m', seTime or [], limit)
            if req is None:
                raise RuntimeError('marketMgr 未启动')
            candles: pdData = await req
            if cover:
                self._pd = candles
            return candles

        candles = await self._request(eMarketId['gcKline'], self._exName, symbol)
        if seTime or timeFrame != '5m':
            sampled = candles.resample(timeFrame, seTime, offsetUtc=False, utcLocal=utcLocal)
            candles = pdData(data=sampled, style='copy')
        if cover:
            self._pd = candles
        return candles

    async def getHistory(self, symbol: str, timeFrame: str = '1D', days: int = 0, cover: bool = False) -> pdData:
        """获取长周期历史K线(1D/1h等), days>0时按天数裁剪尾部"""
        candles: pdData = await self._request(eMarketId['gcHistory'], self._exName, symbol, timeFrame, days)
        if days > 0 and not candles.empty():
            raw = candles.raw()
            cutoff = raw['candle_begin_time'].iloc[-1] - pd.Timedelta(days=days)
            candles = pdData(data=raw[raw['candle_begin_time'] >= cutoff].reset_index(drop=True), style='copy')
        if cover:
            self._pd = candles
        return candles

    async def refresh(self, symbol: str) -> None:
        '读 5m/1h 前显式刷新存储缓存, 保证策略拿到刚收盘的那根'
        req = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcRefresh'], self._exName, symbol)
        if req is not None:
            await req

    async def getLocal(self, symbol: str, timeFrame: str = '1D', days: int = 0,
                      withFlow: bool = False) -> pdData:
        """只用本地 5m 基准缓存重采样(不访问交易所), 按 (symbol,timeFrame,withFlow) 缓存;
        未收盘的 5m 先丢掉, 所以 1D/1W 拿到的是上一根已收盘 bar, 不会出现半根日线。
        withFlow=False 只取 OHLCV(POI 用), 避免把盘口 JSON 在 1W/1D 桶里合并拖慢首算"""
        base = (await self.getOrderFlow(symbol, timeFrame='5m') if withFlow
                else await self._request(eMarketId['gcKline'], self._exName, symbol))
        if base.empty():
            return base
        raw = base.raw()
        drop = [c for c in ('ob_bids', 'ob_asks', 'liq_long_vol', 'liq_short_vol') if c in raw.columns]
        if drop:
            raw = raw.drop(columns=drop)
        lastTime = pd.Timestamp(raw['candle_begin_time'].iloc[-1])
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        if lastTime + pd.Timedelta(minutes=5) > now:
            raw = raw.iloc[:-1]
        if raw.empty:
            return pdData(head=base.raw().columns.tolist())
        lastTime = raw['candle_begin_time'].iloc[-1]
        key = (symbol, timeFrame, withFlow)
        cached = self._localCache.get(key)
        if cached is None or cached[0] != lastTime:
            sampled = pdData(data=raw, style='copy').resample(timeFrame, offsetUtc=False, utcLocal=False)
            cached = (lastTime, pdData(data=sampled, style='copy'))
            self._localCache[key] = cached
        frame = cached[1]
        if days > 0 and not frame.empty():
            data = frame.raw()
            cutoff = data['candle_begin_time'].iloc[-1] - pd.Timedelta(days=days)
            frame = pdData(data=data[data['candle_begin_time'] >= cutoff].reset_index(drop=True), style='copy')
        return frame

    async def getOrderFlow(self, symbol: str, seTime: list | None = None, timeFrame: str = '5m', utcLocal: bool = True) -> pdData:
        """获取5m K线并左连接OrderFlow(taker_buy_vol/oi等), 再按需重采样"""
        candles: pdData = await self._request(eMarketId['gcKline'], self._exName, symbol)
        ofData: pdData = await self._request(eMarketId['gcOrderFlow'], self._exName, symbol)
        candles.pfMerge([candles, ofData], key='left')
        if seTime or timeFrame != '5m':
            raw = candles.raw()
            drop = [c for c in ('ob_bids', 'ob_asks', 'liq_long_vol', 'liq_short_vol') if c in raw.columns]
            if drop:
                candles = pdData(data=raw.drop(columns=drop), style='copy')
            sampled = candles.resample(timeFrame, seTime, offsetUtc=False, utcLocal=utcLocal)
            candles = pdData(data=sampled, style='copy')
        return candles

    def historyCandles(self, symbol: str, seTime: list | None = None, timeFrame: str = '5m', cover: bool = False, utcLocal: bool = True) -> pdData:
        """只读取本地历史文件"""
        fullPd = pdData()
        if not fullPd.readFile(f"{self._exName}_{symbol}", True):
            return fullPd
        if seTime or timeFrame != '5m':
            sampled = fullPd.resample(timeFrame, seTime, offsetUtc=False, utcLocal=utcLocal)
            result = pdData(data=sampled, style='copy')
        else:
            result = pdData(data=fullPd, style='copy')
        if cover:
            self._pd = result
        return result