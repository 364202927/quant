import math
import time
from dataclasses import dataclass
from server.strategy.base.baseCTA import *
from server.market import (eMarketId, kLong, kMaxMarginUse, kMaxStopPct,
                           kMinStopPct, kPm, kShort)
from server.utils import ctaErr, evtReturn, kEvt_Market
from server.utils.science import kMarginRatio

# 风险风格表: 整组参数, 子类改 RISK_STYLE 或 setRiskStyle 切换, 下单时可临时指定
kRiskStyles = {
    'aggressive':   {'riskPct': 0.02,  'leverage': 10, 'minStopPct': 0.0015, 'maxStopPct': 0.06,
                     'minRR': 1.2, 'maxLossStreak': 3, 'cooldownSec': 2 * 3600,  'halfRiskOnResume': False},
    'medium':       {'riskPct': 0.01,  'leverage': 5,  'minStopPct': 0.002,  'maxStopPct': 0.10,
                     'minRR': 1.5, 'maxLossStreak': 2, 'cooldownSec': 8 * 3600,  'halfRiskOnResume': True},
    'conservative': {'riskPct': 0.005, 'leverage': 3,  'minStopPct': 0.003,  'maxStopPct': 0.15,
                     'minRR': 2.0, 'maxLossStreak': 1, 'cooldownSec': 24 * 3600, 'halfRiskOnResume': True},
}
# 可覆盖的风险参数(与风格表字段同名)
kRiskKeys = ('riskPct', 'leverage', 'minStopPct', 'maxStopPct', 'minRR',
             'maxLossStreak', 'cooldownSec', 'halfRiskOnResume')


@dataclass
class orderPlan:
    '下单意图: 策略算好结构止损后交给 contractCTA 过风控'
    side: str
    entry: float
    stop: float
    tp1: float
    riskMult: float = 1.0
    style: str = ''     # 临时风险风格, 空则用当前默认

class contractCTA(baseCTA):
    '合约实盘策略父类: 风险风格(仓位/杠杆/连亏) + 以损定仓 + 下单闸门, 下单委托 realTrade'

    RISK_STYLE = 'medium'
    RISK_OVERRIDE: dict = {}

    def __init__(self):
        super().__init__()
        self._symbol = ''
        self.blockReason = ''   # 最近一次被拦的原因(放行时清空), 供策略日志使用
        self.setRiskStyle(self.RISK_STYLE)

    # ── 风险风格 ──
    def _styleParams(self, style: str, override: dict | None = None) -> dict:
        '风格表 + 类级覆盖 + 临时覆盖, 夹到硬边界; 风格名写错直接抛错(风控参数不能静默换档)'
        if style not in kRiskStyles:
            raise ValueError(f'[{self.name()}] 未知风险风格: {style}, 可选 {tuple(kRiskStyles)}')
        return self._clampRisk({**kRiskStyles[style], **self.RISK_OVERRIDE, **(override or {})})

    def setRiskStyle(self, style: str, override: dict | None = None) -> None:
        '设置默认风险风格, 重复设置会重置连亏/冷却状态'
        params = self._styleParams(style, override)
        self.style = style
        for key in kRiskKeys:
            setattr(self, key, params[key])
        self.resetRisk()

    def _riskParams(self, style: str = '') -> dict:
        '取本次下单生效的风险参数: style 为空用当前默认, 否则临时套用该风格(不改默认)'
        if not style:
            return {key: getattr(self, key) for key in kRiskKeys}
        return self._styleParams(style)

    def _clampRisk(self, params: dict) -> dict:
        '夹到硬边界: 止损区间不得宽于 oms, 且止损距离×杠杆必须小于 1(先止损后爆仓)'
        params['leverage'] = max(int(params['leverage']), 1)
        params['minStopPct'] = max(float(params['minStopPct']), kMinStopPct)
        params['maxStopPct'] = min(float(params['maxStopPct']), kMaxStopPct,
                                   kMaxMarginUse / params['leverage'])
        if params['minStopPct'] >= params['maxStopPct']:
            ctaErr(f'[{self.name()}] 止损区间异常: {params["minStopPct"]:.4%}~{params["maxStopPct"]:.4%}')
            params['minStopPct'] = params['maxStopPct'] / 2
        return params

    def resetRisk(self) -> None:
        '清零连亏/冷却状态(回测 _resetTest 或切换风格时复用)'
        self.lossStreak = 0
        self.sleepUntil = 0.0
        self.halfRiskNext = False

    # ── 合约与账户 ──
    def settingContract(self, exName: str, symbol: str, lv: int = 0) -> None:
        '设置交易所/合约/杠杆, lv=0 用当前风险风格的杠杆'
        self._symbol = symbol
        self.settingTrade(exName, defLv=lv or self.leverage)

    def equity(self) -> float:
        '账户净值, 回测子类覆盖成模拟资金'
        snapshot = evtReturn(kEvt_Market, 'storageCenter', eMarketId['gBalance']) or {}
        # 快照结构: {交易所id: {账户名: 余额}}; _exName 是交易所 id, 不能拿它去匹配账户名
        for acc in (snapshot.get(self._exName) or {}).values():
            pm = acc.get(kPm) or {}
            if pm.get('equity'):
                return float(pm['equity'])
        return 0.0

    def riskGate(self) -> tuple[bool, str]:
        '账户级熔断查询: (是否允许开仓, 原因)'
        result = evtReturn(kEvt_Market, 'marketMgr', eMarketId['gRiskGate'], self._exName)
        return result if isinstance(result, tuple) else (True, '')

    def _block(self, reason: str) -> None:
        '记录拦截原因并返回 None(下单链路统一出口)'
        self.blockReason = reason
        return None

    def _openingBlocked(self) -> bool:
        '账户级开仓闸门; 旧风险路径与新本金预算路径共用'
        if self.isSleeping():
            ctaErr(f'[{self.name()}] 连亏冷却中, 剩余 {self.sleepRemain / 60:.0f}min')
            self._block(f'连亏冷却中, 剩余{self.sleepRemain / 60:.0f}min')
            return True
        allowed, reason = self.riskGate()
        if not allowed:
            ctaErr(f'[{self.name()}] 账户熔断拦截: {reason}')
            self._block(f'账户熔断: {reason}')
            return True
        return False

    # ── 以损定仓 ──
    def calcSizing(self, plan: orderPlan, params: dict | None = None) -> dict | None:
        '单笔风险预算 / 止损距离 => 名义仓位; 不满足条件返回 None, 原因见 blockReason'
        params = params or self._riskParams(plan.style)
        equity = self.equity()
        riskUnit = abs(plan.entry - plan.stop)
        reward = (plan.tp1 - plan.entry) if plan.side == kLong else (plan.entry - plan.tp1)
        if equity <= 0:
            return self._block('账户净值<=0')
        if riskUnit <= 0 or reward <= 0 or plan.entry <= 0:
            return self._block(f'止损/止盈方向异常 risk={riskUnit:.6g} reward={reward:.6g} entry={plan.entry:.6g}')
        distPct = riskUnit / plan.entry
        if not params['minStopPct'] <= distPct <= params['maxStopPct']:
            return self._block(f'止损距离{distPct:.3%}不在[{params["minStopPct"]:.3%},{params["maxStopPct"]:.3%}]')
        rr = reward / riskUnit
        if rr < params['minRR']:
            return self._block(f'RR={rr:.2f}<{params["minRR"]}')
        riskPct = params['riskPct'] * plan.riskMult * (0.5 if self.halfRiskNext else 1.0)
        notional = equity * riskPct / riskUnit * plan.entry
        # 保证金占用上限: 窄止损会把名义放大到撮合层必须静默缩量的程度, 这里先按净值夹紧,
        # 使日志里的名义/风险与实际成交一致(只在止损距离 < riskPct/(kMarginRatio*杠杆) 时生效)
        notional = min(notional, equity * kMarginRatio * params['leverage'])
        if not math.isfinite(notional) or notional <= 0:
            return self._block(f'仓位非有限数 notional={notional}')
        return {'notional': notional, 'riskUnit': riskUnit, 'rr': rr, 'riskPct': riskPct}

    def buildOrder(self, plan: orderPlan) -> dict | None:
        '下单参数包(仓位/杠杆/止损): 冷却与账户熔断在这里拦, 被拦返回 None(原因见 blockReason)'
        self.blockReason = ''
        if self._openingBlocked():
            return None
        params = self._riskParams(plan.style)
        sizing = self.calcSizing(plan, params)
        if sizing is None:
            return None
        return {'symbol': self._symbol, 'side': plan.side,
                'lv': params['leverage'], 'stopPrice': plan.stop, **sizing}

    def openByRisk(self, plan: orderPlan) -> dict | None:
        '过风控后市价开仓, 返回订单参数包; 被拦返回 None(原因见 blockReason)'
        order = self.buildOrder(plan)
        if order is None:
            return None
        openFn = self.openLong if plan.side == kLong else self.openShort
        openFn(order['symbol'], order['notional'], orderBook=-1,
               lv=order['lv'], stopPrice=str(order['stopPrice']))
        self.onOrderOpened()
        return order

    def openBySize(self, plan: orderPlan, notional: float, lv: int) -> dict | None:
        '按外部已算好的名义/杠杆下单; 只保留账户闸门与 OMS 前置检查, 旧 calcSizing 不变'
        self.blockReason = ''
        if self._openingBlocked():
            return None
        if plan.entry <= 0 or plan.stop <= 0 or not math.isfinite(notional) or notional <= 0:
            return self._block(f'下单参数异常 entry={plan.entry:.6g} stop={plan.stop:.6g} '
                               f'notional={notional:.6g}')
        if (plan.side == kLong and plan.stop >= plan.entry) or (
                plan.side == kShort and plan.stop <= plan.entry):
            return self._block('止损方向异常')
        lv = int(lv)
        if lv < 1:
            return self._block('杠杆非法')
        distPct = abs(plan.entry - plan.stop) / plan.entry
        if not kMinStopPct <= distPct <= kMaxStopPct:
            return self._block(f'止损距离{distPct:.3%}不在[{kMinStopPct:.3%},{kMaxStopPct:.3%}]')
        if distPct * lv >= kMaxMarginUse:
            return self._block(f'止损距离×杠杆越界: {distPct:.2%}×{lv} >= {kMaxMarginUse:.0%}')
        order = {'symbol': self._symbol, 'side': plan.side, 'lv': lv,
                 'stopPrice': plan.stop, 'notional': notional,
                 'riskUnit': abs(plan.entry - plan.stop)}
        openFn = self.openLong if plan.side == kLong else self.openShort
        openFn(order['symbol'], order['notional'], orderBook=-1,
               lv=order['lv'], stopPrice=str(order['stopPrice']))
        self.onOrderOpened()
        return order

    # ── 连亏与冷却 ──
    @property
    def sleepRemain(self) -> float:
        return max(self.sleepUntil - time.time(), 0.0)

    def isSleeping(self) -> bool:
        return time.time() < self.sleepUntil

    def onOrderOpened(self) -> None:
        self.halfRiskNext = False

    def onTradeClosed(self, isLoss: bool) -> None:
        '平仓后结算: 连亏达阈值进入冷却, 复出首单按风格决定是否减半'
        if not isLoss:
            self.lossStreak = 0
            return
        self.lossStreak += 1
        if self.lossStreak < self.maxLossStreak:
            return
        self.sleepUntil = time.time() + self.cooldownSec
        self.lossStreak = 0
        self.halfRiskNext = self.halfRiskOnResume
        ctaErr(f'[{self.name()}] 连亏 {self.maxLossStreak} 笔触发冷却 {self.cooldownSec / 3600:.1f}h, '
             f'复出半仓={self.halfRiskNext}')

    def riskSnapshot(self) -> dict:
        return {'style': self.style, 'riskPct': self.riskPct, 'leverage': self.leverage,
                'minRR': self.minRR, 'lossStreak': self.lossStreak,
                'sleepRemainSec': round(self.sleepRemain), 'halfRiskNext': self.halfRiskNext,
                'blockReason': self.blockReason}
