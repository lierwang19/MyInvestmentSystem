"""Read-only reconstruction of account assets from today's state and recorded events."""
from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from functools import lru_cache
import math
import os
import time


from web.backend.utils import to_cents, from_cents, tx_cash_cents, table_columns


def cash_delta(row):
    if 'is_unbooked' in row.keys() and row['is_unbooked']:
        return 0.0
    return from_cents(tx_cash_cents(row['trans_type'], row['total_amt'], row['fee'], row['stamp_tax']))


def quantity_delta(row):
    if 'is_unbooked' in row.keys() and row['is_unbooked']:
        return 0
    raw = int(row['amount'] or 0)
    n = abs(raw)
    return {'BUY': n, 'SELL': -n, 'RIGHTS': n, 'SPLIT': raw,
            'MERGE_IN': n, 'TRANSFER_OUT': -n}.get(row['trans_type'], 0)


@lru_cache(maxsize=128)
def _hk_prices(code, start, end, cache_hour):
    """Use the exact RMB counter only; never substitute its HKD counterpart."""
    del cache_hour
    return _eastmoney_prices('116', code.split('.')[0], start, end)


def _eastmoney_prices(market_id, plain, start, end):
    import requests
    params = {'secid': f'{market_id}.{plain}', 'fields1': 'f1,f2,f3,f4,f5,f6',
              'fields2': 'f51,f52,f53,f54,f55,f56,f57', 'klt': '101', 'fqt': '0',
              'beg': start.replace('-', ''), 'end': end.replace('-', '')}
    proxy = os.environ.get('ASSET_HISTORY_PROXY', '')
    # The workstation's direct route may be unavailable; retry via its configured
    # local proxy without substituting a different ticker or currency.
    routes = [{'http': proxy, 'https': proxy}, None] if proxy else [None]
    last_error = None
    for proxies in routes:
        try:
            response = requests.get('https://33.push2his.eastmoney.com/api/qt/stock/kline/get',
                                    params=params, timeout=6, proxies=proxies)
            response.raise_for_status()
            data = response.json().get('data') or {}
            if str(data.get('code', '')) != plain or not data.get('klines'):
                raise ValueError('行情源未返回指定证券的数据')
            return tuple((parts[0], float(parts[2])) for line in data['klines']
                         for parts in [line.split(',')]
                         if math.isfinite(float(parts[2])) and float(parts[2]) > 0)
        except Exception as exc:
            last_error = exc
    raise RuntimeError('行情源不可用') from last_error


@lru_cache(maxsize=256)
def _fund_prices(code, start, end, cache_hour):
    """Fetch unadjusted exchange-traded fund closes by their exchange code."""
    del cache_hour
    plain = code.split('.')[0]
    # Some imported LOFs carry a mistaken .SH suffix; 16xxxx are Shenzhen LOFs.
    market_id = '0' if plain.startswith('16') else '1'
    return _eastmoney_prices(market_id, plain, start, end)


def reconstruct(user, market, account_id, days=365):
    account = user.execute('SELECT id,cash_balance FROM accounts WHERE id=?', (account_id,)).fetchone()
    if not account:
        raise ValueError('账户不存在')
    latest = market.execute('SELECT MAX(trade_date) FROM market_raw_daily').fetchone()[0]
    if not latest:
        raise ValueError('市场库没有日线行情')
    end = date.fromisoformat(latest)
    start = (end - timedelta(days=days-1)).isoformat()
    # One liquid index constituent gives the A-share trading calendar without a full-table scan.
    dates = [r[0] for r in market.execute(
        'SELECT trade_date FROM market_raw_daily WHERE ts_code=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date',
        ('000001.SZ', start, latest))]
    holdings = {r['ts_code']: int(r['quantity']) for r in user.execute(
        'SELECT ts_code,quantity FROM holdings WHERE account_id=? AND quantity != 0', (account_id,))}
    tx_cols = table_columns(user, 'transactions')
    has_unbooked = 'is_unbooked' in tx_cols
    has_source_seq = 'source_seq' in tx_cols
    unbooked_sel = 'COALESCE(is_unbooked, 0) AS is_unbooked' if has_unbooked else '0 AS is_unbooked'
    unbooked_where = ' AND COALESCE(is_unbooked, 0) = 0' if has_unbooked else ''
    order_expr = 'date DESC, COALESCE(source_seq, id) DESC, id DESC' if has_source_seq else 'date DESC, id DESC'
    tx = [dict(r) for r in user.execute(
        f'''SELECT ts_code,trans_type,amount,total_amt,fee,stamp_tax,date,id,
                   {unbooked_sel}
            FROM transactions
            WHERE account_id=?{unbooked_where}
            ORDER BY {order_expr}''',
        (account_id,),
    )]
    flows = [dict(r) for r in user.execute('''SELECT flow_type,amount,date,id FROM capital_flows
             WHERE account_id=? ORDER BY date DESC,id DESC''', (account_id,))]
    has_repo_tbl = user.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='repo_trades'"
    ).fetchone()
    repos = [
        dict(r) for r in user.execute(
            '''SELECT return_date AS date, COALESCE(net_profit, 0.0) AS net_profit, id
               FROM repo_trades
               WHERE account_id=? AND status='CLOSED' AND return_date IS NOT NULL
               ORDER BY return_date DESC, id DESC''',
            (account_id,),
        )
    ] if has_repo_tbl else []
    codes = set(holdings) | {r['ts_code'] for r in tx if r['date'] >= start}
    series = {}
    aliased_codes = []
    for code in codes:
        if code.endswith('.HK'):
            # Only 8-prefix WR symbols are CNY. Ordinary HKD securities need an FX series.
            if not code.startswith('8'):
                continue
            try:
                rows = _hk_prices(code, (date.fromisoformat(start)-timedelta(days=30)).isoformat(), latest, int(time.time() // 3600))
            except Exception:
                rows = ()
        else:
            prior = market.execute('''SELECT trade_date,close FROM market_raw_daily
                WHERE ts_code=? AND trade_date<? AND close>0 ORDER BY trade_date DESC LIMIT 1''', (code,start)).fetchall()
            rows = list(prior) + list(market.execute('''SELECT trade_date,close FROM market_raw_daily
                WHERE ts_code=? AND trade_date BETWEEN ? AND ? AND close>0 ORDER BY trade_date''', (code,start,latest)))
            plain = code.split('.')[0]
            if not rows and (plain.startswith('16') or (plain.startswith('50') and code.endswith('.SH'))):
                try:
                    rows = _fund_prices(code, (date.fromisoformat(start)-timedelta(days=30)).isoformat(), latest, int(time.time() // 3600))
                    if rows and plain.startswith('16') and code.endswith('.SH'):
                        aliased_codes.append(code)
                except Exception:
                    rows = ()
        if rows:
            series[code] = ([str(r[0]) for r in rows], [float(r[1]) for r in rows])

    # All-history reconciliation is advisory: manually edited balances and initial
    # holdings are not recorded as dated events in the current schema.
    replay_qty = defaultdict(int)
    for row in reversed(tx):
        if row['trans_type'] == 'MERGE_OUT': replay_qty[row['ts_code']] = 0
        else: replay_qty[row['ts_code']] += quantity_delta(row)
    qty_differences = [{'ts_code': c, 'current': holdings.get(c,0), 'replayed': replay_qty.get(c,0)}
                       for c in sorted(set(holdings)|set(replay_qty)) if holdings.get(c,0) != replay_qty.get(c,0)]
    replay_cash_cents = sum(
        0 if r.get('is_unbooked') else tx_cash_cents(r['trans_type'], r['total_amt'], r['fee'], r['stamp_tax'])
        for r in tx
    ) + sum(
        to_cents(r['amount']) * (1 if r['flow_type'] == 'DEPOSIT' else -1) for r in flows
    ) + sum(
        to_cents(r['net_profit']) for r in repos
    )
    replay_cash = from_cents(replay_cash_cents)
    cash_cents = to_cents(account['cash_balance'] or 0)
    positions = defaultdict(int, holdings)
    ti = fi = ri = 0
    out = []
    unsupported = set()
    for day in reversed(dates):
        # Reverse every event strictly after this day's close.
        while ti < len(tx) and tx[ti]['date'] > day:
            row = tx[ti]
            if not row.get('is_unbooked'):
                cash_cents -= tx_cash_cents(row['trans_type'], row['total_amt'], row['fee'], row['stamp_tax'])
            if row['trans_type'] == 'MERGE_OUT': unsupported.add(row['ts_code'])
            else: positions[row['ts_code']] -= quantity_delta(row)
            ti += 1
        while fi < len(flows) and flows[fi]['date'] > day:
            row = flows[fi]
            cash_cents -= to_cents(row['amount']) * (1 if row['flow_type']=='DEPOSIT' else -1)
            fi += 1
        while ri < len(repos) and repos[ri]['date'] > day:
            cash_cents -= to_cents(repos[ri]['net_profit'])
            ri += 1
        cash = from_cents(cash_cents)
        missing, carried, invalid = [], [], []
        value = 0.0
        for code, qty in positions.items():
            if qty == 0 and code not in unsupported: continue
            if qty < 0 or code in unsupported:
                invalid.append(code); continue
            quotes = series.get(code)
            if not quotes:
                missing.append(code); continue
            idx = bisect_right(quotes[0], day) - 1
            if idx < 0:
                missing.append(code); continue
            quoted = quotes[0][idx]
            if quoted != day:
                # Beyond 30 calendar days, a vanished security cannot be assumed suspended.
                if (date.fromisoformat(day)-date.fromisoformat(quoted)).days > 30:
                    missing.append(code); continue
                carried.append(code)
            value += qty * quotes[1][idx]
        out.append(dict(date=day, cash_balance=round(cash,2),
                        total_market_value=round(value,2) if not missing and not invalid else None,
                        total_assets=round(cash+value,2) if not missing and not invalid else None,
                        known_assets=round(cash+value,2) if missing and not invalid else None,
                        missing_codes=missing, carried_codes=carried, unreconciled_codes=invalid))
    return {'data': list(reversed(out)), 'as_of': latest, 'start': start,
            'cash_difference': round(float(account['cash_balance'] or 0)-replay_cash,2),
            'quantity_differences': qty_differences,
            'fund_exchange_aliases': sorted(aliased_codes),
            'basis': '根据当前持仓和现金反向回放已记录交易、分红及资金流水估算；未记录的手工调整无法还原。'}
