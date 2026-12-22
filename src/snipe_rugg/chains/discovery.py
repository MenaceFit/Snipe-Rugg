"""Which chains can be scanned right now, for free?

Public lists name thousands of chains and nodes, most of them dead, private or
crippled. The only way to know is to ask each node the questions a scan will
ask: are you on the right chain, are you up to date, do you serve logs without
an address filter, do you remember old state?
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import defaultdict
from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
import orjson

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.abi import SWAP_TOPICS, ZERO_ADDRESS
from snipe_rugg.evm.rpc import ErrorKind, classify_error

logger = logging.getLogger(__name__)

CHAINLIST = "https://chainlist.org/rpcs.json"
CHAINID = "https://chainid.network/chains.json"
GECKOTERMINAL = "https://api.geckoterminal.com/api/v2/networks"
COINGECKO = "https://api.coingecko.com/api/v3/asset_platforms"
LLAMA_CHAINS = "https://api.llama.fi/v2/chains"

_LIST_PATIENCE = (0.0, 15.0, 45.0)
"""Seconds before each try, for a list that limits its visitors."""
_MAX_URLS_TRIED = 14
_MAX_URLS_KEPT = 8
_ENOUGH = 3
"""Working nodes wanted for a chain known for its trading: one alone may stop any day."""
_GENTLY = 14
"""Questions at a time: measured on 1150 nodes, 210 chains of 212 answered at this
pace, 156 at forty."""
_SECOND_LOOK_SECONDS = 150.0
"""Thousands of nodes may be waiting for it, nearly all of them hopeless: the
chains known for their trading go first, the others take what time remains."""
_MAX_LAG_SECONDS = 1800
_OLD_SECONDS = 2 * 86_400
_WIDE, _NARROW = 1000, 100
_TIMEOUT = 8.0
_PATIENCE = (0.0, 2.0, 6.0)
"""Seconds before each try, when a node says it is too busy."""
_PER_PROVIDER = 4
_PROVIDER_PATIENCE = 60.0
"""Seconds of waiting granted to all the nodes of one provider together."""
_PROVIDER_SECONDS = 150.0
"""Time spent on one provider before leaving its remaining nodes alone."""
_HOPELESS = 5
"""Nodes of one provider found too busy in a row before leaving its others alone:
some gateways serve a thousand chains behind a single limit per visitor."""
_KEY_IN_PATH = re.compile(r"/(?=[^/]*\d)[A-Za-z0-9_-]{24,}(?:/|$)")
"""Lists carry URLs with somebody's API key in them. Published or not, it isn't ours to use."""
_KEY_WORDS = re.compile(r"\$\{|api.?key|/demo|vk_|token=|key=", re.IGNORECASE)


@dataclass(slots=True, frozen=True)
class _Node:
    url: str
    span: int
    old_state: bool
    swaps_per_hour: float
    latency: float

    @property
    def quality(self) -> tuple[bool, bool, float]:
        return self.span >= _WIDE, self.old_state, -self.latency


@dataclass(slots=True)
class _Provider:
    """The company behind a node: its limits are shared by all the chains it serves."""

    gate: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(_PER_PROVIDER))
    too_busy: int = 0
    waited: float = 0.0
    since: float = 0.0

    @property
    def is_worth_asking(self) -> bool:
        self.since = self.since or time.monotonic()
        return self.too_busy < _HOPELESS and time.monotonic() - self.since < _PROVIDER_SECONDS


class _TooBusy(Exception):
    pass


async def discover_chains(
    client: httpx.AsyncClient,
    *,
    known: Iterable[Chain] = (),
    now: float | None = None,
    concurrency: int = 40,
    report: Callable[[str], None] = lambda step: None,
) -> list[Chain]:
    """Every chain at least one free public node serves well enough, busiest first.

    `known` chains are tried first, with the nodes that served them last time, and
    keep their name; one that can't be reached today is returned as it was."""
    entries, networks, slugs = await _public_lists(client)
    now = time.time() if now is None else now
    candidates = {
        int(entry["chainId"]): (entry, _free_urls(entry))
        for entry in entries
        if not entry.get("isTestnet") and "testnet" not in str(entry.get("name")).lower() and entry.get("status") != "deprecated"
    }
    remembered = {chain.chain_id: chain for chain in known}
    for chain in remembered.values():
        listed, urls = candidates.get(chain.chain_id, (None, []))
        candidates[chain.chain_id] = (listed or _entry(chain), list(dict.fromkeys([*chain.rpc_urls, *urls])))
        if chain.geckoterminal:
            networks.setdefault(chain.chain_id, chain.geckoterminal)

    trading = networks.keys() | slugs.keys() | remembered.keys()
    order = sorted(candidates, key=lambda chain_id: chain_id not in trading)
    nodes: defaultdict[int, list[_Node]] = defaultdict(list)

    def new_pass(at_once: int) -> _Pass:
        return _Pass(client, now, asyncio.Semaphore(min(concurrency, at_once)), nodes, report)

    # Asked in a rush, free providers end up refusing everybody. The chains known
    # for their trading are asked gently and first; the others can be hurried.
    first, others, second = new_pass(_GENTLY), new_pass(concurrency), new_pass(_GENTLY)
    await first.run({chain_id: candidates[chain_id][1] for chain_id in order if chain_id in trading})
    await others.run({chain_id: candidates[chain_id][1] for chain_id in order if chain_id not in trading})
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(_SECOND_LOOK_SECONDS):
            await second.run({
                chain_id: first.busy[chain_id] + first.silent[chain_id] + others.busy[chain_id]
                for chain_id in order
                if len(nodes[chain_id]) < (_ENOUGH if chain_id in trading else 1)
            })

    undecided = {url for looked in (first, others, second) for urls in (*looked.busy.values(), *looked.silent.values()) for url in urls}
    found = [
        _describe(
            candidates[chain_id][0], nodes[chain_id], networks.get(chain_id), slugs.get(chain_id), remembered.get(chain_id), undecided
        )
        for chain_id in order
        if nodes[chain_id]
    ]
    found += [chain for chain in remembered.values() if not nodes[chain.chain_id]]
    return _with_unique_keys(sorted(found, key=lambda c: c.swaps_per_hour, reverse=True))


@dataclass(slots=True)
class _Pass:
    """One round of questions, which every provider starts with a clean slate."""

    client: httpx.AsyncClient
    now: float
    gate: asyncio.Semaphore
    nodes: defaultdict[int, list[_Node]]
    report: Callable[[str], None]
    busy: defaultdict[int, list[str]] = field(default_factory=lambda: defaultdict(list))
    """Nodes too busy to answer, or not asked because their provider was."""
    silent: defaultdict[int, list[str]] = field(default_factory=lambda: defaultdict(list))
    """Nodes that couldn't be connected to: most are gone for good."""
    _providers: defaultdict[str, _Provider] = field(default_factory=lambda: defaultdict(_Provider))
    _done: int = 0

    async def run(self, urls: Mapping[int, Sequence[str]]) -> None:
        total = sum(map(len, urls.values()))
        self.report(f"trying {total} nodes of {len(urls)} chains")
        await asyncio.gather(*(self._try(chain_id, url, total) for chain_id, several in urls.items() for url in several))

    async def _try(self, chain_id: int, url: str, total: int) -> None:
        provider = self._providers[".".join(httpx.URL(url).host.split(".")[-2:])]
        async with provider.gate, self.gate:
            try:
                if not provider.is_worth_asking:
                    raise _TooBusy
                node = await _try_node(_Line(self.client, url, provider), chain_id, self.now)
                if node:
                    self.nodes[chain_id].append(node)
            except _TooBusy:
                self.busy[chain_id].append(url)
            except httpx.TransportError:
                self.silent[chain_id].append(url)
            except (httpx.HTTPError, TypeError, ValueError, KeyError):
                pass  # it answers, but not what a node should
        self._done += 1
        if self._done % 500 == 0:
            self.report(f"{self._done}/{total} nodes tried")


# -- the lists -------------------------------------------------------------------------


async def _public_lists(client: httpx.AsyncClient) -> tuple[list[dict[str, Any]], dict[int, str], dict[int, str]]:
    """Chain descriptions, then GeckoTerminal's and DefiLlama's names by chain id."""
    entries, networks, platforms, llama = await asyncio.gather(
        _download(client, CHAINLIST), _geckoterminal_networks(client), _download(client, COINGECKO), _download(client, LLAMA_CHAINS)
    )
    entries = entries or await _download(client, CHAINID)
    if not entries:
        raise RuntimeError("neither chainlist.org nor chainid.network could be read")
    chain_ids = {p["id"]: int(p["chain_identifier"]) for p in platforms or () if p.get("chain_identifier")}
    names: dict[int, str] = {}
    for network in networks:
        chain_id = chain_ids.get(network["attributes"].get("coingecko_asset_platform_id") or "")
        if chain_id is not None:
            names.setdefault(chain_id, network["id"])
    slugs = {int(chain["chainId"]): str(chain["name"]) for chain in llama or () if str(chain.get("chainId") or "").isdigit()}
    return entries, names, slugs


async def _geckoterminal_networks(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    networks: list[dict[str, Any]] = []
    for page in range(1, 6):
        listed = (await _download(client, f"{GECKOTERMINAL}?page={page}") or {}).get("data") or []
        networks += listed
        if len(listed) < 100:
            break
    return networks


async def _download(client: httpx.AsyncClient, url: str) -> Any:
    problem = ""
    for pause in _LIST_PATIENCE:
        await asyncio.sleep(pause)
        try:
            response = await client.get(url, timeout=30, follow_redirects=True)
            if response.status_code == 429:
                problem = "too many requests"
                continue
            response.raise_for_status()
            return orjson.loads(response.content)
        except (httpx.HTTPError, orjson.JSONDecodeError) as exc:
            problem = repr(exc)
            break
    logger.warning("chain_list_unavailable", extra={"fields": {"url": url, "error": problem}})
    return None


def _free_urls(entry: dict[str, Any]) -> list[str]:
    urls = []
    for item in entry.get("rpc") or ():
        url = str(item.get("url") if isinstance(item, dict) else item).strip().rstrip("/")
        if url.startswith("https://") and not _KEY_WORDS.search(url) and not _KEY_IN_PATH.search(url[8:]):
            urls.append(url)
    return list(dict.fromkeys(urls))[:_MAX_URLS_TRIED]


def _entry(chain: Chain) -> dict[str, Any]:
    """A chain no list mentions, in the shape the lists would give it."""
    return {
        "chainId": chain.chain_id,
        "name": chain.name,
        "nativeCurrency": {"symbol": chain.native_symbol},
        "explorers": [{"url": chain.explorer}],
    }


def _describe(
    entry: dict[str, Any],
    nodes: list[_Node],
    network: str | None,
    llama: str | None,
    before: Chain | None,
    undecided: Container[str],
) -> Chain:
    urls = [node.url for node in sorted(nodes, key=lambda node: node.quality, reverse=True)]
    # Too busy to answer today isn't dead: what worked last time stays, behind the others.
    urls += [url for url in (before.rpc_urls if before else ()) if url in undecided and url not in urls]
    name = str(entry["name"]).removesuffix(" Mainnet")
    short = str(entry.get("shortName") or "")
    explorers = [e.get("url") for e in entry.get("explorers") or () if e.get("url")]
    key = before.key if before else _slug(network or llama or short or name)
    others = [_slug(text) for text in (short, network or "", llama or "", entry.get("chainSlug") or "")]
    return Chain(
        chain_id=int(entry["chainId"]),
        key=key,
        name=name,
        native_symbol=str((entry.get("nativeCurrency") or {}).get("symbol") or "ETH"),
        rpc_urls=tuple(urls[:_MAX_URLS_KEPT]),
        explorer=explorers[0] if explorers else None,
        geckoterminal=network,
        aliases=tuple(dict.fromkeys(a for a in (*(before.aliases if before else ()), *others) if a and a != key)),
        swaps_per_hour=round(max(node.swaps_per_hour for node in nodes), 1),
    )


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "-", text.lower()).strip("-")


def _with_unique_keys(chains: list[Chain]) -> list[Chain]:
    taken: set[str] = set()
    result = []
    for chain in chains:
        key = chain.key if chain.key and chain.key not in taken else f"{chain.key or 'chain'}-{chain.chain_id}"
        taken.add(key)
        result.append(chain if key == chain.key else Chain.from_json({**chain.to_json(), "key": key}))
    return result


# -- the nodes -------------------------------------------------------------------------


class _Line:
    """Questions to one node. Being busy isn't a refusal: it gets asked again."""

    def __init__(self, client: httpx.AsyncClient, url: str, provider: _Provider) -> None:
        self._client = client
        self._provider = provider
        self._answered = False
        self.url = url

    async def ask(self, method: str, params: list[Any]) -> Any:
        """None when the node refuses to say."""
        for pause in _PATIENCE:
            if pause:
                if self._provider.waited >= _PROVIDER_PATIENCE:
                    break
                self._provider.waited += pause
                await asyncio.sleep(pause)
            try:
                response = await self._client.post(
                    self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=_TIMEOUT
                )
                body = orjson.loads(response.content)
            except httpx.TimeoutException:
                if not self._answered:
                    raise
                continue
            except orjson.JSONDecodeError:
                if response.status_code in (429, 503):
                    continue
                if response.status_code >= 500:  # a gateway without its node: gone, or restarting
                    raise httpx.ConnectError(f"the gateway answered {response.status_code}") from None
                raise
            error = body.get("error") if isinstance(body, dict) else None
            details = error if isinstance(error, dict) else {}
            kind = classify_error(details.get("code"), str(details.get("message") or error)) if error else None
            if response.status_code not in (429, 503) and kind is not ErrorKind.RATE_LIMIT:
                self._answered = True
                self._provider.too_busy = 0
                return body.get("result") if isinstance(body, dict) else None
        self._provider.too_busy += 1
        raise _TooBusy


async def _try_node(line: _Line, chain_id: int, now: float) -> _Node | None:
    started = time.monotonic()
    if int(await line.ask("eth_chainId", []) or "0x0", 16) != chain_id:
        return None
    latest = await line.ask("eth_getBlockByNumber", ["latest", False])
    head, stamp = int(latest["number"], 16), int(latest["timestamp"], 16)
    if now - stamp > _MAX_LAG_SECONDS:
        return None
    latency = (time.monotonic() - started) / 2
    for span in (_WIDE, _NARROW):
        first = max(0, head - span + 1)
        window = {"fromBlock": hex(first), "toBlock": hex(head), "topics": [list(SWAP_TOPICS)]}
        logs = await line.ask("eth_getLogs", [window])
        if logs is not None:
            break
    else:
        return None
    before = await line.ask("eth_getBlockByNumber", [hex(first), False])
    covered = max(1, stamp - int(before["timestamp"], 16)) if before else 1
    old_block = max(1, head - int(_OLD_SECONDS * max(1, head - first) / covered))
    old_state = await line.ask("eth_getBalance", [ZERO_ADDRESS, hex(old_block)]) is not None
    return _Node(line.url, span, old_state, len(logs) / covered * 3600, latency)
