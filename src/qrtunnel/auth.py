"""In-memory recipient credentials for one running share."""

import hmac
import re
import secrets
import threading
import time
from collections import deque


class RecipientAuth:
    token_lifetime = 86400
    attempt_window = 60
    max_peer_failures = 5
    max_share_failures = 50
    max_tokens = 256

    def __init__(self):
        self._lock = threading.Lock()
        self.reset(None)

    def reset(self, pin):
        with self._lock:
            self._pin = pin if isinstance(pin, str) and re.fullmatch(r"[0-9]{4}", pin) else None
            self._failures = deque()
            self._tokens = {}

    def _expire_tokens(self, now):
        while self._tokens:
            token = next(iter(self._tokens))
            if self._tokens[token] > now:
                break
            del self._tokens[token]

    def login(self, peer, password):
        with self._lock:
            if self._pin is None:
                return 503, None

            now = time.monotonic()
            cutoff = now - self.attempt_window
            while self._failures and self._failures[0][0] <= cutoff:
                self._failures.popleft()
            peer_failures = sum(address == peer for _, address in self._failures)
            if peer_failures >= self.max_peer_failures:
                return 429, None

            if len(self._failures) >= self.max_share_failures:
                return 429, None

            if not re.fullmatch(r"[0-9]{4}", password) or not hmac.compare_digest(
                password, self._pin
            ):
                self._failures.append((now, peer))
                locked = (
                    peer_failures + 1 >= self.max_peer_failures
                    or len(self._failures) >= self.max_share_failures
                )
                return (429 if locked else 403), None

            self._expire_tokens(now)
            if len(self._tokens) >= self.max_tokens:
                return 429, None
            token = secrets.token_urlsafe(32)
            self._tokens[token] = now + self.token_lifetime
            return 303, token

    def authorizes(self, token):
        with self._lock:
            now = time.monotonic()
            self._expire_tokens(now)
            return self._tokens.get(token, 0) > now
