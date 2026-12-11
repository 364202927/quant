import json
import time
from server.market.baseExchange import *
from server.market import kPm, kFullKlineHead, kStopMarket
from server.utils import log, err, warn, generateId, binanceTimestamp

kMaxLimit = 1000    # 现货最大 K 线
kfMaxLimit = 1500   # 合约最大 K 线
kOiMaxLimit = 500   # OI历史单次最大条数
kOiMaxDaysMs = 29 * 86400 * 1000  # 币安OI历史仅保留30天,取29天安全边界
# 项目周期写法 -> 币安interval: 币安只认小写 d
kIntervalMap = {'1D': '1d'}


class binance(baseExchange):
    '币安:只支持 现货/统一账号下的u本位'

    def __init__(self, description: str):
        super().__init__(description, kfMaxLimit)
        self._defaultLv: dict[str, int] = {}

    def _create(self, config: dict):
        super()._create(config)
        api = self._info['api']
        proxy = 'socks5://127.0.0.1:10808'

        def _wsCreate(cls, **options):
            return cls({
                'apiKey':          api['apiKey'],
                'secret':          api['secret'],
                'socksProxy':      proxy,
                'wsSocksProxy':    proxy,
                'enableRateLimit': True,
                'timeout':         30000,
                'options':         options,
            })

        self._ccxt = ccxt.binance({
            'apiKey':          api['apiKey'],
            'secret':          api['secret'],
            'timeout':         30000,
            'enableRateLimit': True,
            'options': {
                'adjustForTimeDifference': True,
                'recvWindow': 10000,
                'defaultType': kSpot
            },
            'portfolioMargin': True,
            'proxies': {'http': proxy, 'https': proxy},
        })
        self._ccxt.load_time_difference()
        self._ccxtSpot = _wsCreate(ccxtpro.binance, defaultType='spot')
        # defaultType 不能写 'papi': ccxt 会把 papi 的 listenKey 缓存进 options['papi'],
        # 而 watchBalance/watchOrders 又把 'papi' 当布尔选项读, 两者冲突会抛 BadRequest;
        # 统一账户由 portfolioMargin=True 走 papi 私有流, 账户桶沿用 ccxt 原生的 'linear'
        self._ccxtUm = _wsCreate(ccxtpro.binance, defaultType='swap', portfolioMargin=True)
        self._klineSpot = _wsCreate(ccxtpro.binance, defaultType='spot')
        self._klineUm = _wsCreate(ccxtpro.binance, defaultType='future')

    def _klineWsClient(self, category: str) -> ccxtpro.Exchange:
        client = self._klineSpot if category == kSpot else self._klineUm
        self._klineWs[category] = client
        return client

    def balance(self, isSpot=True) -> dict:
        super().balance(isSpot)
        pmAcc = self._ccxt.sapiGetPortfolioAccount()
        pmCoin = self._ccxt.papi_get_balance()
        coin = {a: twb for item in pmCoin
                if (a := item['asset']) and (twb := float(item.get('totalWalletBalance', 0))) != 0}
        self._acc[kPm] = {
            'equity': float(pmAcc['accountEquity']),
            'free': float(pmAcc['totalAvailableBalance']),
            'uniMMR': float(pmAcc['uniMMR']),
            'danger': float(pmAcc['accountMaintMargin']),
            'total': coin,
        }
        return self._acc

    def accFree(self, coin: str = '', isPm=False):
        if isPm:
            return self._acc[kPm].get('free')
        return super().accFree(coin)

    def _orderParams(self, category: str) -> dict:
        return {'portfolioMargin': True} if category in (kSwap, kFuture) else {}

    def findOrder(self, symbol: str, orderId: str | int = '', isPos=True, isOpen=False):
        id, category = '', ''
        if symbol:
            category, symbolInfo = self.coinInfo(symbol)
            id = symbolInfo.get('id')
        targetId = str(orderId) if str(orderId) not in ('', '-1') else ''
        if category == kSpot:
            open_orders = self._ccxt.fetch_open_orders(id)
            if targetId:
                open_orders = [o for o in open_orders
                               if str(o.get('id') or o.get('info', {}).get('orderId') or '') == targetId]
            return open_orders
        open_orders, pos_orders = [], []
        if isOpen:
            open_orders = self._ccxt.papi_get_um_openorders()
            if id:
                open_orders = [o for o in open_orders if o['symbol'] == id]
            if targetId:
                open_orders = [o for o in open_orders
                               if str(o.get('orderId') or o.get('id') or '') == targetId]
        if isPos:
            pos_orders = [{
                'symbol': o['symbol'],
                'dir': (kBuy if float(o['positionAmt']) > 0 else kSell) + '_' + o['positionSide'],
                'side': o['positionSide'],
                'open': o['entryPrice'],
                'lv': o['leverage'],
                'unRealized': o['unRealizedProfit'],
                'amount': abs(float(o['positionAmt']))
            } for o in self._ccxt.papiGetUmPositionRisk() if float(o['positionAmt']) != 0]
            if id:
                pos_orders = [p for p in pos_orders if p['symbol'] == id]
        return (open_orders, pos_orders) if isPos else open_orders

    def _contractOrder(self, state: str, symbol: str, amount: float, isMarket: bool, inForce: str,
                       price: float | None = None, lv: int = 1, posSide: str | None = None,
                       clientOrderId: str | None = None, stopPrice: float | None = None):
        _, symbolInfo = self.coinInfo(symbol)
        sid = symbolInfo.get('id')
        if lv and self._defaultLv.get(sid) != lv:
            self._ccxt.papiPostUmLeverage(params={'symbol': sid, 'leverage': lv, 'timestamp': binanceTimestamp()})
            self._defaultLv[sid] = lv

        if stopPrice is not None:
            condParams = {
                'symbol': sid,
                'side': state.upper(),
                'positionSide': posSide,
                'quantity': amount,
                'strategyType': kStopMarket if isMarket else 'STOP',
                'stopPrice': stopPrice,
                'workingType': 'CONTRACT_PRICE',
                'timestamp': binanceTimestamp(),
            }
            if not isMarket:
                condParams['price'] = price
                condParams['timeInForce'] = inForce
            if clientOrderId:
                condParams['newClientStrategyId'] = clientOrderId
            return self._ccxt.papiPostUmConditionalOrder(params=condParams)

        params = {
            'symbol': sid,
            'side': state.upper(),
            'positionSide': posSide,
            'quantity': amount,
            'type': kMarket if isMarket else kLimit
        }
        if not isMarket:
            params['price'] = price
            params['timeInForce'] = inForce
        if clientOrderId:
            params['newClientOrderId'] = clientOrderId
        return self._ccxt.papiPostUmOrder(params=params)

    def _cancelOrder(self, symbol: str, id: str):
        _, symbolInfo = self.coinInfo(symbol)
        sid = symbolInfo.get('id')
        if not id:
            return self._ccxt.papiDeleteUmAllOpenOrders(params={'symbol': sid, 'timestamp': binanceTimestamp()})
        return self._ccxt.papiDeleteUmOrder(params={'symbol': sid, 'orderId': id, 'timestamp': binanceTimestamp()})

    def _batchOrders(self, category: str, orders: list[dict]):
        batchList = []
        for order in orders:
            isLimit = order.get('price') is not None
            item = {
                'symbol': order['symbol'],
                'side': order['side'].upper(),
                'positionSide': order['posSide'],
                'quantity': str(order['amount']),
                'type': kLimit if isLimit else kMarket
            }
            if isLimit:
                item['price'] = str(order['price'])
                item['timeInForce'] = order.get('timeInForce', 'GTC')
            batchList.append(item)
        params = {'batchOrders': json.dumps(batchList), 'timestamp': binanceTimestamp()}
        ok, rt = tryCall(lambda: self._ccxt.papiPostUmBatchOrders(params=params))
        return rt if ok else None

    # ── K线 (同时返回OHLCV与主动买卖成交量列) ──
    def _marketKline(self, symbol: str, beginTime: int | None, endTime: int | None = None,
                     timeframe: str = '5m', limit: int = 0) -> pd.DataFrame | None:
        category, symbolInfo = self.coinInfo(symbol)
        if symbolInfo is None:
            raise ValueError(f"未知的交易对: {symbol!r}")
        sid = symbolInfo['id']
        isSpot = category == kSpot
        self._maxLimit = kMaxLimit if isSpot else kfMaxLimit
        params = {'symbol': sid, 'interval': kIntervalMap.get(timeframe, timeframe), 'limit': limit or self._maxLimit}
        if beginTime is not None:
            params['startTime'] = beginTime
        if endTime is not None:
            params['endTime'] = endTime

        api = self._ccxt.publicGetKlines if isSpot else self._ccxt.fapiPublicGetKlines
        rawRows = tryCatch(lambda: api(params=params))
        if not rawRows:
            return None
        # 提取: 0:开盘时间, 1:open, 2:high, 3:low, 4:close, 5:vol, 7:quote_vol, 9:taker_buy_vol, 10:taker_buy_quote_vol
        trimmed = [[r[0], r[1], r[2], r[3], r[4], r[5], r[7], r[9], r[10]] for r in rawRows]
        kline = pdData(head=kFullKlineHead)
        kline.format(trimmed, style='candle')
        return kline.raw()

    # ── 合约持仓量历史 (仅U本位支持, 现货返回None) ──
    def _marketOi(self, symbol: str, beginTime: int | None, endTime: int | None = None,
                  timeframe: str = '5m', limit: int = 0) -> pd.DataFrame | None:
        category, symbolInfo = self.coinInfo(symbol)
        if category == kSpot or symbolInfo is None:
            return None
        minAllowedMs = int(time.time() * 1000) - kOiMaxDaysMs
        params = {
            'symbol': symbolInfo['id'],
            'period': timeframe,
            'limit': min(limit or kOiMaxLimit, kOiMaxLimit)
        }
        if beginTime is not None:
            params['startTime'] = max(beginTime, minAllowedMs)
        if endTime is not None:
            params['endTime'] = endTime
            if params.get('startTime', 0) >= endTime:
                return None

        try:
            rawOi = tryCatch(lambda: self._ccxt.fapiDataGetOpenInterestHist(params=params))
        except ccxt.ExchangeError as exception:
            message = str(exception)
            # 该端点过载时返回503+code=000004, ccxt按body里的code误判成不可重试错误, 这里按网络类降级
            if '000004' not in message and 'Service load is too heavy' not in message:
                raise
            warn(f"[binance] OI接口过载, 本轮跳过 {symbol}: {exception}")
            return None
        if not rawOi:
            return None
        rows = [[int(item['timestamp']), float(item['sumOpenInterest']), float(item['sumOpenInterestValue'])]
                for item in rawOi]
        oiPd = pdData(head=("candle_begin_time", "oi", "oi_val"))
        oiPd.format(rows, style='candle')
        return oiPd.raw()

    # ── 深度快照 (支撑盘口Heatmap) ──
    def depth(self, symbol: str, limit: int = 500):
        category, symbolInfo = self.coinInfo(symbol)
        if symbolInfo is None:
            return None
        params = {'symbol': symbolInfo['id'], 'limit': limit}
        api = self._ccxt.publicGetDepth if category == kSpot else self._ccxt.fapiPublicGetDepth
        return tryCatch(lambda: api(params=params))

    # ── 实时持仓量 (1m 清算热力, 仅U本位合约; 历史OI接口最小5m) ──
    def openInterest(self, symbol: str) -> float | None:
        category, symbolInfo = self.coinInfo(symbol)
        if category == kSpot or symbolInfo is None:
            return None
        rawOi = tryCatch(lambda: self._ccxt.fapiPublicGetOpenInterest({'symbol': symbolInfo['id']}))
        return float(rawOi['openInterest']) if rawOi else None

    # ── 实时预测资金费率与标记价格 (支撑资金费率2H变化方向与基差校验) ──
    def premiumIndex(self, symbol: str) -> dict | None:
        category, symbolInfo = self.coinInfo(symbol)
        if category == kSpot or symbolInfo is None:
            return None
        raw = tryCatch(lambda: self._ccxt.fapiPublicGetPremiumIndex({'symbol': symbolInfo['id']}))
        if not raw:
            return None
        rate = float(raw.get('lastFundingRate') or 0.0)
        return {
            'symbol': symbol,
            'markPrice': float(raw['markPrice']),
            'indexPrice': float(raw['indexPrice']),
            'fundingRate': rate,
            'fundingBps': rate * 1e4,
            'nextFundingTime': int(raw['nextFundingTime']),
            'time': int(raw['time']),
        }

    # ── 监听合约实时强平流 (支撑清算Heatmap) ──
    async def watchLiquidations(self, symbols: list[str]) -> list[dict] | None:
        symbolMap: dict[str, str] = {}
        unifiedList: list[str] = []
        for sym in symbols:
            cat, info = self.coinInfo(sym)
            if cat in (kSwap, kFuture) and info is not None:
                symbolMap[info['symbol']] = sym
                unifiedList.append(info['symbol'])
        if not unifiedList or not hasattr(self._klineUm, 'watch_liquidations_for_symbols'):
            await asyncio.sleep(5.0)
            return []
        liqs = await self._wsCall(
            self._klineUm.watch_liquidations_for_symbols(unifiedList), '强平WS')
        if liqs is None:
            return None
        results = []
        for item in (liqs or []):
            origSym = symbolMap.get(item.get('symbol'))
            if not origSym:
                continue
            side = str(item.get('side') or '').upper()
            qty = float(item.get('contracts') or item.get('amount') or 0.0)
            price = float(item.get('price') or 0.0)
            results.append({
                'symbol': origSym,
                'liq_long': qty * price if side == 'SELL' else 0.0,
                'liq_short': qty * price if side == 'BUY' else 0.0,
            })
        return results

    # ── 市场公开成交历史 (避免与基类个人成交 trades 冲突) ──
    def marketTrades(self, symbol: str, limit: int = 500):
        category, symbolInfo = self.coinInfo(symbol)
        if symbolInfo is None:
            return []
        params = {'symbol': symbolInfo['id'], 'limit': limit}
        api = self._ccxt.publicGetTrades if category == kSpot else self._ccxt.fapiPublicGetTrades
        return tryCatch(lambda: api(params=params)) or []

    def tickers(self, symbol: str):
        category, symbolInfo = self.coinInfo(symbol)
        if symbolInfo is None:
            return None
        params = {'symbol': symbolInfo['id']}
        api = self._ccxt.publicGetTickerPrice if category == kSpot else self._ccxt.fapiPublicGetTickerPrice
        return tryCatch(lambda: api(params=params))

    def orderBook(self, symbol: str, limit: int = 5):
        _, symbolInfo = self.coinInfo(symbol)
        return self._ccxt.fetch_order_book(symbol=symbolInfo.get('id'), limit=limit)

    def fundingRate(self, symbol: str, category: str):
        _, symbolInfo = self.coinInfo(symbol)
        if symbolInfo is None:
            return None
        return tryCatch(lambda: self._ccxt.fapiPublicGetFundingRate(params={'symbol': symbolInfo['id']}))

    def _wsListen(self) -> list[tuple]:
        return [(self._ccxtSpot, 'SPOT'), (self._ccxtUm, 'UM_FUTURE')]

    def ensureStop(self, symbol: str, posSide: str, stopPrice: float, amount: float = 0.0, lv: int = 1) -> dict | None:
        # closePosition 止损单始终覆盖该方向全部持仓; 加仓不重复挂, 移动止损才换价
        existing = self.findStopOrder(symbol)
        if existing is None:
            return None
        matched = next((o for o in existing if o['posSide'] == posSide), None)
        return matched or self.stopOrder(symbol, posSide, amount, stopPrice, lv)

    def stopOrder(self, symbol: str, posSide: str, amount: float, stopPrice: float, lv: int = 1) -> dict | None:
        _, symbolInfo = self.coinInfo(symbol)
        sid = symbolInfo['id']
        # 双向持仓按 positionSide 反向平仓, closePosition=true 自带只减仓;
        # 不传 quantity/reduceOnly, 数量由触发时的实际持仓决定
        params = {
            'symbol': sid,
            'side': self._closeSide(posSide).upper(),
            'positionSide': posSide,
            'type': kStopMarket,
            'algoType': 'CONDITIONAL',
            'triggerPrice': stopPrice,
            'closePosition': 'true',
            'workingType': 'CONTRACT_PRICE',
            'newOrderRespType': 'RESULT',
            'clientAlgoId': generateId(),
            'timestamp': binanceTimestamp(),
        }
        return self._ccxt.papiPostUmAlgoOrder(params=params)

    def findStopOrder(self, symbol: str = '', orderId: str = '') -> list[dict] | None:
        params = {'timestamp': binanceTimestamp()}
        sid = ''
        if symbol:
            _, symbolInfo = self.coinInfo(symbol)
            sid = symbolInfo['id']
            params['symbol'] = sid
        try:
            rows = self._ccxt.papiGetUmAlgoOpenAlgoOrders(params=params)
        except ccxt.BaseError as exception:
            err(f"[binance] 查询止损失败 {symbol}: {exception}")
            return None
        if rows is None:
            return None
        targetId = str(orderId) if orderId else ''
        result: list[dict] = []
        for item in rows:
            if item.get('algoType') not in (None, '', 'CONDITIONAL'):
                continue
            oid = str(item.get('algoId') or '')
            if targetId and oid != targetId:
                continue
            if sid and item.get('symbol') != sid:
                continue
            result.append({
                'orderId': oid,
                'clientOrderId': str(item.get('clientAlgoId') or ''),
                'symbol': item.get('symbol', ''),
                'posSide': item.get('positionSide', ''),
                'stopPrice': float(item.get('triggerPrice') or 0.0),
                'amount': float(item.get('quantity') or 0.0),
                'closePosition': str(item.get('closePosition') or '').lower() == 'true',
            })
        return result

    def amendStopOrder(self, symbol: str, posSide: str, stopPrice: float, amount: float = 0.0, orderId: str = '') -> dict | None:
        existing = self.findStopOrder(symbol, orderId)
        if existing is None:
            err(f"[binance] 查询止损失败, 跳过移止损: {symbol} {posSide}")
            return None
        sameSide = [o for o in existing if o['posSide'] == posSide]
        # 无持仓时不新挂止损, 只清理同向残留; 避免平仓后留下会误杀新仓的空止损
        try:
            _, positions = self.findOrder(symbol, isPos=True, isOpen=False)
        except ccxt.BaseError as exception:
            err(f"[binance] 查询持仓失败, 跳过移止损 {symbol} {posSide}: {exception}")
            return None
        if not any(p['side'] == posSide for p in positions):
            for old in sameSide:
                try:
                    self.cancelStopOrder(symbol, old['orderId'], posSide)
                except ccxt.BaseError as exception:
                    err(f"[binance] 清理残留止损失败 {symbol} {old['orderId']}: {exception}")
            return None
        # 先挂新价 -> 确认成功 -> 再撤同向旧单, 消除裸奔空窗
        newOrder = self.stopOrder(symbol, posSide, 0.0, stopPrice)
        newId = str(newOrder.get('algoId') or '') if isinstance(newOrder, dict) else ''
        if not newId:
            err(f"[binance] 新止损未返回algoId, 保留旧单: {symbol} {posSide}")
            return None
        for old in sameSide:
            if old['orderId'] == newId:
                continue
            try:
                self.cancelStopOrder(symbol, old['orderId'], posSide)
            except ccxt.BaseError as exception:
                err(f"[binance] 撤旧止损失败 {symbol} {old['orderId']}: {exception}")
        return newOrder

    def cancelStopOrder(self, symbol: str, orderId: str = '', posSide: str = '') -> object:
        _, symbolInfo = self.coinInfo(symbol)
        sid = symbolInfo['id']
        if orderId:
            return self._ccxt.papiDeleteUmAlgoOrder(
                params={'symbol': sid, 'algoId': orderId, 'timestamp': binanceTimestamp()}
            )
        if not posSide:
            return self._ccxt.papiDeleteUmAlgoAllOpenOrders(
                params={'symbol': sid, 'timestamp': binanceTimestamp()}
            )
        stops = self.findStopOrder(symbol)
        if stops is None:
            err(f"[binance] 查询止损失败, 跳过撤单: {symbol} {posSide}")
            return None
        results = []
        for stop in stops:
            if stop['posSide'] != posSide or not stop['orderId']:
                continue
            results.append(self._ccxt.papiDeleteUmAlgoOrder(
                params={'symbol': sid, 'algoId': stop['orderId'], 'timestamp': binanceTimestamp()}
            ))
        return results