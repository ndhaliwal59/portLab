"""A shared ledger across writer, fixer, and reviewer sessions."""
from dataclasses import dataclass
import json


class BudgetExceeded(RuntimeError):
    pass


def tokens(usage):
    return sum(usage.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))


def cost(usage, pricing):
    return sum(usage.get(field, 0) * pricing[rate] for field, rate in (
        ("input_tokens", "input"), ("output_tokens", "output"),
        ("cache_creation_input_tokens", "cache_write"), ("cache_read_input_tokens", "cache_read"))) / 1_000_000


@dataclass
class Budget:
    limits: dict
    turns: int = 0
    used_tokens: int = 0
    used_cost: float = 0.0

    @classmethod
    def restore(cls, limits, events):
        ledger = cls(limits)
        settled = {e["payload"]["reservation"] for e in events if e["kind"] == "usage"}
        for e in events:
            p = e["payload"]
            if e["kind"] == "reservation":
                ledger.turns += 1
                if p["id"] not in settled:
                    ledger.used_tokens += p["tokens"]
                    ledger.used_cost += p["cost"]
            elif e["kind"] == "usage":
                ledger.used_tokens += p["tokens"]
                ledger.used_cost += p["cost"]
        return ledger

    def reserve(self, payload, pricing):
        # Conservative byte bound plus room for provider/tool framing. Cache
        # misses are priced as writes, never assumed to be cheap cache hits.
        inputs = len(json.dumps(payload, ensure_ascii=False).encode()) + 8192
        output = payload["max_tokens"]
        amount = (inputs * max(pricing["input"], pricing["cache_write"]) + output * pricing["output"]) / 1_000_000
        count = inputs + output
        max_tokens = self.limits.get("max_tokens")
        max_turns = self.limits.get("max_turns")
        max_cost = self.limits.get("max_cost_usd")
        if ((max_turns is not None and self.turns >= max_turns) or
                (max_tokens is not None and self.used_tokens + count > max_tokens) or
                (max_cost is not None and self.used_cost + amount > max_cost)):
            raise BudgetExceeded("task turn, token, or cost budget cannot cover next request")
        self.turns += 1
        self.used_tokens += count
        self.used_cost += amount
        return {"tokens": count, "cost": amount}

    def settle(self, reservation, usage, pricing):
        actual = {"tokens": tokens(usage), "cost": cost(usage, pricing)}
        self.used_tokens += actual["tokens"] - reservation["tokens"]
        self.used_cost += actual["cost"] - reservation["cost"]
        return actual
