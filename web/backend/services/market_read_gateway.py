"""Explicit per-purpose read routing for isolated rehearsals; no global source switch."""
from types import MappingProxyType


PURPOSES=('kline','valuation','latest_prices','reference_metrics')


class MarketReadGateway:
    def __init__(self, legacy, local, policy):
        if policy.get('schema_version')!=1 or policy.get('production_writes') is not False:
            raise ValueError('Read-only schema_version 1 policy required')
        routes=policy.get('routes',{})
        if set(routes)!=set(PURPOSES) or any(value not in ('legacy','local') for value in routes.values()):
            raise ValueError('Explicit legacy/local choice required for every purpose')
        basis=policy.get('chart_price_basis')
        if basis not in ('raw','qfq_affine','qfq_ratio'):
            raise ValueError('Explicit chart price basis required')
        self._routes=MappingProxyType(dict(routes))
        self._basis=basis
        self._legacy,self._local=legacy,local

    def _read(self, purpose, *args, **kwargs):
        selected=self._routes[purpose]
        provider=self._local if selected=='local' else self._legacy
        if purpose=='kline' and selected=='local':kwargs['price_basis']=self._basis
        # Errors are propagated: silently mixing another source would obscure gaps.
        result=getattr(provider,purpose)(*args,**kwargs)
        response=dict(result)
        response['metadata']=dict(result.get('metadata',{}),read_route=selected,read_purpose=purpose)
        return response

    def kline(self, stock, as_of, days=252):
        return self._read('kline',stock,as_of,days)

    def valuation(self, stock, as_of, days=252):
        return self._read('valuation',stock,as_of,days)

    def latest_prices(self, stocks, as_of):
        return self._read('latest_prices',stocks,as_of)

    def reference_metrics(self, stock, as_of):
        return self._read('reference_metrics',stock,as_of)
