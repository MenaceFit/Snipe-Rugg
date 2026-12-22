"""An in-memory EVM node behind httpx.MockTransport, with the kinds of limits
real public nodes enforce (messages copied verbatim from live endpoints)."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx
import orjson

from snipe_rugg.evm.abi import encode_uint, topic_from_address

GENESIS_TIME = 1_700_000_000


def addr(number: int) -> str:
    return f"0x{number:040x}"


def tx_hash(number: int) -> str:
    return f"0x{number:064x}"


def signed_word(value: int) -> str:
    return encode_uint(value % (1 << 256))


class FakeNode:
    def __init__(
        self,
        *,
        chain_id: int = 4663,
        head: int = 100_000,
        block_time: float = 1.0,
        max_span: int | None = None,
        span_message: str = "eth_getLogs is limited to a {limit} range",
        max_results: int | None = None,
        max_batch: int | None = None,
        history_floor: int = 0,
        needs_address: bool = False,
        state_floor: int = 0,
        calls_per_second: float | None = None,
        max_topics: int | None = None,
    ) -> None:
        self.chain_id = chain_id
        self.head = head
        self.block_time = block_time
        self.max_span = max_span
        self.span_message = span_message
        self.max_results = max_results
        self.max_batch = max_batch
        self.history_floor = history_floor
        self.needs_address = needs_address
        self.state_floor = state_floor  # a node that forgot balances and code before this block
        self.logs: list[dict[str, Any]] = []
        self._by_tx: dict[str, list[dict[str, Any]]] = {}
        self._by_block: dict[int, list[dict[str, Any]]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.transactions: dict[str, dict[str, Any]] = {}
        self.codes: dict[str, str] = {}
        self.births: dict[str, int] = {}  # block each contract was deployed at
        self.balances: dict[str, int] = {}
        self.nonces: dict[str, int] = {}
        self.storage: dict[tuple[str, str], str] = {}
        self.call_handler: Callable[[dict[str, Any]], str | None] = lambda request: None
        self.requests: list[tuple[str, list[Any]]] = []
        self.throttle_next = 0  # answer 429 to this many upcoming HTTP requests
        self.down = False
        self.forbidden = False
        self.max_topics = max_topics
        self.calls_per_second = calls_per_second  # counted call by call, even inside a batch
        self._allowance = (calls_per_second or 0) / 5
        self._last_refill = time.monotonic()

    # -- building chain state --------------------------------------------------

    def time_of(self, block: int) -> int:
        return GENESIS_TIME + int(block * self.block_time)

    def add_log(self, *, address: str, topics: list[str], data: str, block: int, tx: str) -> dict[str, Any]:
        log = {
            "address": address,
            "topics": topics,
            "data": data,
            "blockNumber": hex(block),
            "blockTimestamp": hex(self.time_of(block)),
            "transactionHash": tx,
            "logIndex": hex(len(self.logs)),
            "removed": False,
        }
        self.logs.append(log)
        self._by_tx.setdefault(tx, []).append(log)
        self._by_block.setdefault(block, []).append(log)
        return log

    def add_transfer(self, *, token: str, sender: str, recipient: str, amount: int, block: int, tx: str) -> dict[str, Any]:
        from snipe_rugg.evm.abi import TOPIC_TRANSFER

        return self.add_log(
            address=token,
            topics=[TOPIC_TRANSFER, topic_from_address(sender), topic_from_address(recipient)],
            data="0x" + encode_uint(amount),
            block=block,
            tx=tx,
        )

    def seal_receipt(self, tx: str, *, sender: str, to: str | None = None, value: int = 0) -> None:
        """Turn every log recorded under `tx` into that transaction's receipt."""
        logs = self._by_tx.get(tx, [])
        block = logs[0]["blockNumber"] if logs else hex(1)
        self.receipts[tx] = {
            "transactionHash": tx,
            "from": sender,
            "to": to,
            "status": "0x1",
            "blockNumber": block,
            "logs": logs,
        }
        self.transactions[tx] = {"hash": tx, "from": sender, "to": to, "value": hex(value), "blockNumber": block}

    # -- serving ------------------------------------------------------------------

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if self.forbidden:
            return httpx.Response(403, text="Forbidden")
        if self.throttle_next > 0:
            self.throttle_next -= 1
            return httpx.Response(429, json={"error": {"code": 429, "message": "Too Many Requests"}})
        payload = orjson.loads(request.content)
        if isinstance(payload, list):
            if self.max_batch is not None and len(payload) > self.max_batch:
                error = {"code": -32014, "message": "too many RPC calls in batch request"}
                return httpx.Response(413, json={"jsonrpc": "2.0", "error": error})
            return httpx.Response(200, json=[self._answer(item) for item in payload])
        return httpx.Response(200, json=self._answer(payload))

    def _answer(self, item: dict[str, Any]) -> dict[str, Any]:
        method, params = item["method"], item["params"]
        if not self._allowed():
            message = "Rate Limit Exceeded. Please get an api key at https://app.conduit.xyz/nodes to increase your limits"
            return {"jsonrpc": "2.0", "id": item["id"], "error": {"code": -32017, "message": message}}
        self.requests.append((method, params))
        try:
            result = getattr(self, "_" + method)(*params)
        except _Refusal as refusal:
            return {"jsonrpc": "2.0", "id": item["id"], "error": {"code": refusal.code, "message": str(refusal)}}
        return {"jsonrpc": "2.0", "id": item["id"], "result": result}

    def _allowed(self) -> bool:
        if self.calls_per_second is None:
            return True
        now = time.monotonic()
        refill = (now - self._last_refill) * self.calls_per_second
        self._allowance = min(self.calls_per_second / 5, self._allowance + refill)
        self._last_refill = now
        if self._allowance < 1:
            return False
        self._allowance -= 1
        return True

    def count(self, method: str) -> int:
        return sum(1 for name, _ in self.requests if name == method)

    def _eth_chainId(self) -> str:
        return hex(self.chain_id)

    def _eth_blockNumber(self) -> str:
        return hex(self.head)

    def _eth_getBlockByNumber(self, tag: str, _full: bool) -> dict[str, Any] | None:
        number = self.head if tag == "latest" else int(tag, 16)
        if number > self.head:
            return None
        return {"number": hex(number), "timestamp": hex(self.time_of(number))}

    def _check_state(self, tag: str) -> int:
        block = self.head if tag == "latest" else int(tag, 16)
        if block < self.state_floor:
            raise _Refusal(-32000, "historical state 9102eff9dbcbfe3b is not available")
        return block

    def _eth_getCode(self, address: str, tag: str) -> str:
        block = self._check_state(tag)
        if block < self.births.get(address.lower(), 0):
            return "0x"
        return self.codes.get(address.lower(), "0x60" if address.lower() in self.births else "0x")

    def _eth_getBalance(self, address: str, tag: str) -> str:
        self._check_state(tag)
        return hex(self.balances.get(address.lower(), 0))

    def _eth_getTransactionCount(self, address: str, tag: str) -> str:
        self._check_state(tag)
        return hex(self.nonces.get(address.lower(), 0))

    def _eth_getStorageAt(self, address: str, slot: str, _tag: str) -> str:
        return self.storage.get((address.lower(), slot), "0x" + "0" * 64)

    def _eth_getTransactionReceipt(self, tx: str) -> dict[str, Any] | None:
        return self.receipts.get(tx)

    def _eth_getTransactionByHash(self, tx: str) -> dict[str, Any] | None:
        return self.transactions.get(tx)

    def _eth_call(self, request: dict[str, Any], _tag: str) -> str:
        answer = self.call_handler(request)
        if answer is None:
            raise _Refusal(3, "execution reverted")
        return answer

    def _eth_getLogs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        lo, hi = int(query["fromBlock"], 16), int(query["toBlock"], 16)
        span = hi - lo + 1
        if self.needs_address and "address" not in query:
            raise _Refusal(-32701, "Please specify an address in your request or, to remove restrictions, order a dedicated full node")
        widest = max((len(t) for t in query.get("topics") or [] if isinstance(t, list)), default=0)
        if self.max_topics is not None and widest > self.max_topics:
            raise _Refusal(-32000, f"too many topics in filter ({widest}), the limit is {self.max_topics}")
        if lo <= self.history_floor:
            raise _Refusal(-32000, "Archive requests require a personal token.")
        if self.max_span is not None and span > self.max_span:
            raise _Refusal(-32602, self.span_message.format(limit=self.max_span, lo=lo, hi=hi, span=span))
        addresses = query.get("address")
        if isinstance(addresses, str):
            addresses = [addresses]
        wanted = {a.lower() for a in addresses} if addresses else None
        blocks = range(lo, hi + 1) if span < len(self._by_block) else sorted(b for b in self._by_block if lo <= b <= hi)
        found = [
            log
            for block in blocks
            for log in self._by_block.get(block, ())
            if (wanted is None or log["address"].lower() in wanted)
            and _topics_match(log["topics"], query.get("topics") or [])
        ]
        if self.max_results is not None and len(found) > self.max_results:
            raise _Refusal(-32005, f"logs matched by query exceeds limit of {self.max_results}")
        return found


class _Refusal(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _topics_match(topics: list[str], wanted: list[Any]) -> bool:
    for index, options in enumerate(wanted):
        if options is None:
            continue
        if index >= len(topics):
            return False
        allowed = [options] if isinstance(options, str) else options
        if topics[index] not in allowed:
            return False
    return True
