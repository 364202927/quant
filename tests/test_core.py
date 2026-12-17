import unittest
import asyncio
import json
import time
from unittest.mock import patch

import pandas as pd

from server.indicators.oscillators.atr import atr
from server.indicators.other.orderbookEvidence import orderbookEvidence
from server.indicators.other.orderbookEvidence import DepthFeatures
from server.indicators.trend.fvg import fvg
from server.indicators.trend.liquidityPool import LiquidityPool
from server.indicators.trend.marketStructure import StructureEvent, marketStructure
from server.indicators.trend.orderBlock import orderBlock
from server.indicators.trend.poi import poi
from server.indicators.volume.openInterest import openInterest
from server.strategy.base.riskPolicy import RiskSignals, classifyRisk, stressReduce, trendFactor
from server.strategy.mantis.planState import PlanLimits, PlanState
from server.strategy.mantis.planState import BreakState
from server.strategy.mantis.confirmation import confirm
from server.strategy.mantis.scriptBuilder import buildPlan
from server.strategy.monitor.poiAssembler import (buildReactionPairs, buildSecondary,
                                                    nearestReactions, reactionLists,
                                                    validateReactions)
from server.strategy.monitor.poiModels import PoiPair
from server.strategy.monitor.poiSentinel import poiSentinel
from server.strategy.monitor.structureBuilder import StructureData
from server.utils import pdData
from server.indicators.trend.poi import PoiZone
from server.indicators.trend.orderBlock import OrderBlock


def _frame(closes):
    n = len(closes)
    return pd.DataFrame({
        'candle_begin_time': pd.date_range('2025-01-01', periods=n, freq='h'),
        'open': closes, 'high': [c + 1 for c in closes], 'low': [c - 1 for c in closes],
        'close': closes, 'atr': [1.0] * n,
        'swing_high': [None] * n, 'swing_low': [None] * n,
    })


class TestIndicators(unittest.TestCase):
    def test_structure_bos_choch_without_future(self):
        frame = _frame([5, 6, 7, 8, 9, 10, 11, 12])
        frame.loc[3, 'swing_high'] = 10.0
        frame.loc[6, 'swing_low'] = 8.0
        scan = marketStructure().scan(frame, '1D')
        self.assertEqual(scan.trend, 1)
        self.assertEqual(scan.events[0].kind, 'BOS')
        self.assertEqual(scan.events[0].side, 1)

    def test_reaction_body_does_not_use_wick_extreme(self):
        frame = _frame([10, 11, 12, 13, 14, 15, 16, 17])
        frame.loc[0, 'open'], frame.loc[0, 'close'] = 10.0, 12.0
        frame.loc[3, 'swing_high'] = 15.0
        body = poi().levels(frame, '1h', mode='body')
        wick = poi().levels(frame, '1h', mode='wick')
        self.assertTrue(body and wick)
        self.assertAlmostEqual(body[0].mid, 12.0, places=3)
        self.assertAlmostEqual(wick[0].mid, 15.0, places=3)

    def test_orderblock_state(self):
        frame = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01', periods=7, freq='h'),
            'open': [10, 10, 10, 10, 12, 11, 11],
            'high': [10, 10, 10, 10, 13, 12, 12],
            'low': [10, 10, 10, 8.2, 11, 9, 8],
            'close': [10, 10, 10, 8.5, 12, 10, 8.1],
            'atr': [1.0] * 7,
        })
        event = StructureEvent('BOS', 1, 12, 10, 4, 1, '4h', 0)
        block = orderBlock().levels(frame, (event,), '4h')[0]
        self.assertEqual(block.state, 'broken')

    def test_fvg(self):
        frame = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01', periods=4, freq='h'),
            'high': [10, 10, 13, 13], 'low': [8, 9, 12, 11], 'close': [9, 9, 12, 11.5],
        })
        out = fvg().levels(frame, '1h')
        self.assertTrue(out)
        self.assertGreater(out[0].high, out[0].low)


class TestRiskAndOrderbook(unittest.TestCase):
    def test_risk_policy_style_factor(self):
        self.assertEqual(trendFactor('aggressive', 'up', 'LONG'), 1.0)
        self.assertAlmostEqual(trendFactor('aggressive', 'up', 'SHORT'), 2 / 3)
        self.assertAlmostEqual(trendFactor('medium', 'range', 'LONG'), 0.5)
        self.assertAlmostEqual(trendFactor('conservative', 'down', 'LONG'), 0.1)
        self.assertAlmostEqual(stressReduce('conservative'), 0.9)
        self.assertEqual(classifyRisk(RiskSignals(dataOk=False)), 'DATA_BLIND')
        self.assertEqual(classifyRisk(RiskSignals(oiCascade=True, moveAtr=2.1)), 'STRESS')
        self.assertEqual(classifyRisk(RiskSignals(fundingPct=0.97)), 'FRAGILE')

    def test_orderbook_evidence(self):
        prev = {'100': 1000, '99': 200}
        curr = {'100': 100}
        frame = pd.DataFrame({
            'candle_begin_time': pd.date_range('2025-01-01', periods=2, freq='min'),
            'ob_bids': [__import__('json').dumps(prev), __import__('json').dumps(curr)],
            'ob_asks': ['{"101": 1000}', '{"101": 1000}'],
        })
        out = orderbookEvidence().features(frame, atr=1.0, snapshotAt=10.0)
        self.assertTrue(out.valid)
        self.assertGreater(out.depthDrop, 0.0)
        self.assertGreater(out.wallPull, 0.0)


class TestPlanState(unittest.TestCase):
    def _pair(self):
        zone = PoiZone(low=100, high=105, mid=102.5, weight=1, side='S', kind='L', tf='1D',
                       state='fresh', touches=2, sources=(), atr=2, startAt=1)
        entry = LiquidityPool('pool', 97, 99, 98, 'S', '1D', 'wick_low', False, 'fresh', 1)
        target = PoiZone(low=110, high=112, mid=111, weight=1, side='R', kind='H', tf='1D',
                         state='fresh', touches=2, sources=(), atr=2, startAt=1)
        return PoiPair('p', 'LONG', zone, entry, (target,), (), 'CANDIDATE', 's', 1)

    def test_long_reclaim_gate_trigger_and_enter(self):
        plan = PlanState(self._pair(), 96.0, 110.0)
        plan.arm(1.0)
        plan.markSweep(10.0, 96.5)
        plan.on1hClose(20.0, 101.0, barStart=11.0)
        self.assertEqual(plan.warning, 0)
        plan.on1hClose(30.0, 104.0, barStart=21.0)
        self.assertTrue(plan.reclaimed)
        plan.on4hClose(40.0, gate=True, reverse=False, barStart=21.0)
        self.assertTrue(plan.gateConfirmed)
        plan.markTrigger(50.0, barStart=40.0)
        plan.markEvidence(60.0, age=30.0, positive=True)
        self.assertEqual(plan.canEnter(61.0, 30.0, True, True, True, 1.0), '')
        plan.markEntered(61.0)
        self.assertEqual(plan.state, 'ENTERED')

    def test_warning_second_close_invalidates(self):
        plan = PlanState(self._pair(), 96.0, 110.0)
        plan.arm(1.0)
        plan.markSweep(10.0, 96.5)
        plan.on1hClose(20.0, 99.0, barStart=11.0)
        self.assertEqual(plan.warning, 1)
        plan.on1hClose(30.0, 99.0, barStart=21.0)
        self.assertEqual(plan.state, 'INVALIDATED')

    def test_gate_before_sweep_is_ignored(self):
        plan = PlanState(self._pair(), 96.0, 110.0)
        plan.arm(1.0)
        plan.markGate(5.0, barStart=0.0)
        self.assertFalse(plan.gateConfirmed)

    def test_reclaim_ttl(self):
        plan = PlanState(self._pair(), 96.0, 110.0, PlanLimits(reclaim1h=1))
        plan.arm(1.0)
        plan.markSweep(10.0, 96.5)
        plan.on1hClose(20.0, 101.0, barStart=11.0)
        self.assertEqual(plan.state, 'INVALIDATED')

    def test_holding_warning_invalidates(self):
        plan = PlanState(self._pair(), 96.0, 110.0)
        plan.arm(1.0)
        plan.markSweep(10.0, 96.5)
        plan.on1hClose(20.0, 104.0, barStart=11.0)
        plan.on4hClose(30.0, True, False, barStart=11.0)
        plan.markTrigger(40.0, barStart=31.0)
        plan.markEvidence(50.0, 10.0, True)
        plan.markEntered(51.0)
        plan.onHolding1hClose(60.0, 96.0)
        self.assertEqual(plan.warning, 1)
        self.assertEqual(plan.state, 'WARNING')
        plan.onHolding1hClose(70.0, 96.0)
        self.assertEqual(plan.state, 'INVALIDATED')

    def test_break_state_waits_for_retest(self):
        plan = PlanState(self._pair(), 96.0, 110.0)
        plan.arm(1.0)
        plan.markSweep(10.0, 96.5)
        plan.on1hClose(20.0, 99.0, barStart=11.0)
        plan.on1hClose(30.0, 99.0, barStart=21.0)
        self.assertEqual(plan.state, 'INVALIDATED')
        br = plan.toBreak(99.5, 90.0)
        br.on1hClose(40.0, 98.0, beyondLiquidity=True, bos=True, evidence=True)
        br.on1hClose(50.0, 97.0, beyondLiquidity=True, bos=True, evidence=True)
        self.assertTrue(br.confirmed)
        self.assertEqual(br.state, 'BREAK_PENDING')
        br.markRetest(60.0, True)
        self.assertEqual(br.state, 'BREAK_READY')
        self.assertEqual(br.canEnter(61.0, 10.0, 1.0), '')

    def test_script_builder_requires_ob_and_target(self):
        zone = PoiZone(low=100, high=105, mid=102.5, weight=1, side='S', kind='L', tf='1D',
                       state='fresh', touches=2, sources=(), atr=2, startAt=1)
        entry = LiquidityPool('pool', 97, 99, 98, 'S', '1D', 'wick_low', False, 'fresh', 1)
        target = PoiZone(low=110, high=112, mid=111, weight=1, side='R', kind='H', tf='1D',
                         state='fresh', touches=2, sources=(), atr=2, startAt=1)
        ob = OrderBlock('ob', 1, 101, 103, 1, 2, '4h', 'mitigated')
        pair = PoiPair('p', 'LONG', zone, entry, (target,), (ob,), 'CANDIDATE', 's', 1)
        plan, reason = buildPlan(pair, 2.0)
        self.assertEqual(reason, '')
        self.assertLess(plan.stopPrice, entry.low)
        self.assertEqual(plan.targetPrice, 110)

    def test_nearest_reactions_ignores_broken(self):
        fresh = PoiZone(low=100, high=105, mid=102.5, weight=3, side='S', kind='L', tf='1D',
                        state='fresh', touches=2, sources=(), atr=2, startAt=1)
        broken = PoiZone(low=99, high=101, mid=100, weight=1, side='S', kind='L', tf='1D',
                         state='broken', touches=1, sources=(), atr=2, startAt=2)
        picked = nearestReactions((broken, fresh), price=103)
        self.assertEqual(picked, (fresh,))

    def test_poi_log_is_one_line(self):
        zone = PoiZone(low=100, high=105, mid=102.5, weight=3, side='S', kind='L', tf='1D',
                       state='fresh', touches=2, sources=(), atr=2, startAt=1)
        sentinel = poiSentinel()
        sentinel._rev = 7
        with patch('server.strategy.monitor.poiSentinel.ctaSignal') as signal:
            sentinel._log(103.0, (zone,))
        self.assertEqual(signal.call_count, 1)
        message = signal.call_args.args[0]
        self.assertNotIn('\n', message)
        self.assertIn('支撑[1D]', message)
        self.assertIn('阻力 -', message)


class TestPoiValidation(unittest.TestCase):
    def _zone(self, low, high, side, state, tf='1D', startAt=1,
              tier='PRIMARY', parentId=''):
        return PoiZone(low=low, high=high, mid=(low + high) / 2, weight=3, side=side,
                       kind='L' if side == 'S' else 'H', tf=tf, state=state, touches=2,
                       sources=(), atr=10, startAt=startAt, tier=tier, parentId=parentId)

    def test_fresh_4h_narrows_1d_reaction(self):
        zone = self._zone(100, 120, 'S', 'fresh')
        confirm = self._zone(105, 112, 'S', 'fresh', tf='4h', startAt=3)
        narrowed = validateReactions((zone,), (confirm,))
        self.assertEqual(len(narrowed), 1)
        self.assertAlmostEqual(narrowed[0].low, 105)
        self.assertAlmostEqual(narrowed[0].high, 112)
        self.assertAlmostEqual(narrowed[0].mid, 108.5)
        self.assertEqual(narrowed[0].startAt, 3)

    def test_broken_4h_does_not_validate_reaction(self):
        zone = self._zone(100, 120, 'R', 'fresh')
        broken = self._zone(105, 112, 'R', 'broken', tf='4h')
        self.assertEqual(validateReactions((zone,), (broken,)), ())

    def test_broken_short_zone_is_skipped_for_next_upper(self):
        oldShort = self._zone(43000, 45000, 'R', 'fresh')
        nextUpper = self._zone(49000, 51000, 'R', 'fresh')
        oldConfirm = self._zone(44000, 44500, 'R', 'broken', tf='4h')
        nextConfirm = self._zone(50000, 50500, 'R', 'fresh', tf='4h')
        validated = validateReactions((oldShort, nextUpper), (oldConfirm, nextConfirm))
        picked = nearestReactions(validated, 43700)
        self.assertEqual(picked[0].low, 50000)
        self.assertEqual(picked[0].high, 50500)

    def test_price_in_support_builds_single_long_pair_with_opposite_target(self):
        support = self._zone(100, 110, 'S', 'fresh')
        resistance = self._zone(115, 120, 'R', 'fresh')
        entry = LiquidityPool('entry', 96, 98, 97, 'S', '1D', 'wick_low', False, 'fresh', 1)
        pairs, active, warnings = buildReactionPairs(
            (support, resistance), (), (entry,), (), (), 105, 10, 0)
        self.assertEqual(warnings, ())
        self.assertEqual(active, (support,))
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].side, 'LONG')
        self.assertEqual(pairs[0].targetPois, (resistance,))

    def test_price_in_resistance_builds_single_short_pair(self):
        support = self._zone(100, 110, 'S', 'fresh')
        resistance = self._zone(115, 120, 'R', 'fresh')
        entry = LiquidityPool('entry', 121, 123, 122, 'R', '1D', 'wick_high', False, 'fresh', 1)
        pairs, active, warnings = buildReactionPairs(
            (support, resistance), (), (entry,), (), (), 117, 10, 0)
        self.assertEqual(warnings, ())
        self.assertEqual(active, (resistance,))
        self.assertEqual(pairs[0].side, 'SHORT')
        self.assertEqual(pairs[0].targetPois, (support,))

    def test_price_outside_every_poi_warns_without_pair(self):
        support = self._zone(100, 110, 'S', 'fresh')
        resistance = self._zone(115, 120, 'R', 'fresh')
        pairs, active, warnings = buildReactionPairs(
            (support, resistance), (), (), (), (), 112.5, 10, 0)
        self.assertEqual(pairs, ())
        self.assertEqual(active, ())
        self.assertEqual(warnings, ('NO_POI_CONTAINS_PRICE',))

    def test_no_1d_parent_warns(self):
        pairs, active, warnings = buildReactionPairs((), (), (), (), (), 105, 10, 0)
        self.assertEqual(pairs, ())
        self.assertEqual(active, ())
        self.assertEqual(warnings, ('NO_1D_POI',))

    def test_no_opposite_poi_warns_without_pair(self):
        support = self._zone(100, 110, 'S', 'fresh')
        entry = LiquidityPool('entry', 96, 98, 97, 'S', '1D', 'wick_low', False, 'fresh', 1)
        pairs, active, warnings = buildReactionPairs(
            (support,), (), (entry,), (), (), 105, 10, 0)
        self.assertEqual(pairs, ())
        self.assertEqual(active, ())
        self.assertEqual(warnings, ('NO_OPPOSITE_POI',))

    def test_reaction_lists_sort_by_distance_ignoring_tier(self):
        parent = self._zone(100, 110, 'S', 'fresh')
        secondary = self._zone(108, 110, 'S', 'fresh', tf='4h',
                               tier='SECONDARY', parentId=parent.key)
        resistance = self._zone(115, 120, 'R', 'fresh')
        supports, resistances = reactionLists((parent, secondary, resistance), 110.5)
        self.assertEqual(supports, (secondary, parent))
        self.assertEqual(resistances, (resistance,))

    def test_secondary_build_is_consumed_then_4h_restores(self):
        parent = self._zone(100, 110, 'S', 'fresh')
        parent = PoiZone(**{**parent.__dict__, 'lastAt': 1, 'sourceAts': (1,)})
        candidate = self._zone(106, 109, 'S', 'fresh', tf='4h')
        candidate = PoiZone(**{**candidate.__dict__, 'startAt': 2, 'lastAt': 2})
        zone = buildSecondary(parent, (candidate,), 107.5, 20, (), close1h=107, close4h=107)
        self.assertIsNotNone(zone)
        self.assertEqual(zone.tier, 'SECONDARY')
        self.assertEqual(zone.parentId, parent.key)
        self.assertEqual(zone.side, parent.side)
        consumed = buildSecondary(parent, (candidate,), 107.5, 20, (), close1h=105, close4h=90)
        self.assertEqual(consumed.state, 'consumed')
        restored = buildSecondary(parent, (candidate,), 107.5, 20, (), close1h=105, close4h=108,
                                  consumed={consumed.key}, reeval=True)
        self.assertEqual(restored.state, 'fresh')

    def test_secondary_pair_uses_local_liquidity(self):
        parent = self._zone(100, 110, 'S', 'fresh')
        parent = PoiZone(**{**parent.__dict__, 'lastAt': 1, 'sourceAts': (1,)})
        candidate = self._zone(106, 109, 'S', 'fresh', tf='4h')
        candidate = PoiZone(**{**candidate.__dict__, 'startAt': 2, 'lastAt': 2})
        secondary = buildSecondary(parent, (candidate,), 107.5, 20, (), close1h=107, close4h=107)
        entry = LiquidityPool('entry', 104, 105, 104.5, 'S', '4h', 'wick_low', False, 'fresh', 1)
        resistance = self._zone(115, 120, 'R', 'fresh')
        pairs, active, warnings = buildReactionPairs(
            (parent, resistance), (secondary,), (), (entry,), (), 107.5, 10, 20)
        self.assertEqual(warnings, ())
        self.assertEqual(active, (secondary,))
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].tier, 'SECONDARY')
        self.assertEqual(pairs[0].parentReaction, parent)
        self.assertEqual(pairs[0].targetPois, (resistance,))

    def test_active_script_survives_before_next_1h_generation(self):
        parent = self._zone(100, 110, 'S', 'fresh')
        entry = LiquidityPool('entry', 96, 98, 97, 'S', '1D', 'wick_low', False, 'fresh', 1)
        pair = PoiPair('p', 'LONG', parent, entry, (), (), 'CANDIDATE', 's', 1,
                       parentReaction=parent)
        sentinel = poiSentinel()
        sentinel._structure = StructureData((parent,), (), (), (), (pair,), 'range', 1.0)
        new = StructureData((parent,), (), (), (), (), 'range', 1.0,
                            warnings=('NO_MATCHING_POI:S',))
        merged = sentinel._mergeActive(new)
        self.assertEqual(merged.pairs, (pair,))
        self.assertEqual(merged.activeReactions, (parent,))
        self.assertEqual(merged.warnings, ())

    def test_merge_active_keeps_one_global_pair(self):
        support = self._zone(100, 110, 'S', 'fresh')
        resistance = self._zone(115, 120, 'R', 'fresh')
        longEntry = LiquidityPool('long', 96, 98, 97, 'S', '1D', 'wick_low', False, 'fresh', 1)
        shortEntry = LiquidityPool('short', 121, 123, 122, 'R', '1D', 'wick_high', False, 'fresh', 1)
        oldPair = PoiPair('long', 'LONG', support, longEntry, (resistance,), (),
                          'CANDIDATE', 's', 1, parentReaction=support)
        newPair = PoiPair('short', 'SHORT', resistance, shortEntry, (support,), (),
                          'CANDIDATE', 's', 2, parentReaction=resistance)
        sentinel = poiSentinel()
        sentinel._structure = StructureData(
            (support, resistance), (), (), (), (oldPair,), 'range', 1.0)
        new = StructureData(
            (support, resistance), (), (), (), (newPair,), 'range', 1.0,
            activeReactions=(resistance,))
        merged = sentinel._mergeActive(new)
        self.assertEqual(merged.pairs, (oldPair,))
        self.assertEqual(merged.activeReactions, (support,))

    def test_generation_prints_new_script(self):
        support = self._zone(100, 110, 'S', 'fresh')
        resistance = self._zone(115, 120, 'R', 'fresh')
        entry = LiquidityPool('entry', 96, 98, 97, 'S', '1D', 'wick_low', False, 'fresh', 1)
        pair = PoiPair('long', 'LONG', support, entry, (resistance,), (), 'CANDIDATE', 's', 1)
        sentinel = poiSentinel()
        sentinel._structure = StructureData((), (), (), (), (), 'range', 1.0)
        structure = StructureData(
            (support, resistance), (), (), (), (pair,), 'range', 1.0,
            activeReactions=(support,))
        with patch('server.strategy.monitor.poiSentinel.ctaSignal') as signal:
            sentinel._applyGeneration(structure, 105)
        self.assertEqual(signal.call_count, 1)
        self.assertIn('1H剧本', signal.call_args.args[0])
        self.assertEqual(sentinel._generationState, 'GENERATED')

    def test_generation_warns_when_no_pair(self):
        sentinel = poiSentinel()
        sentinel._structure = StructureData((), (), (), (), (), 'range', 1.0)
        structure = StructureData((), (), (), (), (), 'range', 1.0,
                                  warnings=('NO_POI_CONTAINS_PRICE',))
        with patch('server.strategy.monitor.poiSentinel.warn') as warning:
            sentinel._applyGeneration(structure, 105)
        self.assertEqual(warning.call_count, 1)
        self.assertIn('NO_POI_CONTAINS_PRICE', warning.call_args.args[0])
        self.assertEqual(sentinel._generationState, 'WARN:NO_POI_CONTAINS_PRICE')


class TestEvidence(unittest.TestCase):
    def test_absorption_and_wall_pull(self):
        plan = PlanState(TestPlanState()._pair(), 96.0, 110.0)
        plan.arm(1.0)
        plan.markSweep(10.0, 96.5)
        plan.on1hClose(20.0, 104.0, barStart=11.0)
        plan.on4hClose(30.0, True, False, barStart=11.0)
        plan.markTrigger(40.0, barStart=31.0)
        row = pd.Series({'absorption': 1.0})
        depth = DepthFeatures(100.0, 101.0, 1.0, 1000, 900, 0.05, 1.0, (), 0.0, 0.0, 2)
        result = confirm(plan, depth, row, 110.0)
        self.assertTrue(result.positive)
        self.assertEqual(result.kind, 'ABSORPTION')
        pulled = DepthFeatures(100.0, 101.0, 1.0, 1000, 900, 0.0, 0.5, (), 0.8, 0.5, 2)
        self.assertFalse(confirm(plan, pulled, row, 110.0).positive)


class _FakeKLine:
    def __init__(self, frame):
        self.frame = frame

    async def getOrderFlow(self, *args, **kwargs):
        return pdData(data=self.frame.copy(), style='copy')


class _FakeOrderFlow:
    def __init__(self, frame):
        self.frame = frame

    async def getHeat(self, *args, **kwargs):
        return pdData(data=self.frame.copy(), style='copy')


class TestSentinelRisk(unittest.IsolatedAsyncioTestCase):
    async def test_risk_context_from_5m_and_1m_depth(self):
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        five = pd.DataFrame({
            'candle_begin_time': pd.date_range(end=now, periods=12, freq='5min'),
            'open': [100.0] * 12, 'high': [101.0] * 12, 'low': [99.0] * 12,
            'close': [100 + i * 0.1 for i in range(12)],
            'vol': [100.0] * 12, 'oi': [1000.0 + i for i in range(12)],
            'liq_long_vol': [0.0] * 12, 'liq_short_vol': [0.0] * 12,
        })
        heat = pd.DataFrame({
            'candle_begin_time': [now - pd.Timedelta(minutes=1)],
            'open': [100.0], 'high': [101.0], 'low': [99.0], 'close': [100.0],
            'vol': [100.0], 'ob_bids': [json.dumps({'99.9': 500.0})],
            'ob_asks': [json.dumps({'100.1': 500.0})],
        })
        sentinel = poiSentinel()
        sentinel.kLine = _FakeKLine(five)
        sentinel.orderFlow = _FakeOrderFlow(heat)
        sentinel.atr = atr()
        sentinel.oi = openInterest()
        sentinel.orderbook = orderbookEvidence()
        sentinel._atr = {'1h': 1.0}
        sentinel._funding = 0.5
        sentinel._fundingAt = time.time()
        sentinel._structure = StructureData((), (), (), (), (), 'up', 1.0)
        sentinel.perpSym = 'BTC/USDT:USDT'
        sentinel._latestPrice = lambda: 100.0
        await sentinel._refreshRisk()
        self.assertTrue(sentinel._risk.dataOk)
        self.assertEqual(sentinel._risk.trend1d, 'up')
        self.assertEqual(sentinel._risk.riskState, 'NORMAL')


if __name__ == '__main__':
    unittest.main()
