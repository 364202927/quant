import asyncio
import ccxt
from itertools import count
from server.utils import log, warn, err, evtFire, evtFireAsync, kEvt_Market, kEvt_Time, threadCall
from server.market import (
    eMarketId, kCancel, kAmendStop, kClose, kSwap, kBuy, kSell, kLong,
    kPriority_Normal, kPriority_Cancel, kOrderFailedStatuses
)
from server.market.baseExchange import baseExchange


class gateway:
    "单交易所下单流水线: 优先级队列+撤单去重, 单消费者协程保证严格顺序提交"

    def __init__(self, ex: baseExchange, exName: str, preTrade, oms):
        self._ex = ex
        self._exName = exName
        self._preTrade = preTrade
        self._oms = oms
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = count()
        self._closed = False

    def submit(self, data: dict) -> None:
        if self._closed:
            warn(f"[gateway:{self._exName}] 已停止接单,丢弃: {data.get('symbol', '')}")
            return
        orderType = data.get('type', '')
        if orderType == kCancel:
            if any(item.get('type') == kCancel and item.get('symbol') == data.get('symbol', '')
                   for _, _, item in list(self._queue._queue)):
                return
            priority = kPriority_Cancel
        elif orderType == kAmendStop:
            priority = kPriority_Cancel
        else:
            priority = kPriority_Normal
        self._queue.put_nowait((priority, next(self._seq), data))

    def close(self) -> None:
        self._closed = True

    async def drain(self, timeout: float = 10.0) -> None:
        self._closed = True
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout)
        except asyncio.TimeoutError:
            warn(f"[gateway:{self._exName}] 排空超时,仍有 {self._queue.qsize()} 笔未提交")

    async def run(self) -> None:
        while True:
            _, _, item = await self._queue.get()
            try:
                await self._pipeline(item)
            except Exception as e:
                err(f"[gateway:{self._exName}] 流水线异常: {e}")
                self._oms.rollback(item)
            finally:
                self._queue.task_done()

    async def _pipeline(self, data: dict) -> None:
        # 移止损单: 只有价格归一化+合法性校验(oms), 不走 preTrade
        if data.get('type') == kAmendStop:
            reason = await self._oms.prepare(data)
            if reason is not True:
                warn(f"[oms] 止损拦截: {reason}")
                return
            await self._sendAmendStop(data)
            return

        reason = self._preTrade.check(data, self._ex)
        if isinstance(reason, str):
            warn(f"[preTrade] 拦截: {reason}")
            if data.get('_replaceOrder'):
                self._ex.requestBalanceRefresh()
            return

        reason = await self._oms.prepare(data)
        if reason is not True:
            warn(f"[oms] 拦截: {reason}")
            if data.get('_replaceOrder'):
                self._ex.requestBalanceRefresh()
            return

        evtFireAsync(kEvt_Market, eMarketId['order'], data)
        try:
            await self._send(data)
        except Exception as e:
            log(f"[gateway:{self._exName}] 下单失败: {e}")
            evtFireAsync(kEvt_Market, eMarketId['orderFailed'], data)
            self._oms.rollback(data)
            self._ex.requestBalanceRefresh()

    async def _sendAmendStop(self, item: dict) -> None:
        symbol, posSide = item.get('symbol', ''), item.get('posSide', '')
        try:
            rt = await threadCall(self._ex, self._ex.amendStopOrder, symbol, posSide, item['stopPrice'])
        except ccxt.BaseError as exception:
            err(f"[gateway:{self._exName}] 移动止损失败 {symbol} {posSide}: {exception}")
            return
        if not rt:
            warn(f"[gateway:{self._exName}] 移动止损未确认 {symbol} {posSide} -> {item['stopPrice']}")
            return
        log(f"[gateway:{self._exName}] 移动止损完成 {symbol} {posSide} -> {item['stopPrice']}")

    async def _send(self, item: dict) -> None:
        def _orderId(result: object) -> str:
            if not isinstance(result, dict):
                return ''
            orderID = (result.get('id') or result.get('orderId') or result.get('orderID')
                       or result.get('strategyId') or result.get('algoId'))
            info = result.get('info') or {}
            if not orderID and isinstance(info, dict):
                orderID = (info.get('orderId') or info.get('ordId') or info.get('i')
                           or info.get('strategyId') or info.get('algoId'))
            data = result.get('data') or []
            if not orderID and isinstance(data, list) and data and isinstance(data[0], dict):
                orderID = data[0].get('orderId') or data[0].get('ordId') or data[0].get('algoId')
            return str(orderID or '')

        symbol = item.get('symbol', '')
        if item.get('type') == kCancel:
            await threadCall(self._ex, self._ex.order, 'cancel', symbol, item.get('orderID', ''), 0)
            evtFireAsync(kEvt_Market, eMarketId['uOpenOrder'], {
                'exName': self._exName, 'taskName': item.get('taskName'),
                'orderID': item.get('orderID', ''), 'symbol': symbol, 'remove': True})
            self._ex.requestBalanceRefresh()
            return

        # 止损合法性已在 oms.prepare 校验并归一化成绝对价, 这里只判断是否需要挂原生止损
        isContractOpen = item.get('type') == kSwap and item.get('dir') in (kBuy, kSell) and 'stopPrice' in item

        result = await threadCall(
            self._ex, self._ex.order,
            typeState=item.get('orderDir') or item.get('dir', ''),
            symbol=symbol, totelPrice=item.get('totelPrice', 0),
            amount=item.get('amount'), price=item.get('price'),
            isMarket=item.get('isMarket', False), inForce=item.get('inForce', 'GTC'),
            posSide=item.get('posSide'), lv=item.get('lv', 1),
            clientOrderId=item.get('clientOrderId')
        )
        if not result:
            # 网络超时时交易所可能已成交, 这里的"无返回"不等于"下单失败"
            warn(f"[gateway:{self._exName}] 下单结果未知(网络异常?) {symbol} "
                 f"{item.get('posSide', '')} {item.get('totelPrice', '')}")
            raise RuntimeError("交易所未返回订单数据")
        status = str(result.get('status') or '').lower() if isinstance(result, dict) else ''
        if status in kOrderFailedStatuses:
            raise RuntimeError(f"交易所返回失败状态: {status}")
        orderID = _orderId(result)
        if not orderID:
            raise RuntimeError("交易所返回数据缺少订单ID")

        item['orderID'] = orderID
        evtFireAsync(kEvt_Market, eMarketId['orderAccepted'], item)
        evtFire(kEvt_Time, 'subscribe', ['5s'], False)

        # 串行确保只减仓硬止损; 已有则跳过, 止损失败不回写开仓结果
        if isContractOpen:
            filledQty = float(result.get('filled') or result.get('executedQty')
                              or result.get('origQty') or item.get('amount') or 0.0)
            stopPx = float(item['stopPrice'])
            try:
                stopRes = await threadCall(
                    self._ex, self._ex.ensureStop, symbol, item['posSide'], stopPx, filledQty, item.get('lv', 1)
                )
            except ccxt.BaseError as exception:
                err(f"[gateway:{self._exName}] 挂止损失败 {symbol} {item['posSide']}: {exception}")
            else:
                if stopRes:
                    log(f"[gateway:{self._exName}] 止损已就绪 {symbol} {item['posSide']} "
                        f"stop={stopPx} id={_orderId(stopRes)}")
                else:
                    warn(f"[gateway:{self._exName}] 止损未确认 {symbol} {item['posSide']}, 等待巡检补挂")

        # 全平仓收尾时清理本方向残留止损; 不能按 symbol 全撤, 否则会误杀另一方向
        if (item.get('type') == kSwap and item.get('dir') == kClose
                and (item.get('_closeAll') or item.get('totelPrice') == 'bet:100')):
            try:
                rt = await threadCall(self._ex, self._ex.cancelStopOrder, symbol, '', item.get('posSide', ''))
                if rt is None:
                    warn(f"[gateway:{self._exName}] 撤止损未确认 {symbol} {item.get('posSide', '')}")
            except ccxt.BaseError as exception:
                err(f"[gateway:{self._exName}] 撤止损失败 {symbol} {item.get('posSide', '')}: {exception}")