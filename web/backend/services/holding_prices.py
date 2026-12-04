"""Display prices use the live quote service; daily files only provide a fallback."""
import logging
import math

logger = logging.getLogger(__name__)


def live_prices(stocks):
    from web.backend.api.quotes import get_realtime_quotes
    try:
        quotes = get_realtime_quotes(','.join(dict.fromkeys(stocks)))['data']
        return {code: q for code, q in quotes.items()
                if math.isfinite(float(q.get('price', 0))) and float(q['price']) > 0}
    except Exception as exc:
        logger.warning('Live holding prices unavailable: %s', exc)
        return {}


def display_prices(stocks, fallback):
    from web.backend.services import production_market
    prices = dict(fallback)
    # A missing daily download must never prevent the live service from being used.
    try:
        if production_market.enabled():
            prices.update({c: q['price'] for c, q in production_market.raw_prices(stocks).items()})
    except Exception as exc:
        logger.warning('Daily holding fallback unavailable: %s', exc)
    prices.update({c: q['price'] for c, q in live_prices(stocks).items()})
    return prices
