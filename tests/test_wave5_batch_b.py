import json
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from web.backend.api import strategy as strategy_api
from web.backend.services import dashu_inspector


def _extract_prompt_snapshot(user_prompt: str) -> dict:
    marker = "```json\n"
    start = user_prompt.index(marker) + len(marker)
    end = user_prompt.index("\n```", start)
    return json.loads(user_prompt[start:end])


def test_stock_pool_ai_diagnosis_enforces_l1_count_and_controller_pledge_in_model_json():
    captured_prompts = []

    def fake_ai_engine(system_prompt: str, user_prompt: str, fallback_md: str):
        captured_prompts.append((system_prompt, user_prompt, fallback_md))
        return {"status": "success", "engine": "rule_summary_fallback", "content": fallback_md}

    items = [
        {
            "ts_code": "600001.SH",
            "name": "测试A",
            "industry_l1": "银行",
            "score": 88,
            "controller_pledge_pct": 18.4,
            "l1_holding_count": 0,
        },
        {
            "ts_code": "600002.SH",
            "name": "测试B",
            "industry_l1": "医药生物",
            "score": 85,
            "pledge_ratio_pct": 4.2,
            "l1_holding_count": 2,
        },
        {
            "ts_code": "600003.SH",
            "name": "旧浮Weight",
            "industry_l1": "煤炭",
            "score": 84,
            "controller_pledge_pct": 5.0,
            "l1_holding_count": 0.045,
        },
        {
            "ts_code": "600004.SH",
            "name": "非法Bool",
            "industry_l1": "电力",
            "score": 83,
            "l1_holding_count": True,
        },
    ]

    with patch.object(dashu_inspector, "_call_ai_engine", side_effect=fake_ai_engine), \
         patch.object(dashu_inspector, "_safe_account_context", return_value={"account_id": "acc_1"}):
        res_with_acc = dashu_inspector.run_stock_pool_ai_diagnosis(items=items, account_id="acc_1")
        snap_acc = _extract_prompt_snapshot(captured_prompts[-1][1])
        cands_acc = {c["ts_code"]: c for c in snap_acc["candidates"]}
        assert cands_acc["600001.SH"]["pledge_ratio_pct"] == 18.4
        assert cands_acc["600001.SH"]["l1_holding_count"] == 0
        assert cands_acc["600002.SH"]["pledge_ratio_pct"] == 4.2
        assert cands_acc["600002.SH"]["l1_holding_count"] == 2
        # Float weight / bool must never leak into model JSON as holding counts
        assert cands_acc["600003.SH"]["l1_holding_count"] is None
        assert cands_acc["600004.SH"]["l1_holding_count"] is None
        assert "可补齐账户空缺一级行业 **1** 只" in res_with_acc["content"]

        # Without account_id: ALL candidates in model JSON must have l1_holding_count = None
        res_no_acc = dashu_inspector.run_stock_pool_ai_diagnosis(items=items, account_id=None)
        snap_no_acc = _extract_prompt_snapshot(captured_prompts[-1][1])
        assert all(c["l1_holding_count"] is None for c in snap_no_acc["candidates"])
        assert "可补齐账户空缺一级行业 **0** 只" in res_no_acc["content"]


def test_watchlist_ai_diagnosis_forwards_change_from_added_and_is_held():
    captured = {}

    def fake_ai_engine(system_prompt: str, user_prompt: str, fallback_md: str):
        captured["user_prompt"] = user_prompt
        return {"status": "success", "engine": "rule_summary_fallback", "content": fallback_md}

    with patch.object(dashu_inspector, "_call_ai_engine", side_effect=fake_ai_engine), \
         patch.object(dashu_inspector, "_safe_account_context", return_value={"account_id": "acc_1"}):
        dashu_inspector.run_watchlist_ai_diagnosis(
            items=[
                {
                    "ts_code": "600519.SH",
                    "name": "贵州茅台",
                    "change_from_added_pct": -6.25,
                    "is_held": True,
                }
            ],
            account_id="acc_1",
        )
    snap = _extract_prompt_snapshot(captured["user_prompt"])
    assert snap["watchlist_items"][0]["change_from_added_pct"] == -6.25
    assert snap["watchlist_items"][0]["is_held"] is True


def test_diagnose_account_dashu_ai_rejects_stale_snapshot_hash_with_409():
    fake_snapshot = {
        "status": "success",
        "account_id": "acc_1",
        "inspected_at": "2026-12-02 12:00:00",
        "params": {"max_industry_pct": 5},
        "overview": {"market_pb": 1.6, "cash_balance": 50000},
        "sell_candidates": [],
        "overweight_industries": [],
        "add_candidates": [],
        "frozen_holdings": [],
        "new_buy_candidates": [],
        "pending_verification": [],
    }
    fake_snapshot["snapshot_hash"] = dashu_inspector.compute_inspection_snapshot_hash(fake_snapshot)

    with patch.object(dashu_inspector, "inspect_account", return_value=fake_snapshot), \
         patch.object(dashu_inspector, "run_ai_diagnosis", return_value={"status": "success", "content": "# ok"}) as mock_diag:
        with pytest.raises(HTTPException) as exc:
            strategy_api.diagnose_account_dashu_ai(
                account_id="acc_1",
                expected_snapshot_hash="00000000deadbeef",
            )
        assert exc.value.status_code == 409
        assert mock_diag.call_count == 0

        res = strategy_api.diagnose_account_dashu_ai(
            account_id="acc_1",
            expected_snapshot_hash=fake_snapshot["snapshot_hash"],
        )
        assert res["status"] == "success"
        assert mock_diag.call_count == 1

