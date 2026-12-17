'''Tests for reading Furnace-published trade contracts.'''

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from nexus.strategy.trade_contract import (
    contract_digest,
    contract_product_kind,
    frozen_contract,
    load_trade_contract,
)

_SERIES = 'time_15m'
_CONTRACT: dict[str, Any] = {
    'rule_version': 1,
    'policy': {
        'product': {'kind': 'cash_spot', 'quantity_step': 0.001},
        'notional_rate': 1.0,
        'flat_threshold': 0.0,
    },
    'partition': [1, 2],
    'calibration': None,
    'rules': {'sizing': 'signal_change_post_cost_equity'},
}
_LIMEN_DIGEST = '536ab398d409300faebff27f5e5d99d184b00fa71dad06fda8b9fd6e7d737b44'


def _publish(
    conduit_dir: Path,
    *,
    contract: dict[str, Any] | None = None,
    served_digest: str | None = _LIMEN_DIGEST,
) -> None:
    entry: dict[str, Any] = {'path': f'{_SERIES}/latest.arrow', 'prediction_mode': 'target_exposure'}
    if served_digest is not None:
        entry['trade_contract_digest'] = served_digest
    manifest = {'version': 1, 'generated_at': '2026-01-01T00:00:00+00:00', 'series': {_SERIES: entry}}
    (conduit_dir / 'serving_manifest.json').write_text(json.dumps(manifest))
    if contract is not None:
        (conduit_dir / _SERIES).mkdir(parents=True, exist_ok=True)
        (conduit_dir / _SERIES / 'trade_contract.json').write_text(json.dumps(contract))


class TestContractDigest:

    def test_digest_matches_limen(self) -> None:

        '''
        The digest equals the one Limen's `contract_digest` computes for the same contract.
        '''

        assert contract_digest(_CONTRACT) == _LIMEN_DIGEST

    def test_digest_survives_a_json_round_trip(self) -> None:

        '''
        A contract written to JSON and read back keeps its digest.
        '''

        assert contract_digest(json.loads(json.dumps(_CONTRACT))) == _LIMEN_DIGEST

    def test_non_finite_number_raises(self) -> None:

        '''
        A contract holding NaN has no digest, as in Limen.
        '''

        with pytest.raises(ValueError, match='Out of range float values'):
            contract_digest({'policy': {'notional_rate': float('nan')}})


class TestContractProductKind:

    def test_returns_policy_product_kind(self) -> None:

        '''
        The product kind is read from `policy.product.kind`.
        '''

        assert contract_product_kind(_CONTRACT) == 'cash_spot'

    @pytest.mark.parametrize(
        'contract',
        [{}, {'policy': None}, {'policy': {'product': {}}}, {'policy': {'product': {'kind': 1}}}],
    )
    def test_missing_kind_raises(self, contract: dict[str, Any]) -> None:

        '''
        A contract without a string product kind is refused.
        '''

        with pytest.raises(ValueError, match=r'policy\.product\.kind'):
            contract_product_kind(contract)


class TestFrozenContract:

    def test_nested_mapping_refuses_changes(self) -> None:

        '''
        A mapping nested in the frozen contract cannot be changed.
        '''

        frozen = frozen_contract(_CONTRACT)

        with pytest.raises(TypeError):
            frozen['policy']['product']['kind'] = 'linear_perpetual'

    def test_lists_become_tuples(self) -> None:

        '''
        A list in the contract is returned as a tuple.
        '''

        frozen = frozen_contract({'policy': {'venues': ['binance', {'name': 'okx'}]}})

        venues = frozen['policy']['venues']
        assert venues == ('binance', {'name': 'okx'})
        with pytest.raises(TypeError):
            venues[1]['name'] = 'kraken'

    def test_leaves_the_original_unchanged(self) -> None:

        '''
        A change to the original after freezing does not reach the frozen copy.
        '''

        contract = json.loads(json.dumps(_CONTRACT))

        frozen = frozen_contract(contract)
        contract['policy']['product']['kind'] = 'linear_perpetual'

        assert frozen['policy']['product']['kind'] == 'cash_spot'


class TestLoadTradeContract:

    def test_returns_matching_contract(self, tmp_path: Path) -> None:

        '''
        A contract whose digest matches the manifest entry and the declaration is returned.
        '''

        _publish(tmp_path, contract=_CONTRACT)

        assert load_trade_contract(tmp_path, _SERIES, _LIMEN_DIGEST) == _CONTRACT

    @pytest.mark.parametrize('served_digest', [None, 'f' * 64])
    def test_manifest_digest_mismatch_raises(self, tmp_path: Path, served_digest: str | None) -> None:

        '''
        A series served under another digest, or none, is refused.
        '''

        _publish(tmp_path, contract=_CONTRACT, served_digest=served_digest)

        with pytest.raises(ValueError, match='is served under trade contract'):
            load_trade_contract(tmp_path, _SERIES, _LIMEN_DIGEST)

    def test_series_missing_from_manifest_raises(self, tmp_path: Path) -> None:

        '''
        A series the serving manifest does not list is refused.
        '''

        _publish(tmp_path, contract=_CONTRACT)

        with pytest.raises(ValueError, match='is served under trade contract None'):
            load_trade_contract(tmp_path, 'other_series', _LIMEN_DIGEST)

    @pytest.mark.parametrize('listed', [[], 'time_15m', None])
    def test_malformed_series_listing_raises(self, tmp_path: Path, listed: Any) -> None:

        '''
        A serving manifest whose `series` is not a mapping is refused with a ValueError.
        '''

        _publish(tmp_path, contract=_CONTRACT)
        manifest = json.loads((tmp_path / 'serving_manifest.json').read_text())
        manifest['series'] = listed
        (tmp_path / 'serving_manifest.json').write_text(json.dumps(manifest))

        with pytest.raises(ValueError, match='is served under trade contract None'):
            load_trade_contract(tmp_path, _SERIES, _LIMEN_DIGEST)

    def test_published_contract_mismatch_raises(self, tmp_path: Path) -> None:

        '''
        A published contract that does not hash to the declared digest is refused.
        '''

        _publish(tmp_path, contract={**_CONTRACT, 'rule_version': 2})

        with pytest.raises(ValueError, match='does not match digest'):
            load_trade_contract(tmp_path, _SERIES, _LIMEN_DIGEST)

    def test_contract_without_product_kind_raises(self, tmp_path: Path) -> None:

        '''
        A matching contract that names no product kind is refused.
        '''

        contract = {'rule_version': 1}
        _publish(tmp_path, contract=contract, served_digest=contract_digest(contract))

        with pytest.raises(ValueError, match=r'policy\.product\.kind'):
            load_trade_contract(tmp_path, _SERIES, contract_digest(contract))

    def test_missing_contract_file_raises(self, tmp_path: Path) -> None:

        '''
        A manifest naming the digest without a published contract file is refused.
        '''

        _publish(tmp_path)

        with pytest.raises(FileNotFoundError):
            load_trade_contract(tmp_path, _SERIES, _LIMEN_DIGEST)

    def test_missing_manifest_raises(self, tmp_path: Path) -> None:

        '''
        A conduit without a serving manifest is refused.
        '''

        with pytest.raises(FileNotFoundError):
            load_trade_contract(tmp_path, _SERIES, _LIMEN_DIGEST)
