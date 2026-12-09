# -*- coding: utf-8 -*-
"""
腾讯行情数据源（A 股 + 港股）

A 股接口:  http://qt.gtimg.cn/q=sh600519,sz000001,...
港股接口:  http://qt.gtimg.cn/q=hk00700,hk09988,...
"""

import math
import re
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests

from .base import BaseFetcher, MARKET_A, MARKET_HK

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))
BATCH_SIZE = 80
TIMEOUT = 5


def _field_float(parts, index) -> float:
    """按下标安全取浮点：缺失/空串/非法值一律兜底 0.0，不让单字段拖垮整行解析。"""
    try:
        return float(parts[index]) if len(parts) > index and parts[index] else 0.0
    except (ValueError, IndexError):
        return 0.0


class TencentFetcher(BaseFetcher):
    """腾讯行情（A 股）"""

    name = 'tencent_a'
    priority = 0
    supported_markets = frozenset({MARKET_A})

    def fetch(self, ts_codes: List[str], market: str = MARKET_A) -> Dict[str, dict]:
        results: Dict[str, dict] = {}
        if not ts_codes:
            return results

        # 单只格式异常（缺 "."、未知交易所）跳过容错，绝不中断整批请求
        sina_codes = []
        for c in ts_codes:
            try:
                sina_codes.append(self._to_sina(c))
            except (ValueError, KeyError) as e:
                logger.warning(f"[{self.name}] skip malformed ts_code {c!r}: {e}")

        for i in range(0, len(sina_codes), BATCH_SIZE):
            batch = sina_codes[i:i + BATCH_SIZE]
            try:
                url = f"http://qt.gtimg.cn/q={','.join(batch)}"
                resp = requests.get(url, timeout=TIMEOUT)
                resp.encoding = 'gbk'
                results.update(self._parse(resp.text))
            except requests.RequestException as e:
                logger.error(f"[{self.name}] request failed: {e}")

        return results

    @staticmethod
    def _to_sina(ts_code: str) -> str:
        """600519.SH -> sh600519；920002.BJ -> bj920002；400218.NQ -> nq400218"""
        code, exchange = ts_code.split('.')
        return {'SH': 'sh', 'SZ': 'sz', 'BJ': 'bj', 'NQ': 'nq'}[exchange.upper()] + code

    @staticmethod
    def _parse(text: str) -> Dict[str, dict]:
        results = {}
        for line in text.strip().split(';'):
            line = line.strip()
            if '~' not in line:
                continue
            parts = line.split('~')
            if len(parts) < 35:
                continue
            var_match = re.search(r'v_(\w\w)', line)
            if not var_match:
                continue
            prefix = var_match.group(1)
            if prefix not in ('sh', 'sz', 'bj', 'nq'):
                continue
            exchange = prefix.upper()
            ts_code = f"{parts[2]}.{exchange}"
            try:
                price = float(parts[3]) if parts[3] else 0
                if price <= 0:
                    continue
                try:
                    pb_reference=float(parts[46]) if len(parts)>46 and parts[46] else None
                except ValueError:
                    pb_reference=None
                def optional_number(index,scale=1):
                    try:return float(parts[index])*scale if len(parts)>index and parts[index] else None
                    except ValueError:return None
                results[ts_code] = {
                    'name': parts[1],
                    'price': price,
                    'prev_close': float(parts[4]) if parts[4] else 0,
                    'open': float(parts[5]) if parts[5] else 0,
                    'high': float(parts[33]) if parts[33] else 0,
                    'low': float(parts[34]) if parts[34] else 0,
                    'volume': float(parts[6]) if parts[6] else 0,
                    'amount': float(parts[37]) if len(parts) > 37 and parts[37] else 0,
                    'change_pct': float(parts[32]) if parts[32] else 0,
                    'change_amt': float(parts[31]) if parts[31] else 0,
                    'time': datetime.now(CST).strftime('%H:%M:%S'),
                    'quote_time': parts[30],
                    'source': 'tencent_a',
                    'pb_reference': pb_reference,
                    'pe_reference': optional_number(39),
                    # 44 is free-float capitalization; 45 uses total shares.
                    'float_market_cap_reference': optional_number(44,1e8),
                    'market_cap_reference': optional_number(45,1e8),
                    'total_shares_reference': optional_number(73),
                }
            except (ValueError, IndexError):
                pass
        return results


class TencentHKFetcher(BaseFetcher):
    """腾讯行情（港股）"""

    name = 'tencent_hk'
    priority = 0
    supported_markets = frozenset({MARKET_HK})

    def fetch(self, ts_codes: List[str], market: str = MARKET_HK) -> Dict[str, dict]:
        results: Dict[str, dict] = {}
        if not ts_codes:
            return results

        tencent_codes = ['hk' + c.split('.')[0] for c in ts_codes]

        for i in range(0, len(tencent_codes), BATCH_SIZE):
            batch = tencent_codes[i:i + BATCH_SIZE]
            try:
                url = f"http://qt.gtimg.cn/q={','.join(batch)}"
                resp = requests.get(url, timeout=TIMEOUT)
                resp.encoding = 'gbk'
                results.update(self._parse(resp.text))
            except requests.RequestException as e:
                logger.error(f"[{self.name}] request failed: {e}")

        return results

    @staticmethod
    def _parse(text: str) -> Dict[str, dict]:
        results = {}
        for line in text.strip().split(';'):
            line = line.strip()
            if '~' not in line:
                continue
            parts = line.split('~')
            if len(parts) < 35:
                continue
            var_match = re.search(r'v_(hk\d+)', line)
            if not var_match:
                continue
            tencent_code = var_match.group(1)
            ts_code = tencent_code[2:] + '.HK'
            try:
                price = float(parts[3]) if parts[3] else 0
                if price <= 0:
                    continue

                def _optional(index: int) -> Optional[float]:
                    """按下标安全取浮点：缺失/空串/非法/非有限值一律 None（区别于 0）。"""
                    try:
                        value = float(parts[index]) if len(parts) > index and parts[index] else None
                    except ValueError:
                        return None
                    return value if value is not None and math.isfinite(value) else None

                # 57=PE_TTM；无效/为 0 时回退 39 静态 PE。保留负值以识别亏损（如美团 -9.22）。
                pe_ttm = _optional(57)
                if pe_ttm is None or pe_ttm == 0:
                    pe_ttm = _optional(39)
                # 58=PB，仅 >0 有效（负资产/缺失置 None，避免污染 PB 打分与胜算）。
                pb_value = _optional(58)
                results[ts_code] = {
                    'name': parts[1],
                    'price': price,
                    'prev_close': float(parts[4]) if parts[4] else 0,
                    'open': float(parts[5]) if parts[5] else 0,
                    'high': float(parts[33]) if parts[33] else 0,
                    'low': float(parts[34]) if parts[34] else 0,
                    'volume': _field_float(parts, 6),
                    'amount': _field_float(parts, 37),
                    'change_pct': float(parts[32]) if parts[32] else 0,
                    'change_amt': float(parts[31]) if parts[31] else 0,
                    'time': datetime.now(CST).strftime('%H:%M:%S'),
                    'quote_time': parts[30] if len(parts) > 30 else '',
                    # 港股估值兜底：market.db 无 .HK 估值时 analysis/watchlist 直接消费这两个字段
                    'pb': pb_value if pb_value is not None and pb_value > 0 else None,
                    'pe_ttm': pe_ttm,
                }
            except (ValueError, IndexError):
                pass
        return results
