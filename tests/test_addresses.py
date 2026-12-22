from __future__ import annotations

import pytest

from snipe_rugg.core.addresses import is_evm_address, is_solana_address


@pytest.mark.parametrize(
    ("text", "solana", "evm"),
    [
        ("7ciiS6jxZh7kb6MVvmTMjwXWd59XT9jXLUdF3Z3PfVdj", True, False),
        ("11111111111111111111111111111111", True, False),
        ("7ciiS6jxZh7kb6MVvmTMjwXWd59XT9jXLUdF3Z3PfVd0", False, False),  # 0 isn't in the alphabet
        ("7ciiS6jxZh7kb6MVvmTMjwXWd59XT9jXLUdF3Z3P", False, False),  # truncated
        ("0x51d502710b206c8e0e64c6925d134aee217dd972", False, True),
        ("0x51D502710b206c8e0e64c6925d134aee217dd972", False, True),
        ("0x51d502710b206c8e0e64c6925d134aee217dd9", False, False),
        ("", False, False),
    ],
)
def test_addresses_are_recognised(text, solana, evm):
    assert is_solana_address(text) is solana
    assert is_evm_address(text) is evm
