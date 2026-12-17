'''Trade contracts published by Furnace beside each Conduit series.

A `target_exposure` series is served under a Limen trade contract.
Furnace writes the contract to `<conduit>/<series>/trade_contract.json`
and names its digest in the series' serving manifest entry. The digest
is computed exactly as Limen's `contract_digest`, so a strategy's
declared digest, the manifest's and the published file's can be
compared without importing Limen.
'''

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

__all__ = ['contract_digest', 'contract_product_kind', 'frozen_contract', 'load_trade_contract']

_MANIFEST_NAME = 'serving_manifest.json'
_CONTRACT_NAME = 'trade_contract.json'


def contract_digest(contract: Mapping[str, Any]) -> str:
    '''Compute the SHA-256 digest Limen assigns to a trade contract.

    Args:
        contract: Trade contract as exported by Limen.

    Returns:
        Hex SHA-256 of the contract as JSON with sorted keys and
        separators `,` and `:`.

    Raises:
        ValueError: When the contract holds a non-finite number.
    '''

    encoded = json.dumps(contract, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def contract_product_kind(contract: Mapping[str, Any]) -> str:
    '''Return the product kind a trade contract trades, such as `cash_spot`.

    Args:
        contract: Trade contract as exported by Limen.

    Returns:
        The contract's `policy.product.kind`.

    Raises:
        ValueError: When the contract names no product kind.
    '''

    policy = contract.get('policy')
    product = policy.get('product') if isinstance(policy, Mapping) else None
    kind = product.get('kind') if isinstance(product, Mapping) else None

    if not isinstance(kind, str):
        msg = 'trade contract names no policy.product.kind'
        raise ValueError(msg)

    return kind


def frozen_contract(value: Any) -> Any:
    '''Return a read-only copy of a trade contract.

    Every mapping becomes a read-only mapping and every list a tuple, at
    every depth, so a strategy callback cannot change the contract that
    another callback receives.

    Args:
        value: Trade contract, or any value nested in one.

    Returns:
        The read-only copy.
    '''

    if isinstance(value, Mapping):
        return MappingProxyType({key: frozen_contract(item) for key, item in value.items()})

    if isinstance(value, list):
        return tuple(frozen_contract(item) for item in value)

    return value


def load_trade_contract(conduit_dir: Path, series: str, digest: str) -> dict[str, Any]:
    '''Load the contract a series is served under and check it against a digest.

    Args:
        conduit_dir: Mount holding the serving manifest and series folders.
        series: Conduit series the contract belongs to.
        digest: Digest the caller declared for the series' contract.

    Returns:
        The published contract.

    Raises:
        ValueError: When the serving manifest does not list the series
            under `digest`, or the published contract's digest is not
            `digest`.
        OSError: When the serving manifest or the contract file cannot
            be read.
    '''

    manifest = json.loads((conduit_dir / _MANIFEST_NAME).read_text(encoding='utf-8'))
    listed = manifest.get('series') if isinstance(manifest, dict) else None
    entry = listed.get(series) if isinstance(listed, dict) else None
    served = entry.get('trade_contract_digest') if isinstance(entry, dict) else None

    if served != digest:
        msg = f'series {series!r} is served under trade contract {served!r}, not {digest!r}'
        raise ValueError(msg)

    contract = json.loads((conduit_dir / series / _CONTRACT_NAME).read_text(encoding='utf-8'))

    if not isinstance(contract, dict) or contract_digest(contract) != digest:
        msg = f'published trade contract for series {series!r} does not match digest {digest!r}'
        raise ValueError(msg)

    contract_product_kind(contract)

    return contract
