import unittest
from scripts.tools.audit_tdx_price_basis import classify


class PriceBasisTests(unittest.TestCase):
    def test_cash_match_is_only_a_candidate(self):
        event=dict(event_date='2026-06-12',value1=3.6,value2=0,value3=0,value4=0)
        self.assertEqual(classify('2026-06-10',.36,[event])['kind'],'cash_adjustment_candidate')
        self.assertEqual(classify('2026-06-12',.36,[event])['kind'],'unexplained')
        self.assertEqual(classify('2026-04-01',.36,[event])['kind'],'unexplained')
        self.assertEqual(classify('2026-06-10',-.36,[event])['kind'],'unexplained')
        for field in ('value2','value3','value4'):
            self.assertEqual(classify('2026-06-10',.36,[dict(event,**{field:1})])['kind'],'unexplained')

    def test_no_arbitrary_future_event_matching(self):
        events=[dict(event_date='2026-06-11',value1=1,value2=0,value3=0,value4=0),
                dict(event_date='2026-06-12',value1=3.6,value2=0,value3=0,value4=0)]
        self.assertEqual(classify('2026-06-10',.36,events)['kind'],'unexplained')
