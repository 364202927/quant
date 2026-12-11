from typing import TypedDict

kPm = 'PortfolioMargin'  # 统一账号
kSpot, kSwap, kCancel, kClose,= 'spot', 'swap', 'cancel', 'close'
kBuy, kSell, kFind = 'buy', 'sell', 'find'
kMarket, kLimit, kStopMarket = 'MARKET', 'LIMIT', 'STOP_MARKET'
kFuture, kDelivery = 'future', 'delivery'
kLong, kShort = 'LONG', 'SHORT'
kAmendStop = 'amendStop'

# 止损校验硬边界: oms 兜底, 策略侧只能收紧不能放宽
kMinStopPct, kMaxStopPct = 0.001, 0.25   # 止损偏离参考价的允许区间
kMaxMarginUse = 0.8                      # 止损距离×杠杆上限, 保证止损先于强平触发

# 标准表头定义
kKlineHead = ("candle_begin_time", "open", "high", "low", "close", "vol")
kFullKlineHead = (
    "candle_begin_time", "open", "high", "low", "close", "vol",
    "quote_vol", "taker_buy_vol", "taker_buy_quote_vol"
)
kOfHead = (
    "candle_begin_time", "quote_vol", "taker_buy_vol", "taker_buy_quote_vol",
    "oi", "oi_val", "liq_long_vol", "liq_short_vol", "ob_bids", "ob_asks"
)
# 1m 热力数据(深度+清算热力输入), 纯REST采集, 不含WS清算列
kHeatHead = (
    "candle_begin_time", "open", "high", "low", "close", "vol",
    "quote_vol", "taker_buy_vol", "taker_buy_quote_vol",
    "oi", "oi_val", "ob_bids", "ob_asks"
)
# ccxt 统一后的订单失败终态
kOrderFailedStatuses: tuple[str, ...] = (
    'cancel', 'canceled', 'cancelled', 'rejected', 'expired', 'failed'
)

# kEvt_Market 子消息 ID
eMarketId = {
    # 缓存
    'balance':        1000,     # 初始化账号数据
    'positions':      1001,     # 初始化仓位数据
    'submit':         1002,     # 策略下单意图入队
    'order':          1004,     # 下单已提交,记录待匹配
    'orderFailed':    1005,     # 下单失败,回滚待匹配记录
    'orderAccepted':  1006,     # REST已返回交易所orderID,回填待匹配记录

    # ws
    'wsBalance':      1100,     # ws 个人数据更新
    'wsOrder':        1101,     # ws order更新

    # set
    'scKline':        1200,     # 订阅k线数据
    'scOrderFlow':    1201,     # 订阅OrderFlow数据(OI/CVD/Heatmap)

    # get
    'gcKline':        1300,     # 获取5m基准k线
    'gBalance':       1301,     # 获得center balance数据
    'gPosit':         1302,     # 检测交易所是否存在持仓
    'gOpenOrders':    1303,     # 获取本地待成交订单
    'uOpenOrder':     1304,     # 更新本地待成交订单追踪信息
    'checkOrders':    1305,     # 检查待成交订单
    'gcOrderFlow':    1306,     # 获取OrderFlow数据
    'gcFunding':      1307,     # 获取资金费率历史
    'gcHeat':         1308,     # 获取1m热力数据(深度/清算)
    'gcHeatInfo':     1309,     # 获取1m热力最新写入时间
    'gcRawKline':     1310,     # 按需透传拉取原始K线(不落盘, 供1m等临时周期使用)
    'gcHistory':      1311,     # 获取长周期历史K线(a/b/c加载并纳入统一落盘)
    'gcLatestPrice':  1312,     # 获取最新成交价
    'gcRefresh':      1317,     # 策略读取前强制刷新该交易对5m缓存
    'gcPremiumIndex': 1313,     # 获取实时预测资金费率与标记价格
    'gMarketKline': 1314,  # 直连 marketMgr 拉取临时 1m K 线
    'gStopOrders': 1315,   # 直连 marketMgr 查询活动条件止损单
    'gRiskGate': 1316,     # 查询账户级熔断状态(是否允许开仓)
}

# oms下单优先度
kPriority_ForceClose = 0
kPriority_Cancel     = 1
kPriority_Normal     = 5

from server.utils.science import priceStep
from server.market.baseExchange import baseExchange
from server.market.marketMgr import marketMgr

__all__ = [
    'kPm', 'kSpot', 'kSwap', 'kFuture', 'kDelivery',
    'kBuy', 'kSell', 'kFind', 'kMarket', 'kLimit', 'kStopMarket',
    'kLong', 'kShort', 'kAmendStop',
    'kMinStopPct', 'kMaxStopPct', 'kMaxMarginUse',
    'kKlineHead', 'kFullKlineHead', 'kOfHead', 'kHeatHead', 'priceStep',
    'kOrderFailedStatuses',
    'eMarketId',
    'kPriority_ForceClose', 'kPriority_Cancel', 'kPriority_Normal',
    'baseExchange', 'marketMgr',
]