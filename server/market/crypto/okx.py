from server.market.baseExchange import *
kMaxLimit = 100  # 最大k线数据

# todo:批次下单没做


class okx(baseExchange):
    _name = "okx"

    def __init__(self, description: str):
        super().__init__(description, kMaxLimit)

    def _create(self, config: dict) -> None:
        super()._create(config)
        self._ccxt = ccxt.okx({
            'apiKey': config['apiKey'],
            'secret': config['secret'],
            'password': config['passphrase'],
            'timeout': 3000,
            'enableRateLimit': True,
        })

    # def showApi(self):
    #     print("~~~~私有~~~~~",*list(dir(ccxt.okx())), sep='\n')
    #     print('~~~~支持信息~~~~~~')
    #     logFormat(self._ccxt.has)

    # SPOT：币币,MARGIN：币币杠杆,SWAP：永续合约,FUTURES：交割合约,OPTION：期权
    def optionOrder(self, **kwargs):
        state = kwargs['state']
        symbol = strReplace(kwargs['symbol'])
        params = {'instId': symbol}
        if state == 'buy' or state == 'sell':
            params.update({
                'tdMode': 'isolated',  # 交易模式(isolated逐，cross全)
                'side': state,  # 订单方向，buy sell
                'posSide': state == 'buy' and 'long' or 'short',  # 持仓方向，long short 平仓
                'ordType': 'market',  # 类型，market，limit，
                'sz': kwargs['amount'],  # 委托数量
            })
            if kwargs.get('price'):  # 限价委托
                params['ordType'] = 'limit'
                params['px'] = kwargs.get('price')
            if kwargs.get('tp'):  # 止盈
                params['tpTriggerPx'] = kwargs.get('tp')
                params['tpOrdPx'] = '-1'
            if kwargs.get('sl'):  # 止损
                params['slTriggerPx'] = kwargs.get('sl')
                params['slOrdPx'] = '-1'
            # 设置杠杆倍数，如有挂单会失败
            rt = self._ccxt.privatePostAccountSetLeverage(params={
                'instId': symbol,
                'posSide': state == 'buy' and 'long' or 'short',
                'lever': kwargs.get("lv") and str(kwargs['lv']) or '1',
                'mgnMode': 'isolated'})
            # print('杠杆倍数:', rt['data'][0].get('lever'))
        elif state == 'cancel':
            params['ordId'] = kwargs['id']
        elif state == 'bill':
            params['mgnMode'] = 'isolated'
            params['posSide'] = kwargs['posSide']
        # print("~~~params~~~",state, params)
        rt = switchFn({'buy': self._ccxt.privatePostTradeOrder,
                       'sell': self._ccxt.privatePostTradeOrder,
                       'cancel': self._ccxt.privatePostTradeCancelOrder,
                       'bill': self._ccxt.privatePostTradeClosePosition},
                      key=state, params=params)
        return rt

    # spot现货，swap永续，future期权              symbol:BTC-USD-SWAP #BTC/USDT
    def _marketKline(self, symbol: str, beginTime: int | None, endTime: int | None, timeframe: str = '5m', limit: int = 0) -> pd.DataFrame | None:
        category, newSymbol = slit(symbol, '_')
        params = {'instId': newSymbol,
                  'bar': timeframe,  # [1m/3m/5m/15m/30m/1H/2H/4H]
                  'limit': limit == 0 and self._maxLimit or limit}
        if beginTime is not None:
            params['before'] = str(max(beginTime - 1, 0))
        if endTime is not None:
            params['after'] = str(endTime)
        if category == 'spot':
            kLineData = self._ccxt.publicGetMarketHistoryIndexCandles(
                params=params)
        elif category == "swap":
            kLineData = self._ccxt.publicGetMarketHistoryCandles(params=params)
        else:
            raise ValueError(f"未知的交易品种类型: {category!r} (symbol={symbol!r})")
        if not kLineData or not kLineData.get('data'):
            return None
        pdata = pdData()
        pdata.format(kLineData['data'], style='candle')
        return pdata.raw()

    def _instId(self, symbol: str) -> str:
        _, info = self.coinInfo(symbol)
        return info['id'] if info else slit(symbol, '_')[1]

    def stopOrder(self, symbol: str, posSide: str, amount: float, stopPrice: float, lv: int = 1) -> dict | None:
        instId = self._instId(symbol)
        params = {
            'instId': instId,
            'tdMode': 'cross',
            'side': self._closeSide(posSide),
            'posSide': posSide.lower(),
            'ordType': 'conditional',
            'sz': str(amount),
            'slTriggerPx': str(stopPrice),
            'slOrdPx': '-1',
            'reduceOnly': True,
        }
        return self._ccxt.privatePostTradeOrderAlgo(params=params)

    def findStopOrder(self, symbol: str = '', orderId: str = '') -> list[dict]:
        params = {'ordType': 'conditional', 'instType': 'SWAP'}
        if symbol:
            params['instId'] = self._instId(symbol)
        if orderId:
            params['algoId'] = str(orderId)
        rt = tryCatch(lambda: self._ccxt.privateGetTradeOrdersAlgoPending(params=params)) or {}
        return [{
            'orderId': str(o.get('algoId') or ''),
            'symbol': o.get('instId', ''),
            'posSide': str(o.get('posSide') or '').upper(),
            'stopPrice': float(o.get('slTriggerPx') or 0.0),
            'amount': float(o.get('sz') or 0.0),
        } for o in rt.get('data', [])]

    def amendStopOrder(self, symbol: str, posSide: str, stopPrice: float, amount: float = 0.0, orderId: str = '') -> dict | None:
        existing = [o for o in self.findStopOrder(symbol, orderId) if o['posSide'] == posSide]
        if not existing:
            return self.stopOrder(symbol, posSide, amount, stopPrice) if amount > 0 else None
        params = {
            'instId': self._instId(symbol),
            'algoId': existing[0]['orderId'],
            'newSlTriggerPx': str(stopPrice),
            'newSlOrdPx': '-1',
        }
        return self._ccxt.privatePostTradeAmendAlgos(params=params)

    def cancelStopOrder(self, symbol: str, orderId: str = '', posSide: str = '') -> object:
        instId = self._instId(symbol)
        if orderId:
            targets = [orderId]
        else:
            targets = [o['orderId'] for o in self.findStopOrder(symbol)
                       if not posSide or o['posSide'] == posSide]
        if not targets:
            return []
        payload = [{'instId': instId, 'algoId': oid} for oid in targets]
        return self._ccxt.privatePostTradeCancelAlgos(params=payload)