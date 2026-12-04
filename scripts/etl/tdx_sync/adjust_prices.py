"""Isolated forward-adjustment calculations for TDX ordinary-stock daily bars.

Both proportional (等比) and affine (等差) modes are explicit. This module has
no database, network, scheduler or trading-account side effects. Category 1
cash/bonus/rights events drive price adjustments. Category 11 (扩缩股) is
supported when the payload is a pure share-count change: value3=bonus_per10>0
with value1=value2=value4=0 (verified against 600381.SH 2014-06-27 where
2.08/0.12418539822101593 = 16.749 matches Tencent official qfq bars). Category
12 (非流通股缩股) only shrinks non-tradable major-holder shares; the tradable
float is untouched and exchanges do not ex-rights, so price adjustment is a
strict no-op (verified 8/8 against Tencent official qfq daily bars). Category
15 (破产重整资本公积转增) records only the transfer ratio in gbbq, so each
event needs a separately validated exchange ex-reference: a CorporateAction
carrying a verified price_ratio is applied as pure multiplicative scaling
(price_ratio=1 means the event had no ex-rights effect and stays a strict
no-op; see scripts/etl/tdx_sync/verify_category15.py and
config/tdx_category15_adjustments.json, verified against Tencent official qfq
bars). Unvalidated category-15 events and malformed category-11 payloads still
raise UnsupportedCorporateAction.
"""
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Literal


Mode = Literal["ratio", "affine"]
CENT = Decimal("0.01")
TEN = Decimal(10)


def dec(value) -> Decimal:
    value = value if isinstance(value, Decimal) else Decimal(str(value))
    if not value.is_finite():
        raise ValueError("Nonfinite adjustment input")
    return value


def valid_date(value: int) -> None:
    date.fromisoformat(str(value))


@dataclass(frozen=True)
class DailyBar:
    date: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int = 0
    amount: Decimal = Decimal(0)


@dataclass(frozen=True)
class CorporateAction:
    date: int
    cash_per10: Decimal = Decimal(0)
    rights_price: Decimal = Decimal(0)
    bonus_per10: Decimal = Decimal(0)
    rights_per10: Decimal = Decimal(0)
    category: int = 1
    price_ratio: Decimal | None = None


@dataclass(frozen=True)
class AdjustmentStep:
    date: int
    prior_trade_date: int
    reference_before: Decimal
    reference_after: Decimal
    ratio: Decimal
    shares_multiplier: Decimal
    cash_outflow: Decimal


@dataclass(frozen=True)
class AdjustedBar:
    raw: DailyBar
    multiplier: Decimal
    offset: Decimal
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True)
class AdjustmentResult:
    mode: Mode
    anchor_date: int
    bars: tuple[AdjustedBar, ...]
    steps: tuple[AdjustmentStep, ...]
    ignored_future_events: int
    ignored_prehistory_events: int


class UnsupportedCorporateAction(ValueError):
    pass


def rounded_price(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def forward_adjust(bars: list[DailyBar], events: list[CorporateAction], *,
                   mode: Mode, as_of: int | None = None) -> AdjustmentResult:
    """Normalize to the latest available bar on/before as_of, preserving raw bars.

    Per category-1 event, m=(10+bonus+rights)/10 and c=(cash-rights*price)/10.
    The ex-right reference is (P-c)/m. A validated category-11 shrink uses
    m=bonus_per10 (value3) with c=0, so the reference becomes P/m; payloads
    outside that shape raise UnsupportedCorporateAction. Category-12 events are
    skipped as strict price no-ops. A category-15 event with a separately
    validated price_ratio scales the reference by that ratio (P*ratio);
    ratio=1 is a verified no-ex-rights no-op and ratios without validation or
    with a nonpositive ratio raise UnsupportedCorporateAction.
    Ratio mode multiplies historical prices by this reference / previous
    reference; affine mode applies the full transform. Multiple events inside
    one suspension gap, or a category-1 plus a valid category-11 event sharing
    one ex-date, are chained before the next quote rather than repeatedly using
    the same unadjusted prior close.
    """
    if mode not in ("ratio", "affine"):
        raise ValueError(f"Unknown adjustment mode: {mode}")
    if not bars:
        raise ValueError("No raw bars")
    if as_of is not None:
        valid_date(as_of)
    dates = [b.date for b in bars]
    if dates != sorted(set(dates)):
        raise ValueError("Raw bars must have unique, ascending dates")
    chosen = [b for b in bars if as_of is None or b.date <= as_of]
    if not chosen:
        raise ValueError("No raw bars at/before as_of")
    for b in chosen:
        valid_date(b.date)
        o, h, l, c = (dec(v) for v in (b.open, b.high, b.low, b.close))
        if not (0 < l <= min(o, c) <= max(o, c) <= h):
            raise ValueError(f"Invalid raw OHLC on {b.date}")
        if b.volume < 0 or dec(b.amount) < 0:
            raise ValueError(f"Negative volume/amount on {b.date}")
    anchor = chosen[-1].date
    selected, future, prehistory = {}, 0, 0
    for event in events:
        valid_date(event.date)
        if event.category not in (1, 11, 12, 15):
            continue
        if event.category == 12:
            # Non-tradable share shrink: float and quotes are untouched, so the
            # exchange does not ex-rights and price adjustment is a strict no-op.
            continue
        if event.date > anchor:
            future += 1
            continue
        if event.date <= chosen[0].date:
            prehistory += 1
            continue
        if event.category == 15:
            if event.price_ratio is None or dec(event.price_ratio) <= 0:
                raise UnsupportedCorporateAction(
                    f"Category 15 on {event.date} requires separate validation")
            if dec(event.price_ratio) == Decimal(1):
                # Verified restructuring transfer without an exchange ex-rights
                # reference change: quotes are untouched, strict price no-op.
                continue
        if event.category == 11:
            cash, rights_price, bonus, rights = (dec(v) for v in (
                event.cash_per10, event.rights_price, event.bonus_per10, event.rights_per10))
            if cash != 0 or rights_price != 0 or rights != 0 or bonus <= 0:
                raise UnsupportedCorporateAction(
                    f"Category 11 on {event.date} requires separate validation")
        key = (event.date, event.category)
        if key in selected and event != selected[key]:
            raise ValueError(f"Conflicting category-{event.category} events on {event.date}")
        selected[key] = event
    with localcontext() as context:
        context.prec = 40
        dates = [b.date for b in chosen]
        steps = []
        previous_index = None
        synthetic = None
        for event in sorted(selected.values(), key=lambda e: (e.date, e.category)):
            i = bisect_left(dates, event.date) - 1
            if previous_index != i:
                synthetic = dec(chosen[i].close)
            previous_index = i
            cash, rights_price, bonus, rights = (dec(v) for v in (
                event.cash_per10, event.rights_price, event.bonus_per10, event.rights_per10))
            if min(cash, rights_price, bonus, rights) < 0:
                raise ValueError(f"Negative category-{event.category} payload on {event.date}")
            if event.category == 15:
                # Verified restructuring transfer: the exchange ex-reference is
                # a pure multiplicative rescale by the validated ratio r, so
                # both ratio and affine modes scale history by exactly r.
                r = dec(event.price_ratio)
                m = Decimal(1) / r
                c = Decimal(0)
                after = synthetic * r
                ratio = r
            else:
                if event.category == 11:
                    # Validated pure share-count change: m = value3, c = 0.
                    m = bonus
                    c = Decimal(0)
                else:
                    m = (TEN + bonus + rights) / TEN
                    c = (cash - rights * rights_price) / TEN
                after = (synthetic - c) / m
                ratio = after / synthetic
            if synthetic <= 0 or after <= 0:
                raise ValueError(f"Nonpositive ex-right reference on {event.date}")
            steps.append(AdjustmentStep(event.date, chosen[i].date, synthetic,
                                        after, ratio, m, c))
            synthetic = after
        a, b, ei = Decimal(1), Decimal(0), len(steps) - 1
        adjusted = []
        for raw in reversed(chosen):
            while ei >= 0 and steps[ei].date > raw.date:
                step = steps[ei]
                if mode == "ratio":
                    a *= step.ratio
                else:
                    a /= step.shares_multiplier
                    b -= a * step.cash_outflow
                ei -= 1
            prices = [rounded_price(a * dec(v) + b) for v in
                      (raw.open, raw.high, raw.low, raw.close)]
            adjusted.append(AdjustedBar(raw, a, b, *prices))
        adjusted.reverse()
        return AdjustmentResult(mode, anchor, tuple(adjusted), tuple(steps), future, prehistory)
