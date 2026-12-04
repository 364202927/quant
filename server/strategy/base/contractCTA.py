import math
import time
from dataclasses import dataclass
from server.strategy.base.baseCTA import *
from server.market import eMarketId, kMaxMarginUse, kMaxStopPct, kMinStopPct, kPm
from server.utils import evtReturn, kEvt_Market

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
        self.setRiskStyle(self.RISK_STYLE)

    # ── 风险风格 ──
    def setRiskStyle(self, style: str, override: dict | None = None) -> None:
        '设置默认风险风格, 重复设置会重置连亏/冷却状态'
        if style not in kRiskStyles:
            warn(f'[{self.name()}] 未知风险风格: {style}, 回退 medium')
            style = 'medium'
        params = self._clampRisk({**kRiskStyles[style], **self.RISK_OVERRIDE, **(override or {})})
        self.style = style
        for key in kRiskKeys:
            setattr(self, key, params[key])
        self.resetRisk()

    def _riskParams(self, style: str = '') -> dict:
        '取本次下单生效的风险参数: style 为空用当前默认, 否则临时套用该风格(不改默认)'
        if not style:
            return {key: getattr(self, key) for key in kRiskKeys}
        if style not in kRiskStyles:
            warn(f'[{self.name()}] 未知风险风格: {style}, 本次下单用默认')
            return {key: getattr(self, key) for key in kRiskKeys}
        return self._clampRisk({**kRiskStyles[style], **self.RISK_OVERRIDE})

    def _clampRisk(self, params: dict) -> dict:
        '夹到硬边界: 止损区间不得宽于 oms, 且止损距离×杠杆必须小于 1(先止损后爆仓)'
        params['leverage'] = max(int(params['leverage']), 1)
        params['minStopPct'] = max(float(params['minStopPct']), kMinStopPct)
        params['maxStopPct'] = min(float(params['maxStopPct']), kMaxStopPct,
                                   kMaxMarginUse / params['leverage'])
        if params['minStopPct'] >= params['maxStopPct']:
            warn(f'[{self.name()}] 止损区间异常: {params["minStopPct"]:.4%}~{params["maxStopPct"]:.4%}')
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
        for accounts in snapshot.values():
            pm = (accounts.get(self._exName) or {}).get(kPm) or {}
            if pm.get('equity'):
                return float(pm['equity'])
        return 0.0

    def riskGate(self) -> tuple[bool, str]:
        '账户级熔断查询: (是否允许开仓, 原因)'
        result = evtReturn(kEvt_Market, 'marketMgr', eMarketId['gRiskGate'], self._exName)
        return result if isinstance(result, tuple) else (True, '')

    # ── 以损定仓 ──
    def calcSizing(self, plan: orderPlan, params: dict | None = None) -> dict | None:
        '单笔风险预算 / 止损距离 => 名义仓位; 不满足RR或资金不足返回 None'
        params = params or self._riskParams(plan.style)
        equity = self.equity()
        riskUnit = abs(plan.entry - plan.stop)
        reward = (plan.tp1 - plan.entry) if plan.side == kLong else (plan.entry - plan.tp1)
        if equity <= 0 or riskUnit <= 0 or reward <= 0 or plan.entry <= 0:
            return None
        distPct = riskUnit / plan.entry
        if not params['minStopPct'] <= distPct <= params['maxStopPct']:
            return None
        rr = reward / riskUnit
        if rr < params['minRR']:
            return None
        riskPct = params['riskPct'] * plan.riskMult * (0.5 if self.halfRiskNext else 1.0)
        notional = equity * riskPct / riskUnit * plan.entry
        if not math.isfinite(notional) or notional <= 0:
            return None
        return {'notional': notional, 'riskUnit': riskUnit, 'rr': rr, 'riskPct': riskPct}

    def buildOrder(self, plan: orderPlan) -> dict | None:
        '下单参数包(仓位/杠杆/止损): 冷却与账户熔断在这里拦, 被拦返回 None'
        if self.isSleeping():
            warn(f'[{self.name()}] 连亏冷却中, 剩余 {self.sleepRemain / 60:.0f}min')
            return None
        allowed, reason = self.riskGate()
        if not allowed:
            warn(f'[{self.name()}] 账户熔断拦截: {reason}')
            return None
        params = self._riskParams(plan.style)
        sizing = self.calcSizing(plan, params)
        if sizing is None:
            return None
        return {'symbol': self._symbol, 'side': plan.side,
                'lv': params['leverage'], 'stopPrice': plan.stop, **sizing}

    def openByRisk(self, plan: orderPlan) -> dict | None:
        '过风控后市价开仓, 返回订单参数包; 被拦返回 None'
        order = self.buildOrder(plan)
        if order is None:
            return None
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
        warn(f'[{self.name()}] 连亏 {self.maxLossStreak} 笔触发冷却 {self.cooldownSec / 3600:.1f}h, '
             f'复出半仓={self.halfRiskNext}')

    def riskSnapshot(self) -> dict:
        return {'style': self.style, 'riskPct': self.riskPct, 'leverage': self.leverage,
                'minRR': self.minRR, 'lossStreak': self.lossStreak,
                'sleepRemainSec': round(self.sleepRemain), 'halfRiskNext': self.halfRiskNext}
