"""EVM event topics, function selectors and the few ABI helpers this project needs.

Every constant here is recomputed from its signature by tests/test_evm_abi.py
(keccak-256), so a typo can't survive: a wrong topic would not fail loudly, it
would just make a whole DEX family invisible.

Only fixed-size words are decoded (addresses, integers) plus the one dynamic
type `symbol()`/`name()` return, so a full ABI library isn't worth a dependency.
"""
from __future__ import annotations

ZERO_ADDRESS = "0x" + "0" * 40
DEAD_ADDRESS = "0x000000000000000000000000000000000000dead"
BURN_ADDRESSES = frozenset({ZERO_ADDRESS, DEAD_ADDRESS, "0x" + "0" * 39 + "1"})

TOPIC_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

# Swap events. V3 also covers Algebra, Slipstream, Ramses and Kyber forks: they
# kept Uniswap V3's exact signature.
TOPIC_SWAP_V2 = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
TOPIC_SWAP_SOLIDLY = "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b"
TOPIC_SWAP_V3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
TOPIC_SWAP_PANCAKE_V3 = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
TOPIC_SWAP_V4 = "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"
SWAP_TOPICS: tuple[str, ...] = (
    TOPIC_SWAP_V2,
    TOPIC_SWAP_SOLIDLY,
    TOPIC_SWAP_V3,
    TOPIC_SWAP_PANCAKE_V3,
    TOPIC_SWAP_V4,
)

# Liquidity put in and taken out.
TOPIC_LIQUIDITY_V4 = "0xf208f4912782fd25c7f114ca3723a2d5dd6f3bcc3ac8db5af63baa85f711d5ec"
TOPIC_MINT_V3 = "0x7a53080ba414158be7ec69b987b5fb7d07dee101fe85488f0853ae16239d0bde"
TOPIC_BURN_V3 = "0x0c396cd989a39f4459b5fa1aed6a9a8dcdbc45908acfd67e028cd568da98982c"
TOPIC_MINT_V2 = "0x4c209b5fc8ad50758f13e2e1088ba56a560dff690a1c6fef26394f4c03821c4f"
TOPIC_BURN_V2 = "0xdccd412f0b1252819cb1fd330b93224ca42612892bb3f4f789976e6d81936496"
TOPIC_SYNC_V2 = "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"
TOPIC_SYNC_SOLIDLY = "0xcf2aa50876cdfbb541206f89af0ee78d44a2abf8d328e37fa4917f982149848a"

TOPIC_PAIR_CREATED = "0x0d3648bd0f6ba80134a33ba9275ac585d9d315f0ad8355cddefde31afa28d0e9"
TOPIC_POOL_CREATED = "0x783cca1c0412dd0d695e784568c96da2e9c22ff989357a2e8b1d9b2b4e6b7118"
TOPIC_POOL_INITIALIZED = "0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438"
POOL_CREATION_TOPICS = frozenset({TOPIC_PAIR_CREATED, TOPIC_POOL_CREATED, TOPIC_POOL_INITIALIZED})

TOPIC_USER_OPERATION = "0x49628fd1471006c1482da88028e9ce4dbb080b815c9b0344d39e5a8e6ec1419f"
"""UserOperationEvent of ERC-4337 entry points; its second topic is the smart account that acted."""

SEL_TOKEN0 = "0x0dfe1681"
SEL_TOKEN1 = "0xd21220a7"
SEL_SYMBOL = "0x95d89b41"
SEL_NAME = "0x06fdde03"
SEL_DECIMALS = "0x313ce567"
SEL_TOTAL_SUPPLY = "0x18160ddd"
SEL_OWNER = "0x8da5cb5b"
SEL_GET_OWNER = "0x893d20e8"
SEL_BALANCE_OF = "0x70a08231"
SEL_TRANSFER = "0xa9059cbb"
SEL_AGGREGATE3 = "0x82ad56cb"

# Where EIP-1967 proxies keep the address of the code they run.
IMPLEMENTATION_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
BEACON_SLOT = "0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50"

OWNER_POWERS: dict[str, tuple[tuple[str, str], ...]] = {
    "create more tokens": (
        ("mint(address,uint256)", "40c10f19"),
        ("mint(uint256)", "a0712d68"),
    ),
    "block wallets": (
        ("blacklist(address)", "f9f92be4"),
        ("setBlacklist(address,bool)", "153b0d1e"),
        ("addBlacklist(address)", "9cfe42da"),
        ("blacklistAddress(address,bool)", "455a4396"),
        ("addToBlacklist(address)", "44337ea1"),
        ("blockAddress(address)", "ad2bb1b3"),
        ("setBots(address[])", "b515566a"),
        ("addBots(address[])", "d34628cc"),
        ("setBot(address,bool)", "342aa8b5"),
    ),
    "stop all transfers": (
        ("pause()", "8456cb59"),
        ("setPaused(bool)", "16c38b3c"),
        ("setTradingEnabled(bool)", "c2e5ec04"),
        ("setTradingActive(bool)", "959bd6c2"),
    ),
    "change the tax": (
        ("setTaxes(uint256,uint256)", "c647b20e"),
        ("setTaxes(uint256,uint256,uint256)", "e9dae5ed"),
        ("setTax(uint256)", "2e5bb6ff"),
        ("setFee(uint256)", "69fe0e2d"),
        ("setFee(uint256,uint256)", "52f7c988"),
        ("setFees(uint256,uint256)", "0b78f9c0"),
        ("setFees(uint256,uint256,uint256)", "cec10c11"),
        ("updateFees(uint256,uint256)", "6db79437"),
        ("updateFees(uint256,uint256,uint256)", "22429085"),
        ("updateBuyFees(uint256,uint256,uint256)", "8095d564"),
        ("updateSellFees(uint256,uint256,uint256)", "c17b5b8c"),
        ("setBuyFee(uint256)", "0cc835a3"),
        ("setSellFee(uint256)", "8b4cee08"),
        ("setBuyTax(uint256)", "dc1052e2"),
        ("setSellTax(uint256)", "8cd09d50"),
    ),
}
"""What a token's owner may be able to do to its holders, by the functions that do it."""

# Same address on nearly every EVM chain; its presence is checked, not assumed.
MULTICALL3_ADDRESS = "0xca11bde05977b3631167028862be2a173976ca11"

_WORD = 64
_UINT256_MOD = 1 << 256
_SIGN_BIT = 1 << 255


def topic_from_address(address: str) -> str:
    """An address as an indexed event topic (left-padded to 32 bytes)."""
    return "0x" + address.lower().removeprefix("0x").rjust(_WORD, "0")


def address_from_word(word: str) -> str:
    """The address held in a 32-byte word (with or without 0x)."""
    return "0x" + word.removeprefix("0x")[-40:].lower()


def words(data: str) -> list[str]:
    """Split ABI data into 32-byte hex words, dropping a trailing partial one."""
    body = data.removeprefix("0x")
    return [body[i : i + _WORD] for i in range(0, len(body) - _WORD + 1, _WORD)]


def to_uint(word: str) -> int:
    return int(word, 16) if word else 0


def to_int(word: str) -> int:
    """Two's-complement signed 256-bit integer (int128/int256 are both sign-extended)."""
    value = int(word, 16) if word else 0
    return value - _UINT256_MOD if value & _SIGN_BIT else value


def encode_uint(value: int) -> str:
    return f"{value:064x}"


def encode_address(address: str) -> str:
    return address.lower().removeprefix("0x").rjust(_WORD, "0")


def decode_string(data: str | None) -> str | None:
    """Decode a `string` return value, or the bytes32 some old tokens return."""
    if not data or data == "0x":
        return None
    body = data.removeprefix("0x")
    try:
        if len(body) >= 128 and int(body[:64], 16) == 32:
            length = int(body[64:128], 16)
            if length > 4096:
                return None
            raw = bytes.fromhex(body[128 : 128 + length * 2])
        else:
            raw = bytes.fromhex(body[:64]).rstrip(b"\x00")
    except ValueError:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    return text or None


def encode_aggregate3(calls: list[tuple[str, str]]) -> str:
    """Calldata for Multicall3.aggregate3 with allowFailure=true on every call."""
    encoded: list[str] = []
    for target, calldata in calls:
        body = calldata.removeprefix("0x")
        padded = body.ljust((len(body) + _WORD - 1) // _WORD * _WORD, "0")
        encoded.append(
            encode_address(target) + encode_uint(1) + encode_uint(96) + encode_uint(len(body) // 2) + padded
        )
    offsets: list[str] = []
    position = len(calls) * 32
    for item in encoded:
        offsets.append(encode_uint(position))
        position += len(item) // 2
    return SEL_AGGREGATE3 + encode_uint(32) + encode_uint(len(calls)) + "".join(offsets) + "".join(encoded)


def decode_aggregate3(data: str, count: int) -> list[str | None]:
    """Each call's return data (0x...), or None where that call failed."""
    body = data.removeprefix("0x")

    def word_at(byte_offset: int) -> int:
        return int(body[byte_offset * 2 : byte_offset * 2 + _WORD], 16)

    array_start = word_at(0)
    if word_at(array_start) != count:
        raise ValueError("unexpected aggregate3 result length")
    items_start = array_start + 32
    results: list[str | None] = []
    for index in range(count):
        item = items_start + word_at(items_start + index * 32)
        success = word_at(item) == 1
        bytes_start = item + word_at(item + 32)
        length = word_at(bytes_start)
        payload = body[(bytes_start + 32) * 2 : (bytes_start + 32 + length) * 2]
        results.append("0x" + payload if success else None)
    return results
