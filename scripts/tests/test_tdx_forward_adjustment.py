"""Economic boundary checks for forward-adjustment; no production data required."""
import unittest
from decimal import Decimal as D

from scripts.etl.tdx_sync.adjust_prices import (
    CorporateAction as Event, DailyBar as Bar, UnsupportedCorporateAction,
    forward_adjust, rounded_price,
)


def bar(date, price, volume=1234):
    p = D(str(price))
    return Bar(date, p, p, p, p, volume, p * volume)


class ForwardAdjustmentTests(unittest.TestCase):
    def test_cash_modes_differ_away_from_reference_close(self):
        bars = [bar(20260101, 10), bar(20260102, 20), bar(20260105, 19)]
        events = [Event(20260105, cash_per10=D(10))]
        ratio = forward_adjust(bars, events, mode="ratio")
        affine = forward_adjust(bars, events, mode="affine")
        self.assertEqual(ratio.bars[0].close, D("9.50"))
        self.assertEqual(affine.bars[0].close, D("9.00"))
        for result in (ratio, affine):
            self.assertEqual(result.bars[1].close, D(19))
            self.assertEqual(result.bars[-1].close, D(19))

    def test_bonus_divides_share_count_and_not_just_cash(self):
        bars = [bar(20260102, 20), bar(20260105, 10)]
        event = Event(20260105, bonus_per10=D(10))
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, [event], mode=mode)
            self.assertEqual(result.bars[0].close, D(10))
            self.assertEqual(result.steps[0].ratio, D("0.5"))

    def test_rights_subscription_injects_cash_and_increases_shares(self):
        bars = [bar(20260102, 20), bar(20260105, 17)]
        event = Event(20260105, rights_price=D(5), rights_per10=D(3))
        result = forward_adjust(bars, [event], mode="ratio")
        expected = (D(20) + D("1.5")) / D("1.3")
        self.assertAlmostEqual(result.steps[0].reference_after, expected, places=25)
        self.assertEqual(result.bars[0].close, D("16.54"))

    def test_two_events_in_suspension_gap_chain_reference(self):
        bars = [bar(20260102, 20), bar(20260109, 18)]
        events = [Event(20260105, cash_per10=D(10)), Event(20260107, cash_per10=D(10))]
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, events, mode=mode)
            self.assertEqual(result.bars[0].close, D("18.00"))
            self.assertEqual(result.steps[1].reference_before, D(19))

    def test_event_on_ex_day_changes_only_earlier_bars(self):
        bars = [bar(20260102, 20), bar(20260105, 19)]
        result = forward_adjust(bars, [Event(20260105, cash_per10=D(10))], mode="ratio")
        self.assertEqual(result.bars[-1].multiplier, D(1))
        self.assertEqual(result.bars[-1].offset, D(0))

    def test_future_events_and_later_bars_do_not_leak_into_historical_as_of(self):
        bars = [bar(20260102, 20), bar(20260105, 19), bar(20260109, 18)]
        events = [Event(20260105, cash_per10=D(10)), Event(20260109, cash_per10=D(10))]
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, events, mode=mode, as_of=20260105)
            self.assertEqual(len(result.bars), 2)
            self.assertEqual(result.bars[0].close, D(19))
            self.assertEqual(result.ignored_future_events, 1)

    def test_cash_then_bonus_composition_uses_correct_order(self):
        bars = [bar(20260102, 20), bar(20260105, 19), bar(20260109, D("9.5"))]
        events = [Event(20260105, cash_per10=D(10)), Event(20260109, bonus_per10=D(10))]
        result = forward_adjust(bars, events, mode="affine")
        self.assertEqual(result.bars[0].close, D("9.50"))
        self.assertEqual(result.bars[0].multiplier, D("0.5"))
        self.assertEqual(result.bars[0].offset, D("-0.5"))

    def test_conflicting_events_and_unvalidated_shrink_fail_explicitly(self):
        bars = [bar(20260102, 20), bar(20260105, 19)]
        with self.assertRaises(ValueError):
            forward_adjust(bars, [Event(20260105, cash_per10=D(10)),
                                 Event(20260105, cash_per10=D(20))], mode="ratio")
        with self.assertRaises(UnsupportedCorporateAction):
            forward_adjust(bars, [Event(20260105, category=11)], mode="affine")
        for bad in (Event(20260105, bonus_per10=D("0.5"), cash_per10=D(1), category=11),
                    Event(20260105, bonus_per10=D("0.5"), rights_price=D(3), category=11),
                    Event(20260105, bonus_per10=D("0.5"), rights_per10=D(1), category=11)):
            with self.assertRaises(UnsupportedCorporateAction):
                forward_adjust(bars, [bad], mode="ratio")

    def test_category15_is_not_silently_ignored_for_prices(self):
        bars=[bar(20260102,20),bar(20260105,19)]
        with self.assertRaises(UnsupportedCorporateAction):
            forward_adjust(bars,[Event(20260105,category=15)],mode='affine')
        result=forward_adjust(bars,[Event(20260106,category=15)],mode='affine')
        self.assertEqual(result.ignored_future_events,1)

    def test_category15_without_positive_validated_ratio_raises(self):
        bars = [bar(20260102, 20), bar(20260105, 19)]
        for bad in (Event(20260105, category=15, price_ratio=D(0)),
                    Event(20260105, category=15, price_ratio=D("-0.5"))):
            with self.assertRaises(UnsupportedCorporateAction):
                forward_adjust(bars, [bad], mode='affine')
            with self.assertRaises(UnsupportedCorporateAction):
                forward_adjust(bars, [bad], mode='ratio')

    def test_category15_verified_noop_leaves_prices_untouched(self):
        # 600157.SH 2020-12-29 / 002608.SZ 2016-12-28 style: ratio verified as 1.
        bars = [bar(20260102, 20), bar(20260105, 19), bar(20260109, 18)]
        event = Event(20260105, bonus_per10=D(10), category=15, price_ratio=D(1))
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, [event], mode=mode)
            self.assertEqual(result.steps, ())
            for adj in result.bars:
                self.assertEqual(adj.multiplier, D(1))
                self.assertEqual(adj.offset, D(0))
                self.assertEqual(adj.close, rounded_price(adj.raw.close))

    def test_category15_partial_ex_rights_scales_history_pure_multiplicatively(self):
        # 000430.SZ 2025-12-29: exchange reference 6.87 vs prior close 7.90.
        r = D("6.87") / D("7.90")
        bars = [bar(20251226, 7.9), bar(20251229, 6.87)]
        event = Event(20251229, bonus_per10=D("2.2"), category=15, price_ratio=r)
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, [event], mode=mode)
            step = result.steps[0]
            self.assertEqual(step.ratio, r)
            self.assertAlmostEqual(step.shares_multiplier * r, D(1), places=20)
            self.assertEqual(step.cash_outflow, D(0))
            self.assertEqual(result.bars[0].close, D("6.87"))
            self.assertEqual(result.bars[-1].close, D("6.87"))

    def test_category15_then_cash_dividend_composes_in_both_modes(self):
        r = D("6.87") / D("7.90")
        bars = [bar(20251226, 7.9), bar(20251229, 6.87), bar(20260109, D("6.37"))]
        events = [Event(20251229, category=15, price_ratio=r),
                  Event(20260109, cash_per10=D(10))]
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, events, mode=mode)
            self.assertEqual([s.date for s in result.steps], [20251229, 20260109])
            self.assertEqual(result.bars[0].close, D("5.87"))
            self.assertEqual(result.bars[1].close, D("5.87"))
            self.assertEqual(result.bars[-1].close, D("6.37"))

    def test_category12_non_tradable_shrink_is_strict_price_noop(self):
        bars = [bar(20260102, 20), bar(20260105, 19), bar(20260109, 18)]
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, [Event(20260105, category=12)], mode=mode)
            self.assertEqual(result.steps, ())
            for adj in result.bars:
                self.assertEqual(adj.multiplier, D(1))
                self.assertEqual(adj.offset, D(0))
                self.assertEqual(adj.close, rounded_price(adj.raw.close))

    def test_category12_before_cash_dividend_only_the_dividend_adjusts(self):
        bars = [bar(20260102, 20), bar(20260105, 19), bar(20260109, 18)]
        events = [Event(20260105, category=12), Event(20260109, cash_per10=D(10))]
        ratio = forward_adjust(bars, events, mode="ratio")
        affine = forward_adjust(bars, events, mode="affine")
        self.assertEqual(len(ratio.steps), 1)
        self.assertEqual(ratio.steps[0].date, 20260109)
        self.assertEqual(affine.steps[0].reference_before, D(19))
        for result in (ratio, affine):
            self.assertEqual(result.bars[1].close, D("18.00"))
            self.assertEqual(result.bars[-1].close, D("18.00"))
        self.assertEqual(ratio.bars[0].close, D("18.95"))
        self.assertEqual(affine.bars[0].close, D("19.00"))

    def test_category11_validated_shrink_scales_history_exactly(self):
        # 600381.SH 2014-06-27: value3=0.12418539822101593, 2.08/m = 16.749 -> 16.75
        m = D("0.12418539822101593")
        bars = [bar(20140626, 2.08), bar(20140627, 2.08)]
        event = Event(20140627, bonus_per10=m, category=11)
        for mode in ("ratio", "affine"):
            result = forward_adjust(bars, [event], mode=mode)
            self.assertEqual(result.steps[0].shares_multiplier, m)
            self.assertEqual(result.steps[0].cash_outflow, D(0))
            self.assertEqual(result.bars[0].close, D("16.75"))
            self.assertEqual(result.bars[-1].close, D("2.08"))

    def test_category11_then_cash_dividend_composes_in_both_modes(self):
        bars = [bar(20140626, 4), bar(20140627, 4), bar(20140630, D("3.8"))]
        events = [Event(20140627, bonus_per10=D("0.5"), category=11),
                  Event(20140630, cash_per10=D(2))]
        ratio = forward_adjust(bars, events, mode="ratio")
        affine = forward_adjust(bars, events, mode="affine")
        self.assertEqual([s.date for s in ratio.steps], [20140627, 20140630])
        for result in (ratio, affine):
            self.assertEqual(result.bars[1].close, D("3.80"))
            self.assertEqual(result.bars[-1].close, D("3.80"))
        self.assertEqual(ratio.bars[0].close, D("7.60"))
        self.assertEqual(affine.bars[0].close, D("7.80"))

    def test_same_day_category1_and_category11_chain_in_category_order(self):
        bars = [bar(20260102, 20), bar(20260105, D("9.7"))]
        events = [Event(20260105, cash_per10=D(3), category=1),
                  Event(20260105, bonus_per10=D("0.5"), category=11)]
        result = forward_adjust(bars, events, mode="ratio")
        self.assertEqual(len(result.steps), 2)
        self.assertEqual(result.steps[0].cash_outflow, D("0.3"))
        self.assertEqual(result.steps[1].shares_multiplier, D("0.5"))
        self.assertEqual(result.bars[0].close, D("39.40"))
        self.assertEqual(result.bars[-1].close, D("9.70"))

    def test_preserve_raw_volume_amount_and_allow_negative_affine_history(self):
        bars = [bar(20260101, 1), bar(20260102, 20), bar(20260105, 18)]
        result = forward_adjust(bars, [Event(20260105, cash_per10=D(20))], mode="affine")
        self.assertEqual(result.bars[0].close, D("-1.00"))
        self.assertIs(result.bars[0].raw, bars[0])
        self.assertEqual(bars[0].volume, 1234)
        self.assertEqual(bars[0].close, D(1))

    def test_decimal_half_up_and_validation(self):
        self.assertEqual(rounded_price(D("1.005")), D("1.01"))
        self.assertEqual(rounded_price(D("-1.005")), D("-1.01"))
        with self.assertRaises(ValueError):
            forward_adjust([bar(20260105, 10), bar(20260102, 20)], [], mode="ratio")
        with self.assertRaises(ValueError):
            forward_adjust([bar(20260102, 10)], [], mode="unknown")


if __name__ == "__main__":
    unittest.main()
