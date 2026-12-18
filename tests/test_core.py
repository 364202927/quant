import unittest
import json

import pandas as pd

from server.indicators.other.orderbookEvidence import orderbookEvidence
from server.indicators.trend.fvg import fvg
from server.indicators.trend.marketStructure import StructureEvent, marketStructure
from server.indicators.trend.orderBlock import orderBlock
from server.indicators.trend.poi import poi
from server.strategy.base.riskPolicy import RiskSignals, classifyRisk, stressReduce, trendFactor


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
            'ob_bids': [json.dumps(prev), json.dumps(curr)],
            'ob_asks': ['{"101": 1000}', '{"101": 1000}'],
        })
        out = orderbookEvidence().features(frame, atr=1.0, snapshotAt=10.0)
        self.assertTrue(out.valid)
        self.assertGreater(out.depthDrop, 0.0)
        self.assertGreater(out.wallPull, 0.0)


if __name__ == '__main__':
    unittest.main()
