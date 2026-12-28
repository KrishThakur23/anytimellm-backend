"""Shared per-process limiter. Trust forwarded client addresses only from the reverse proxy."""
from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address, default_limits=["200/minute"])
