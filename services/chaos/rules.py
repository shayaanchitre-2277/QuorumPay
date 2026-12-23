"""Chaos rule engine, deterministic seeded fault schedule, and event ring buffer.

SIMULATION ONLY: provides application-level fault injection rules for testing
and reproducible benchmarking.
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from common.db import utc_now_iso

VALID_ACTIONS = frozenset(
    {"partition", "delay_response", "drop_request", "drop_response", "duplicate"}
)
VALID_VERBS = frozenset({"prepare", "commit", "abort", "apply", "any"})


def extract_verb(path: str) -> str:
    """Extract logical payment verb from a proxied URL path."""
    lowered = path.lower().strip("/")
    segments = [seg for seg in lowered.split("/") if seg]
    for seg in reversed(segments):
        if seg in ("prepare", "commit", "abort", "apply"):
            return seg
    return "any"


@dataclass
class FaultRule:
    id: str
    action: str
    source: str | None = None
    target: str | None = None
    verb: str = "any"
    between: list[str] | None = None
    ms: int | None = None
    times: int | None = None
    count: int | None = None
    ttl_s: float | None = None
    expires_at: float | None = None
    created_at: str = field(default_factory=utc_now_iso)
    hits: int = 0

    def is_expired(self, now_mono: float) -> bool:
        if self.expires_at is not None and now_mono >= self.expires_at:
            return True
        if self.count is not None and self.count <= 0:
            return True
        return False

    def matches(self, *, source: str, target: str, verb: str) -> bool:
        src = source.lower()
        tgt = target.lower()
        vb = verb.lower()

        if self.action == "partition" and self.between and len(self.between) == 2:
            a, b = self.between[0].lower(), self.between[1].lower()
            pair_match = (src == a and tgt == b) or (src == b and tgt == a)
            if not pair_match:
                return False
            return self.verb == "any" or self.verb == vb

        if self.source and self.source != "any" and src != self.source:
            return False
        if self.target and self.target != "any" and tgt != self.target:
            return False
        if self.verb != "any" and vb != self.verb:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        remaining_ttl: float | None = None
        if self.expires_at is not None:
            remaining_ttl = round(max(0.0, self.expires_at - time.monotonic()), 3)
        return {
            "id": self.id,
            "action": self.action,
            "source": self.source,
            "target": self.target,
            "verb": self.verb,
            "between": list(self.between) if self.between else None,
            "ms": self.ms,
            "times": self.times,
            "count": self.count,
            "ttl_s": self.ttl_s,
            "remaining_ttl_s": remaining_ttl,
            "created_at": self.created_at,
            "hits": self.hits,
            "simulation_only": True,
        }


@dataclass
class FaultSchedule:
    enabled: bool = False
    seed: str = "1"
    drop_request_rate: float = 0.0
    drop_response_rate: float = 0.0
    delay_rate: float = 0.0
    delay_ms: int = 500

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "seed": self.seed,
            "drop_request_rate": self.drop_request_rate,
            "drop_response_rate": self.drop_response_rate,
            "delay_rate": self.delay_rate,
            "delay_ms": self.delay_ms,
            "simulation_only": True,
        }


def compute_schedule_bucket(
    *,
    seed: str,
    client_ref: str,
    leg: str,
    phase: str,
    attempt: str,
) -> float:
    """Return deterministic float in [0.0, 1.0) from SHA256(seed:client_ref:leg:phase:attempt)."""
    raw = f"{seed}:{client_ref}:{leg}:{phase}:{attempt}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    return int(digest[:8], 16) / 0x100000000


class RuleEngine:
    """Thread-safe container for chaos rules, seeded schedule, and event log."""

    def __init__(self, max_events: int = 500) -> None:
        self._lock = threading.Lock()
        self._rules: list[FaultRule] = []
        self._schedule = FaultSchedule()
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)

    def _prune_locked(self, now_mono: float) -> None:
        self._rules = [r for r in self._rules if not r.is_expired(now_mono)]

    def add_rule(self, spec: dict[str, Any]) -> dict[str, Any]:
        action = str(spec["action"]).lower()
        if action not in VALID_ACTIONS:
            raise ValueError(f"unsupported action: {action}")

        verb = str(spec.get("verb") or "any").lower()
        if verb not in VALID_VERBS:
            raise ValueError(f"unsupported verb: {verb}")

        between = spec.get("between")
        if action == "partition":
            if not between or len(between) != 2:
                raise ValueError("partition rule requires between: [nodeA, nodeB]")
            between = [str(between[0]).lower(), str(between[1]).lower()]

        ttl_s = float(spec["ttl_s"]) if spec.get("ttl_s") is not None else None
        if ttl_s is not None and ttl_s <= 0:
            raise ValueError("ttl_s must be > 0")

        count = int(spec["count"]) if spec.get("count") is not None else None
        if count is not None and count <= 0:
            raise ValueError("count must be > 0")

        ms = int(spec["ms"]) if spec.get("ms") is not None else None
        if action == "delay_response" and (ms is None or ms < 0):
            raise ValueError("delay_response requires non-negative ms")

        times = int(spec["times"]) if spec.get("times") is not None else None
        if action == "duplicate":
            times = max(1, times if times is not None else 2)

        source = str(spec["source"]).lower() if spec.get("source") else None
        target = str(spec["target"]).lower() if spec.get("target") else None
        expires_at = (time.monotonic() + ttl_s) if ttl_s is not None else None

        rule = FaultRule(
            id=uuid.uuid4().hex[:10],
            action=action,
            source=source,
            target=target,
            verb=verb,
            between=between,
            ms=ms,
            times=times,
            count=count,
            ttl_s=ttl_s,
            expires_at=expires_at,
        )
        with self._lock:
            self._prune_locked(time.monotonic())
            self._rules.append(rule)
            return rule.to_dict()

    def list_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked(time.monotonic())
            return [r.to_dict() for r in self._rules]

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.id != rule_id]
            return len(self._rules) < before

    def clear_rules(self) -> int:
        with self._lock:
            removed = len(self._rules)
            self._rules.clear()
            return removed

    def set_schedule(self, spec: dict[str, Any]) -> dict[str, Any]:
        drop_req = float(spec.get("drop_request_rate", 0.0))
        drop_resp = float(spec.get("drop_response_rate", 0.0))
        delay_rate = float(spec.get("delay_rate", 0.0))
        for name, val in (
            ("drop_request_rate", drop_req),
            ("drop_response_rate", drop_resp),
            ("delay_rate", delay_rate),
        ):
            if not (0.0 <= val <= 1.0):
                raise ValueError(f"{name} must be between 0.0 and 1.0")
        if drop_req + drop_resp + delay_rate > 1.0 + 1e-9:
            raise ValueError("sum of schedule fault rates must be <= 1.0")

        delay_ms = int(spec.get("delay_ms", 500))
        if delay_ms < 0:
            raise ValueError("delay_ms must be >= 0")

        with self._lock:
            self._schedule = FaultSchedule(
                enabled=bool(spec.get("enabled", True)),
                seed=str(spec.get("seed", "1")),
                drop_request_rate=drop_req,
                drop_response_rate=drop_resp,
                delay_rate=delay_rate,
                delay_ms=delay_ms,
            )
            return self._schedule.to_dict()

    def get_schedule(self) -> dict[str, Any]:
        with self._lock:
            return self._schedule.to_dict()

    def clear_schedule(self) -> dict[str, Any]:
        with self._lock:
            self._schedule = FaultSchedule()
            return self._schedule.to_dict()

    def match(
        self,
        *,
        source: str,
        target: str,
        verb: str,
        headers: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Evaluate active rules (then seeded schedule) and consume hit counts."""
        now_mono = time.monotonic()
        with self._lock:
            self._prune_locked(now_mono)

            # 1) Short-circuit on partition / drop_request first.
            for rule in self._rules:
                if rule.action in ("partition", "drop_request") and rule.matches(
                    source=source, target=target, verb=verb
                ):
                    rule.hits += 1
                    if rule.count is not None:
                        rule.count -= 1
                    snapshot = rule.to_dict()
                    snapshot["origin"] = "rule"
                    self._prune_locked(now_mono)
                    return [snapshot]

            # 2) Collect matching duplicate / delay_response / drop_response rules.
            matched: list[dict[str, Any]] = []
            seen_actions: set[str] = set()
            for rule in self._rules:
                if rule.action in seen_actions:
                    continue
                if rule.action in ("duplicate", "delay_response", "drop_response") and rule.matches(
                    source=source, target=target, verb=verb
                ):
                    rule.hits += 1
                    if rule.count is not None:
                        rule.count -= 1
                    snapshot = rule.to_dict()
                    snapshot["origin"] = "rule"
                    matched.append(snapshot)
                    seen_actions.add(rule.action)

            if matched:
                self._prune_locked(now_mono)
                return matched

            # 3) Fall back to deterministic seeded schedule if enabled.
            sched = self._schedule
            if sched.enabled:
                lowered_hdrs = {k.lower(): v for k, v in headers.items()}
                client_ref = lowered_hdrs.get("x-client-ref", "")
                leg = lowered_hdrs.get("x-leg", target)
                attempt = lowered_hdrs.get("x-attempt", "1")
                u = compute_schedule_bucket(
                    seed=sched.seed,
                    client_ref=client_ref,
                    leg=leg,
                    phase=verb,
                    attempt=attempt,
                )
                if u < sched.drop_request_rate:
                    return [
                        {
                            "id": f"sched:{sched.seed}",
                            "action": "drop_request",
                            "origin": "schedule",
                            "bucket": round(u, 6),
                            "client_ref": client_ref,
                            "leg": leg,
                            "phase": verb,
                            "attempt": attempt,
                        }
                    ]
                if u < sched.drop_request_rate + sched.drop_response_rate:
                    return [
                        {
                            "id": f"sched:{sched.seed}",
                            "action": "drop_response",
                            "origin": "schedule",
                            "bucket": round(u, 6),
                            "client_ref": client_ref,
                            "leg": leg,
                            "phase": verb,
                            "attempt": attempt,
                        }
                    ]
                if u < sched.drop_request_rate + sched.drop_response_rate + sched.delay_rate:
                    return [
                        {
                            "id": f"sched:{sched.seed}",
                            "action": "delay_response",
                            "ms": sched.delay_ms,
                            "origin": "schedule",
                            "bucket": round(u, 6),
                            "client_ref": client_ref,
                            "leg": leg,
                            "phase": verb,
                            "attempt": attempt,
                        }
                    ]

            return []

    def record_event(self, event: dict[str, Any]) -> None:
        entry = {"ts": utc_now_iso(), **event}
        with self._lock:
            self._events.append(entry)

    def list_events(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._events)
        return items[-limit:] if limit > 0 else items

    def clear_events(self) -> int:
        with self._lock:
            removed = len(self._events)
            self._events.clear()
            return removed
