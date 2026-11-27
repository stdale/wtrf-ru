"""Public aircraft-database lookups with caching and rate limiting.

An aircraft is considered *known* as soon as any provider returns a record
with a registration, type or owner.  It is considered *unknown* (and gets
flagged) only when every provider that answered said "not found".  Network
errors never cause a flag: those lookups are retried with back-off.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Protocol

from . import __version__
from .icao import country_for, us_n_number

log = logging.getLogger(__name__)

USER_AGENT = f"adsbflag/{__version__} (personal ADS-B receiver)"

FOUND, NOT_FOUND, ERROR = "found", "not_found", "error"


@dataclass
class ProviderResult:
    provider: str
    status: str  # found | not_found | error
    info: dict = field(default_factory=dict)
    error: str | None = None


@dataclass
class LookupOutcome:
    icao: str
    status: str  # known | unknown | error | unchecked
    results: list[ProviderResult]
    checked_at: float
    info: dict = field(default_factory=dict)  # merged info from the found provider(s)
    from_cache: bool = False

    def to_dict(self) -> dict:
        return {
            "icao": self.icao,
            "status": self.status,
            "checked_at": self.checked_at,
            "info": self.info,
            "results": [r.__dict__ for r in self.results],
        }


class Provider(Protocol):
    name: str
    min_interval: float

    def lookup(self, icao: str) -> ProviderResult: ...


# --------------------------------------------------------------------------- HTTP helpers


class HttpStatusError(Exception):
    def __init__(self, code: int, body: str, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {code}")
        self.code, self.body, self.retry_after = code, body, retry_after


def http_get_json(url: str, timeout: float = 10.0, headers: dict | None = None) -> tuple[int, object]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                               **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(body) if body.strip() else None)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        ra = exc.headers.get("Retry-After") if exc.headers else None
        try:
            retry_after = float(ra) if ra else None
        except ValueError:
            retry_after = None
        try:
            parsed = json.loads(body) if body.strip() else None
        except ValueError:
            parsed = body
        if exc.code == 404:
            return 404, parsed
        raise HttpStatusError(exc.code, body[:200], retry_after) from None


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", "n/a", "N/A", "Unknown", "unknown")}


def _has_identity(info: dict) -> bool:
    return any(info.get(k) for k in ("registration", "type", "icao_type", "manufacturer", "owner", "model"))


# --------------------------------------------------------------------------- providers


class AdsbdbProvider:
    """https://www.adsbdb.com  (free, no key)."""

    name = "adsbdb"
    min_interval = 1.0

    def __init__(self, getter: Callable = http_get_json, base: str = "https://api.adsbdb.com/v0") -> None:
        self.get, self.base = getter, base

    def lookup(self, icao: str) -> ProviderResult:
        code, data = self.get(f"{self.base}/aircraft/{icao.upper()}")
        if code == 404 or not isinstance(data, dict) or not isinstance(data.get("response"), dict):
            return ProviderResult(self.name, NOT_FOUND)
        ac = data["response"].get("aircraft") or {}
        info = _clean({
            "registration": ac.get("registration"),
            "type": ac.get("type"),
            "icao_type": ac.get("icao_type"),
            "manufacturer": ac.get("manufacturer"),
            "owner": ac.get("registered_owner"),
            "country": ac.get("registered_owner_country_name"),
            "operator_code": ac.get("registered_owner_operator_flag_code"),
            "photo": ac.get("url_photo_thumbnail"),
        })
        return ProviderResult(self.name, FOUND if _has_identity(info) else NOT_FOUND, info)


class HexdbProvider:
    """https://hexdb.io  (free, no key)."""

    name = "hexdb"
    min_interval = 1.0

    def __init__(self, getter: Callable = http_get_json, base: str = "https://hexdb.io/api/v2") -> None:
        self.get, self.base = getter, base

    def lookup(self, icao: str) -> ProviderResult:
        code, data = self.get(f"{self.base}/aircraft/{icao.upper()}")
        if code == 404 or not isinstance(data, dict) or "error" in data:
            return ProviderResult(self.name, NOT_FOUND)
        info = _clean({
            "registration": data.get("registration") or data.get("Registration"),
            "type": data.get("type") or data.get("Type"),
            "icao_type": data.get("icao_type_code") or data.get("ICAOTypeCode"),
            "manufacturer": data.get("manufacturer") or data.get("Manufacturer"),
            "owner": data.get("registered_owner") or data.get("RegisteredOwners"),
            "operator_code": data.get("operator_flag_code") or data.get("OperatorFlagCode"),
        })
        return ProviderResult(self.name, FOUND if _has_identity(info) else NOT_FOUND, info)


class OpenSkyProvider:
    """OpenSky Network aircraft metadata (may require an account; errors are tolerated)."""

    name = "opensky"
    min_interval = 5.0

    def __init__(self, getter: Callable = http_get_json,
                 base: str = "https://opensky-network.org/api/metadata/aircraft/icao",
                 token: str | None = None) -> None:
        self.get, self.base, self.token = getter, base, token

    def lookup(self, icao: str) -> ProviderResult:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        if headers:
            code, data = self.get(f"{self.base}/{icao.lower()}", headers=headers)
        else:
            code, data = self.get(f"{self.base}/{icao.lower()}")
        if code == 404 or not isinstance(data, dict):
            return ProviderResult(self.name, NOT_FOUND)
        info = _clean({
            "registration": data.get("registration"),
            "type": data.get("model"),
            "icao_type": data.get("typecode"),
            "manufacturer": data.get("manufacturerName"),
            "owner": data.get("owner") or data.get("operator"),
            "operator_code": data.get("operatorIcao"),
            "serial": data.get("serialNumber"),
        })
        return ProviderResult(self.name, FOUND if _has_identity(info) else NOT_FOUND, info)


class FaaProvider:
    """Offline FAA releasable-aircraft database (only covers US addresses)."""

    name = "faa"
    min_interval = 0.0

    def __init__(self, faa_db) -> None:
        self.db = faa_db

    def applies(self, icao: str) -> bool:
        return us_n_number(icao) is not None

    def lookup(self, icao: str) -> ProviderResult:
        rec = self.db.get(icao)
        if rec is None:
            return ProviderResult(self.name, NOT_FOUND)
        return ProviderResult(self.name, FOUND, _clean(rec))


class StaticProvider:
    """Offline provider backed by a dict (used by tests and ``--providers demo``)."""

    min_interval = 0.0

    def __init__(self, records: dict[str, dict], name: str = "static") -> None:
        self.records = {k.upper(): v for k, v in records.items()}
        self.name = name

    def lookup(self, icao: str) -> ProviderResult:
        rec = self.records.get(icao.upper())
        if rec is None:
            return ProviderResult(self.name, NOT_FOUND)
        return ProviderResult(self.name, FOUND, dict(rec))


DEMO_RECORDS = {
    "4840D6": {"registration": "PH-BXL", "type": "Boeing 737-800 (demo)"},
    "A835AF": {"registration": "N628TS", "type": "demo record"},
    "C06F86": {"registration": "C-FIVK", "type": "demo record"},
    "400F01": {"registration": "G-DEMO", "type": "demo record"},
}


# --------------------------------------------------------------------------- rate limiting


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self._next: dict[str, float] = {}
        self.clock, self.sleep = clock, sleep

    def wait(self, name: str, min_interval: float) -> None:
        now = self.clock()
        due = self._next.get(name, 0.0)
        if due > now:
            self.sleep(due - now)
            now = due
        self._next[name] = now + min_interval

    def penalize(self, name: str, seconds: float) -> None:
        self._next[name] = max(self._next.get(name, 0.0), self.clock() + seconds)

    def blocked_for(self, name: str) -> float:
        return max(0.0, self._next.get(name, 0.0) - self.clock())


# --------------------------------------------------------------------------- service


class LookupService:
    """Resolves ICAO addresses against the cache and the public providers."""

    FOUND_TTL = 30 * 86400
    NOT_FOUND_TTL = 86400

    def __init__(self, providers: list, store=None, limiter: RateLimiter | None = None,
                 clock: Callable[[], float] = time.time, max_provider_wait: float = 60.0) -> None:
        self.providers = providers
        self.store = store
        self.limiter = limiter or RateLimiter()
        self.clock = clock
        self.max_provider_wait = max_provider_wait
        self._failures: dict[str, int] = {}
        self.stats = {"lookups": 0, "cache_hits": 0, "http": 0, "errors": 0}

    def cached(self, icao: str) -> LookupOutcome | None:
        if self.store is None:
            return None
        row = self.store.get_lookup(icao)
        if row is None:
            return None
        age = self.clock() - row["checked_at"]
        ttl = self.FOUND_TTL if row["status"] == "known" else self.NOT_FOUND_TTL
        if row["status"] == "error" or age > ttl:
            return None
        results = [ProviderResult(**r) for r in row.get("results", [])]
        self.stats["cache_hits"] += 1
        return LookupOutcome(icao, row["status"], results, row["checked_at"], row.get("info", {}), True)

    def resolve(self, icao: str, use_cache: bool = True) -> LookupOutcome:
        icao = icao.upper()
        self.stats["lookups"] += 1
        if use_cache:
            hit = self.cached(icao)
            if hit is not None:
                return hit

        results: list[ProviderResult] = []
        for p in self.providers:
            if hasattr(p, "applies") and not p.applies(icao):
                continue
            if self._failures.get(p.name, 0) >= 10 and self.limiter.blocked_for(p.name) > 0:
                results.append(ProviderResult(p.name, ERROR, error="provider temporarily disabled"))
                continue
            if self.limiter.blocked_for(p.name) > self.max_provider_wait:
                results.append(ProviderResult(p.name, ERROR, error="rate limited"))
                continue
            self.limiter.wait(p.name, p.min_interval)
            try:
                self.stats["http"] += 1
                res = p.lookup(icao)
                self._failures[p.name] = 0
            except HttpStatusError as exc:
                res = ProviderResult(p.name, ERROR, error=str(exc))
                self._note_failure(p.name, exc.retry_after or (60.0 if exc.code == 429 else 0.0))
            except Exception as exc:  # noqa: BLE001 - network errors of all kinds
                res = ProviderResult(p.name, ERROR, error=f"{type(exc).__name__}: {exc}")
                self._note_failure(p.name, 0.0)
            results.append(res)
            if res.status == FOUND:
                break  # one public record is enough to ignore this aircraft

        outcome = self._decide(icao, results)
        if self.store is not None and outcome.status in ("known", "unknown"):
            self.store.put_lookup(outcome)
        return outcome

    def _note_failure(self, name: str, backoff: float) -> None:
        self.stats["errors"] += 1
        n = self._failures.get(name, 0) + 1
        self._failures[name] = n
        backoff = max(backoff, min(600.0, 2.0 ** min(n, 9)))
        self.limiter.penalize(name, backoff)

    def _decide(self, icao: str, results: list[ProviderResult]) -> LookupOutcome:
        now = self.clock()
        if not results:
            # No provider applies (e.g. --offline without an FAA database): cannot judge.
            return LookupOutcome(icao, "unchecked", results, now,
                                 _clean({"country_hint": country_for(icao), "n_number_hint": us_n_number(icao)}))
        found = [r for r in results if r.status == FOUND]
        if found:
            info: dict = {}
            for r in found:
                for k, v in r.info.items():
                    info.setdefault(k, v)
            info["source"] = found[0].provider
            return LookupOutcome(icao, "known", results, now, info)
        definitive = [r for r in results if r.status == NOT_FOUND]
        errors = [r for r in results if r.status == ERROR]
        hints = _clean({"country_hint": country_for(icao), "n_number_hint": us_n_number(icao)})
        if definitive and not errors:
            return LookupOutcome(icao, "unknown", results, now, hints)
        return LookupOutcome(icao, "error", results, now, hints)


class LookupWorker:
    """Background thread: deduplicates requests and retries errors with back-off."""

    RETRY_DELAYS = (30.0, 120.0, 600.0, 1800.0)

    def __init__(self, service: LookupService, on_result: Callable[[LookupOutcome], None],
                 flag_after_errors: bool = True) -> None:
        self.service = service
        self.on_result = on_result
        self.flag_after_errors = flag_after_errors
        self._q: queue.PriorityQueue = queue.PriorityQueue()
        self._pending: set[str] = set()
        self._attempts: dict[str, int] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="lookup", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._q.put((0.0, ""))
        self._thread.join(timeout=5)

    def submit(self, icao: str, delay: float = 0.0) -> bool:
        with self._lock:
            if icao in self._pending:
                return False
            self._pending.add(icao)
        self._q.put((time.time() + delay, icao))
        return True

    def pending(self) -> int:
        return len(self._pending)

    def _run(self) -> None:
        while not self._stop.is_set():
            due, icao = self._q.get()
            if not icao:
                continue
            wait = due - time.time()
            if wait > 0:
                # Not due yet: put back and sleep a little (new items may be due sooner).
                self._q.put((due, icao))
                self._stop.wait(min(wait, 1.0))
                continue
            try:
                outcome = self.service.resolve(icao)
            except Exception:  # noqa: BLE001
                log.exception("lookup of %s crashed", icao)
                outcome = LookupOutcome(icao, "error", [], time.time())
            with self._lock:
                self._pending.discard(icao)
            if outcome.status == "error":
                n = self._attempts.get(icao, 0)
                self._attempts[icao] = n + 1
                if n < len(self.RETRY_DELAYS):
                    self.submit(icao, self.RETRY_DELAYS[n])
                elif self.flag_after_errors and any(r.status == NOT_FOUND for r in outcome.results):
                    outcome.status = "unknown"
                    outcome.info["partial"] = True
            else:
                self._attempts.pop(icao, None)
            try:
                self.on_result(outcome)
            except Exception:  # noqa: BLE001
                log.exception("lookup result handler failed")
