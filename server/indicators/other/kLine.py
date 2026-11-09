from server.indicators.baseIndicators import *
from server.utils import kEvt_Market, evtFire, evtReturn
from server.market import eMarketId, kKlineHead

kFileType = '.parquet'


class kLine(baseIndicators):

    def init(self):
        self._exName = None

    def delimit(self, exName: str, symbols: list[str]):
        self._exName = exName
        evtFire(kEvt_Market, eMarketId['scKline'], {exName: symbols})

    def calculate(self, *args: baseIndicators) -> pdData | None:
        if self._pd is None or self._pd.empty():
            return None
        pdResults: pdData | pd.DataFrame = self._pd.raw()
        for indicator in args:
            pdResults = indicator.calculateTa(pdResults)
        return pdResults if isinstance(pdResults, pdData) else pdData(data=pdResults, style='copy')

    def calculateTa(self, *args: baseIndicators) -> pdData | None:
        return self.calculate(*args)

    async def getCandles(self, symbol: str, seTime: list | None = None,timeFrame: str = '5m', cover: bool = True) -> pdData:
        request = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcKline'], self._exName, symbol)
        if request is None:
            raise RuntimeError('K线缓存服务未启动')
        candles: pdData = await request
        if seTime or timeFrame != '5m':
            sampledDf = candles.resample(timeFrame, seTime, offsetUtc=False)
            candles = pdData(head=kKlineHead, data=sampledDf, style='copy')
        if cover:
            self._pd = candles
        return candles

    async def getFunding(self, symbol: str, seTime: list) -> pdData:
        request = evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcFunding'], self._exName, symbol, seTime)
        if request is None:
            raise RuntimeError('资金费率服务未启动')
        return await request

    def historyCandles(self, symbol: str, seTime: list | None = None,timeFrame: str = '5m', cover: bool = False) -> pdData:
        if not self._exName:
            raise ValueError("请先通过 delimit 设置交易所名称")
        fileName = f"{self._exName}_{symbol}"
        fullPd = pdData(head=kKlineHead)
        if seTime:
            if not fullPd.readRange(fileName, seTime[0], seTime[1] if len(seTime) > 1 else None):
                return fullPd
        elif not fullPd.readFile(fileName, True):
            return fullPd
        if seTime or timeFrame != '5m':
            sampledDf = fullPd.resample(timeFrame, seTime, offsetUtc=False)
            fullPd = pdData(head=kKlineHead, data=sampledDf, style='copy')
        result = pdData(head=kKlineHead, data=fullPd.raw(), style='copy')
        if cover:
            self._pd = result
        return result