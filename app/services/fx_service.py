import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, List, Tuple, Optional
import httpx
import redis

from app.config import settings

logger = logging.getLogger(__name__)

# Fallback reference exchange rates (relative to USD)
DEFAULT_FALLBACK_RATES = {
    "USD": Decimal("1.00000000"),
    "GHS": Decimal("15.50000000"),
    "GBP": Decimal("0.78000000"),
}


class FXService:
    def __init__(self):
        self._in_memory_cache: Dict[str, dict] = {}
        self._quote_store: Dict[str, dict] = {}
        self._redis_client = None
        self._init_redis()

    def _init_redis(self):
        try:
            self._redis_client = redis.Redis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_timeout=1.5,
                socket_connect_timeout=1.5
            )
            self._redis_client.ping()
            logger.info("Connected to Redis for FX exchange rate caching.")
        except Exception as e:
            logger.warning(f"Redis connection unavailable ({e}). Using in-memory caching for FX service.")
            self._redis_client = None

    def _prune_expired(self):
        """Evicts expired entries from in-memory fallback stores to prevent memory leaks."""
        now = datetime.now(timezone.utc)
        expired_rates = [k for k, v in self._in_memory_cache.items() if now >= v["expires_at"]]
        for k in expired_rates:
            self._in_memory_cache.pop(k, None)

        expired_quotes = [k for k, v in self._quote_store.items() if now > v["expires_at"]]
        for k in expired_quotes:
            self._quote_store.pop(k, None)

    def _get_cached_rate(self, cache_key: str) -> Optional[Decimal]:
        if self._redis_client:
            try:
                cached = self._redis_client.get(cache_key)
                if cached:
                    return Decimal(str(cached))
            except Exception as e:
                logger.warning(f"Error reading from Redis cache: {e}")

        self._prune_expired()
        if cache_key in self._in_memory_cache:
            entry = self._in_memory_cache[cache_key]
            if datetime.now(timezone.utc) < entry["expires_at"]:
                return entry["rate"]
        return None

    def _set_cached_rate(self, cache_key: str, rate: Decimal, ttl_seconds: int = settings.FX_CACHE_TTL_SECONDS):
        if self._redis_client:
            try:
                self._redis_client.setex(cache_key, ttl_seconds, str(rate))
            except Exception as e:
                logger.warning(f"Error writing to Redis cache: {e}")

        self._prune_expired()
        self._in_memory_cache[cache_key] = {
            "rate": rate,
            "expires_at": datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
        }

    async def get_live_exchange_rate(self, source_currency: str, target_currency: str) -> Tuple[Decimal, bool]:
        """
        Retrieves the exchange rate from source_currency to target_currency.
        Returns: (rate: Decimal, is_cached: bool)
        """
        source = source_currency.upper()
        target = target_currency.upper()

        if source == target:
            return Decimal("1.00000000"), True

        cache_key = f"fx:rate:{source}:{target}"
        cached_rate = self._get_cached_rate(cache_key)
        if cached_rate is not None:
            return cached_rate, True

        rate = await self._fetch_live_rate_from_api(source, target)
        if rate is None:
            rate = self._calculate_fallback_rate(source, target)
            logger.warning(f"Using fallback exchange rate for {source}->{target}: {rate}")
            self._set_cached_rate(cache_key, rate, settings.FX_CACHE_TTL_SECONDS)

        return rate, False

    async def _fetch_live_rate_from_api(self, source: str, target: str) -> Optional[Decimal]:
        url = f"{settings.EXCHANGE_RATE_API_URL}/{source}"
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    data = response.json()
                    rates = data.get("rates", {})
                    # Cache all supported target currencies from this base response
                    for curr in settings.SUPPORTED_CURRENCIES:
                        if curr != source and curr in rates:
                            curr_rate = Decimal(str(rates[curr])).quantize(
                                Decimal("0.00000001"), rounding=ROUND_HALF_UP
                            )
                            self._set_cached_rate(
                                f"fx:rate:{source}:{curr}",
                                curr_rate,
                                settings.FX_CACHE_TTL_SECONDS
                            )
                    if target in rates:
                        return Decimal(str(rates[target])).quantize(
                            Decimal("0.00000001"), rounding=ROUND_HALF_UP
                        )
        except Exception as ex:
            logger.error(f"Live FX API request failed for {source}->{target}: {ex}")
        return None

    def _calculate_fallback_rate(self, source: str, target: str) -> Decimal:
        source_in_usd = DEFAULT_FALLBACK_RATES.get(source, Decimal("1.0"))
        target_in_usd = DEFAULT_FALLBACK_RATES.get(target, Decimal("1.0"))
        return (target_in_usd / source_in_usd).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)

    async def get_ticker_rates(self, pairs: Optional[List[Tuple[str, str]]] = None) -> Dict[str, str]:
        """
        Lightweight rate lookup for UI tickers without allocating locked quotes.
        """
        if pairs is None:
            pairs = [("USD", "GHS"), ("USD", "GBP"), ("GBP", "GHS")]
        result: Dict[str, str] = {}
        for src, tgt in pairs:
            rate, _ = await self.get_live_exchange_rate(src, tgt)
            result[f"{src}:{tgt}"] = str(rate)
        return result

    async def create_quote(
        self,
        source_currency: str,
        target_currency: str,
        source_amount: Decimal,
        fee_percentage: Decimal = Decimal("0.005"),  # 0.5% standard fee
        user_id: Optional[int] = None
    ) -> dict:
        """
        Creates a single-use locked quote guaranteed for QUOTE_VALIDITY_SECONDS.
        """
        src = source_currency.upper()
        tgt = target_currency.upper()
        if src == tgt:
            raise ValueError("Source and target currencies must be distinct for an FX quote.")

        quantized_source = Decimal(str(source_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if quantized_source <= Decimal("0.00"):
            raise ValueError("Source amount must be at least 0.01.")

        rate, is_cached = await self.get_live_exchange_rate(src, tgt)

        fee_amount = (quantized_source * fee_percentage).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        net_source = quantized_source - fee_amount
        if net_source <= Decimal("0.00"):
            raise ValueError("Source amount after fees must be strictly positive.")

        target_amount = (net_source * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if target_amount <= Decimal("0.00"):
            raise ValueError(
                f"Converted payout in {tgt} rounds to 0.00. Increase the conversion amount."
            )

        quote_id = f"quote_{uuid.uuid4().hex[:16]}"
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=settings.QUOTE_VALIDITY_SECONDS)

        quote_data = {
            "quote_id": quote_id,
            "user_id": user_id,
            "source_currency": src,
            "target_currency": tgt,
            "source_amount": quantized_source,
            "fee_amount": fee_amount,
            "fee_currency": src,
            "target_amount": target_amount,
            "exchange_rate": rate,
            "expires_at": expires_at,
            "is_cached": is_cached
        }

        if self._redis_client:
            try:
                redis_data = quote_data.copy()
                redis_data["source_amount"] = str(quote_data["source_amount"])
                redis_data["fee_amount"] = str(quote_data["fee_amount"])
                redis_data["target_amount"] = str(quote_data["target_amount"])
                redis_data["exchange_rate"] = str(quote_data["exchange_rate"])
                redis_data["expires_at"] = quote_data["expires_at"].isoformat()
                self._redis_client.setex(
                    f"fx:quote:{quote_id}",
                    settings.QUOTE_VALIDITY_SECONDS,
                    json.dumps(redis_data)
                )
            except Exception as e:
                logger.warning(f"Error caching quote to Redis: {e}")

        self._prune_expired()
        self._quote_store[quote_id] = quote_data
        return quote_data

    def get_valid_quote(self, quote_id: str) -> Optional[dict]:
        """
        Retrieves and validates an existing unexpired quote.
        """
        if self._redis_client:
            try:
                cached_json = self._redis_client.get(f"fx:quote:{quote_id}")
                if cached_json:
                    data = json.loads(cached_json)
                    expires_at = datetime.fromisoformat(data["expires_at"])
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) <= expires_at:
                        return {
                            "quote_id": data["quote_id"],
                            "user_id": data.get("user_id"),
                            "source_currency": data["source_currency"],
                            "target_currency": data["target_currency"],
                            "source_amount": Decimal(data["source_amount"]),
                            "fee_amount": Decimal(data["fee_amount"]),
                            "fee_currency": data["fee_currency"],
                            "target_amount": Decimal(data["target_amount"]),
                            "exchange_rate": Decimal(data["exchange_rate"]),
                            "expires_at": expires_at,
                            "is_cached": data.get("is_cached", False)
                        }
            except Exception as e:
                logger.warning(f"Error fetching quote from Redis: {e}")

        self._prune_expired()
        quote = self._quote_store.get(quote_id)
        if quote and datetime.now(timezone.utc) <= quote["expires_at"]:
            return quote
        return None

    def consume_quote(self, quote_id: Optional[str]) -> None:
        """
        Invalidates a quote once redeemed so it cannot be replayed.
        """
        if not quote_id:
            return
        self._quote_store.pop(quote_id, None)
        if self._redis_client:
            try:
                self._redis_client.delete(f"fx:quote:{quote_id}")
            except Exception as e:
                logger.warning(f"Error deleting consumed quote from Redis: {e}")


fx_service = FXService()
