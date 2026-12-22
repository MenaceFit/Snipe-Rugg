"""JSON-RPC client for EVM chains, built for free public endpoints.

Small chains are reachable without an API key, but every public node has its own
undocumented limits (measured on live chains: `eth_getLogs` ranges from 100 to
50,000+ blocks, batches from 10 to 100+ calls, very different rate limits). So
nothing here is hard-coded per chain; each endpoint's limits are *learned* from
its own error messages and remembered:

- request rate: additive increase, multiplicative decrease on a 429;
- log range: grows until the node refuses, then settles on the limit it states;
- batch size: halves when the node refuses a batch;
- batch price: some nodes count a batch as one request, others count its calls.

An endpoint is only used after its `eth_chainId` matches the chain it is
supposed to serve, because the URLs come from a public community list.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import math
import random
import re
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import httpx
import orjson

from snipe_rugg.evm.abi import MULTICALL3_ADDRESS, decode_aggregate3, encode_aggregate3

logger = logging.getLogger(__name__)

INITIAL_LOG_SPAN = 10_000
MAX_LOG_SPAN = 100_000
INITIAL_BATCH_SIZE = 50
# Limits public nodes actually use, tried in turn when a refusal doesn't state one.
_COMMON_SPANS = (50_000, 30_000, 20_000, 10_000, 5_000, 2_000, 1_000, 500, 250, 100, 50, 10, 1)
MULTICALL_CHUNK = 150
MIN_RATE = 0.5
SECOND_CHANCE = 900.0
"""Seconds before a node that was unreachable or refused access is tried again."""
_INTRODUCTIONS = 3
_INTRODUCTION_SECONDS = 8.0
"""Saying which chain it serves costs a node nothing: one that takes longer isn't worth waiting for."""
_ERROR_LABELS = 40


class EvmRpcError(Exception):
    """The node answered with an error that retrying elsewhere did not fix."""


class NoUsableEndpoint(EvmRpcError):
    """No configured endpoint for this chain can serve the request."""


class FilterTooLarge(EvmRpcError):
    """The node accepts fewer addresses or topics per log query than were given."""


class ErrorKind(StrEnum):
    RATE_LIMIT = "rate_limit"
    LOG_RANGE = "log_range"
    LOG_RESULTS = "log_results"
    NEEDS_ADDRESS = "needs_address"
    NO_HISTORY = "no_history"
    FILTER_SIZE = "filter_size"
    BATCH_SIZE = "batch_size"
    OTHER = "other"


_NEEDS_ADDRESS = re.compile(r"specify an address|address (?:is|are) required|must (?:include|specify|provide).{0,20}address", re.IGNORECASE)
_NO_HISTORY = re.compile(
    r"archive|pruned|missing trie node|history (?:is )?not available|historical (?:state|data)"
    r"|recent blocks|unknown state|no state available|insufficient changesets",
    re.IGNORECASE,
)
_RATE = re.compile(
    r"rate.?limit|too many requests|request limit|requests? (?:per|/)|/ ?sec|per second|throttl|quota|capacity|^limit exceeded$",
    re.IGNORECASE,
)
_BATCH = re.compile(r"batch", re.IGNORECASE)
_FILTER = re.compile(
    r"too many (?:topics|addresses)|topics (?:can contain|per)|parameter 'topics'|condition expanded|addresses.{0,30}(?:limit|max|exceed)",
    re.IGNORECASE,
)
_RESULTS = re.compile(
    r"more than [\d,]+ (?:results|logs)|(?:logs|results) matched|response size|too many (?:results|logs)"
    r"|(?:logs|results).{0,30}exceed|result set|time[d]? ?out|response (?:is )?too large",
    re.IGNORECASE,
)
_RANGE = re.compile(r"range|span|too many blocks|block.{0,20}(?:limit|max)", re.IGNORECASE)
_NUMBER = re.compile(r"\d[\d,]*(?:\s?[kK]\b)?")


def classify_error(code: Any, message: str) -> ErrorKind:
    """What an RPC error means for *how to retry*. Codes are not standardised
    across providers (-32005 alone means three different things), so the wording
    decides and the code is only a tie-breaker."""
    if _NEEDS_ADDRESS.search(message):
        return ErrorKind.NEEDS_ADDRESS
    if _NO_HISTORY.search(message):
        return ErrorKind.NO_HISTORY
    if code == 429 or _RATE.search(message):
        return ErrorKind.RATE_LIMIT
    if _BATCH.search(message):
        return ErrorKind.BATCH_SIZE
    if _FILTER.search(message):
        return ErrorKind.FILTER_SIZE
    if _RESULTS.search(message):
        return ErrorKind.LOG_RESULTS
    if _RANGE.search(message):
        return ErrorKind.LOG_RANGE
    return ErrorKind.OTHER


def stated_limit(message: str, requested: int) -> int | None:
    """The block-range limit a node mentions in its refusal, if any. Block
    numbers and the refused span itself also appear in these messages, so only
    values below what was requested count, and the smallest one is the limit."""
    found: list[int] = []
    for match in _NUMBER.findall(message):
        text = match.replace(",", "").strip()
        value = int(text[:-1].strip()) * 1000 if text[-1] in "kK" else int(text)
        if 10 <= value < requested:
            found.append(value)
    return min(found) if found else None


@dataclass
class Endpoint:
    url: str
    rate: float = 6.0
    max_rate: float = 20.0
    max_span: int = INITIAL_LOG_SPAN
    span_settled: bool = False
    batch_size: int = INITIAL_BATCH_SIZE
    batch_ceiling: int = INITIAL_BATCH_SIZE
    counts_calls: bool = False  # its rate limit applies to each call of a batch
    verified: bool = False
    disabled_reason: str | None = None
    disabled_until: float = 0.0
    open_logs: bool = True
    old_state: bool = True  # balances and code as of an old block, not just logs
    history_floor: int = 0  # refuses blocks up to this one (a node that prunes old data)
    next_slot: float = 0.0
    cooldown_until: float = 0.0
    strikes: int = 0
    calls: int = 0
    throttled: int = 0

    @property
    def host(self) -> str:
        """Host only: a user-supplied URL may carry an API key in its path."""
        return urlsplit(self.url).hostname or "?"

    def disable(self, reason: str, until: float) -> None:
        self.disabled_reason, self.disabled_until, self.verified = reason, until, False

    def is_usable(self, now: float) -> bool:
        if self.disabled_reason is not None and now >= self.disabled_until:
            self.disabled_reason, self.strikes = None, 0  # its chain id gets checked again
        return self.disabled_reason is None

    def ready_at(self, now: float) -> float:
        return max(now, self.next_slot, self.cooldown_until)

    def finish_estimate(self, now: float, span: int) -> float:
        """When this endpoint would be done serving a log range of `span` blocks."""
        return self.ready_at(now) + -(-span // self.max_span) / self.rate

    def reserve(self, now: float, cost: float) -> float:
        start = self.ready_at(now)
        self.next_slot = start + cost / self.rate
        return start

    def succeeded(self) -> None:
        self.strikes = 0
        self.rate = min(self.max_rate, self.rate + 0.1)

    def throttle(self, now: float, retry_after: float | None) -> None:
        self.throttled += 1
        if now < self.cooldown_until:
            return  # already slowed down for this burst; don't punish every in-flight request
        self.strikes += 1
        self.rate = max(MIN_RATE, self.rate * 0.6)
        pause = retry_after if retry_after else min(30.0, 0.8 * 2 ** (self.strikes - 1))
        self.cooldown_until = now + pause

    def fail(self, now: float) -> None:
        self.strikes += 1
        self.cooldown_until = max(self.cooldown_until, now + min(15.0, 2.0 ** (self.strikes - 1)))

    def learn_span(self, refused: int, limit: int | None) -> None:
        self.max_span = limit or next((s for s in _COMMON_SPANS if s < refused), 1)
        self.span_settled = True  # never probe upwards again: the ceiling is now known

    def refuse_batch(self, size: int, answered: int = 0) -> None:
        """A batch of `size` was too much; `answered` of it got through."""
        self.batch_ceiling = max(1, min(self.batch_ceiling, size - 1))
        self.batch_size = max(1, min(self.batch_ceiling, answered or size // 2))

    def batch_cost(self, size: int) -> float:
        return float(size) if self.counts_calls else max(1.0, size / 10)

    def accept_batch(self, size: int) -> None:
        if size >= self.batch_size:
            self.batch_size = min(self.batch_ceiling, self.batch_size + 1 + self.batch_size // 8)

    def grow_span(self, served: int) -> None:
        if not self.span_settled and served >= self.max_span:
            self.max_span = min(MAX_LOG_SPAN, self.max_span * 2)
            self.span_settled = self.max_span >= MAX_LOG_SPAN


class _NodeError(Exception):
    def __init__(self, kind: ErrorKind, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retry_after = retry_after


@dataclass(slots=True, frozen=True)
class BlockHeader:
    number: int
    timestamp: int


@dataclass
class RpcStats:
    requests: int = 0
    throttled: int = 0
    errors: dict[str, int] = field(default_factory=dict)


class EvmRpc:
    def __init__(
        self,
        urls: Sequence[str],
        *,
        chain_id: int | None = None,
        client: httpx.AsyncClient | None = None,
        connect: Callable[[], httpx.AsyncClient] = httpx.AsyncClient,
        max_attempts: int = 8,
        initial_rate: float = 6.0,
        max_rate: float = 20.0,
    ) -> None:
        """`client` is used as it is and never closed here. Without one, `connect`
        makes one whenever it is needed."""
        if not urls:
            raise ValueError("EvmRpc needs at least one RPC URL")
        self._endpoints = [Endpoint(url, rate=initial_rate, max_rate=max_rate) for url in dict.fromkeys(urls)]
        self._chain_id = chain_id
        self._given = client
        self._connect = connect
        self._own: httpx.AsyncClient | None = None
        self._max_attempts = max_attempts
        self._ids = itertools.count(1)
        self._introductions: dict[str, asyncio.Task[None]] = {}
        self._has_multicall: bool | None = None
        self.stats = RpcStats()

    @property
    def endpoints(self) -> list[Endpoint]:
        return self._endpoints

    @property
    def log_span(self) -> int:
        """Blocks of logs the best endpoint returns in one call, as learned so far."""
        return max((e.max_span for e in self._endpoints if e.disabled_reason is None and e.open_logs), default=1)

    async def aclose(self) -> None:
        """Close the connections. What was learned about the nodes is kept, and the
        next call opens new ones."""
        unfinished = list(self._introductions.values())
        for introduction in unfinished:
            introduction.cancel()
        await asyncio.gather(*unfinished, return_exceptions=True)
        own, self._own = self._own, None
        if own is not None:
            await own.aclose()

    def describe_endpoints(self) -> str:
        """Why each endpoint can or can't be used, for error messages and /doctor."""
        return "; ".join(
            f"{e.host}: "
            + (
                e.disabled_reason
                or ("refuses log queries without an address" if not e.open_logs else "")
                or ("no old history" if e.history_floor else "")
                or ("no old state" if not e.old_state else "")
                or "ok"
            )
            for e in self._endpoints
        )

    # -- endpoint selection -------------------------------------------------

    async def _pick(
        self, *, open_logs: bool = False, block: int | None = None, span: int = 1, old_state: bool = False
    ) -> Endpoint:
        """The endpoint that would be done soonest among those able to serve this
        request: right chain, log queries without an address, old enough history.
        `span` is the number of blocks of logs wanted: a node accepting 100 times
        more blocks per call is worth waiting for."""
        patient = True
        while True:
            now = self._now()
            usable = [
                e
                for e in self._endpoints
                if e.is_usable(now)
                and (e.open_logs or not open_logs)
                and (block is None or block > e.history_floor)
                and (e.old_state or not old_state)
            ]
            if not usable:
                raise NoUsableEndpoint(f"no usable RPC endpoint ({self.describe_endpoints()})")
            # The new ones are asked all at once: one that never answers must not hold the others up.
            introductions = [self._introduce(e) for e in usable if not e.verified]
            known = [e for e in usable if e.verified]
            best = min(known, key=lambda e: e.finish_estimate(now, span)) if known else None
            pause = best.ready_at(now) - now if best else None
            if best and not (pause and introductions and patient):
                return best
            # Either nobody is known yet, or the best one is busy: another may be ready before it.
            await asyncio.wait(introductions, timeout=pause, return_when=asyncio.FIRST_COMPLETED)
            patient = False

    def _introduce(self, endpoint: Endpoint) -> asyncio.Task[None]:
        if endpoint.url not in self._introductions:
            introduction = asyncio.create_task(self._verify(endpoint))
            introduction.add_done_callback(lambda _: self._introductions.pop(endpoint.url, None))
            self._introductions[endpoint.url] = introduction
        return self._introductions[endpoint.url]

    async def _verify(self, endpoint: Endpoint) -> None:
        """Check that it serves the right chain; it ends up verified or disabled."""
        for attempt in range(_INTRODUCTIONS):
            try:
                async with asyncio.timeout(_INTRODUCTION_SECONDS):
                    reported = int(await self._send(endpoint, "eth_chainId", []), 16)
            except (_NodeError, httpx.HTTPError, TimeoutError, ValueError, TypeError) as exc:
                endpoint.fail(self._now())
                if endpoint.disabled_reason is not None:
                    return  # it said no: asking again won't help
                if attempt == _INTRODUCTIONS - 1:
                    endpoint.disable(f"unreachable ({type(exc).__name__})", self._now() + SECOND_CHANCE)
                continue
            if self._chain_id is not None and reported != self._chain_id:
                endpoint.disable(f"serves chain {reported}, expected {self._chain_id}", math.inf)
                logger.warning(
                    "rpc_wrong_chain",
                    extra={"fields": {"host": endpoint.host, "expected": self._chain_id, "reported": reported}},
                )
                return
            endpoint.verified = True
            endpoint.succeeded()
            return

    # -- transport ----------------------------------------------------------

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    async def _post(self, endpoint: Endpoint, payload: Any, cost: float) -> Any:
        now = self._now()
        wait = endpoint.reserve(now, cost) - now
        if wait > 0:
            await asyncio.sleep(wait)
        endpoint.calls += 1
        self.stats.requests += 1
        client = self._given or self._own
        if client is None:
            client = self._own = self._connect()
        response = await client.post(
            endpoint.url, content=orjson.dumps(payload), headers={"Content-Type": "application/json"}
        )
        # Several providers put a normal JSON-RPC error in a 400/413 body, so the
        # body is read first and the status only matters when there isn't one.
        try:
            body = orjson.loads(response.content)
        except orjson.JSONDecodeError:
            body = None
        if response.status_code == 429:
            raise _NodeError(ErrorKind.RATE_LIMIT, "HTTP 429", _retry_after(response))
        if body is None or (response.status_code >= 400 and not _has_rpc_error(body)):
            if response.status_code in (401, 403):
                endpoint.disable(f"HTTP {response.status_code}", self._now() + SECOND_CHANCE)
            raise _NodeError(ErrorKind.OTHER, f"HTTP {response.status_code}")
        return body

    async def _send(self, endpoint: Endpoint, method: str, params: list[Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        body = await self._post(endpoint, payload, 1.0)
        if not isinstance(body, dict):
            raise _NodeError(ErrorKind.OTHER, "malformed JSON-RPC response")
        if body.get("error"):
            raise _node_error(body["error"])
        return body.get("result")

    def _note_failure(self, endpoint: Endpoint, exc: Exception) -> None:
        now = self._now()
        if isinstance(exc, _NodeError) and exc.kind is ErrorKind.RATE_LIMIT:
            self.stats.throttled += 1
            endpoint.throttle(now, exc.retry_after)
            return
        label = type(exc).__name__ if not isinstance(exc, _NodeError) else exc.message[:80]
        if label not in self.stats.errors and len(self.stats.errors) >= _ERROR_LABELS:
            label = "other"
        self.stats.errors[label] = self.stats.errors.get(label, 0) + 1
        endpoint.fail(now)

    # -- single calls ---------------------------------------------------------

    async def call(self, method: str, params: list[Any]) -> Any:
        last: Exception | None = None
        for _ in range(self._max_attempts):
            endpoint = await self._pick()
            try:
                result = await self._send(endpoint, method, params)
            except (_NodeError, httpx.HTTPError) as exc:
                last = exc
                # A revert is the contract's answer, not the node's problem.
                if isinstance(exc, _NodeError) and _is_revert(exc.message):
                    raise EvmRpcError(exc.message) from exc
                self._note_failure(endpoint, exc)
                continue
            endpoint.succeeded()
            return result
        raise EvmRpcError(f"{method} failed after {self._max_attempts} attempts: {last}")

    async def block_number(self) -> int:
        return int(await self.call("eth_blockNumber", []), 16)

    async def get_block_header(self, number: int | str) -> BlockHeader | None:
        tag = hex(number) if isinstance(number, int) else number
        block = await self.call("eth_getBlockByNumber", [tag, False])
        if not block:
            return None
        return BlockHeader(number=int(block["number"], 16), timestamp=int(block["timestamp"], 16))

    async def get_code(self, address: str) -> str:
        return await self.call("eth_getCode", [address, "latest"]) or "0x"

    async def eth_call(self, to: str, data: str, *, from_address: str | None = None) -> str:
        """Raises EvmRpcError if the call reverts."""
        request = {"to": to, "data": data}
        if from_address:
            request["from"] = from_address
        return await self.call("eth_call", [request, "latest"]) or "0x"

    # -- batches ----------------------------------------------------------------

    async def batch(
        self, calls: Sequence[tuple[str, list[Any]]], *, concurrency: int = 6, old_state: bool = False
    ) -> list[Any]:
        """Results in call order; None for an item the node kept refusing.
        `old_state`: the calls read state as of old blocks, which many nodes drop."""
        results: list[Any] = [None] * len(calls)
        queue: list[int] = list(range(len(calls)))
        attempts = [0] * len(calls)

        async def worker() -> None:
            while queue:
                endpoint = await self._pick(old_state=old_state)
                size = max(1, endpoint.batch_size)
                taken, queue[:] = queue[:size], queue[size:]
                if not taken:
                    return
                retry = await self._send_batch(endpoint, calls, taken, results)
                for index in retry:
                    attempts[index] += 1
                    if attempts[index] < self._max_attempts:
                        queue.append(index)

        await _gather_or_cancel([worker() for _ in range(max(1, concurrency))])
        return results

    async def _send_batch(
        self, endpoint: Endpoint, calls: Sequence[tuple[str, list[Any]]], indexes: list[int], results: list[Any]
    ) -> list[int]:
        """Fill in `results`; return the indexes worth retrying."""
        payload = [
            {"jsonrpc": "2.0", "id": index, "method": calls[index][0], "params": calls[index][1]} for index in indexes
        ]
        try:
            body = await self._post(endpoint, payload, endpoint.batch_cost(len(indexes)))
            if isinstance(body, dict):
                raise _node_error(body.get("error") or {})
        except (_NodeError, httpx.HTTPError) as exc:
            if isinstance(exc, _NodeError) and exc.kind is not ErrorKind.RATE_LIMIT and len(indexes) > 1:
                endpoint.refuse_batch(len(indexes))
            else:
                self._note_failure(endpoint, exc)
            return indexes

        answered = {item.get("id"): item for item in body if isinstance(item, dict)}
        retry: list[int] = []
        throttled = too_big = False
        for index in indexes:
            item = answered.get(index)
            if item is None:
                retry.append(index)
            elif item.get("error"):
                error = _node_error(item["error"])
                if error.kind is ErrorKind.NO_HISTORY:
                    endpoint.old_state = False
                    retry.append(index)
                elif error.kind in (ErrorKind.RATE_LIMIT, ErrorKind.BATCH_SIZE):
                    throttled = throttled or error.kind is ErrorKind.RATE_LIMIT
                    too_big = too_big or error.kind is ErrorKind.BATCH_SIZE
                    retry.append(index)
                elif not _is_revert(error.message):
                    retry.append(index)
            else:
                results[index] = item.get("result")
        if throttled:
            endpoint.counts_calls = True
        if throttled or too_big:
            endpoint.refuse_batch(len(indexes), answered=len(indexes) - len(retry))
            self.stats.throttled += 1
            endpoint.throttle(self._now(), None)
        elif not retry:
            endpoint.succeeded()
            endpoint.accept_batch(len(indexes))
        return retry

    async def get_receipts(self, hashes: Sequence[str]) -> dict[str, dict[str, Any]]:
        unique = list(dict.fromkeys(hashes))
        found = await self.batch([("eth_getTransactionReceipt", [h]) for h in unique])
        return {h: receipt for h, receipt in zip(unique, found, strict=True) if receipt}

    async def get_transactions(self, hashes: Sequence[str]) -> dict[str, dict[str, Any]]:
        unique = list(dict.fromkeys(hashes))
        found = await self.batch([("eth_getTransactionByHash", [h]) for h in unique])
        return {h: tx for h, tx in zip(unique, found, strict=True) if tx}

    async def get_codes(self, addresses: Sequence[str]) -> dict[str, str]:
        unique = list(dict.fromkeys(addresses))
        found = await self.batch([("eth_getCode", [a, "latest"]) for a in unique])
        return {a: code for a, code in zip(unique, found, strict=True) if code is not None}

    async def codes_at(self, questions: Sequence[tuple[str, int]]) -> list[bool]:
        """Was there a contract at this address at this block? Raises
        NoUsableEndpoint when every node dropped its old state."""
        found = await self.batch([("eth_getCode", [address, hex(block)]) for address, block in questions], old_state=True)
        return [len(code or "0x") > 2 for code in found]

    async def multicall(self, calls: Sequence[tuple[str, str]]) -> list[str | None]:
        """Many read-only calls; None where one reverted. Uses Multicall3 when the
        chain has it, plain batches otherwise."""
        if not calls:
            return []
        if self._has_multicall is None:
            self._has_multicall = len(await self.get_code(MULTICALL3_ADDRESS)) > 2
        if not self._has_multicall:
            return await self.batch([("eth_call", [{"to": to, "data": data}, "latest"]) for to, data in calls])

        results: list[str | None] = []
        for start in range(0, len(calls), MULTICALL_CHUNK):
            chunk = list(calls[start : start + MULTICALL_CHUNK])
            try:
                raw = await self.eth_call(MULTICALL3_ADDRESS, encode_aggregate3(chunk))
                results.extend(decode_aggregate3(raw, len(chunk)))
            except (EvmRpcError, ValueError):
                # One gas-hungry target can sink the whole aggregate; ask one by one instead.
                results.extend(
                    await self.batch([("eth_call", [{"to": to, "data": data}, "latest"]) for to, data in chunk])
                )
        return results

    # -- logs ---------------------------------------------------------------------

    async def get_logs(
        self,
        *,
        from_block: int,
        to_block: int,
        address: str | list[str] | None = None,
        topics: list[Any] | None = None,
        concurrency: int = 4,
    ) -> list[dict[str, Any]]:
        """Every matching log in [from_block, to_block], ordered. The range can be
        any size: it is cut to what the node accepts and fetched in parallel."""
        if to_block < from_block:
            return []
        query = _log_query(address, topics)
        chunks: list[list[dict[str, Any]]] = []
        cursor = from_block
        # Settle on the node's range limit first, one request at a time; guessing
        # it in parallel would just multiply the refusals.
        while cursor <= to_block:
            endpoint = await self._pick(open_logs=address is None, block=cursor, span=to_block - cursor + 1)
            if endpoint.span_settled:
                break
            upper = min(to_block, cursor + endpoint.max_span - 1)
            chunks.append(await self._logs_range(cursor, upper, query))
            cursor = upper + 1

        if cursor <= to_block:
            span = (await self._pick(open_logs=address is None, block=cursor, span=to_block - cursor + 1)).max_span
            ranges = [(lo, min(to_block, lo + span - 1)) for lo in range(cursor, to_block + 1, span)]
            gate = asyncio.Semaphore(concurrency)

            async def fetch(lo: int, hi: int) -> list[dict[str, Any]]:
                async with gate:
                    return await self._logs_range(lo, hi, query)

            chunks.extend(await _gather_or_cancel([fetch(lo, hi) for lo, hi in ranges]))
        return [log for chunk in chunks for log in chunk]

    async def iter_logs(
        self,
        *,
        from_block: int,
        to_block: int,
        address: str | list[str] | None = None,
        topics: list[Any] | None = None,
    ) -> AsyncIterator[tuple[int, int, list[dict[str, Any]]]]:
        """Ascending (from, to, logs) chunks, for a caller that may stop early."""
        query = _log_query(address, topics)
        cursor = from_block
        while cursor <= to_block:
            endpoint = await self._pick(open_logs=address is None, block=cursor, span=to_block - cursor + 1)
            upper = min(to_block, cursor + endpoint.max_span - 1)
            yield cursor, upper, await self._logs_range(cursor, upper, query)
            cursor = upper + 1

    async def _logs_range(self, lo: int, hi: int, query: dict[str, Any]) -> list[dict[str, Any]]:
        last: Exception | None = None
        attempts = 0
        unexplained = 0
        span = hi - lo + 1
        while attempts < self._max_attempts:
            endpoint = await self._pick(open_logs="address" not in query, block=lo, span=span)
            # Read once: the limit can be lowered while these parts are being
            # fetched, and a stride that no longer matches the width skips blocks.
            width = endpoint.max_span
            if span > width:
                parts: list[dict[str, Any]] = []
                for start in range(lo, hi + 1, width):
                    parts.extend(await self._logs_range(start, min(hi, start + width - 1), query))
                return parts
            request = {**query, "fromBlock": hex(lo), "toBlock": hex(hi)}
            try:
                logs = await self._send(endpoint, "eth_getLogs", [request])
            except (_NodeError, httpx.HTTPError) as exc:
                last = exc
                kind = exc.kind if isinstance(exc, _NodeError) else ErrorKind.OTHER
                if kind is ErrorKind.FILTER_SIZE:
                    raise FilterTooLarge(str(exc)) from exc
                if kind is ErrorKind.LOG_RANGE and span > 1:
                    endpoint.learn_span(span, stated_limit(str(exc), span))
                    continue
                if (kind is ErrorKind.LOG_RESULTS or isinstance(exc, httpx.ReadTimeout)) and span > 1:
                    middle = (lo + hi) // 2
                    return await self._logs_range(lo, middle, query) + await self._logs_range(middle + 1, hi, query)
                if kind is ErrorKind.NEEDS_ADDRESS:
                    endpoint.open_logs = False
                    continue
                if kind is ErrorKind.NO_HISTORY:
                    endpoint.history_floor = max(endpoint.history_floor, lo)
                    continue
                attempts += 1
                self._note_failure(endpoint, exc)
                if isinstance(exc, _NodeError) and kind is ErrorKind.OTHER and span > 1:
                    # Wording nobody planned for: twice in a row, assume the range is what bothers it.
                    unexplained += 1
                    if unexplained >= 2:
                        endpoint.learn_span(span, stated_limit(str(exc), span))
                        unexplained = 0
                continue
            endpoint.succeeded()
            endpoint.grow_span(span)
            return logs or []
        raise EvmRpcError(f"eth_getLogs failed for blocks {lo}-{hi}: {last}")


def _log_query(address: str | list[str] | None, topics: list[Any] | None) -> dict[str, Any]:
    query: dict[str, Any] = {}
    if address:
        query["address"] = address
    if topics:
        query["topics"] = topics
    return query


async def _gather_or_cancel(coroutines: list[Any]) -> list[Any]:
    """gather(), but one failure cancels the siblings instead of leaving them
    hammering a node whose answer nobody will read."""
    tasks = [asyncio.create_task(c) for c in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _has_rpc_error(body: Any) -> bool:
    return isinstance(body, dict) and bool(body.get("error"))


def _node_error(error: Any) -> _NodeError:
    if not isinstance(error, dict):
        return _NodeError(classify_error(None, str(error)), str(error))
    message = str(error.get("message") or error)
    return _NodeError(classify_error(error.get("code"), message), message)


def _is_revert(message: str) -> bool:
    return "revert" in message.lower() or "invalid opcode" in message.lower()


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        return None  # HTTP-date form: rare here, the default pause is fine
    return min(value, 60.0) + random.uniform(0, 0.2) if value > 0 else None
