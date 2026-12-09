"""Isolated read-only HTTP preview. Never imported by the production application."""
from pathlib import Path
import sqlite3
from typing import Literal

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from scripts.etl.tdx_sync.archive import protect_database
from scripts.etl.tdx_sync.adjust_prices import UnsupportedCorporateAction
from scripts.etl.tdx_sync.repository import LocalRepository
from scripts.etl.tdx_sync.capital_review import lookup_current_capital,capital_databases
from web.backend.services.local_market import LocalMarketAdapter


def create_app(official_database, history_database=None, ui_directory=None, catalog_database=None, capital_database=None, observations=None):
    official_database=Path(official_database)
    history_database=Path(history_database) if history_database else None
    protect_database(official_database)
    if history_database:protect_database(history_database)
    app=FastAPI(title='TDX local data preview',docs_url='/preview/docs',redoc_url=None)
    ui_directory=Path(ui_directory) if ui_directory else None
    ui_available=bool(ui_directory and (ui_directory/'tdx-preview.html').is_file() and (ui_directory/'assets').is_dir())
    if ui_available:
        app.mount('/preview/ui/assets',StaticFiles(directory=ui_directory/'assets'),name='preview-assets')
        @app.get('/preview/ui/',include_in_schema=False)
        def ui():return FileResponse(ui_directory/'tdx-preview.html')

    def read(method,*args,**kwargs):
        # Open/use/close on the same request thread; no cross-thread SQLite handles.
        with LocalRepository(official_database,history_database) as repository:
            repository.official.execute('BEGIN')
            if repository.history:repository.history.execute('BEGIN')
            capital_lookup=(lambda stock,day:lookup_current_capital(repository,stock,day,catalog_database,capital_databases(capital_database,observations,day))) if catalog_database and capital_database else None
            return getattr(LocalMarketAdapter(repository,capital_lookup),method)(*args,**kwargs)

    @app.exception_handler(ValueError)
    def invalid_request(request,exc):
        return JSONResponse(status_code=422,content=dict(status='error',message=str(exc)))

    @app.exception_handler(UnsupportedCorporateAction)
    def unsupported_action(request,exc):
        return JSONResponse(status_code=409,content=dict(status='error',message='Adjustment unavailable for this corporate action',production_accepted=False))

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    def unavailable(request,exc):
        return JSONResponse(status_code=503,content=dict(status='error',message='Local dataset unavailable',production_accepted=False))

    @app.get('/preview/health')
    def health():
        return dict(status='success',mode='read_only_preview',live_routes_changed=False,
                    ui_available=ui_available,
                    dataset_files_present=official_database.is_file() and (history_database is None or history_database.is_file()))

    @app.get('/preview/stocks/kline/{stock}')
    def kline(stock:str,as_of:str=Query(...),days:int=Query(252,ge=1,le=10000),
              price_basis:Literal['raw','qfq_affine','qfq_ratio']=Query(...)):
        return read('kline',stock,as_of,days,price_basis=price_basis)

    @app.get('/preview/stocks/latest')
    def latest(codes:str=Query(...,min_length=1),as_of:str=Query(...)):
        stocks=[code.strip() for code in codes.split(',') if code.strip()]
        if not stocks:raise ValueError('At least one ordinary A-share code is required')
        return read('latest_prices',stocks,as_of)

    @app.get('/preview/stocks/reference/{stock}')
    def reference(stock:str,as_of:str=Query(...)):
        return read('reference_metrics',stock,as_of)

    @app.get('/preview/stocks/valuation/{stock}')
    def valuation(stock:str,as_of:str=Query(...),days:int=Query(252,ge=1,le=10000)):
        return read('valuation',stock,as_of,days)

    return app


ROOT=Path(__file__).resolve().parents[2]
app=create_app(ROOT/'data/tdx_local/validation/market.db',ROOT/'data/tdx_local/history/history.sqlite',ROOT/'web/frontend/dist-tdx-preview',ROOT/'data/tdx_local/catalog.sqlite',ROOT/'data/tdx_local/capital/capital.sqlite',ROOT/'data/tdx_observation')
