import asyncio
import ccxt
import time
from collections import deque
from server.utils import evtReturn, kEvt_Market, log, warn, err, threadCall
from server.market import eMarketId, kPm, kBuy, kSell, kLong, kShort

# 币安PM: uniMMR < 1.05 即强平, 这里留缓冲提前离场; bybit/okx 口径不同, 接入前需按经纪商核实
_MIN_MMR = 1.2             # 强平线(保证金率)
_GATE_MMR = 1.5            # 禁开仓线(保证金率)
_NORMAL_INTERVAL = 60.0    # 正常采样间隔
_FAST_INTERVAL = 2.0       # 熔断后加密采样
_WINDOW_SEC = 300.0        # 权益回撤观察窗口
_GATE_DROP_PCT = 0.10      # 窗口内回撤 >=10% -> 禁开仓
_FORCE_DROP_PCT = 0.30     # 窗口内回撤 >=30% -> 强制平仓
_GATE_TTL = 4 * 3600.0     # 禁开仓自动恢复时长, 强平不自动恢复


class circuitBreaker:
    """账户级兜底断路器: 权益快速回撤/保证金率破线 -> 禁开仓 -> 绕过策略直接强平

    与策略层 contractCTA 的分工: 策略管单笔风险与连亏冷却, 这里只管策略失效或行情极端时的账户兜底
    """

    def __init__(self, getEx=None):
        self._getEx = getEx                                  # exName -> baseExchange
        self._window: dict[str, deque] = {}                  # {exName: deque[(ts, equity)]}
        self._halted: dict[str, tuple[str, float]] = {}      # {exName: (原因, 解除时间)}, 0 表示需人工解除
        self._pending: set[str] = set()                      # 待强平(失败则下轮重试)

    async def run(self) -> None:
        while True:
            self._sample()
            for exName in list(self._pending):
                await self._forceClose(exName)
            await asyncio.sleep(_FAST_INTERVAL if self._halted else _NORMAL_INTERVAL)

    # ── 采样与判定 ──
    def _sample(self) -> None:
        self._expire()
        snapshot = evtReturn(kEvt_Market, 'storageCenter', eMarketId['gBalance']) or {}
        # 外层 key 才是交易所 id, 与 contractCTA.riskGate 的 _exName 对齐; 内层是账户名
        for exName, accounts in snapshot.items():
            for acc in accounts.values():
                pm = acc.get(kPm) or {}
                equity = float(pm.get('equity') or 0)
                if equity <= 0:
                    continue
                self._push(exName, equity)
                self._judge(exName, equity, float(pm.get('uniMMR') or 0))

    def _push(self, exName: str, equity: float) -> None:
        window = self._window.setdefault(exName, deque())
        now = time.time()
        window.append((now, equity))
        while window and now - window[0][0] > _WINDOW_SEC:
            window.popleft()

    def _judge(self, exName: str, equity: float, mmr: float) -> None:
        if exName in self._halted:
            return
        peak = max((value for _, value in self._window[exName]), default=equity)
        drop = (peak - equity) / peak if peak > 0 else 0.0
        if mmr and mmr < _MIN_MMR:
            self._halt(exName, f'uniMMR={mmr:.2f} 低于强平线 {_MIN_MMR}')
            self._pending.add(exName)
            return
        if drop >= _FORCE_DROP_PCT:
            self._halt(exName, f'{_WINDOW_SEC / 60:.0f}min 权益回撤 {drop:.2%}')
            self._pending.add(exName)
            return
        if mmr and mmr < _GATE_MMR:
            self._halt(exName, f'uniMMR={mmr:.2f} 低于 {_GATE_MMR}', _GATE_TTL)
            return
        if drop >= _GATE_DROP_PCT:
            self._halt(exName, f'{_WINDOW_SEC / 60:.0f}min 权益回撤 {drop:.2%}', _GATE_TTL)

    def _halt(self, exName: str, reason: str, ttl: float = 0.0) -> None:
        self._halted[exName] = (reason, time.time() + ttl if ttl > 0 else 0.0)
        err(f'[circuitBreaker] {exName} 熔断: {reason}')

    def _expire(self) -> None:
        '到期解除只作用于带 TTL 的禁开仓, 强平(ttl=0)需人工处理'
        now = time.time()
        for name, (_, until) in list(self._halted.items()):
            if until and now >= until:
                del self._halted[name]
                log(f'[circuitBreaker] {name} 禁开仓到期, 恢复')

    # ── 对外: 策略开仓前查询 ──
    def gate(self, exName: str = '') -> tuple[bool, str]:
        '返回 (是否允许开仓, 原因); exName 为空表示任一交易所被熔断即不允许'
        self._expire()
        for name, (reason, _) in self._halted.items():
            if not exName or exName == name:
                return False, reason
        return True, ''

    # ── 强平: 直达交易所, 不依赖策略/网关/预交易校验 ──
    async def _forceClose(self, exName: str) -> None:
        ex = self._getEx(exName) if self._getEx else None
        if ex is None:
            warn(f'[circuitBreaker] {exName} 强平失败: 未找到交易所')
            self._pending.discard(exName)
            return
        try:
            _, positions = await threadCall(ex, ex.findOrder, '', isPos=True, isOpen=True) or ([], [])
        except Exception as exception:      # 交易所网络异常: 保留待强平标记, 下轮重试
            err(f'[circuitBreaker] {exName} 查询持仓失败, 下轮重试: {exception}')
            return
        for pos in positions:
            await self._closePos(ex, pos)
        ex.requestBalanceRefresh()
        self._pending.discard(exName)
        log(f'[circuitBreaker] {exName} 强平完成, 处理持仓 {len(positions)} 个')

    async def _closePos(self, ex, pos: dict) -> None:
        symbol, side = pos.get('symbol', ''), pos.get('side', '')
        amount = float(pos.get('amount') or 0)
        if not symbol or side not in (kLong, kShort) or amount <= 0:
            return
        state = kSell if side == kLong else kBuy
        try:
            await threadCall(ex, ex.order, state, symbol, None, amount,
                             isMarket=True, posSide=side, lv=int(pos.get('lv') or 0))
        except Exception as exception:      # 单仓失败不影响其余仓位
            err(f'[circuitBreaker] 强平失败 {symbol} {side}: {exception}')
            return
        try:
            await threadCall(ex, ex.cancelStopOrder, symbol, '', side)
        except ccxt.BaseError as exception:  # 平仓已成交, 撤止损失败只记日志
            err(f'[circuitBreaker] 强平后撤止损失败 {symbol} {side}: {exception}')
        log(f'[circuitBreaker] 强平 {symbol} {side} amount={amount}')
