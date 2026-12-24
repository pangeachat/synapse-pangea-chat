"""The limiters live in `synapse_pangea_chat.rate_limit`; this keeps the old import."""

from synapse_pangea_chat.rate_limit import AdminRateLimiter, SlidingWindowRateLimiter

__all__ = ["AdminRateLimiter", "SlidingWindowRateLimiter"]
