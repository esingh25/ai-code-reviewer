"""Rate limiting via slowapi.

Webhook is the only externally-reachable write endpoint; we cap it at
120 requests per minute per source IP. GitHub publishes a fixed set of
webhook IP ranges (https://api.github.com/meta) — at the volume we'd see
in practice this is comfortably above their normal delivery rate but
protects us from a misconfigured app or an attacker who's discovered the
URL but not the HMAC secret.
"""

from __future__ import annotations

from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address, default_limits=[])

WEBHOOK_RATE_LIMIT = "120/minute"
