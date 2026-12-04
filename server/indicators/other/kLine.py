from server.indicators.baseIndicators import *
from server.utils import kEvt_Market, evtFire, evtReturn
from server.market import eMarketId


class kLine(baseIndicators):

    def init(self):
        self._exName = None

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

    async def getOrderFlow(self, symbol: str, seTime: list | None = None, timeFrame: str = '5m', utcLocal: bool = True) -> pdData:
        """获取5m K线并左连接OrderFlow(taker_buy_vol/oi等), 再按需重采样"""
        candles: pdData = await self._request(eMarketId['gcKline'], self._exName, symbol)
        ofData: pdData = await self._request(eMarketId['gcOrderFlow'], self._exName, symbol)
        candles.pfMerge([candles, ofData], key='left')
        if seTime or timeFrame != '5m':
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