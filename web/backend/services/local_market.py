"""Candidate local adapter for existing chart contracts; not registered in live APIs."""
from datetime import date, timedelta
import sqlite3
from scripts.etl.tdx_sync.adjust_prices import rounded_price, UnsupportedCorporateAction
from scripts.etl.tdx_sync.formats import iso_date
from scripts.etl.tdx_sync.repository import validate_stock


class LocalMarketAdapter:
    def __init__(self, repository, capital_lookup=None):
        self.repository = repository
        self.capital_lookup = capital_lookup

    def _prices(self, stock, as_of, days):
        stock = stock.upper().strip()
        validate_stock(stock)
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 10000:
            raise ValueError('days must be an integer between 1 and 10000')
        # days means traded bars, as in the existing API, rather than calendar days.
        return stock, self.repository.daily(stock, '19900101', iso_date(as_of))[-days:]

    def latest_prices(self, stocks, as_of):
        """Raw last-trade prices for valuation callers; never zero-fill missing prices."""
        if not isinstance(stocks,(list,tuple)) or len(stocks)>500:
            raise ValueError('Provide at most 500 stock codes')
        cutoff=iso_date(as_of);prices={};missing=[];carried=[]
        for stock in dict.fromkeys(code.upper().strip() for code in stocks):
            row=self.repository.latest(stock,cutoff)
            if row is None:
                missing.append(stock);continue
            prices[stock]=dict(price=row['close'],price_date=row['trade_date'],source=row['source'],
                              price_basis='raw_close',requested_as_of=cutoff,
                              age_calendar_days=(date.fromisoformat(cutoff)-date.fromisoformat(row['trade_date'])).days,
                              is_exact_date=row['trade_date']==cutoff)
            if row['trade_date']!=cutoff:carried.append(stock)
        return dict(status='warning' if missing or carried else 'success',data=prices,missing=missing,carried_forward=carried,
                    metadata=dict(purpose='holding_valuation',price_basis='raw_close',
                                  production_accepted=False,staleness_policy='caller_must_check_price_date'))

    def kline(self, stock, as_of, days=252, *, price_basis):
        if price_basis not in ('raw','qfq_affine','qfq_ratio'):
            raise ValueError('Explicit raw, qfq_affine or qfq_ratio price basis required')
        stock, raw = self._prices(stock, as_of, days)
        metadata = dict(source='tdx_local_candidate',price_basis=price_basis,
                        requested_as_of=iso_date(as_of),production_accepted=False,
                        volume_unit='share',purpose='chart')
        if not raw:
            return dict(status='warning',message=f'No K-line data for {stock}',data=[],count=0,metadata=metadata)
        metadata['latest_trade_date'] = raw[-1]['trade_date']
        metadata['sources'] = sorted({r['source'] for r in raw})
        if price_basis == 'raw':
            data = [dict(date=r['trade_date'],**{k:r[k] for k in ('open','high','low','close','volume')}) for r in raw]
        else:
            result = self.repository.adjusted(stock,raw[0]['trade_date'],as_of,mode=price_basis.removeprefix('qfq_'))
            metadata['anchor_date'] = iso_date(result['anchor_date'])
            data = [dict(date=iso_date(bar.raw.date),
                         **{k:float(rounded_price(getattr(bar,k))) for k in ('open','high','low','close')},
                         volume=bar.raw.volume) for bar in result['bars']]
        return dict(status='success',data=data,count=len(data),metadata=metadata)

    def valuation(self, stock, as_of, days=252):
        stock, prices = self._prices(stock,as_of,days)
        rows, diagnostics = [], []
        for price in prices:
            result = self.repository.valuation(stock,price['trade_date'])
            candidate=None;capital=None
            if self.capital_lookup and price['trade_date']==iso_date(as_of):
                try:capital=self.capital_lookup(stock,price['trade_date'])
                except (sqlite3.Error,OSError,ValueError):
                    capital=dict(dual_source_agreement=False,reasons=['capital_observation_unavailable'])
                profit=result.get('parent_profit_ttm')
                if capital['dual_source_agreement'] and profit and profit>0:
                    candidate=result['close']*float(capital['event_total_shares'])/profit
            rows.append(dict(date=price['trade_date'],pb=result['pb'],pe=result['pe_ttm'],close=result['close'],pe_candidate=candidate))
            diagnostics.append(dict(date=price['trade_date'],missing_reasons=result['missing_reasons'],
                                    pe_report_shares=result['pe_report_shares'],current_capital_check=capital,
                                    financial_provenance=result.get('financial_provenance'),
                                    period_end=result.get('period_end'),announce_date=result.get('announce_date'),
                                    parent_profit_ttm=result.get('parent_profit_ttm'),
                                    pe_candidate_method='raw_close * gbbq_post_total_shares / FN308_yuan' if candidate is not None else None))
        available = dict(pb=sum(r['pb'] is not None for r in rows),pe=sum(r['pe'] is not None for r in rows))
        complete = bool(rows) and all(r['pb'] is not None and r['pe'] is not None for r in rows)
        return dict(status='success' if complete else 'warning',data=rows,count=len(rows),
                    metadata=dict(source='tdx_local_candidate',price_basis='raw_close',
                                  production_accepted=False,point_in_time_safe=False,
                                  available=available,diagnostics=diagnostics))

    def reference_metrics(self, stock, as_of):
        """Candidate stock-pool inputs: raw latest price, consistently adjusted lows."""
        stock,raw=self._prices(stock,as_of,10000)
        if not raw:
            return dict(status='warning',data=None,production_accepted=False)
        anchor=date.fromisoformat(raw[-1]['trade_date'])
        def start(years):
            try:boundary=anchor.replace(year=anchor.year-years)
            except ValueError:boundary=anchor.replace(year=anchor.year-years,day=28)
            return (boundary+timedelta(days=1)).isoformat()
        errors={}
        try:
            bars=self.repository.adjusted(stock,'19900101',as_of,mode='affine')['bars']
        except (UnsupportedCorporateAction,ValueError):
            bars=None
        def low_since(key,boundary):
            try:
                # Old special actions must not invalidate an unrelated recent window.
                selected=bars if bars is not None else self.repository.adjusted(stock,boundary,as_of,mode='affine')['bars']
                cutoff=int(boundary.replace('-',''))
                eligible=[bar.low for bar in selected if bar.raw.date>=cutoff]
                return float(rounded_price(min(eligible))) if eligible else None
            except (UnsupportedCorporateAction,ValueError) as exc:
                reason=str(exc)
                if isinstance(exc,UnsupportedCorporateAction):
                    import re
                    match=re.fullmatch(r'Category (\d+) on (\d{8}) requires separate validation',reason)
                    if match:
                        category,day=match.groups()
                        if category=='15':
                            reason=f'{day[:4]}-{day[4:6]}-{day[6:]} 破产重整转增等特殊股本变动（gbbq 缺少除权参考价），该事件之前的复权价格暂不可用'
                        else:
                            kind={'11':'扩缩股','12':'非流通股缩股'}.get(category,'特殊股本变动')
                            reason=f'{day[:4]}-{day[4:6]}-{day[6:]} {kind}，该事件之前的复权价格算法尚未核验'
                errors[key]=reason
                return None
        lows={key:low_since(key,boundary) for key,boundary in
              (('low_252d',start(1)),('low_756d',start(3)),('low_all','1990-01-01'))}
        previous=bars[-2].close if bars is not None and len(bars)>1 else None
        change=float((bars[-1].close/previous-1)*100) if previous is not None and previous>0 else None
        return dict(status='success',production_accepted=False,
                    data=dict(ts_code=stock,trade_date=raw[-1]['trade_date'],latest=raw[-1]['close'],
                              prev_close_raw=raw[-2]['close'] if len(raw)>1 else None,
                              pct_chg=change,**lows,reference_errors=errors),
                    metadata=dict(latest_basis='raw_close',low_basis='qfq_affine',
                                  change_basis='qfq_affine_close_ratio',anchor_date=anchor.isoformat(),
                                  lookback_basis='calendar_years',one_year_start=start(1),three_year_start=start(3),
                                  limitation='Candidate reference metrics; adjusted historical lows can be nonpositive'))
