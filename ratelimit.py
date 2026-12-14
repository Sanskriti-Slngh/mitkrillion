"""Per-address request limits, kept in memory (nothing about visitors is written to disk).

Each rule allows `count` requests per `seconds` from one address. A restart clears the counters,
which is fine: the limits stop floods, not determined people with many addresses.
"""
from __future__ import annotations

import collections
import threading
import time

RULES = {
    'api': (300, 60),                 # any /api request: 5 a second on average
    'new-game': (6, 86400),           # new player ids starting today's game
    'round': (120, 600),              # rounds started
    'answer': (300, 600),             # answers typed
    'suggest': (20, 3600),
    'vote': (120, 3600),
    'code-email': (5, 3600),          # MIT verification emails asked for
    'code-check': (30, 3600),
    'profile': (30, 3600),            # profile saves and deletes
}
GLOBAL_RULES = {
    'code-email': (250, 86400),       # all verification emails together: Gmail allows about 500 a day
}


class Limiter:
    def __init__(self, rules=RULES, global_rules=GLOBAL_RULES, clock=time.monotonic):
        self.rules, self.global_rules, self.clock = rules, global_rules, clock
        self.hits = collections.defaultdict(collections.deque)
        self.lock = threading.Lock()

    def _take(self, key, count, seconds, now):
        recent = self.hits[key]
        while recent and recent[0] <= now - seconds:
            recent.popleft()
        if len(recent) >= count:
            return False
        recent.append(now)
        return True

    def allow(self, rule, address):
        """True if `address` may make one more `rule` request now (and counts it)."""
        now = self.clock()
        with self.lock:
            if rule in self.global_rules:
                count, seconds = self.global_rules[rule]
                recent = self.hits[('*', rule)]
                while recent and recent[0] <= now - seconds:
                    recent.popleft()
                if len(recent) >= count:
                    return False
            count, seconds = self.rules[rule]
            if not self._take((address, rule), count, seconds, now):
                return False
            if rule in self.global_rules:
                self.hits[('*', rule)].append(now)
            if len(self.hits) > 50000:   # forget idle addresses
                for key in [k for k, v in self.hits.items() if not v or v[-1] < now - 86400]:
                    del self.hits[key]
            return True
