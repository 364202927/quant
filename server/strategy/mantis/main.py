from __future__ import annotations
from typing import TYPE_CHECKING
import time
import pandas as pd
from server.indicators.baseIndicators import lastValue, toFrame
from server.market import eMarketId, kLong, kShort
from server.strategy.base.contractCTA import contractCTA, orderPlan
from server.strategy.base.testTrade import testTrade
from server.strategy.mantis.confidence import Flow, calcScore, flowOk, kMinScore, macroAlign, makeFlow
from server.strategy.mantis.models import HoldingPos, Playbook, TpTarget, Trigger, kPlanIds
from server.utils import evtReturn, kEvt_Market, log, spot, swapU, warn
from server.utils.science import kRoundTripRate

if TYPE_CHECKING:  # 类型标注: POI 区间来自 trend.poi, 快照来自 poiSentinel
    from server.indicators.trend.poi import PoiZone
    from server.strategy.monitor.poiSentinel import PoiSnapshot

kRiskMult = {1: 1.2, 0: 1.0, -1: 0.5}   # 宏观一致度 => 风险倍数
kCooldownSec = 45 * 60                   # 反包全平后同区间冷却时长
kDropSec = 90 * 60                      # 消费/突破/低分丢弃的同区间冷却, 到期后价格回来可重新观察


def _sameZone(low: float, high: float, poi: PoiZone) -> bool:
    '两个区间重叠超过较窄者一半 => 判为同一个位(边界随ATR微调不算换了位)'
    overlap = min(high, poi.high) - max(low, poi.low)
    return overlap > 0.5 * min(high - low, poi.width)


class main(contractCTA, testTrade):
    """Mantis V1.6: 剧本编译 + 盘整钝化 + 三态执行机(IDLE/READY/HOLDING)

    POI 全部来自 poiSentinel 快照(注册顺序 poiSentinel → main), 本类只做剧本/触发/持仓, 不修改 POI。
    剧本只在 IDLE 且(新快照/新 1h 资金流)时重编: 价格还在接近带内(READY)或持仓中不更新, 走出来(回到 IDLE)才更新;
    价格穿过 POI 远端并走出接近带 => 该位被突破, 本地丢弃, 直到新快照到达。
    继承 testTrade 做模拟下单: 接口与 realTrade 一致, 成交直接进 testTrade 订单记录。
    """

    EX_NAME = 'binance'
    BASE_COIN = 'BTC/USDT'
    RISK_STYLE = 'medium'
    SNAP_MAX_AGE = 5 * 3600
    PAPER_EQUITY = 1000.0          # 交易所未激活(取不到净值)时的模拟本金
    MIN_SCORE = kMinScore
    LOW_CONF_WAIT = 15 * 60        # 低分反复触碰的等待上限, 到期丢弃该位
    READY_TIMEOUT = 35 * 60        # 到价后一直无任何信号 => 本轮钝化(不丢位)

    async def load(self) -> None:
        self.perpSym = swapU(self.BASE_COIN)
        self.spotSym = spot(self.BASE_COIN)
        self.settingContract(self.EX_NAME, self.perpSym)
        # 1h 资金流+剧本 / 5m 基础指标 / 1m 触发 / 15s 巡检 / 5s 级联 / 1s 盯盘
        self.regTime('1h', '5m', '1m', '15s', '5s', '1s')
        self.regIndicators({
            'kLine': 'other.kLine',
            'atr': 'oscillators.atr',
            'ms': 'trend.supportResistance',
            'poi': 'trend.poi',
            'cvd': 'volume.cvd',
            'oi': 'volume.openInterest',
            'pa': 'other.priceAction'})
        self.kLine.delimit(self.EX_NAME, [self.perpSym, self.spotSym], enableOf=True)

        # 模拟下单: 有交易所净值就用真实净值, 交易所未激活才用配置本金
        self._paperEquity = self._realEquity() or self.PAPER_EQUITY
        self.initPaper(self._paperEquity)

        self.state = 'IDLE'  # IDLE(巡航) / READY(到价待触发) / HOLDING(持仓)
        self.snap: PoiSnapshot | None = None
        self.flow1h: Flow | None = None
        self.playbooks: list[Playbook] = []
        self.dirty = False              # 有新快照/新资金流待编译
        self.compiledRev = 0            # 已编译的快照 revision
        self.compiledPrice = 0.0        # 上次编译时的价格, 价格跑远要重算 TP/止损
        self.pendingSnap: PoiSnapshot | None = None   # READY/HOLDING 期间暂不应用的快照
        self.activePoiKey = ''
        self.readyFrom = ''             # READY 时价格在 POI 的哪一侧: above(跌破为突破) / below(涨破为突破)
        self.readySince = 0.0
        self.lowConfSince = 0.0
        self.holding: HoldingPos | None = None

        self.exhaustedPois: set[str] = set()                        # 本轮钝化, 下次编译清空
        self.droppedPois: list[tuple[float, float, float]] = []     # (low, high, 丢弃时刻) 被消费/突破/低分失效
        self.zoneCooldown: list[tuple[float, float, float]] = []    # (low, high, 解禁时刻) 反包全平后的同区间冷却
        self.cascadeSide = ''
        self.cascadeUntil = 0.0

        self.atr1h = 0.0
        self.atr5m = 0.0
        self.move3m = 0.0
        self.df5m = pd.DataFrame()
        self.last1mTs = None
        self.new1hFlag = False
        self.lastMacroFlowOk = True
        await self.update_1h('load', '1h')

    # ── 快照同步与剧本编译 ──
    def _syncSnapshot(self) -> None:
        '读 poiSentinel 快照; revision 变化才是新 POI, funding-only 更新不重编/不复活丢弃'
        snap = self.readState('poiSentinel', 'poiSnapshot', maxAgeSec=self.SNAP_MAX_AGE)
        if snap is None:
            if self.snap is not None:
                warn('[mantis] poiSentinel 快照缺失或过期, 不再编译新剧本')
            self.snap, self.dirty = None, True
            return
        if self.snap is not None and snap.revision == self.snap.revision:
            self.snap = snap          # 只更新 funding 等附属字段, 不重编
            return
        if self.state != 'IDLE':
            self.pendingSnap = snap
            if self.state == 'READY' and self.activePoiKey:
                old = next((p.poi for p in self.playbooks if p.poi.key == self.activePoiKey), None)
                new = next((z for z in snap.activePois if z.key == self.activePoiKey), None)
                if old is None or new is None or new != old:
                    log(f"[mantis] READY 位已被新快照移除/改价: {self.activePoiKey}")
                    self._toIdle()
            return
        self._applySnapshot(snap)

    def _applySnapshot(self, snap: PoiSnapshot) -> None:
        'IDLE 时应用新快照: 标记待编译(丢弃位由 kDropSec 时间冷却, 不再被快照清掉)'
        self.snap, self.pendingSnap, self.dirty = snap, None, True
        log(f"[mantis] 新快照 rev{snap.revision} POI={len(snap.activePois)} "
            f"macro={snap.macroState} trend4h={snap.trend4h}")

    def _tryCompile(self) -> None:
        '待编译且 IDLE 才编译: READY/HOLDING 期间(价格没走出来)不更新剧本; 无价格时顺延'
        price = self._latestPrice()
        if not self.dirty or self.state != 'IDLE' or price is None:
            return
        self.dirty = False
        snap, flow = self.snap, self.flow1h
        if snap is None or flow is None:
            self.playbooks = []
            return
        if snap.revision != self.compiledRev:
            self.compiledRev = snap.revision
        self.exhaustedPois.clear()
        pois = tuple(p for p in snap.activePois if not self._isDropped(p))
        self.playbooks = self._buildPlaybooks(snap, pois, flow, price)
        self.compiledPrice = price
        log(f"[mantis 编译] 剧本={[(f'{p.planId}[{p.poi.tf}]', round(p.poi.mid, 1)) for p in self.playbooks]} "
            f"macro={snap.macroState} trend4h={snap.trend4h} atr1h={self.atr1h:.2f} price={price:.2f}")

    def _isDropped(self, poi: PoiZone) -> bool:
        '该价格区间是否仍在丢弃冷却期(到期清理, 价格回来后允许重新观察)'
        now = time.time()
        self.droppedPois = [d for d in self.droppedPois if now - d[2] < kDropSec]
        return any(_sameZone(low, high, poi) for low, high, _ in self.droppedPois)

    def _inCooldown(self, poi: PoiZone) -> bool:
        '该价格区间是否还在冷却期(顺带清理过期项)'
        now = time.time()
        self.zoneCooldown = [c for c in self.zoneCooldown if c[2] > now]
        return any(_sameZone(low, high, poi) for low, high, _ in self.zoneCooldown)

    def _buildPlaybooks(self, snap: PoiSnapshot, pois: tuple[PoiZone, ...], flow: Flow, price: float) -> list[Playbook]:
        '只给现价附近/覆盖的 POI 生成剧本: 4 个方向候选都保留, 由 1m 触发时再用 flow/score 决定'
        if not pois or price <= 0:
            return []
        # 观察带: 2×ATR4h, 比 READY 的 0.5×ATR1h 宽; 超出这个距离的 POI 不生成剧本
        watch = max(self.atr1h * 0.5, snap.atr4h * 2.0)
        near = [p for p in pois if p.coreLow - watch <= price <= p.coreHigh + watch]
        if not near:
            return []

        # 每周期最近位都生成各自的 2 方向, 不再只取全局 S1/R1; 1s 负责选哪个位进入 READY
        plays: list[Playbook] = []
        for poi in near:
            if poi.coreHigh < price:
                directions = ((kLong, 'REVERSAL'), (kShort, 'BREAK'))
            elif poi.coreLow > price:
                directions = ((kShort, 'REVERSAL'), (kLong, 'BREAK'))
            else:
                directions = ((kLong, 'REVERSAL'), (kShort, 'BREAK')) if price >= poi.mid \
                    else ((kShort, 'REVERSAL'), (kLong, 'BREAK'))
            for side, mode in directions:
                riskMult = self._macroGate(side, mode, snap)
                if not riskMult:
                    continue
                tp1, tp2 = self._targets(side, poi, pois, snap, price)
                plays.append(Playbook(kPlanIds[(side, mode)], side, mode, poi, tp1, tp2, riskMult, snap.macroState))

        # 同一 POI 上多空两个方向同时成立, 且 CVD 与 OI 背离(平仓驱动) => 整组撤销
        if not (abs(flow.pImb) > 0.10 and flow.dOi < -0.005):
            return plays
        sides: dict[str, set[str]] = {}
        for p in plays:
            sides.setdefault(p.poi.key, set()).add(p.side)
        kept = [p for p in plays if len(sides[p.poi.key]) < 2]
        if len(kept) < len(plays):
            log(f"[mantis] 双向成立且量价背离, 撤销 {[p.planId for p in plays if p not in kept]}")
        return kept

    def _targets(self, side: str, base: PoiZone, pois: tuple[PoiZone, ...],snap: PoiSnapshot, price: float) -> tuple[TpTarget, TpTarget]:
        '止盈候选: 现价与 POI 之外的前方位(结构 POI 边界 ∪ Fib 双向扩展 ∪ VP 三线), 不足按 ATR4H 外推'
        isLong = side == kLong
        refHigh, refLow = max(base.high, price), min(base.low, price)
        targets = tuple(p for p in (*pois, *snap.contextPois) if p.state != 'expired')
        rows = [(edge, mid, 'POI') for edge, mid in self.poi.beyond(targets, isLong, refLow, refHigh)]
        extras = (*snap.fibUp, *snap.fibDown, snap.vpPoc, snap.vpVah, snap.vpVal)
        rows += [(f, 0.0, 'EXT') for f in extras if (f > refHigh if isLong else 0 < f < refLow)]
        rows.sort(key=lambda r: r[0], reverse=not isLong)
        sign = 1.0 if isLong else -1.0
        if not rows:
            edge = refHigh if isLong else refLow
            return (TpTarget(edge + sign * snap.atr4h * 2.5, 0.0, 'ATR'),
                    TpTarget(edge + sign * snap.atr4h * 4.5, 0.0, 'ATR'))
        tp1 = TpTarget(*rows[0])
        tp2 = TpTarget(*rows[1]) if len(rows) > 1 else TpTarget(tp1.price + sign * snap.atr4h * 2.0, 0.0, 'ATR')
        return tp1, tp2

    def _macroGate(self, side: str, mode: str, snap: PoiSnapshot) -> float:
        '风险倍数: 只硬禁极端场景; 震荡不再一票否决 BREAK, 4h 趋势只做 0.9/1.1 小权重'
        macro, funding = snap.macroState, snap.fundingPct
        blocked = ((macro == 'PRICE_DISCOVERY' and side == kShort and mode == 'REVERSAL')
                   or (mode == 'BREAK' and side == kShort and funding < 0.05)
                   or (mode == 'BREAK' and side == kLong and funding > 0.95))
        if blocked:
            return 0.0
        risk = kRiskMult[macroAlign(macro, side)]
        aligned = (snap.trend4h > 0 and side == kLong) or (snap.trend4h < 0 and side == kShort)
        against = (snap.trend4h > 0 and side == kShort) or (snap.trend4h < 0 and side == kLong)
        if aligned:
            risk *= 1.1
        elif against:
            risk *= 0.9
        return risk

    # ── 1h: 资金流 / 前提复核 ──
    async def update_1h(self, tabId: str, timeKey: str) -> None:
        '更新 1h 资金流与持仓前提; 先刷新 5m/1h 数据, 最后只编译一次'
        await self.update_5m(tabId, timeKey, compile=False)   # 先刷新 5m 基准帧, 避免 dOi 少一根
        await self.kLine.refresh(self.spotSym)
        perp1h = await self.kLine.getOrderFlow(self.perpSym, timeFrame='1h')
        spot1h = await self.kLine.getOrderFlow(self.spotSym, timeFrame='1h')
        if perp1h.empty() or spot1h.empty():
            warn('[mantis] 1h K线为空(行情断流?), 跳过本轮')
            return
        df = toFrame(perp1h.getIndicators(self.atr, self.cvd))
        sDf = toFrame(self.cvd.calculateTa(spot1h))
        self.atr1h = lastValue(df, 'atr')
        # pImb=永续主动失衡, sImb=现货失衡(现货不反向才算顺势), dOi=持仓量变化(5m 基准帧的 1h 口径)
        self.flow1h = makeFlow(df, sDf, lastValue(self.df5m, 'delta_oi_1h'))
        self.dirty = True
        self.new1hFlag = self.holding is not None
        pos = self.holding
        if pos is not None and self.snap is not None:
            side, mode = pos.plan.side, pos.plan.mode
            self.lastMacroFlowOk = bool(self._macroGate(side, mode, self.snap)) and flowOk(side, mode, self.flow1h)
        self._tryCompile()

    async def update_5m(self, tabId: str, timeKey: str, compile: bool = True) -> None:
        await self.kLine.refresh(self.perpSym)
        perp5m = await self.kLine.getOrderFlow(self.perpSym, timeFrame='5m')
        if perp5m.empty():
            warn('[mantis] 5m K线为空(行情断流?), 跳过本轮')
            return
        df = toFrame(perp5m.getIndicators(self.atr))
        self.oi.apply(df)
        self.df5m = df.tail(200).reset_index(drop=True)   # 1m 只用末行/1h 变化, 不保留全历史
        self.atr5m = lastValue(df, 'atr')
        self._syncSnapshot()
        if compile:
            self._tryCompile()

    def update_5s(self, tabId: str, timeKey: str) -> None:
        '级联探测: 5m 内 OI 骤降(oi_cascade) 且 3m 位移 >2 ATR5m => 去杠杆踩踏, 记录 3 分钟方向'
        if self.df5m.empty or self.atr5m <= 0:
            return
        now = time.time()
        if bool(self.df5m['oi_cascade'].iloc[-1]) and abs(self.move3m) > 2.0 * self.atr5m:
            if now >= self.cascadeUntil:
                log(f"[mantis CASCADE] move3m={self.move3m:.2f} dOi5m={lastValue(self.df5m, 'delta_oi_5m'):.3f}")
            self.cascadeSide = kLong if self.move3m > 0 else kShort
            self.cascadeUntil = now + 180.0
            return
        if now >= self.cascadeUntil:
            self.cascadeSide = ''

    # ── 1m: 位移 / 触发与打分闸门 ──
    async def update_1m(self, tabId: str, timeKey: str) -> None:
        '每分钟更新 3m 位移(级联用); 仅 READY 态继续: 亚型匹配 => 级联/流硬门槛 => 打分 => 下单'
        perp1m = await self.kLine.getCandles(self.perpSym, timeFrame='1m')
        if perp1m.empty():
            warn('[mantis] 1m K线为空(行情断流?), 跳过本轮')
            return
        df1m = self._dropForming1m(toFrame(self.pa.calculateTa(perp1m)))
        if df1m.empty:
            warn('[mantis] 1m 已收盘 K线不足, 跳过本轮')
            return
        self.move3m = lastValue(df1m, 'move_3m')
        if self.state != 'READY' or self.isSleeping():
            return
        barTs = df1m['candle_begin_time'].iloc[-1]
        if barTs == self.last1mTs:
            return  # Bar 级去重
        self.last1mTs = barTs
        spot1m = await self.kLine.getCandles(self.spotSym, timeFrame='1m')
        if spot1m.empty():
            warn('[mantis] 现货 1m K线为空(行情断流?), 跳过本轮')
            return
        if self.state != 'READY':
            return  # await 期间 1s 盯盘可能已改状态
        self.ms.applyVolAnomaly(df1m)
        self.cvd.apply(df1m, useTa=True)
        sDf1m = self._dropForming1m(toFrame(self.cvd.calculateTa(spot1m)))
        if sDf1m.empty:
            warn('[mantis] 现货 1m 已收盘 K线不足, 跳过本轮')
            return

        # 亚型匹配: 突破用回踩站稳, 反转用扫损收回/未触即转(未触即转只允许防御墙, 磁铁必须走扫损)
        trigger = None
        for plan in (p for p in self.playbooks if p.poi.key == self.activePoiKey):
            rng = (plan.poi.coreLow, plan.poi.coreHigh)
            if plan.mode == 'BREAK':
                if self.pa.checkBreakRetest(df1m, self.df5m, rng, self.atr5m, plan.side):
                    trigger = Trigger(plan, 'BREAK')
                    break
                continue
            swept, extreme = self.pa.checkSweep(df1m, rng, self.atr5m, plan.side)
            if swept:
                trigger = Trigger(plan, 'SWEEP', extreme)
                break
            if plan.poi.kind == 'DEFENSE_WALL' and self.pa.checkReject(df1m, rng, plan.side):
                trigger = Trigger(plan, 'REJECT')
                break
        if trigger is None:
            return

        plan = trigger.plan
        if self.cascadeSide and self.cascadeSide != plan.side:
            log(f"[mantis SKIP] {plan.planId} 级联反向 cascade={self.cascadeSide}")
            return
        flow1m = makeFlow(df1m, sDf1m, lastValue(self.df5m, 'delta_oi_5m'))
        if plan.mode == 'BREAK' and not flowOk(plan.side, 'BREAK', flow1m, pMin=0.15, needOi=False):
            log(f"[mantis SKIP] {plan.planId} 1m突破流出局 pImb={flow1m.pImb:.2f} sImb={flow1m.sImb:.2f}")
            return

        score, parts = calcScore(trigger, {'perp1m': df1m.iloc[-1], 'spot1m': sDf1m.iloc[-1],
                                           'perp5m': self.df5m.iloc[-1]})
        now = time.time()
        if score < self.MIN_SCORE:
            self.lowConfSince = self.lowConfSince or now
            log(f"[mantis WEAK] {plan.planId} 亚型={trigger.subtype} 得分={score:.2f} {parts} "
                f"已等={(now - self.lowConfSince) / 60:.0f}min")
            if now - self.lowConfSince >= self.LOW_CONF_WAIT:
                self._retirePoi(plan.poi, f'低分 {score:.2f} 反复触碰')
                self._toIdle()
            return

        # 结构止损: 扫过极值挂极值外侧, 否则挂 POI 边界外侧
        isLong = plan.side == kLong
        if trigger.extreme > 0:
            stopPx = trigger.extreme - 0.3 * self.atr5m if isLong else trigger.extreme + 0.3 * self.atr5m
        else:
            stopPx = plan.poi.coreLow - 0.5 * self.atr5m if isLong else plan.poi.coreHigh + 0.5 * self.atr5m
        entry = lastValue(df1m, 'close')
        self._feedPaper(entry)
        order = self.openByRisk(orderPlan(plan.side, entry, stopPx, plan.tp1.price, plan.riskMult))
        if order is None:
            log(f"[mantis BLOCK] {plan.planId} 风控拦截: {self.blockReason} entry={entry:.2f} "
                f"stop={stopPx:.2f} tp1={plan.tp1.price:.2f}")
            return
        self.holding = HoldingPos(plan, entry, stopPx, order['riskUnit'], now,
                                  tp1Px=plan.tp1.price, tp2Px=plan.tp2.price)
        self.state = 'HOLDING'
        self.lowConfSince = 0.0
        self.new1hFlag = False
        self.lastMacroFlowOk = bool(self._macroGate(plan.side, plan.mode, self.snap)) and flowOk(plan.side, plan.mode, self.flow1h)
        log(f"[mantis OPEN] {plan.planId} 亚型={trigger.subtype} 得分={score:.2f} {parts} "
            f"entry={entry:.2f} stop={stopPx:.2f} tp1={plan.tp1.price:.2f} tp2={plan.tp2.price:.2f} "
            f"rr={order['rr']:.2f} lv={order['lv']} notional={order['notional']:.2f}")
        self._retirePoi(plan.poi, '已触发消费')   # 剧本已被触发 => 该位消费掉, 避免同位置反复开仓

    @staticmethod
    def _dropForming1m(frame: pd.DataFrame) -> pd.DataFrame:
        '1m REST 的最后一根是当前未收盘 bar, 必须丢掉; 成交/EV/评分都要用已收盘 bar'
        if frame.empty:
            return frame
        last = pd.Timestamp(frame['candle_begin_time'].iloc[-1])
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        if last + pd.Timedelta(minutes=1) > now:
            return frame.iloc[:-1].reset_index(drop=True)
        return frame

    # ── 15s 持仓巡检 ──
    def update_15s(self, tabId: str, timeKey: str) -> None:
        pos = self.holding
        price = self._latestPrice()
        if pos is None:
            self.new1hFlag = False
            return
        if price is None:
            return
        rMult = pos.rMult(price)
        elapsed = time.time() - pos.openedAt

        # 1) 首次达 1.5R 推保本(+双边手续费与滑点缓冲)
        if not pos.movedBreakeven and rMult >= 1.5:
            pos.movedBreakeven = True
            pad = pos.entryPrice * kRoundTripRate
            self._moveStop(pos, pos.entryPrice + pad if pos.plan.side == kLong else pos.entryPrice - pad)
            log(f"[mantis 保本] {pos.plan.planId} R={rMult:.2f} stop={pos.stopPrice:.2f}")

        # 2) 8H 死水时间止损
        if elapsed >= 8 * 3600 and abs(rMult) <= 0.5:
            self._feedPaper(price)
            self.closePos(self.perpSym, pos.plan.side, 'bet:100', orderBook=-1, lv=self.leverage)
            log(f"[mantis 死水平仓] {pos.plan.planId} 持仓={elapsed / 3600:.1f}h R={rMult:.2f}")
            self._finishPos(pos, price)
            return

        # 3) 连续 2 根 1H 前提失效减仓 50%(每根 1H 只判一次)
        if not self.new1hFlag:
            return
        self.new1hFlag = False
        pos.invalid1hCount = 0 if self.lastMacroFlowOk else (pos.invalid1hCount + 1)
        if pos.invalid1hCount >= 2:
            self._feedPaper(price)
            self.closePos(self.perpSym, pos.plan.side, 'bet:50', orderBook=-1, lv=self.leverage)
            log(f"[mantis 前提失效减仓] {pos.plan.planId} 连续2根1H失效, 减仓50%")
            pos.invalid1hCount = 0

    # ── 1s 巡航 / 接近带 / 持仓守卫 ──
    def update_1s(self, tabId: str, timeKey: str) -> None:
        price = self._latestPrice()
        if price is None or self.atr1h <= 0:
            return
        self._feedPaper(price)
        pos = self.holding
        if self.state == 'HOLDING':
            if not self.checkStops(price):   # testTrade.checkStops 模拟交易所 STOP_MARKET, 触发即收尾
                self._onHolding1s(price)
                return
            rMult = pos.rMult(price)
            log(f"[mantis STOP] {pos.plan.planId} price={price:.2f} stop={pos.stopPrice:.2f} R={rMult:.2f}")
            self._finishPos(pos, price)
            return
        if self.isSleeping():
            return
        if self.state == 'IDLE':
            self._tryCompile()   # 价格晚到/快照晚到时的补编
            self._scanIdle(price)
            return
        self._scanReady(price)

    def _scanIdle(self, price: float) -> None:
        '巡航: 在接近带内按“到 core 距离 > 周期权重 > fresh > 触碰”排序, 只武装最优的一个位'
        band = 0.5 * self.atr1h
        now = time.time()
        if self.compiledPrice and abs(price - self.compiledPrice) > 0.75 * self.atr1h:
            self.dirty = True
            self._tryCompile()
        candidates: dict[str, tuple[tuple, Playbook]] = {}
        for plan in self.playbooks:
            poi, key = plan.poi, plan.poi.key
            if key in self.exhaustedPois or self._isDropped(poi) or self._inCooldown(poi):
                continue
            if not (poi.coreLow - band) <= price <= (poi.coreHigh + band):
                continue
            dist = max(poi.coreLow - price, price - poi.coreHigh, 0.0)
            rank = (round(dist / max(self.atr1h, 1e-9), 2), 0 if poi.state == 'fresh' else 1,
                    round(poi.coreWidth / max(self.atr1h, 1e-9), 2), -poi.weight, -len(poi.cycles))
            if key not in candidates or rank < candidates[key][0]:
                candidates[key] = (rank, plan)
        if not candidates:
            return
        bestKey, (_, plan) = min(candidates.items(), key=lambda item: item[1][0])
        poi = plan.poi
        self.state, self.activePoiKey, self.readySince, self.lowConfSince = 'READY', bestKey, now, 0.0
        self.readyFrom = 'above' if price >= poi.mid else 'below'
        log(f"[mantis READY] poi={poi.side}[{poi.tf or ','.join(poi.cycles)}] "
            f"区间=[{poi.coreLow:.6g},{poi.coreHigh:.6g}] price={price:.2f} state={poi.state} "
            f"剧本={[p.planId for p in self.playbooks if p.poi.key == bestKey]}")

    def _scanReady(self, price: float) -> None:
        'READY: 从来向走回=保留; 穿过远端=突破(有 BREAK 剧本时不丢位, 只回巡航等回踩) / 超时钝化'
        plans = [p for p in self.playbooks if p.poi.key == self.activePoiKey]
        if not plans:
            self._toIdle()
            return
        poi = plans[0].poi
        band = 0.5 * self.atr1h
        farBand = band * 1.5 if any(p.mode == 'BREAK' for p in plans) else band
        beyondFar = price < (poi.coreLow - farBand) if self.readyFrom == 'above' else price > (poi.coreHigh + farBand)
        if beyondFar:
            if any(p.mode == 'BREAK' for p in plans):
                self._toIdle()   # 没等到 1m 回踩, 不删位, 下次回踩还能再武装
            else:
                self._retirePoi(poi, '被突破, 结构大概率已变')
                self._toIdle()
            return
        if price < (poi.coreLow - band) or price > (poi.coreHigh + band):
            self._toIdle()
            return
        if (time.time() - self.readySince) >= self.READY_TIMEOUT:
            self.exhaustedPois.add(self.activePoiKey)
            log(f"[mantis 钝化] poi={poi.key} 停留{(time.time() - self.readySince) / 60:.0f}min 无信号")
            self._toIdle()

    def _onHolding1s(self, price: float) -> None:
        '持仓盯盘(平仓优先级): 反向级联应急 > 顺向级联锁利 > TP2 全平 > TP1 分支'
        pos = self.holding
        if self.atr5m <= 0:
            return
        side = pos.plan.side
        isLong = side == kLong
        rMult = pos.rMult(price)

        # 1) 反向级联应急: 平 50% + 止损至少推到入场价(只做一次, 与 1.5R 保本互不屏蔽)
        if self.cascadeSide and self.cascadeSide != side and not pos.cascadeCut \
                and abs(self.move3m) > 1.5 * self.atr5m:
            pos.cascadeCut = True
            self.closePos(self.perpSym, side, 'bet:50', orderBook=-1, lv=self.leverage)
            self._moveStop(pos, pos.entryPrice)
            log(f"[mantis 反向级联] {pos.plan.planId} R={rMult:.2f} 平50% 推保本 {pos.stopPrice:.2f}")
            return

        # 2) 顺向级联锁利(防重入): 浮盈 >= 1.5R -> 平 40% + 止损推至 1.0R
        if self.cascadeSide == side and rMult >= 1.5 and not pos.cascadeLocked:
            pos.cascadeLocked = True
            self.closePos(self.perpSym, side, 'bet:40', orderBook=-1, lv=self.leverage)
            self._moveStop(pos, pos.entryPrice + pos.riskUnit if isLong else pos.entryPrice - pos.riskUnit)
            log(f"[mantis 顺向级联锁利] {pos.plan.planId} R={rMult:.2f} 平40% 锁1.0R {pos.stopPrice:.2f}")
            return

        # 3) TP2: 到价全平(止盈位随 POI 刷新, 只向有利方向移动)
        if (price >= pos.tp2Px) if isLong else (price <= pos.tp2Px):
            self.closePos(self.perpSym, side, 'bet:100', orderBook=-1, lv=self.leverage)
            log(f"[mantis TP2全平] {pos.plan.planId} price={price:.2f} tp2={pos.tp2Px:.2f} R={rMult:.2f}")
            self._finishPos(pos, price)
            return

        # 4) 触及 TP1 分支: 未到过 TP1 且无峰值记录则继续持有
        hitTp1 = (price >= pos.tp1Px) if isLong else (price <= pos.tp1Px)
        if not hitTp1 and pos.tp1Peak == 0.0:
            return
        pos.tp1Peak = max(pos.tp1Peak, price) if isLong else min(pos.tp1Peak or price, price)
        pullback = (pos.tp1Peak - price) if isLong else (price - pos.tp1Peak)
        brokeClean = ((price - pos.tp1Px) if isLong else (pos.tp1Px - price)) > 0.5 * self.atr5m

        # 丝滑击穿 TP1 超 0.5*ATR_5m -> 不止盈, 止损推至 TP1 边界锁利
        if brokeClean and not pos.tp1Handled:
            pos.tp1Handled = True
            self._moveStop(pos, pos.tp1Px)
            log(f"[mantis 丝滑击穿] {pos.plan.planId} 止损推至TP1 {pos.stopPrice:.2f}")
            return
        # 刺穿后反包收回超 0.6*ATR_5m -> 全平 + 45 分钟同区间冷却
        if pullback > 0.6 * self.atr5m and not hitTp1:
            self.closePos(self.perpSym, side, 'bet:100', orderBook=-1, lv=self.leverage)
            log(f"[mantis 反包全平] {pos.plan.planId} 回吐={pullback:.2f} R={rMult:.2f}")
            self._finishPos(pos, price, cooldown=True)
            return
        # 遇阻回撤超 0.3*ATR_5m -> 平 50% 留底仓博弈 TP2
        if not pos.tp1Handled and pullback > 0.3 * self.atr5m:
            pos.tp1Handled = True
            self.closePos(self.perpSym, side, 'bet:50', orderBook=-1, lv=self.leverage)
            log(f"[mantis TP1减仓] {pos.plan.planId} 回撤={pullback:.2f} 平50%")

    # ── 收尾与辅助 ──
    def _moveStop(self, pos: HoldingPos, price: float) -> None:
        '止损只向有利方向移动(不会放松), 并同步交易所'
        pos.stopPrice = max(pos.stopPrice, price) if pos.plan.side == kLong else min(pos.stopPrice, price)
        self.amendStop(self.perpSym, pos.plan.side, pos.stopPrice)

    def _retirePoi(self, poi: PoiZone, reason: str) -> None:
        '本地丢弃该位(按价格区间记, 新快照发布前不再武装): 消费/突破/低分失效都走这里'
        self.exhaustedPois.add(poi.key)
        self.droppedPois.append((poi.low, poi.high, time.time()))
        log(f"[mantis DROP] poi={poi.side}[{','.join(poi.cycles)}] 区间=[{poi.low:.6g},{poi.high:.6g}] 原因={reason}")

    def _isNetLoss(self, pos: HoldingPos, price: float) -> bool:
        '按双边成本(手续费+滑点)折算后的净额方向: 结构上赚但不够成本也算亏'
        cost = pos.entryPrice * kRoundTripRate
        return price > pos.entryPrice - cost if pos.plan.side == kShort else price < pos.entryPrice + cost

    def _finishPos(self, pos: HoldingPos, price: float, cooldown: bool = False) -> None:
        '平仓收尾: 按净额判胜负 + 可选同区间冷却 + 回到巡航(回到 IDLE 时补编待编译的剧本)'
        if cooldown:
            self.zoneCooldown.append((pos.plan.poi.low, pos.plan.poi.high, time.time() + kCooldownSec))
        self.onTradeClosed(self._isNetLoss(pos, price))
        self.holding = None
        self._toIdle()

    def _toIdle(self) -> None:
        self.state = 'IDLE'
        self.activePoiKey = ''
        self.readyFrom = ''
        self.lowConfSince = 0.0
        pending, self.pendingSnap = self.pendingSnap, None
        if pending is not None and (self.snap is None or pending.revision > self.snap.revision):
            self._applySnapshot(pending)
        self._tryCompile()

    def _feedPaper(self, price: float) -> None:
        '模拟载体喂价: testTrade 按该价即时成交(接口与 realTrade 一致)'
        self.feed(price, int(time.time() // 60))

    def _realEquity(self) -> float:
        '交易所真实净值(未激活/无数据时为 0)'
        return contractCTA.equity(self)

    def equity(self) -> float:
        '以损定仓的净值口径: 优先交易所真实净值, 未激活才用模拟本金'
        return self._realEquity() or self._paperEquity

    def _latestPrice(self) -> float | None:
        return evtReturn(kEvt_Market, 'storageSubscribe', eMarketId['gcLatestPrice'], self.EX_NAME, self.perpSym)
