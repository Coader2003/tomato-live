"""Single-process token buckets. Identity keys come from verified JWTs."""

from collections import OrderedDict
from time import monotonic

from auth import require

buckets = OrderedDict()


def consume(key, rate, burst):
    now = monotonic()
    previous, tokens = buckets.pop(key, (now, burst))
    tokens = min(burst, tokens + (now - previous) * rate)
    allowed = tokens >= 1
    buckets[key] = now, tokens - int(allowed)
    if len(buckets) > 50000:
        buckets.popitem(last=False)
    require(allowed, 429, "Rate limit exceeded")
