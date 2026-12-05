from server.strategy.base.baseTrade import baseTrade
from server.utils import evtFire, kEvt_Market, spot
from server.market import (
    eMarketId, kSpot, kSwap, kCancel, kAmendStop,
    kBuy, kSell, kLong, kShort, kClose)

class realTrade(baseTrade):
    "订单->发送交易所"

    def __init__(self):
        super().__init__()

    def _order(self, **fields) -> dict:
        base = {'taskName': self.name(), 'amount': None, 'inForce': 'GTC'}
        return {**base, **fields}

    def _spotOrder(self, symbol: str, dir: str, totelPrice, orderBook: int, price, inForce: str) -> dict:
        return self._order(
            type=kSpot, symbol=spot(symbol), totelPrice=totelPrice,
            orderBook=orderBook, price=price, isMarket=orderBook < 0,
            inForce=inForce, lv=0, posSide=None, dir=dir)

    def _swapOrder(self, symbol: str, dir: str, posSide: str, totelPrice, orderBook: int,
                   price, lv: int, inForce: str, stopPrice: str | float | None = None) -> dict:
        data = self._order(
            type=kSwap, symbol=symbol, totelPrice=totelPrice,
            orderBook=orderBook, price=price, isMarket=orderBook < 0,
            inForce=inForce, lv=self._defLv if lv == 0 else lv,
            posSide=posSide, dir=dir)
        if stopPrice is not None:
            data['stopPrice'] = stopPrice
        return data

    def _dispatch(self, evtId, exName, data: dict) -> None:
        targets = exName if exName else [self._exName]
        for name in targets:
            evtFire(kEvt_Market, evtId, {**data, 'exName': name})

    def buy(self, symbol: str, totelPrice: float | str, orderBook: int = 0,
            price: float | None = None, inForce: str = 'GTC',
            exName: list[str] | None = None) -> None:
        data = self._spotOrder(symbol, kBuy, totelPrice, orderBook, price, inForce)
        self._dispatch(eMarketId['submit'], exName, data)

    def sell(self, symbol: str, totelPrice: float | str = 'bet:100', orderBook: int = 0,
             price: float | None = None, inForce: str = 'GTC',
             exName: list[str] | None = None) -> None:
        data = self._spotOrder(symbol, kSell, totelPrice, orderBook, price, inForce)
        self._dispatch(eMarketId['submit'], exName, data)

    def cencel(self, symbol: str, orderID: str = '', exName: list[str] | None = None) -> None:
        data = {'type': kCancel, 'taskName': self.name(), 'symbol': symbol, 'orderID': orderID}
        self._dispatch(eMarketId['submit'], exName, data)

    def openLong(self, symbol: str, totelPrice: float | str, orderBook: int = 0,
                 price: float | None = None, lv: int = 0, inForce: str = 'GTC',
                 exName: list[str] | None = None, stopPrice: str | float = '20%') -> None:
        data = self._swapOrder(symbol, kBuy, kLong, totelPrice, orderBook, price, lv, inForce, stopPrice)
        self._dispatch(eMarketId['submit'], exName, data)

    def openShort(self, symbol: str, totelPrice: float | str, orderBook: int = 0,
                  price: float | None = None, lv: int = 0, inForce: str = 'GTC',
                  exName: list[str] | None = None, stopPrice: str | float = '20%') -> None:
        data = self._swapOrder(symbol, kSell, kShort, totelPrice, orderBook, price, lv, inForce, stopPrice)
        self._dispatch(eMarketId['submit'], exName, data)

    def amendStop(self, symbol: str, dir: str, stopPrice: float | str,
                  exName: list[str] | None = None) -> None:
        data = {'type': kAmendStop, 'taskName': self.name(), 'symbol': symbol,
                'posSide': dir, 'stopPrice': stopPrice}
        self._dispatch(eMarketId['submit'], exName, data)

    def closePos(self, symbol: str, dir: str, totelPrice: float | str = 'bet:100',
                 orderBook: int = 0, price: float | None = None, lv: int = 0,
                 inForce: str = 'GTC', exName: list[str] | None = None) -> None:
        if dir not in (kLong, kShort):
            raise ValueError(f"closePos 必须显式指定 {kLong}/{kShort}, 收到: {dir!r}")
        data = self._swapOrder(symbol, kClose, dir, totelPrice, orderBook, price, lv, inForce)
        self._dispatch(eMarketId['submit'], exName, data)