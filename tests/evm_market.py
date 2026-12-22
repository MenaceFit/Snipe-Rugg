"""A small chain economy on a FakeNode: coins, pools and trades, leaving the
events and receipts real DEXes leave. Amounts are whole units; every token has
18 decimals except USDC (6)."""
from __future__ import annotations

import itertools
import math
from typing import Any

from snipe_rugg.evm import abi
from snipe_rugg.evm.rpc import EvmRpc
from tests.evm_node import FakeNode, addr, signed_word, tx_hash

WETH = addr(0xE7000)
USDC = addr(0x5D000)
ROUTER = addr(0x40000)
POOL_MANAGER = addr(0x44000)
SUPPLY = 1_000_000_000  # what launchpads mint, in whole tokens


def raw(token: str, amount: float) -> int:
    return round(amount * 10 ** (6 if token == USDC else 18))


def abi_string(text: str) -> str:
    body = text.encode().hex()
    return "0x" + abi.encode_uint(32) + abi.encode_uint(len(text.encode())) + body.ljust((len(body) + 63) // 64 * 64, "0")


class FakeMarket:
    def __init__(self, **node_options: Any) -> None:
        self.node = FakeNode(**node_options)
        self.node.call_handler = self._call
        self.symbols = {WETH: "WETH", USDC: "USDC"}
        self.supplies = {WETH: 5_000.0, USDC: 9_000_000.0}
        self.holdings: dict[tuple[str, str], float] = {}
        self.pools: dict[str, tuple[str, str, str]] = {}  # id -> token0, token1, kind
        self.owners: dict[str, str] = {}
        self.blocked: dict[str, set[str]] = {}  # token -> recipients its contract refuses
        self.largest_transfer: dict[str, float] = {}
        self.taxes: dict[str, tuple[float, float]] = {}  # token -> share kept of a purchase, of a sale
        self.liquidity: dict[str, int] = {}  # v3 and v4 pools
        self.shares: dict[str, dict[str, float]] = {}  # v2 pool -> who owns its liquidity
        self.node.balances[WETH] = raw(WETH, 5_000)
        for contract in (WETH, USDC, ROUTER, POOL_MANAGER):
            self.node.births[contract] = 1
        self._numbers = itertools.count(1)
        self._transactions = itertools.count(1)

    def rpc(self) -> EvmRpc:
        return EvmRpc(["https://node.test"], client=self.node.client(), initial_rate=100_000, max_rate=100_000)

    # -- things that exist -------------------------------------------------------

    def token(self, symbol: str, *, born: int = 1, supply: float = SUPPLY, creator: str | None = None) -> str:
        token = addr(0x700000 + next(self._numbers))
        self.symbols[token], self.supplies[token] = symbol, supply
        self.node.births[token] = born
        mint = tx_hash(next(self._transactions))
        self.node.add_transfer(
            token=token, sender=abi.ZERO_ADDRESS, recipient=token, amount=raw(token, supply), block=born, tx=mint
        )
        self.node.seal_receipt(mint, sender=creator or addr(0xC0000), to=None)
        return token

    def pool(self, token: str, quote: str = WETH, *, kind: str = "v3") -> str:
        """`kind`: v2, v3 or v4; a v4 pool may quote in the native coin (ZERO_ADDRESS)."""
        number = next(self._numbers)
        pool = tx_hash(0xB00000 + number) if kind == "v4" else addr(0x900000 + number)
        token0, token1 = sorted((token, quote), key=lambda a: int(a, 16))
        self.pools[pool] = (token0, token1, kind)
        if kind != "v4":
            self.node.births[pool] = 1
        return pool

    # -- things that happen ------------------------------------------------------

    def buy(self, trader: str, pool: str, token: str, *, amount: float, spend: float, block: int, **options: Any) -> str:
        return self._trade(trader, pool, token, amount, spend, block, buying=True, **options)

    def sell(self, trader: str, pool: str, token: str, *, amount: float, receive: float, block: int, **options: Any) -> str:
        return self._trade(trader, pool, token, amount, receive, block, buying=False, **options)

    def _trade(
        self,
        trader: str,
        pool: str,
        token: str,
        amount: float,
        quote_amount: float,
        block: int,
        *,
        buying: bool,
        sender: str | None = None,
        split: dict[str, float] | None = None,
        tx: str | None = None,
    ) -> str:
        """`split`: who really receives the tokens, as shares of `amount`.
        `tx`: another leg of a transaction already made."""
        tx = tx or tx_hash(next(self._transactions))
        token0, token1, kind = self.pools[pool]
        quote = token1 if token0 == token else token0
        holder = POOL_MANAGER if kind == "v4" else pool
        tokens, money = raw(token, amount), raw(quote, quote_amount)
        native = quote in (WETH, abi.ZERO_ADDRESS)
        payer = ROUTER if native else trader
        buy_tax, sell_tax = self.taxes.get(token, (0.0, 0.0))
        if quote != abi.ZERO_ADDRESS:
            path = (payer, holder) if buying else (holder, payer)
            self.node.add_transfer(token=quote, sender=path[0], recipient=path[1], amount=money, block=block, tx=tx)
        if buying:
            for who, share in (split or {trader: 1.0 - buy_tax, token: buy_tax}).items():
                if share:
                    self.transfer(token, holder, who, amount=amount * share, block=block, tx=tx)
        else:
            if sell_tax:
                self.transfer(token, trader, token, amount=amount * sell_tax, block=block, tx=tx)
                amount *= 1 - sell_tax
                tokens = raw(token, amount)
            self.transfer(token, trader, holder, amount=amount, block=block, tx=tx)
        into_pool = {token: -tokens if buying else tokens, quote: money if buying else -money}
        self._swap_log(pool, kind, into_pool[token0], into_pool[token1], block, tx)
        self.node.seal_receipt(tx, sender=sender or trader, to=ROUTER, value=money if native and buying else 0)
        return tx

    def v4_route(self, trader: str, path: list[str], pools: list[str], amounts: list[float], *, block: int) -> str:
        """One purchase through several V4 pools. What a hop pays out, the next one
        takes in, so only both ends of the route move: the middle leaves no transfer."""
        tx = tx_hash(next(self._transactions))
        quantities = [raw(token, amount) for token, amount in zip(path, amounts, strict=True)]
        native = path[0] == abi.ZERO_ADDRESS
        if not native:
            self.node.add_transfer(
                token=path[0], sender=trader, recipient=POOL_MANAGER, amount=quantities[0], block=block, tx=tx
            )
        self.transfer(path[-1], POOL_MANAGER, trader, amount=amounts[-1], block=block, tx=tx)
        for i, pool in enumerate(pools):
            token0, token1, _ = self.pools[pool]
            into_pool = {path[i]: quantities[i], path[i + 1]: -quantities[i + 1]}
            self._swap_log(pool, "v4", into_pool[token0], into_pool[token1], block, tx)
        self.node.seal_receipt(tx, sender=trader, to=ROUTER, value=quantities[0] if native else 0)
        return tx

    def withdraw(
        self, pool: str, *, block: int, share: float = 1.0, tx: str | None = None, ticks: tuple[int, int] = (-887_200, 887_200)
    ) -> str:
        """Take `share` of a pool's liquidity out; put some in when negative."""
        tx = tx or tx_hash(next(self._transactions))
        kind, amount = self.pools[pool][2], round(share * self.liquidity.get(pool, 10**20))
        low, high = (signed_word(tick) for tick in ticks)
        who, money = abi.topic_from_address(ROUTER), abi.encode_uint(10**18)
        if kind == "v4":
            data = low + high + signed_word(-amount) + signed_word(0)
            self.node.add_log(
                address=POOL_MANAGER, topics=[abi.TOPIC_LIQUIDITY_V4, pool, who], data="0x" + data, block=block, tx=tx
            )
        elif kind == "v3":
            topic, first = (abi.TOPIC_BURN_V3, "") if amount > 0 else (abi.TOPIC_MINT_V3, who[2:])
            data = first + abi.encode_uint(abs(amount)) + money * 2
            self.node.add_log(address=pool, topics=[topic, who, "0x" + low, "0x" + high], data="0x" + data, block=block, tx=tx)
        else:
            left = abi.encode_uint(round((1 - share) * 10**18))
            self.node.add_log(address=pool, topics=[abi.TOPIC_SYNC_V2], data="0x" + left * 2, block=block, tx=tx)
            topics = [abi.TOPIC_BURN_V2, who, who] if share > 0 else [abi.TOPIC_MINT_V2, who]
            moved = abi.encode_uint(round(abs(share) * 10**18))
            self.node.add_log(address=pool, topics=topics, data="0x" + moved * 2, block=block, tx=tx)
        self.node.seal_receipt(tx, sender=ROUTER, to=ROUTER)
        return tx

    def _swap_log(self, pool: str, kind: str, in0: int, in1: int, block: int, tx: str) -> None:
        price = abi.encode_uint(int(math.sqrt(abs(in1) / abs(in0)) * 2**96))
        rest = abi.encode_uint(self.liquidity.get(pool, 10**20)) + signed_word(0)
        who = [abi.topic_from_address(ROUTER), abi.topic_from_address(ROUTER)]
        if kind == "v2":
            data = "".join(abi.encode_uint(v) for v in (max(in0, 0), max(in1, 0), max(-in0, 0), max(-in1, 0)))
            topics, emitter = [abi.TOPIC_SWAP_V2, *who], pool
        elif kind == "v3":
            data = signed_word(in0) + signed_word(in1) + price + rest
            topics, emitter = [abi.TOPIC_SWAP_V3, *who], pool
        else:
            data = signed_word(-in0) + signed_word(-in1) + price + rest + abi.encode_uint(3000)
            topics, emitter = [abi.TOPIC_SWAP_V4, pool, who[0]], POOL_MANAGER
        self.node.add_log(address=emitter, topics=topics, data="0x" + data, block=block, tx=tx)

    def transfer(self, token: str, sender: str, recipient: str, *, amount: float, block: int, tx: str | None = None) -> str:
        standalone = tx is None
        tx = tx or tx_hash(next(self._transactions))
        self.node.add_transfer(
            token=token, sender=sender, recipient=recipient, amount=raw(token, amount), block=block, tx=tx
        )
        self.holdings[token, sender] = self.holdings.get((token, sender), 0.0) - amount
        self.holdings[token, recipient] = self.holdings.get((token, recipient), 0.0) + amount
        if standalone:
            self.node.seal_receipt(tx, sender=sender, to=token)
        return tx

    # -- contract reads --------------------------------------------------------------

    def _call(self, request: dict[str, Any]) -> str | None:
        target, data = request["to"].lower(), request["data"]
        selector, argument = data[:10], data[10:]
        if target in self.symbols:
            if selector in (abi.SEL_SYMBOL, abi.SEL_NAME):
                return abi_string(self.symbols[target])
            if selector == abi.SEL_DECIMALS:
                return "0x" + abi.encode_uint(6 if target == USDC else 18)
            if selector == abi.SEL_TOTAL_SUPPLY:
                return "0x" + abi.encode_uint(raw(target, self.supplies[target]))
            if selector == abi.SEL_BALANCE_OF:
                held = self.holdings.get((target, abi.address_from_word(argument[:64])), 0.0)
                return "0x" + abi.encode_uint(max(0, raw(target, held)))
            if selector == abi.SEL_OWNER and target in self.owners:
                return "0x" + abi.encode_address(self.owners[target])
            if selector == abi.SEL_TRANSFER:
                recipient, amount = abi.address_from_word(argument[:64]), abi.to_uint(argument[64:128]) / 10**18
                held = self.holdings.get((target, request.get("from", "").lower()), 0.0)
                refused = recipient in self.blocked.get(target, ()) or amount > self.largest_transfer.get(target, 1e30)
                return None if refused or amount > held * (1 + 1e-9) else "0x" + abi.encode_uint(1)
        if target in self.pools and self.pools[target][2] != "v4":
            if selector == abi.SEL_TOKEN0:
                return "0x" + abi.encode_address(self.pools[target][0])
            if selector == abi.SEL_TOKEN1:
                return "0x" + abi.encode_address(self.pools[target][1])
        if target in self.shares:
            if selector == abi.SEL_TOTAL_SUPPLY:
                return "0x" + abi.encode_uint(raw(target, sum(self.shares[target].values())))
            if selector == abi.SEL_BALANCE_OF:
                return "0x" + abi.encode_uint(raw(target, self.shares[target].get(abi.address_from_word(argument[:64]), 0)))
        return None


def run_up(
    market: FakeMarket,
    pool: str,
    token: str,
    *,
    start: int,
    prices: list[float],
    every: int = 60,
    first_trader: int = 0x10000,
    spend: float = 0.05,
    sells: bool = True,
) -> list[str]:
    """One buy per price, each by a new wallet, with a sell after every third one.
    Prices are native coins per whole token. Returns the buyers in order."""
    buyers = []
    for i, price in enumerate(prices):
        buyer, block = addr(first_trader + i), start + i * every
        market.buy(buyer, pool, token, amount=spend / price, spend=spend, block=block)
        buyers.append(buyer)
        if sells and i % 3 == 2:
            market.sell(buyers[i - 1], pool, token, amount=0.4 * spend / price, receive=0.4 * spend, block=block + 1)
    return buyers


def climb(low: float, high: float, steps: int, *, hold: int = 0) -> list[float]:
    """Geometric rise from `low` to `high`, then `hold` more trades at the top."""
    return [low * (high / low) ** (i / (steps - 1)) for i in range(steps)] + [high] * hold
