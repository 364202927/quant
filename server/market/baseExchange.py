import asyncio, ccxt, time, traceback
import pandas as pd
import ccxt.pro as ccxtpro
from concurrent.futures import ThreadPoolExecutor
from server.market import (kSpot, kSwap, kFuture, kDelivery, kBuy, kSell,
                           kShort, kLong, kMarket, kLimit, eMarketId, kCancel,
                           kOrderFailedStatuses)
from server.utils import switch, switchFn, tryCatch, tryCall, slit, str2ms, pdData, err, log, warn, timeFrame2Float, evtFireAsync, kEvt_Market, threadCall, spawnTask

kSymbol = 'coinInfo'
kWsConnectTimeout = 30
kFundingRetry = 2   # 资金费率分页遇到网络异常的重试次数(短退避); 执行线程只有1个, 不能无限重试


def _backoff(start: float = 5.0, factor: float = 1.5, cap: float = 60.0):
    delay = start
    while True:
        yield delay
        delay = min(delay * factor, cap)


def _utcMs(value: object) -> int:
    if isinstance(value, pd.Timestamp):
        ts = value.tz_convert('UTC').tz_localize(None) if value.tzinfo is not None else value
        return int(ts.value // 1_000_000)
    return str2ms(value)


class baseExchange:

    def __init__(self, description: str, maxLimit: int):
        self.__description = description
        self._maxLimit = maxLimit
        self._ccxt = None
        self._title = ''
        self._acc = {}
        self._info = {kSymbol: {}, 'api': {}}
        self._balanceRefreshPending = False
        self._balanceRefreshDelay = 1.0
        self._klineWs: dict[str, ccxtpro.Exchange] = {}
        self.wsReady = asyncio.Event()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f'ccxt-{self.__class__.__name__}')

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False)

    async def closeKlineWs(self) -> None:
        clients = list({id(client): client for client in self._klineWs.values()}.values())
        self._klineWs.clear()
        if clients:
            await asyncio.gather(*(client.close() for client in clients), return_exceptions=True)

    def get(self, key: str):
        return switch({
            'id': self.__class__.__name__,
            'des': self.__description,
            'title': self._title,
            'ccxt': self._ccxt,
            'coinInfo': self._info[kSymbol]
        }, key=key)

    def enroll(self, config: dict, title: str):
        self._create(config)
        self._title = title

    def showApi(self):
        log("ccxt版本：", ccxt.__version__, "public/private + get/post + path, 驼峰编码")
        log("~~~~ccxt私有~~~~~\n", dir(self._ccxt))
        log('\n~~~~支持信息~~~~~~\n', self._ccxt.has)

    def balance(self, isSpot=True):
        if not isSpot:
            return
        bal = self._ccxt.fetch_balance()
        def _pos(src: dict) -> dict:
            return {k: fv for k, v in src.items() if v and (fv := float(v)) > 0}
        self._acc = {
            'total': _pos(bal.get('total', {})),
            'free':  _pos(bal.get('free', {})),
        }
        return self._acc

    def requestBalanceRefresh(self) -> None:
        if self._balanceRefreshPending:
            return
        self._balanceRefreshPending = True
        spawnTask(self._refreshBalanceLater(), name=f"balanceRefresh:{self.get('title')}")

    async def _refreshBalanceLater(self) -> None:
        try:
            await asyncio.sleep(self._balanceRefreshDelay)
            bal = await threadCall(self, self.balance)
            if bal:
                evtFireAsync(kEvt_Market, eMarketId['balance'], self.get('id'), self.get('title'), bal)
        except ccxt.BaseError as e:
            log(f"[{self.get('title')}] 余额刷新失败: {e}")
        finally:
            self._balanceRefreshPending = False

    def accFree(self, coin: str = '', isPm: bool = False):
        return self._acc.get('free', {}).get(coin or 'USDT', 0)

    def initMarkets(self, reset: bool = False) -> dict:
        if not reset and self._info.get(kSymbol):
            return self._info[kSymbol]
        self._info[kSymbol] = {kSpot: {}, kSwap: {}, kFuture: {}}
        markets = self._ccxt.loadMarkets()
        for symbol, market in markets.items():
            if market['active'] and market['type'] in self._info[kSymbol]:
                self._info[kSymbol][market['type']][symbol] = {
                    'id': market['id'],
                    'symbol': symbol,
                    'step': market['precision']['amount'],
                    'priceStep': market['precision'].get('price'),
                    'market': market['limits'].get('market'),
                    'amount': market['limits']['amount'],
                    'price': market['limits']['price'],
                    'cost': market['limits']['cost']
                }
        return self._info[kSymbol]

    def coinInfo(self, symbol: str) -> tuple:
        category, newSymbol = slit(symbol, '_')
        market = self.get("coinInfo")

        def _direct() -> dict | None:
            categoryData = market.get(category, {})
            direct = categoryData.get(newSymbol)
            if direct is not None:
                return direct
            return next((item for item in categoryData.values() if item.get('id') == newSymbol), None)

        def _find() -> dict | None:
            res = slit(newSymbol, '-')
            futureSymbol = newSymbol if res is False else res[0]
            catData = market.get(category, {})
            direct = catData.get(futureSymbol)
            if direct is not None:
                return direct
            keys = sorted([k for k in catData if k.split(':')[0] == futureSymbol],
                          key=lambda k: k.split('-')[-1])
            if not keys:
                return None
            sel = int(res[1]) if res else 0
            return catData.get(keys[sel])

        info = switchFn({kFuture: _find, 'default': _direct}, key=category)
        return category, info

    def _paginateFetch(self, fetchFn, symbol: str, seTime: list, timeframe: str, limit: int) -> pd.DataFrame | None:
        beginMs = _utcMs(seTime[0]) if len(seTime) > 0 else None
        endMs = _utcMs(seTime[1]) if len(seTime) > 1 else None

        def _sortAndClip(frame: pd.DataFrame) -> pd.DataFrame:
            frame = frame.sort_values('candle_begin_time').reset_index(drop=True)
            if beginMs is not None:
                frame = frame[frame.candle_begin_time >= pd.to_datetime(beginMs, unit='ms')]
            if endMs is not None:
                frame = frame[frame.candle_begin_time <= pd.to_datetime(endMs, unit='ms')]
            return frame.reset_index(drop=True)

        df = fetchFn(symbol, beginMs, endMs, timeframe, limit)
        if df is None or df.empty:
            return df
        df = df.sort_values('candle_begin_time').reset_index(drop=True)
        if not endMs:
            return df

        allData = [df]
        intervalMs = int(timeFrame2Float(timeframe) * 1000)
        pageBeginMs = beginMs
        while True:
            lastTimeMs = int(pd.Timestamp(df.iloc[-1].candle_begin_time).value // 1_000_000)
            nextBeginMs = lastTimeMs + intervalMs
            if nextBeginMs > endMs or (pageBeginMs is not None and nextBeginMs <= pageBeginMs):
                break
            df = fetchFn(symbol, nextBeginMs, endMs, timeframe, limit)
            if df is None or df.empty:
                break
            df = df.sort_values('candle_begin_time').reset_index(drop=True)
            allData.append(df)
            pageBeginMs = nextBeginMs

        if len(allData) == 1:
            return _sortAndClip(allData[0])
        merged = pd.concat(allData, ignore_index=True).drop_duplicates(subset=['candle_begin_time'], keep='last')
        return _sortAndClip(merged)

    def getKline(self, symbol: str, seTime: list, timeframe: str = '5m', limit: int = 0) -> pd.DataFrame | None:
        return self._paginateFetch(self._marketKline, symbol, seTime, timeframe, limit)

    def getOiHist(self, symbol: str, seTime: list, timeframe: str = '5m', limit: int = 0) -> pd.DataFrame | None:
        # 币安OI接口返回区间内最新limit条, 需按endTime向过去翻页; 无区间/指定limit时保持单页
        if limit or not seTime or len(seTime) < 2:
            return self._paginateFetch(self._marketOi, symbol, seTime, timeframe, limit)
        beginMs = _utcMs(seTime[0])
        endMs = _utcMs(seTime[1])
        pageLimit = 500
        frames: list[pd.DataFrame] = []
        cursor = endMs
        while True:
            page = self._marketOi(symbol, beginMs, cursor, timeframe, pageLimit)
            if page is None or page.empty:
                break
            frames.append(page)
            firstMs = int(pd.Timestamp(page.iloc[0]['candle_begin_time']).value // 10 ** 6)
            if firstMs <= beginMs:
                break
            nextEnd = firstMs - 1
            if nextEnd >= cursor:
                break
            cursor = nextEnd
            if len(page) < pageLimit:
                break
        if not frames:
            return None
        merged = (pd.concat(frames, ignore_index=True)
                  .drop_duplicates(subset=['candle_begin_time'], keep='last')
                  .sort_values('candle_begin_time').reset_index(drop=True))
        return merged[merged['candle_begin_time'] >= pd.to_datetime(beginMs, unit='ms')].reset_index(drop=True)

    # 资金费率历史: 返回 candle_begin_time/funding_bps, 现货返回None; 按since分页拉取
    def fundingHistory(self, symbol: str, seTime: list | None = None, limit: int = 0) -> pd.DataFrame | None:
        category, symbolInfo = self.coinInfo(symbol)
        if symbolInfo is None or category == kSpot or not hasattr(self._ccxt, 'fetch_funding_rate_history'):
            return None
        beginMs = _utcMs(seTime[0]) if seTime and len(seTime) > 0 else None
        endMs = _utcMs(seTime[1]) if seTime and len(seTime) > 1 else None
        pageLimit = limit or 1000
        rows: list[dict] = []
        cursor = beginMs
        retries = kFundingRetry
        while True:
            try:
                page = self._ccxt.fetch_funding_rate_history(symbolInfo['symbol'], cursor, pageLimit)
            except ccxt.NetworkError as exception:
                if retries <= 0:
                    warn(f"[fundingHistory] {symbol} 网络异常, 放弃本轮, 返回已取 {len(rows)} 条: {exception}")
                    break
                retries -= 1
                time.sleep(1.0)
                continue
            retries = kFundingRetry
            if not page:
                break
            rows.extend(page)
            lastMs = int(page[-1]['timestamp'])
            if endMs is not None and lastMs >= endMs:
                break
            nextCursor = lastMs + 1
            if cursor is not None and nextCursor <= cursor:
                break
            cursor = nextCursor
            if len(page) < pageLimit:
                break
        if not rows:
            return None
        frame = pd.DataFrame(
            [(int(row['timestamp']), float(row['fundingRate']) * 1e4)
             for row in rows if row.get('timestamp') is not None and row.get('fundingRate') is not None],
            columns=['candle_begin_time', 'funding_bps']
        )
        if frame.empty:
            return None
        frame['candle_begin_time'] = (pd.to_datetime(frame['candle_begin_time'], unit='ms', utc=True)
                                      .dt.tz_localize(None).dt.floor('5min'))
        if endMs is not None:
            # 结算时间可能比区间末端晚几毫秒, 放宽5分钟避免漏掉末端结算
            frame = frame[frame['candle_begin_time'] <= pd.to_datetime(endMs, unit='ms') + pd.Timedelta(minutes=5)]
        if beginMs is not None:
            frame = frame[frame['candle_begin_time'] >= pd.to_datetime(beginMs, unit='ms')]
        return (frame.drop_duplicates('candle_begin_time', keep='last')
                .sort_values('candle_begin_time').reset_index(drop=True))

    def order(self, typeState: str, symbol: str, totelPrice, amount: float, price: float | None = None,
              isMarket=False, inForce='GTC', posSide: str | None = None, lv: int = 1,
              clientOrderId: str | None = None, stopPrice: float | None = None):
        category, symbolInfo = self.coinInfo(symbol)
        kwargs = {'state': typeState, 'symbol': symbolInfo['id']}
        isSpot = category == kSpot

        def _spotOrder(state: str, symbol, totelPrice=None, amount=None, price=None, clientOrderId=None):
            extraParams = {'clientOrderId': clientOrderId} if clientOrderId else {}
            params = {'symbol': symbol.get('id'), 'side': state, 'type': kMarket, 'amount': amount, 'price': None}
            if amount and price:
                params.update(type=kLimit, price=price)
            elif state == kBuy and amount is None:
                extraParams['quoteOrderQty'] = totelPrice
            elif state == kSell and amount is None:
                raise ValueError(f"现货卖出缺少 amount: {symbol.get('id')}")
            if extraParams:
                params['params'] = extraParams
            return self._ccxt.create_order(**params)

        def _setKwargs():
            kwargs.update(symbol=symbolInfo, totelPrice=totelPrice, amount=amount, price=price, clientOrderId=clientOrderId)
            if isSpot:
                return
            kwargs.update(symbol=symbol, lv=lv, posSide=posSide, isMarket=isMarket,
                          inForce=inForce, stopPrice=stopPrice)
            kwargs.pop('totelPrice', None)

        def _setCancel():
            nonlocal kwargs
            kwargs = {'id': totelPrice, 'symbol': symbolInfo.get('symbol') if isSpot else symbol}

        def _cancelSpot(symbol: str, id: str):
            if id:
                return self._ccxt.cancelOrder(id, symbol)
            return [self._ccxt.cancelOrder(o.get('id'), symbol) for o in self._ccxt.fetch_open_orders(symbol)]

        switchFn({kCancel: _setCancel, 'default': _setKwargs}, key=typeState)
        log("~~~~~~send order~~~~~~~", kwargs)
        dispatch = {
            kBuy: _spotOrder if isSpot else self._contractOrder,
            kSell: _spotOrder if isSpot else self._contractOrder,
            kCancel: _cancelSpot if isSpot else self._cancelOrder
        }
        fn = dispatch.get(typeState)
        return fn(**kwargs) if fn else False

    def _klineWsClient(self, category: str) -> ccxtpro.Exchange:
        client = self._klineWs.get(category)
        if client is not None:
            return client
        exchangeClass = getattr(ccxtpro, self.__class__.__name__)
        defaultType = 'spot' if category == kSpot else 'swap'
        client = exchangeClass({
            'enableRateLimit': True,
            'options': {'defaultType': defaultType},
        })
        self._klineWs[category] = client
        return client

    async def _wsCall(self, coro, label: str):
        "WS兼容层: 各交易所的订阅方法都从这里过, 网络异常统一 warn 并返回None(失败哨兵)"
        try:
            return await coro
        except ccxt.NetworkError as exception:
            warn(f"[{self.get('id')}] {label}网络异常: {exception}")
            return None

    async def watchKlines(self, category: str, symbols: list[str], timeframe: str = '5m') -> dict[str, list] | None:
        symbolMap: dict[str, str] = {}
        subscriptions: list[list[str]] = []
        for symbol in symbols:
            symbolCategory, symbolInfo = self.coinInfo(symbol)
            if symbolCategory != category or symbolInfo is None:
                raise ValueError(f"K线订阅交易对不存在: {self.get('id')}/{symbol}")
            unified = symbolInfo['symbol']
            symbolMap[unified] = symbol
            subscriptions.append([unified, timeframe])
        if not subscriptions:
            return {}
        result = await self._wsCall(
            self._klineWsClient(category).watch_ohlcv_for_symbols(subscriptions, limit=1), f'K线WS {category}')
        if result is None:
            return None
        latest: dict[str, list] = {}
        for unified, timeframes in result.items():
            candles = timeframes.get(timeframe, []) if isinstance(timeframes, dict) else []
            if candles and unified in symbolMap:
                latest[symbolMap[unified]] = candles[-1]
        return latest

    async def watchLiquidations(self, symbols: list[str]) -> list[dict] | None:
        "None=网络失败, []=该交易所未实现强平流, 两者不能混"
        return []

    def trades(self, symbol: str, limit: int = 500) -> list[dict]:
        category, symbolInfo = self.coinInfo(symbol)
        if category == kSwap:
            return self._trades(symbol, limit)
        rt = tryCatch(lambda: self._ccxt.fetch_my_trades(symbolInfo['symbol'], limit=limit))
        return rt or []

    def batchOrders(self, category: str, orders: list[dict]) -> list:
        if not orders or len(orders) > 5:
            err("batchOrders: 订单数量需在1-5之间")
            return []
        return self._batchOrders(category, orders)

    def editOrder(self, orderID: str, symbol: str, side: str, amount: float,
                  price: float, clientOrderId: str | None = None) -> dict | None:
        category, symbolInfo = self.coinInfo(symbol)
        if not symbolInfo or not orderID:
            return None
        params = self._orderParams(category)
        if category == kSpot and clientOrderId:
            params = {**params, 'newClientOrderId': clientOrderId}
        return tryCatch(lambda: self._ccxt.edit_order(
            str(orderID), symbolInfo.get('symbol') or symbolInfo.get('id'),
            'limit', side, amount, price, params))

    def _orderParams(self, category: str) -> dict:
        return {}

    async def run(self) -> None:
        ws_pairs = self._wsListen()
        if not ws_pairs:
            self.wsReady.set()
            return

        async def _tryConnect(exchange, market_type):
            try:
                await asyncio.wait_for(exchange.fetch_balance(), timeout=kWsConnectTimeout)
                return (exchange, market_type)
            except (asyncio.TimeoutError, ccxt.BaseError) as e:
                log(f"[{self.get('title')}] {market_type} WS连接失败: {e},跳过该连接")
            return None

        results = await asyncio.gather(*[_tryConnect(e, mt) for e, mt in ws_pairs])
        connected = [pair for pair in results if pair is not None]
        if not connected:
            err(f"[{self.get('title')}] 全部WS连接失败,本次运行该交易所没有任何实时推送")

        tasks = [
            spawnTask(coro, name=f"ws:{label}:{market_type}:{self.get('title')}")
            for exchange, market_type in connected
            for label, coro in (('balance', self._listen_balance(exchange, market_type)),
                                ('orders', self._listen_orders(exchange, market_type)))
        ]
        self.wsReady.set()
        log("~~~~ws 开始监听~~~")
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            raise
        finally:
            await self._close_ws(ws_pairs)

    def _wsListen(self) -> list[tuple[ccxtpro.Exchange, str]]:
        return []

    async def _close_ws(self, ws_pairs: list[tuple]) -> None:
        await asyncio.gather(*[e.close() for e, _ in ws_pairs], return_exceptions=True)

    async def _ws_loop(self, label: str, market_type: str, callback):
        delays = _backoff()
        failedAt = 0.0
        while True:
            try:
                await callback()
                if failedAt:
                    log(f"[{market_type}] {label} WS已恢复, 中断 {(time.time() - failedAt) / 60:.1f}min")
                    failedAt = 0.0
                delays = _backoff()
            except asyncio.CancelledError:
                raise
            except ccxt.AuthenticationError as e:
                failedAt = failedAt or time.time()
                delay = next(delays)
                err(f"[{market_type}] {label}认证失败: {e} — {delay:.0f}s 后重试")
                await asyncio.sleep(delay)
            except ccxt.NetworkError as e:
                failedAt = failedAt or time.time()
                delay = next(delays)
                err(f"[{market_type}] {label}网络异常: [{type(e).__name__}] {e} — {delay:.0f}s 后重试")
                await asyncio.sleep(delay)
            except Exception as e:
                failedAt = failedAt or time.time()
                delay = next(delays)
                err(f"[{market_type}] {label}严重错误: {e}")
                traceback.print_exc()
                await asyncio.sleep(delay)

    async def _listen_balance(self, exchange, market_type: str):
        async def _on_balance():
            balances = await exchange.watch_balance()
            if market_type == 'SPOT':
                self._sync_balance(balances)
            else:
                self.requestBalanceRefresh()
            evtFireAsync(kEvt_Market, eMarketId['wsBalance'], self.get('id'), self.get('title'), balances)
        await self._ws_loop('资金流', market_type, _on_balance)

    def _sync_balance(self, balances: dict) -> None:
        if not isinstance(balances, dict):
            return
        for key in ('free', 'used', 'total'):
            data = balances.get(key, {})
            if isinstance(data, dict):
                self._acc.setdefault(key, {}).update({k: float(v) for k, v in data.items() if v is not None})

    async def _listen_orders(self, exchange: ccxtpro.Exchange, market_type: str, symbol=None) -> None:
        async def _on_orders():
            orders = await exchange.watch_orders(symbol)
            for order in orders:
                log(f"[{market_type}] ws订单更新: {order['status']} : {order}")
                status = str(order.get('status') or '').lower()
                if status != 'closed' and status not in kOrderFailedStatuses:
                    continue
                evtFireAsync(kEvt_Market, eMarketId['wsOrder'], self.get('title'), order)
                if market_type != 'SPOT':
                    self.requestBalanceRefresh()
        await self._ws_loop('订单流', market_type, _on_orders)

    def _create(self, config: dict):
        self._info['api'] = {'apiKey': config['apiKey'], 'secret': config['secret']}

    def orderBook(self, symbol: str, limit: int = 5): pass
    def depth(self, symbol: str, limit: int = 500): pass
    def openInterest(self, symbol: str) -> float | None: pass
    def premiumIndex(self, symbol: str) -> dict | None: return None
    def tickers(self, symbol: str): pass
    def marketTrades(self, symbol: str, limit: int = 500): pass
    def findOrder(self, symbol: str, orderId: str = '', isPos=True, isOpen=False): pass
    def _accPm(self, account, coin) -> float: return 0
    def _contractOrder(self, state: str, symbol: dict, amount: float, isMarket, inForce,
                       price: float | None = None, lv: int = 1, posSide: str | None = None,
                       clientOrderId: str | None = None, stopPrice: float | None = None): pass
    def _cancelOrder(self, symbol: str, id: str): pass
    def _batchOrders(self, category, orders): pass
    def _trades(self, symbol: str, limit: int = 500) -> list[dict]: pass
    def _marketOi(self, symbol: str, beginTime: int | None, endTime: int | None = None, timeframe: str = '5m', limit: int = 500) -> pd.DataFrame | None: return None

    def _marketKline(self, symbol: str, beginTime: int | None, endTime=None, timeframe: str = '5m', limit: int = 1000):
        return self._ccxt.fetch_ohlcv(symbol=symbol, timeframe=timeframe, since=beginTime, limit=limit)

    def _closeSide(self, posSide: str) -> str:
        return kSell if posSide == kLong else kBuy

    #止损单的操作
    def stopOrder(self, symbol: str, posSide: str, amount: float, stopPrice: float, lv: int = 1) -> dict | None:
        raise NotImplementedError
    # 开仓后确保有止损: 默认每次新挂; 子类可覆盖为"已有则跳过"
    def ensureStop(self, symbol: str, posSide: str, stopPrice: float, amount: float = 0.0, lv: int = 1) -> dict | None:
        return self.stopOrder(symbol, posSide, amount, stopPrice, lv)
    # 查询失败返回None(与"没有止损"的[]区分), 调用方不能把失败当成空
    def findStopOrder(self, symbol: str = '', orderId: str = '') -> list[dict] | None:
        return []
    def amendStopOrder(self, symbol: str, posSide: str, stopPrice: float, amount: float = 0.0, orderId: str = '') -> dict | None:
        raise NotImplementedError
    def cancelStopOrder(self, symbol: str, orderId: str = '', posSide: str = '') -> object:
        raise NotImplementedError