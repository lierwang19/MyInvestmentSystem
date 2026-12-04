"""A no-op valuation request must not reserve a task or pause ingestion."""
import asyncio
from contextlib import contextmanager
import sqlite3
import unittest
from unittest.mock import patch
from fastapi import BackgroundTasks
from web.backend.api import system


class ValuationStateTests(unittest.TestCase):
    def test_empty_targets_leave_state_and_drip_unchanged(self):
        conn=sqlite3.connect(':memory:')
        conn.execute('CREATE TABLE holdings(ts_code,quantity)')
        conn.execute("INSERT INTO holdings VALUES('83690.HK',10)")
        @contextmanager
        def user_db():yield conn
        original=system.VALUATION_ETL_STATE.copy()
        try:
            system.VALUATION_ETL_STATE['status']='idle'
            with patch('web.backend.database.get_db',user_db),patch('web.backend.drip_sync.pause_drip_for_manual_etl') as pause:
                tasks=BackgroundTasks()
                result=asyncio.run(system.etl_valuation(tasks))
                self.assertEqual(result['status'],'success')
                self.assertEqual(system.VALUATION_ETL_STATE['status'],'idle')
                self.assertFalse(tasks.tasks)
                pause.assert_not_called()
        finally:system.VALUATION_ETL_STATE.update(original);conn.close()


class DependencyTests(unittest.TestCase):
    def test_successful_valuation_triggers_factor_after_event_release(self):
        from web.backend import scheduler
        from web.backend.services import production_market
        with patch.dict(scheduler.SCHEDULER_LAST_RUN,{},clear=True),patch.object(production_market,'policy',return_value={'canonical_database':True}),patch.object(scheduler,'run_factor_build') as factor:
            @scheduler._complete_job(scheduler._valuation_done)
            def valuation():
                scheduler.SCHEDULER_LAST_RUN['valuation_build']={'status':'ok','date':scheduler._scheduler_day_key()}
            factor.side_effect=lambda:self.assertTrue(scheduler._valuation_done.is_set())
            valuation()
            factor.assert_called_once()

    def test_failed_valuation_cannot_trigger_factor(self):
        from web.backend import scheduler
        with patch.dict(scheduler.SCHEDULER_LAST_RUN,{},clear=True),patch.object(scheduler,'run_factor_build') as factor:
            @scheduler._complete_job(scheduler._valuation_done)
            def valuation():
                scheduler.SCHEDULER_LAST_RUN['valuation_build']={'status':'error','date':scheduler._scheduler_day_key()}
            valuation()
            factor.assert_not_called()


class CanonicalMarketTests(unittest.TestCase):
    def test_current_market_keeps_contract_and_does_not_fetch_network(self):
        from fastapi import HTTPException
        from web.backend.api import market
        from web.backend.services import production_market
        with patch.object(production_market,'policy',return_value={'canonical_database':True}),patch.object(market,'_get_current_aggregate',return_value={'pb':1.2,'source':'local_db'}),patch.object(market.ts,'pro_api') as network:
            result=market.get_current_market()
            self.assertEqual(result,{'status':'success','data':{'pb':1.2,'source':'local_db'}})
            network.assert_not_called()
        with patch.object(production_market,'policy',return_value={'canonical_database':True}),patch.object(market,'_get_current_aggregate',return_value=None),patch.object(market.ts,'pro_api') as network:
            with self.assertRaises(HTTPException) as ctx:
                market.get_current_market()
            self.assertEqual(ctx.exception.status_code,503)
            network.assert_not_called()
