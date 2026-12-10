from server.market.baseExchange import *
from server.market import kPm
kMaxLimit = 5000  # 交易所仅提供最近5000根K线
kTimeInForce = {'GTC': 'Gtc', 'IOC': 'Ioc', 'FOK': 'Ioc', 'GTX': 'Alo'}


class hyperliquid(baseExchange):
    """Hyperliquid: 现货 + USDC永续(全仓,仅单向持仓)。
    配置: apiKey=钱包地址, secret=钱包私钥(建议使用API钱包)。
    单向持仓下沿用 posSide 语义: sell+LONG / buy+SHORT 为平仓(reduceOnly)"""

    def __init__(self, description: str):
        super().__init__(description, kMaxLimit)
        self._defaultLv: dict[str, int] = {}  # {symbol: leverage}

    def _create(self, config: dict) -> None:
        super()._create(config)
        api = self._info['api']
        options = {'walletAddress': api['apiKey'],
                   'privateKey': api['secret'],
                   'timeout': 30000,
                   'enableRateLimit': True}
        self._ccxt = ccxt.hyperliquid({**options, 'options': {'defaultType': kSpot}})
        self._wsSpot = ccxtpro.hyperliquid({**options, 'options': {'defaultType': 'spot'}})
        self._wsSwap = ccxtpro.hyperliquid({**options, 'options': {'defaultType': 'swap'}})

    def _unified(self, symbol: str) -> str:
        """'swap_xxx' / id / 统一符号 → ccxt统一符号"""
        return self._ccxt.market(slit(symbol, '_')[1] if '_' in symbol else symbol)['symbol']

    # ── 账户 ──
    def balance(self, isSpot=True) -> dict:
        super().balance(isSpot)  # 现货账户 → total/free
        perp = self._ccxt.fetch_balance({'type': 'swap'})
        summary = perp['info']['marginSummary']
        equity = float(summary['accountValue'])
        mmr = float(perp['info']['crossMaintenanceMarginUsed'])
        self._acc[kPm] = {  # 永续账户,抵押币为USDC
            'equity': equity,
            'free': float(perp['info']['withdrawable']),
            'uniMMR': equity / mmr if mmr else 0.0,
            'danger': mmr,
            'total': {'USDC': equity},
        }
        return self._acc

    def accFree(self, coin: str = '', isPm: bool = False):
        if isPm:
            return self._acc[kPm].get('free')
        return super().accFree(coin)

    # ── 订单/持仓查询 ──
    def findOrder(self, symbol: str, orderId: str | int = '', isPos=True, isOpen=False):
        category, symbolInfo = self.coinInfo(symbol) if symbol else ('', {})
        unified = symbolInfo.get('symbol')
        targetId = str(orderId) if str(orderId) not in ('', '-1') else ''

        def _openOrders() -> list[dict]:
            swaps = self._info[kSymbol][kSwap]
            orders = self._ccxt.fetch_open_orders(unified)
            if category != kSpot:
                orders = [o for o in orders if o['symbol'] in swaps]
            return [o for o in orders if not targetId or str(o['id']) == targetId]

        if category == kSpot:
            return _openOrders()
        positions = []
        if isPos:
            positions = [{'symbol': self._ccxt.market(p['symbol'])['id'],
                          'dir': (kBuy if p['side'] == 'long' else kSell) + '_' + p['side'].upper(),
                          'side': p['side'].upper(),
                          'open': p['entryPrice'],
                          'lv': p['leverage'],
                          'unRealized': p['unrealizedPnl'],
                          'amount': abs(float(p['contracts']))}
                         for p in self._ccxt.fetch_positions([unified] if unified else None)
                         if float(p['contracts'] or 0) != 0]
        openOrders = _openOrders() if isOpen else []
        return (openOrders, positions) if isPos else openOrders

    # ── 合约下单 ──
    def _contractOrder(self, state: str, symbol: dict, amount: float, isMarket: bool, inForce: str, price: float | None = None, lv: int = 1, posSide: str | None = None, clientOrderId: str | None = None):
        unified = self._unified(symbol)
        if self._defaultLv.get(unified) != lv:
            self._ccxt.set_leverage(lv, unified)
            self._defaultLv[unified] = lv
        params = {'reduceOnly': (state, posSide) in ((kSell, kLong), (kBuy, kShort))}
        if clientOrderId:
            params['clientOrderId'] = '0x' + clientOrderId  # 要求128位十六进制
        if not isMarket:
            params['timeInForce'] = kTimeInForce.get(inForce, 'Gtc')
        return self._ccxt.create_order(unified, 'market' if isMarket else 'limit', state, amount, price, params)

    # ── 合约撤单 ──
    def _cancelOrder(self, symbol: str, id: str):
        unified = self._unified(symbol)
        if id:
            return self._ccxt.cancel_order(id, unified)
        ids = [o['id'] for o in self._ccxt.fetch_open_orders(unified)]
        return self._ccxt.cancel_orders(ids, unified) if ids else []

    # ── 批量下单 ──
    def _batchOrders(self, category: str, orders: list[dict]):
        """order['symbol'] 为交易所id,与binance一致"""
        requests = [{'symbol': self._ccxt.market(o['symbol'])['symbol'],
                     'type': 'limit' if o.get('price') is not None else 'market',
                     'side': o['side'],
                     'amount': o['amount'],
                     'price': o.get('price'),
                     'params': {'reduceOnly': (o['side'], o.get('posSide')) in ((kSell, kLong), (kBuy, kShort)),
                                'timeInForce': kTimeInForce.get(o.get('timeInForce', 'GTC'), 'Gtc')}}
                    for o in orders]
        ok, rt = tryCall(lambda: self._ccxt.create_orders(requests))
        return rt if ok else None

    # ── K线 ──
    def _marketKline(self, symbol: str, beginTime: int | None, endTime: int | None = None,
                     timeframe: str = '5m', limit: int = 0) -> pd.DataFrame | None:
        params = {'until': endTime} if endTime is not None else {}
        data = tryCatch(lambda: self._ccxt.fetch_ohlcv(
            self._unified(symbol), timeframe, beginTime, limit or self._maxLimit, params))
        if not data:
            return None
        kline = pdData()
        kline.format(data)
        return kline.raw()

    # ── 行情 ──
    def depth(self, symbol: str, limit: int):
        return tryCatch(lambda: self._ccxt.fetch_order_book(self._unified(symbol), limit))

    def orderBook(self, symbol: str, limit: int = 5):
        return self._ccxt.fetch_order_book(self._unified(symbol), limit)

    def trades(self, symbol: str, limit: int):
        """公开成交,字段对齐binance: isBuyerMaker=主动卖出"""
        data = tryCatch(lambda: self._ccxt.fetch_trades(self._unified(symbol), limit=limit)) or []
        return [{'price': t['price'], 'qty': t['amount'], 'quoteQty': t['cost'],
                 'isBuyerMaker': t['side'] == 'sell', 'time': t['timestamp']} for t in data]

    def tickers(self, symbol: str):
        ticker = tryCatch(lambda: self._ccxt.fetch_ticker(self._unified(symbol)))
        return ticker and {'symbol': ticker['symbol'], 'price': ticker['last']}

    def fundingRate(self, symbol: str, category: str = kSwap):
        return tryCatch(lambda: self._ccxt.fetch_funding_rate_history(self._unified(symbol)))

    # ── ws监听 ──
    def _wsListen(self) -> list[tuple]:
        return [(self._wsSpot, 'SPOT'),
                (self._wsSwap, 'SWAP')]
