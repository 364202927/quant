import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from server.indicators.other.orderbookEvidence import DepthFeatures, orderbookEvidence
from server.indicators.trend.liquidityPool import LiquidityPool
from server.indicators.trend.orderBlock import OrderBlock
from server.indicators.trend.poi import PoiZone
from server.strategy.mantis.budgetSizer import (SizingContext, sizeByQuality)
from server.strategy.mantis.mantisCTA import mantisCTA
from server.strategy.mantis.models import HoldingPos, TrackedScript
from server.strategy.mantis.positionRules import PositionContext, planActions
from server.strategy.mantis.qualityScore import (QualityContext, QualityResult,
                                                 scoreScript)
from server.strategy.monitor.liquidityMonitor import LiquidityInput, liquidityMonitor
from server.strategy.monitor.poiAssembler import buildReactionPairs, buildSecondary
from server.strategy.monitor.poiModels import (PoolSweep, PoiPair, VpContext)
from server.strategy.monitor.poiReport import monitorEventText, scriptGenerationText
from server.strategy.monitor.poiScript import (breakoutConfirmed, breakoutReady,
                                                buildScript, entryContains, nextTargetPrice)
from server.strategy.monitor.poiSentinel import poiSentinel
from server.strategy.monitor.structureBuilder import StructureData, structureBuilder
from server.strategy.monitor.vpContext import zoneNearPoc


def _zone(low, high, side='S', kind='L', tf='1h', tier='PRIMARY'):
    mid = (low + high) / 2
    return PoiZone(low=low, high=high, mid=mid, weight=1.0, side=side, kind=kind,
                   tf=tf, state='fresh', touches=1, sources=(), atr=1.0,
                   startAt=1.0, tier=tier)


def _pool(pool_id='pool', low=80.0, high=82.0, side='S'):
    return LiquidityPool(id=pool_id, low=low, high=high, mid=(low + high) / 2,
                         side=side, tf='4h', source='wick_low', estimated=False,
                         state='fresh', createdAt=1.0)


def _pair(pair_id='p1', side='LONG', target=150.0, entry_low=80.0):
    support = _zone(90.0, 95.0, 'S', 'L')
    resistance = _zone(target, target + 2.0, 'R', 'H')
    return PoiPair(
        id=pair_id, side=side, reaction=support,
        entryLiquidity=_pool('pool', entry_low, entry_low + 2.0),
        targetPois=(resistance,), parentReaction=support, tier='PRIMARY')


def _supportShortPair():
    support = _zone(90.0, 95.0, 'S', 'L')
    return PoiPair(
        id='support-short', side='SHORT', reaction=support,
        entryLiquidity=_pool('pool', 80.0, 82.0),
        targetPois=(_zone(60.0, 65.0, 'S', 'L'),),
        parentReaction=support, tier='PRIMARY')


class TestScriptAndScore(unittest.TestCase):
    def test_script_without_orderblock_and_geometry(self):
        pair = _pair()
        script, reason = buildScript(pair, atr=10.0, createdAt=100.0)
        self.assertEqual(reason, '')
        self.assertIsNotNone(script)
        self.assertLess(script.stopPrice, pair.reaction.mid)
        self.assertGreater(script.targetPrice, pair.reaction.high)
        self.assertEqual(script.pair.orderBlocks, ())
        self.assertTrue(entryContains(script, 91.0))
        self.assertTrue(entryContains(script, 81.0))
        self.assertFalse(entryContains(script, 85.0))

    def test_opposite_direction_script_is_breakout_mode(self):
        pair = _supportShortPair()
        script, reason = buildScript(pair, atr=10.0)
        self.assertEqual(reason, '')
        self.assertEqual(pair.mode, 'BREAKOUT')
        self.assertGreater(script.stopPrice, pair.reaction.high)
        self.assertTrue(breakoutReady(script, 92.0))
        self.assertFalse(breakoutConfirmed(script, 91.0))
        self.assertTrue(breakoutConfirmed(script, 89.0))
        self.assertTrue(entryContains(script, 92.0))
        self.assertFalse(entryContains(script, 81.0))

    def test_each_nearest_poi_builds_long_and_short(self):
        supports = (_zone(60.0, 65.0, 'S'), _zone(90.0, 95.0, 'S'))
        resistances = (_zone(120.0, 125.0, 'R'), _zone(150.0, 155.0, 'R'),
                       _zone(170.0, 175.0, 'R'))
        pools = (_pool('lo', 80.0, 82.0), _pool('hi', 130.0, 132.0, 'R'))
        pairs, active, warnings = buildReactionPairs(
            supports + resistances, (), pools, (), (), 105.0, 10.0, 10.0)
        self.assertFalse(warnings)
        self.assertEqual(len(pairs), 4)
        self.assertEqual(len(active), 2)
        self.assertEqual({pair.side for pair in pairs}, {'LONG', 'SHORT'})
        self.assertEqual(sorted(pair.side for pair in pairs),
                         ['LONG', 'LONG', 'SHORT', 'SHORT'])
        for pair in pairs:
            script, reason = buildScript(pair, atr=10.0)
            self.assertEqual(reason, '')
            self.assertIsNotNone(script)

    def test_secondary_must_match_parent_side(self):
        support = replace(_zone(100.0, 110.0, 'S', 'L'), lastAt=1.0)
        resistance = replace(_zone(114.0, 116.0, 'R', 'H'), lastAt=2.0)
        self.assertIsNone(buildSecondary(support, (resistance,), 120.0, 10.0, ()))

    def test_same_secondary_is_not_duplicated_across_parents(self):
        near = replace(_zone(130.0, 140.0, 'R', 'H', tf='1D'), lastAt=1.0)
        far = replace(_zone(150.0, 160.0, 'R', 'H', tf='1D'), lastAt=1.0)
        candidate = replace(_zone(114.0, 116.0, 'R', 'H'), lastAt=2.0)
        zones = structureBuilder._secondaries(
            (far, near), (candidate,), 110.0, 10.0, (), 0.0, 0.0, None, False)
        self.assertEqual(len(zones), 1)
        self.assertEqual(zones[0].parentId, near.key)

    def test_quality_normalized_and_evidence_gate(self):
        script, _ = buildScript(_pair(), atr=10.0)
        frame1m = pd.DataFrame({
            'absorption': [0.0, 0.0, 1.0],
            'delta': [1.0, 2.0, 3.0],
            'vol': [10.0, 10.0, 10.0],
        })
        frame5m = pd.DataFrame({'oi_state': [0, 1]})
        depth = DepthFeatures(
            snapshotAt=1000.0, mid=100.0, spreadBps=1.0, bidDepth=100.0,
            askDepth=50.0, imbalance=0.3, depthRatio=1.0, walls=(),
            wallPull=0.0, depthDrop=0.0, samples=2)
        block = OrderBlock(id='ob', side=1, low=90.0, high=94.0, originAt=1.0,
                           createdAt=1.0, tf='4h', state='fresh')
        sweep = PoolSweep(poolId='pool', side='S', low=80.0, high=82.0,
                          sweptAt=1.0, extreme=79.0, reclaimedAt=2.0, reclaimed=True)
        context = QualityContext(
            frame1m=frame1m, frame5m=frame5m, depth=depth, sweeps=(sweep,),
            trend4h=1, fundingPct=0.05, price=95.0, now=1001.0, blocks=(block,))
        result = scoreScript(script, context)
        self.assertEqual(result.raw, result.total)
        self.assertEqual(result.quality, 1.0)
        self.assertEqual(result.total, 12.0)
        self.assertTrue(result.evidenceOk)
        self.assertEqual(result.parts['rr'], 2.0)
        self.assertEqual(result.parts['poc'], 0.0)

        nearPoc = replace(
            context, atr4h=4.0,
            vp=VpContext(active=True, poc=81.0, vah=100.0, val=60.0,
                         balanceLow=60.0, balanceHigh=100.0, atr4h=4.0))
        penalized = scoreScript(script, nearPoc)
        self.assertEqual(penalized.parts['poc'], -2.0)
        self.assertEqual(penalized.raw, result.raw - 2.0)
        self.assertLess(penalized.quality, result.quality)

        self.assertEqual(scoreScript(script, replace(context, price=100.0)).parts['rr'], 1.0)
        self.assertEqual(scoreScript(script, replace(context, price=110.0)).parts['rr'], 0.0)

        noEvidence = QualityContext(
            frame1m=pd.DataFrame(), frame5m=pd.DataFrame(), depth=None,
            sweeps=(), trend4h=0, fundingPct=0.5, price=95.0, now=1001.0)
        empty = scoreScript(script, noEvidence)
        self.assertFalse(empty.evidenceOk)
        self.assertLess(empty.quality, result.quality)

    def test_high_quality_wide_stop_is_not_dropped(self):
        script, _ = buildScript(_pair(target=160.0), atr=10.0)
        quality = QualityResult(quality=1.0, raw=13.0, total=13.0, parts={},
                                evidenceOk=True, rr=3.0)
        context = SizingContext(equity=1000.0, price=95.0, trend1d='up',
                                riskState='NORMAL', halfRisk=False, leverageCap=5)
        result = sizeByQuality(script, quality, 'medium', context)
        self.assertNotIsInstance(result, str)
        self.assertGreater(result.notional, 0.0)
        self.assertLessEqual(result.marginUsed, result.marginBudget)
        self.assertLessEqual(result.maxLoss, result.riskBudget + 1e-9)
        low = QualityResult(quality=0.2, raw=2.6, total=13.0, parts={},
                            evidenceOk=True, rr=3.0)
        self.assertIsInstance(sizeByQuality(script, low, 'medium', context), str)

    def test_target_falls_back_to_next_poi_when_first_rr_is_low(self):
        near = _zone(100.0, 102.0, 'R', 'H')
        far = _zone(150.0, 152.0, 'R', 'H')
        pair = PoiPair(
            id='targets', side='LONG', reaction=_zone(90.0, 95.0, 'S', 'L'),
            entryLiquidity=_pool('pool', 80.0, 82.0),
            targetPois=(near, far), parentReaction=_zone(90.0, 95.0, 'S', 'L'),
            tier='PRIMARY')
        script, reason = buildScript(pair, atr=10.0)
        self.assertEqual(reason, '')
        self.assertEqual(script.targetPrice, 150.0)
        self.assertEqual(script.targetPoi.key, far.key)
        self.assertEqual(nextTargetPrice(script), far.high)
        nearPair = PoiPair(
            id='near-only', side='LONG', reaction=_zone(90.0, 95.0, 'S', 'L'),
            entryLiquidity=_pool('pool', 80.0, 82.0), targetPois=(near,),
            parentReaction=_zone(90.0, 95.0, 'S', 'L'), tier='PRIMARY')
        rejected, why = buildScript(nearPair, atr=10.0)
        self.assertIsNone(rejected)
        self.assertEqual(why, '无满足RR的目标')

    def test_script_cache_key_includes_target_list(self):
        base = _pair()
        empty = PoiPair(
            id=base.id, side=base.side, reaction=base.reaction,
            entryLiquidity=base.entryLiquidity, targetPois=(),
            parentReaction=base.parentReaction, tier=base.tier)
        self.assertNotEqual(poiSentinel._scriptKey(base), poiSentinel._scriptKey(empty))

    def test_1h_generation_publishes_new_same_side_script(self):
        old_pair = _pair(target=150.0)
        new_pair = PoiPair(
            id='new-side', side='LONG', reaction=_zone(105.0, 108.0, 'S', 'L'),
            entryLiquidity=_pool('pool-new', 99.0, 101.0),
            targetPois=(_zone(130.0, 132.0, 'R', 'H'),),
            parentReaction=_zone(105.0, 108.0, 'S', 'L'), tier='PRIMARY')
        sentinel = object.__new__(poiSentinel)
        sentinel._atr = {'4h': 10.0, '1D': 10.0}
        sentinel._scriptCache = {}
        sentinel._scripts = ()
        sentinel._lastGenerationAt = 0.0
        sentinel._generationState = ''
        with patch('server.strategy.monitor.poiSentinel.ctaSignal'):
            sentinel._applyGeneration(
                StructureData((old_pair.reaction,), (), (), (), (old_pair,), 'range', 10.0),
                95.0)
            sentinel._applyGeneration(
                StructureData((new_pair.reaction,), (), (), (), (new_pair,), 'range', 10.0),
                109.0)
        self.assertEqual(len(sentinel._scripts), 1)
        self.assertEqual(sentinel._scripts[0].pair.id, 'new-side')
        self.assertEqual(sentinel._scripts[0].targetPrice, 130.0)


class TestMonitorAndLogs(unittest.TestCase):
    def _scan(self, frame1m, pool):
        heat = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01 00:00', periods=2, freq='min'),
            'ob_bids': ['{"90": 1000}', '{"90": 1000}'],
            'ob_asks': ['{"91": 1000}', '{"91": 1000}']})
        frame5 = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01', periods=3, freq='5min'),
            'close': [88.0, 89.0, 90.0], 'atr': [1.0, 1.0, 1.0],
            'liq_long_vol': [1.0, 1.0, 1.0], 'liq_short_vol': [1.0, 1.0, 1.0]})
        now = pd.Timestamp('2025-01-01 00:02:30').timestamp()
        return liquidityMonitor().scan(LiquidityInput(
            frame5=frame5, heat=heat, frame1m=frame1m, pools=(pool,), price=81.0,
            atr=1.0, fundingPct=0.5, trend1d='range', now=now))

    def test_wall_change_detail(self):
        previous = json.dumps({'100': 1000, '99': 200})
        current = json.dumps({'100': 100, '99': 200})
        frame = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01', periods=2, freq='min'),
            'ob_bids': [previous, current],
            'ob_asks': ['{"101": 1000}', '{"101": 1000}'],
        })
        out = orderbookEvidence().features(frame, atr=1.0)
        self.assertTrue(out.valid)
        self.assertGreaterEqual(out.wallPull, 0.5)
        self.assertTrue(out.wallChanges)
        self.assertAlmostEqual(out.wallChanges[0].changePct, 0.9)

    def test_monitor_events_and_one_formatted_log(self):
        heat = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01 00:00', periods=2, freq='min'),
            'ob_bids': ['{"100": 1000}', '{"100": 100}'],
            'ob_asks': ['{"101": 1000}', '{"101": 1000}'],
        })
        frame5 = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01', periods=3, freq='5min'),
            'close': [95.0, 96.0, 97.0], 'atr': [1.0, 1.0, 1.0],
            'liq_long_vol': [1.0, 2.0, 1.0], 'liq_short_vol': [1.0, 1.0, 1.0],
        })
        frame1m = pd.DataFrame({
            'candle_begin_time': [pd.Timestamp('2025-01-01 00:01')],
            'high': [82.0], 'low': [79.0], 'close': [82.0],
        })
        now = pd.Timestamp('2025-01-01 00:02:30').timestamp()
        data = LiquidityInput(
            frame5=frame5, heat=heat, frame1m=frame1m,
            pools=(_pool('pool'),), price=82.0, atr=1.0, fundingPct=0.5,
            trend1d='range', now=now)
        scan = liquidityMonitor().scan(data)
        kinds = {event.kind for event in scan.events}
        self.assertIn('WALL_PULL', kinds)
        self.assertIn('POOL_SWEPT', kinds)
        self.assertTrue(scan.risk.alerts)
        text = monitorEventText(scan.events, 82.0)
        self.assertIn('\n', text)
        self.assertIn('WALL_PULL', text)

    def test_script_log_is_one_multiline_string(self):
        script, _ = buildScript(_pair(), atr=10.0)
        text = scriptGenerationText((script,), ('LONG:NO_REACTION',), 95.0, 1)
        self.assertIn('\n', text)
        self.assertEqual(len(text.splitlines()), 3)

    def test_script_log_shows_ready_band_and_no_current_price_rr(self):
        script, _ = buildScript(_pair(), atr=10.0)
        text = scriptGenerationText((script,), (), 95.0, 1)
        self.assertIn('[POI生成] close1h=95.00', text)
        self.assertIn('ready=80.0~82.0,90.0~95.0', text)
        self.assertIn('liq=80.0~82.0', text)
        self.assertIn('band=80.0~95.0', text)
        self.assertNotIn('rr=', text)

    def test_breakout_script_log_shows_trigger_not_pool(self):
        script, _ = buildScript(_supportShortPair(), atr=10.0)
        text = scriptGenerationText((script,), (), 95.0, 1)
        self.assertIn('BREAKOUT', text)
        self.assertIn('trigger=close1h<90.0', text)
        self.assertIn('liq=80.0~82.0', text)
        self.assertNotIn('ready=', text)

    def test_pool_sweep_uses_pool_side_and_outer_edge_for_reclaim(self):
        pool = _pool('pool', 80.0, 82.0, 'S')
        inside = pd.DataFrame({'candle_begin_time': [pd.Timestamp('2025-01-01 00:01')],
                               'high': [90.0], 'low': [79.0], 'close': [81.0]})
        scan = self._scan(inside, pool)
        sweep = next(item for item in scan.sweeps if item.poolId == 'pool')
        self.assertEqual(sweep.side, 'S')
        self.assertFalse(sweep.reclaimed)
        self.assertEqual({event.side for event in scan.events if event.kind == 'POOL_SWEPT'}, {'S'})
        reclaimed = pd.DataFrame({'candle_begin_time': [pd.Timestamp('2025-01-01 00:02')],
                                  'high': [90.0], 'low': [79.0], 'close': [82.0]})
        scan = self._scan(reclaimed, pool)
        sweep = next(item for item in scan.sweeps if item.poolId == 'pool')
        self.assertTrue(sweep.reclaimed)

    def test_same_1m_sweep_is_not_emitted_twice(self):
        pool = _pool('pool', 80.0, 82.0, 'S')
        frame1m = pd.DataFrame({'candle_begin_time': [pd.Timestamp('2025-01-01 00:01')],
                                'high': [90.0], 'low': [79.0], 'close': [81.0]})
        heat = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01 00:00', periods=2, freq='min'),
            'ob_bids': ['{"90": 1000}', '{"90": 1000}'],
            'ob_asks': ['{"91": 1000}', '{"91": 1000}']})
        frame5 = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01', periods=3, freq='5min'),
            'close': [88.0, 89.0, 90.0], 'atr': [1.0, 1.0, 1.0],
            'liq_long_vol': [1.0, 1.0, 1.0], 'liq_short_vol': [1.0, 1.0, 1.0]})
        now = pd.Timestamp('2025-01-01 00:02:30').timestamp()
        data = LiquidityInput(frame5=frame5, heat=heat, frame1m=frame1m,
                              pools=(pool,), price=81.0, atr=1.0, fundingPct=0.5,
                              trend1d='range', now=now)
        monitor = liquidityMonitor()
        first = monitor.scan(data)
        second = monitor.scan(data)
        self.assertTrue([event for event in first.events if event.kind == 'POOL_SWEPT'])
        self.assertFalse([event for event in second.events if event.kind == 'POOL_SWEPT'])

    def test_drop_forming_1h_frame(self):
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        current = now.floor('h')
        frame = pd.DataFrame({
            'candle_begin_time': [current - pd.Timedelta(hours=1), current],
            'close': [2.0, 1.0]})
        out = poiSentinel._dropForming(frame, '1h')
        self.assertEqual(len(out), 1)
        self.assertEqual(out['close'].iloc[-1], 2.0)


class TestPositionRules(unittest.TestCase):
    def _holding(self, script):
        return HoldingPos(
            script=script, entryPrice=100.0, stopPrice=90.0, targetPrice=125.0,
            riskUnit=10.0, openedAt=1.0, notional=100.0, margin=20.0,
            initialRisk=10.0, totalRisk=10.0, leverage=5, marginBudget=100.0,
            riskBudget=10.0, usedScripts={script.id})

    def test_profit_side_poi_trails_stop(self):
        base, _ = buildScript(_pair(), atr=10.0)
        higherPair = PoiPair(
            id='p2', side='LONG', reaction=_zone(105.0, 108.0, 'S', 'L'),
            entryLiquidity=_pool('pool2', 99.0, 101.0),
            targetPois=(_zone(130.0, 132.0, 'R', 'H'),),
            parentReaction=_zone(105.0, 108.0, 'S', 'L'), tier='PRIMARY')
        higher, _ = buildScript(higherPair, atr=10.0)
        tracked = TrackedScript(script=higher)
        actions = planActions(
            self._holding(base), (tracked,),
            PositionContext(style='medium', price=109.0, riskState='NORMAL'))
        self.assertEqual([action.kind for action in actions], ['TRAIL_STOP'])
        self.assertGreater(actions[0].stopPrice, 90.0)

    def test_profit_add_also_returns_stop_improvement(self):
        base, _ = buildScript(_pair(), atr=10.0)
        higherPair = PoiPair(
            id='p2-add', side='LONG', reaction=_zone(105.0, 108.0, 'S', 'L'),
            entryLiquidity=_pool('pool2', 99.0, 101.0),
            targetPois=(_zone(130.0, 132.0, 'R', 'H'),),
            parentReaction=_zone(105.0, 108.0, 'S', 'L'), tier='PRIMARY')
        higher, _ = buildScript(higherPair, atr=10.0)
        holding = self._holding(base)
        holding.stopPrice = 101.0
        quality = QualityResult(quality=0.9, raw=11.7, total=13.0, parts={},
                                evidenceOk=True, rr=2.0)
        tracked = TrackedScript(script=higher, inside=True, quality=quality)
        actions = planActions(
            holding, (tracked,),
            PositionContext(style='medium', price=109.0, riskState='NORMAL'))
        self.assertEqual([action.kind for action in actions], ['ADD'])
        self.assertGreater(actions[0].stopPrice, 101.0)

    def test_opposite_high_quality_reverses_only_in_profit(self):
        base, _ = buildScript(_pair(), atr=10.0)
        short_pair = PoiPair(
            id='p3', side='SHORT', reaction=_zone(115.0, 120.0, 'R', 'H'),
            entryLiquidity=_pool('pool3', 122.0, 124.0, 'R'),
            targetPois=(_zone(90.0, 92.0, 'S', 'L'),),
            parentReaction=_zone(115.0, 120.0, 'R', 'H'), tier='PRIMARY')
        short_script, _ = buildScript(short_pair, atr=10.0)
        quality = QualityResult(quality=0.9, raw=11.7, total=13.0, parts={},
                                evidenceOk=True, rr=2.0)
        tracked = TrackedScript(script=short_script, inside=True, quality=quality)
        action = planActions(
            self._holding(base), (tracked,),
            PositionContext(style='medium', price=118.0, riskState='NORMAL'))
        self.assertIn('REVERSE', [item.kind for item in action])

    def test_opposite_below_min_rr_does_not_reduce(self):
        base, _ = buildScript(_pair(), atr=10.0)
        short_pair = PoiPair(
            id='p3-lowrr', side='SHORT', reaction=_zone(115.0, 120.0, 'R', 'H'),
            entryLiquidity=_pool('pool3', 122.0, 124.0, 'R'),
            targetPois=(_zone(90.0, 92.0, 'S', 'L'),),
            parentReaction=_zone(115.0, 120.0, 'R', 'H'), tier='PRIMARY')
        short_script, _ = buildScript(short_pair, atr=10.0)
        quality = QualityResult(quality=0.6, raw=7.8, total=13.0, parts={},
                                evidenceOk=True, rr=1.2)
        tracked = TrackedScript(script=short_script, inside=True, quality=quality)
        actions = planActions(
            self._holding(base), (tracked,),
            PositionContext(style='medium', price=118.0, riskState='NORMAL'))
        self.assertFalse(actions)

    def test_poc_zone_guard(self):
        vp = VpContext(active=True, poc=100.0, vah=110.0, val=93.0,
                       balanceLow=90.0, balanceHigh=110.0, atr4h=4.0)
        self.assertTrue(zoneNearPoc(99.0, 101.0, vp, atr4h=4.0))
        self.assertFalse(zoneNearPoc(105.0, 106.0, vp, atr4h=4.0))

    def test_holding_partial_take_profit_advances_target(self):
        base, _ = buildScript(_pair(), atr=10.0)
        pos = self._holding(base)
        pos.targetPrice = 150.0
        inst = object.__new__(mantisCTA)
        inst._close = Mock()
        inst._moveStop = Mock(return_value=True)
        with patch('server.strategy.mantis.mantisCTA.ctaOrder'):
            inst._takePartialTarget(pos, 150.0)
        inst._close.assert_called_once_with(pos, 0.5, 150.0)
        self.assertTrue(pos.tp1Done)
        self.assertEqual(pos.targetPrice, 152.0)

    def test_holding_stress_reduces_once(self):
        base, _ = buildScript(_pair(), atr=10.0)
        pos = self._holding(base)
        inst = object.__new__(mantisCTA)
        inst.style = 'medium'
        inst.snap = SimpleNamespace(
            close1h=0.0, close1hAt=0.0,
            risk=SimpleNamespace(riskState='STRESS'))
        inst._close = Mock()
        inst._finishHolding = Mock()
        with patch('server.strategy.mantis.mantisCTA.ctaOrder'):
            reduced = inst._reduceOnStress(pos, 100.0)
            again = inst._reduceOnStress(pos, 100.0)
        self.assertTrue(reduced)
        self.assertFalse(again)
        inst._close.assert_called_once_with(pos, 0.5, 100.0)
        self.assertTrue(pos.stressReduced)

    def test_removed_unused_script_is_not_consumed(self):
        script, _ = buildScript(_pair(), atr=10.0)
        tracked = TrackedScript(script=script)
        inst = object.__new__(mantisCTA)
        inst._tracked = {script.id: tracked}
        inst._consumedIds = set()
        inst._syncScripts(SimpleNamespace(scripts=()))
        self.assertNotIn(script.id, inst._consumedIds)
        used = TrackedScript(script=script, used=True)
        inst._tracked = {script.id: used}
        inst._syncScripts(SimpleNamespace(scripts=()))
        self.assertIn(script.id, inst._consumedIds)

    def test_breakout_needs_1h_close_confirmation(self):
        script, _ = buildScript(_supportShortPair(), atr=10.0)
        quality = QualityResult(quality=0.9, raw=10.8, total=12.0, parts={},
                                evidenceOk=True, rr=2.0)
        inst = object.__new__(mantisCTA)
        inst.snap = SimpleNamespace(close1h=88.0)
        inst._tracked = {script.id: TrackedScript(script=script)}
        inst._consumedIds = set()
        inst._quality = Mock(return_value=quality)
        with patch('server.strategy.mantis.mantisCTA.ctaSignal'):
            inst._observeScripts(92.0, 1.0)
        self.assertTrue(inst._tracked[script.id].breakoutConfirmed)
        self.assertTrue(inst._tracked[script.id].inside)

        unconfirmed = object.__new__(mantisCTA)
        unconfirmed.snap = SimpleNamespace(close1h=91.0)
        unconfirmed._tracked = {script.id: TrackedScript(script=script)}
        unconfirmed._consumedIds = set()
        unconfirmed._quality = Mock(return_value=quality)
        with patch('server.strategy.mantis.mantisCTA.ctaSignal'):
            unconfirmed._observeScripts(92.0, 1.0)
        self.assertFalse(unconfirmed._tracked[script.id].breakoutConfirmed)
        self.assertFalse(unconfirmed._tracked[script.id].inside)

    def test_same_poi_ready_selects_one_direction(self):
        long_pair = _pair()
        long_script, _ = buildScript(long_pair, atr=10.0)
        short_pair = PoiPair(
            id='same-poi-short', side='SHORT', reaction=long_pair.reaction,
            entryLiquidity=long_pair.entryLiquidity,
            targetPois=(_zone(60.0, 65.0, 'S', 'L'),),
            parentReaction=long_pair.reaction, tier='PRIMARY')
        short_script, _ = buildScript(short_pair, atr=10.0)
        low = QualityResult(quality=0.5, raw=6.5, total=13.0, parts={},
                            evidenceOk=True, rr=2.0)
        high = QualityResult(quality=0.9, raw=11.7, total=13.0, parts={},
                             evidenceOk=True, rr=2.0)
        inst = object.__new__(mantisCTA)
        inst.holding = None
        inst.snap = SimpleNamespace()
        inst._tracked = {
            long_script.id: TrackedScript(script=long_script, inside=True, quality=low),
            short_script.id: TrackedScript(script=short_script, inside=True, quality=high),
        }
        inst._prepareOpen = Mock(return_value=object())
        inst._openScript = Mock()
        inst._tryEnter(92.0, 10.0)
        inst._openScript.assert_called_once()
        self.assertEqual(inst._openScript.call_args.args[0].id, short_script.id)

    def test_same_poi_without_matching_conditions_does_not_open(self):
        long_pair = _pair()
        long_script, _ = buildScript(long_pair, atr=10.0)
        quality = QualityResult(quality=0.4, raw=5.2, total=13.0, parts={},
                                evidenceOk=False, rr=2.0)
        inst = object.__new__(mantisCTA)
        inst.holding = None
        inst.snap = SimpleNamespace()
        inst._tracked = {
            long_script.id: TrackedScript(script=long_script, inside=True, quality=quality),
        }
        inst._prepareOpen = Mock(return_value='无真实成交流/流动性证据')
        inst._noteBlocked = Mock()
        inst._openScript = Mock()
        inst._tryEnter(92.0, 10.0)
        inst._openScript.assert_not_called()
        inst._noteBlocked.assert_called_once()


if __name__ == '__main__':
    unittest.main()
