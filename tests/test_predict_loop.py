'''Tests for the single-process Conduit PredictLoop.'''

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import polars as pl
import pytest

from nexus.core.domain.enums import OperationalMode, OrderSide
from nexus.core.domain.order_types import ExecutionMode, OrderType
from nexus.startup.sequencer import SignalBinding
from nexus.strategy.action import Action, ActionType
from nexus.strategy.base import Strategy
from nexus.strategy.context import StrategyContext
from nexus.strategy.executor import StrategyExecutor
from nexus.strategy.params import StrategyParams
from nexus.strategy.predict_loop import PredictLoop
from nexus.strategy.runner import StrategyRunner
from nexus.strategy.signal import Signal
from nexus.strategy.trade_contract import contract_digest, contract_product_kind, load_trade_contract

_SERIES = 'time_15m'
_TS = 1_700_000_000_000_000_000
_CLOSE = 70500.0
_POLL_COUNT = 3
_WAIT_SECONDS = 5
_MISSING_PROBABILITIES = [None, float('nan')]
_NON_FINITE_WARNING = 'non-finite probability, dispatching without it'
_CONTRACT: dict[str, Any] = {'rule_version': 1, 'policy': {'product': {'kind': 'cash_spot'}}}
_DIGEST = contract_digest(_CONTRACT)
_DECLARING_PARAMS = {'strat_a': StrategyParams(raw={'trade_contract': _CONTRACT})}


def _fixed_clock(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


def _context_provider(_strategy_id: str) -> StrategyContext:
    return StrategyContext(
        positions=(),
        capital_available=Decimal('10000'),
        operational_mode=OperationalMode.ACTIVE,
    )


def _write_manifest(
    conduit_dir: Path,
    generated_at: datetime,
    *,
    series: str = _SERIES,
    cohort_id: str = 'cohort_a',
    name: str = 'alpha',
    include_series: bool = True,
    entry_fields: dict[str, Any] | None = None,
) -> None:
    entries: dict[str, Any] = {}
    if include_series:
        entries[series] = {
            'cohort_id': cohort_id,
            'name': name,
            'path': f'{series}/latest.arrow',
            'rows': 1,
            'max_ts': _TS,
            **(entry_fields or {}),
        }

    manifest = {
        'version': 1,
        'generated_at': generated_at.isoformat(),
        'series': entries,
    }
    (conduit_dir / 'serving_manifest.json').write_text(json.dumps(manifest))


def _write_conduit_frame(
    conduit_dir: Path,
    *,
    series: str = _SERIES,
    rows: list[dict[str, Any]] | None = None,
    prediction_dtype: type[pl.DataType] = pl.Int8,
) -> None:
    if rows is None:
        rows = [
            {
                'ts': _TS,
                'prediction': 1,
                'probability': 0.85,
                'reason_code': 0,
            },
        ]

    frame = pl.DataFrame(
        rows,
        schema={
            'ts': pl.Int64,
            'prediction': prediction_dtype,
            'probability': pl.Float64,
            'reason_code': pl.Int8,
        },
    )
    series_dir = conduit_dir / series
    series_dir.mkdir(parents=True, exist_ok=True)
    frame.write_ipc(series_dir / 'latest.arrow')


def _write_arrow_frame(
    arrow_dir: Path,
    *,
    series: str = _SERIES,
    rows: list[dict[str, Any]] | None = None,
) -> None:
    if rows is None:
        rows = [{'ts': _TS, 'close': _CLOSE}]

    frame = pl.DataFrame(rows, schema={'ts': pl.Int64, 'close': pl.Float64})
    series_dir = arrow_dir / series
    series_dir.mkdir(parents=True, exist_ok=True)
    frame.write_ipc(series_dir / 'latest.arrow')


def _build_fixture(
    tmp_path: Path,
    generated_at: datetime,
    **manifest_kwargs: Any,
) -> tuple[Path, Path]:
    conduit_dir = tmp_path / 'conduit'
    arrow_dir = tmp_path / 'arrow'
    conduit_dir.mkdir()
    arrow_dir.mkdir()
    _write_manifest(conduit_dir, generated_at, **manifest_kwargs)
    _write_conduit_frame(conduit_dir)
    _write_arrow_frame(arrow_dir)
    return conduit_dir, arrow_dir


def _make_loop(
    conduit_dir: Path,
    arrow_dir: Path,
    runner: StrategyRunner,
    *,
    clock: Callable[[], datetime],
    action_submit: Callable[[list[Action], str], None] | None = None,
    binding: SignalBinding | None = None,
    strategy_params: dict[str, StrategyParams] | None = None,
) -> PredictLoop:
    return PredictLoop(
        runner=runner,
        signal_bindings=[binding or _binding()],
        context_provider=_context_provider,
        action_submit=action_submit,
        conduit_dir=conduit_dir,
        arrow_dir=arrow_dir,
        clock=clock,
        strategy_params=strategy_params,
    )


def _binding(
    strategy_id: str = 'strat_a',
    series: str = _SERIES,
    interval_seconds: int = 1,
) -> SignalBinding:
    return SignalBinding(
        strategy_id=strategy_id,
        series=series,
        interval_seconds=interval_seconds,
    )


def _declared_binding(contract: dict[str, Any] = _CONTRACT) -> SignalBinding:
    return SignalBinding(
        strategy_id='strat_a',
        series=_SERIES,
        interval_seconds=1,
        trade_contract_digest=contract_digest(contract),
        product_kind=contract_product_kind(contract),
    )


def _strategy_runner() -> tuple[MagicMock, StrategyRunner]:

    '''
    Create a StrategyRunner around a mocked Strategy so calls to `on_signal` can be counted.

    Returns:
        tuple[MagicMock, StrategyRunner]: The mocked strategy and the runner dispatching to it
    '''

    strategy = MagicMock(spec=Strategy)
    strategy.strategy_id = 'strat_a'
    strategy.on_signal.return_value = []
    return strategy, StrategyRunner({'strat_a': StrategyExecutor(strategy)})


def _count_polls(loop: PredictLoop, polls: int) -> threading.Event:

    '''
    Create an event that is set once the loop has resolved a signal the given number of times.

    Args:
        loop (PredictLoop): Loop whose signal resolution is counted
        polls (int): Number of resolutions after which the event is set

    Returns:
        threading.Event: Event set after the given number of resolutions
    '''

    polled = threading.Event()
    resolve = loop._resolve_signal
    count = 0

    def counting(binding: SignalBinding) -> tuple[Signal, int] | None:
        nonlocal count
        result = resolve(binding)
        count += 1
        if count >= polls:
            polled.set()
        return result

    loop._resolve_signal = counting  # type: ignore[method-assign]
    return polled


class TestPredictionModeAndContract:

    @pytest.mark.parametrize('entry_fields', [{}, {'prediction_mode': 'binary'}])
    def test_binary_series_dispatches_to_an_undeclared_strategy(
        self,
        tmp_path: Path,
        entry_fields: dict[str, Any],
    ) -> None:

        '''
        A series with no mode, or the binary mode, dispatches to a strategy that declares no contract.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now, entry_fields=entry_fields)
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 1

    @pytest.mark.parametrize('mode', ['signed', None, 3])
    def test_unknown_prediction_mode_skips_dispatch(self, tmp_path: Path, mode: object) -> None:

        '''
        A manifest entry naming a mode other than binary or target_exposure is skipped.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'prediction_mode': mode, 'trade_contract_digest': _DIGEST},
        )
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=_DECLARING_PARAMS,
        )

        loop.tick_once(_declared_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_target_exposure_series_skips_an_undeclared_strategy(self, tmp_path: Path) -> None:

        '''
        A strategy that declares no contract never acts on a target_exposure series.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'prediction_mode': 'target_exposure', 'trade_contract_digest': _DIGEST},
        )
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    @pytest.mark.parametrize('served', [None, 'f' * 64])
    def test_declared_strategy_skips_another_served_contract(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        served: str | None,
    ) -> None:

        '''
        A declaring strategy is skipped while its series is served under another contract or none, warned once per bar.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'trade_contract_digest': served},
        )
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=_DECLARING_PARAMS,
        )

        with caplog.at_level('WARNING', logger='nexus.strategy.predict_loop'):
            loop.tick_once(_declared_binding())
            loop.tick_once(_declared_binding())

        warned = [r for r in caplog.records if r.message == 'series not served under the declared trade contract, skipping tick']
        assert runner.dispatch_signal.call_count == 0
        assert len(warned) == 1
        assert warned[0].declared_digest == _DIGEST

    def test_skip_warns_again_on_a_new_bar(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:

        '''
        A skip still in force when the next bar is published is warned again for that bar.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'trade_contract_digest': 'f' * 64},
        )
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=_DECLARING_PARAMS,
        )

        with caplog.at_level('WARNING', logger='nexus.strategy.predict_loop'):
            loop.tick_once(_declared_binding())
            _write_conduit_frame(
                conduit_dir,
                rows=[{'ts': _TS + 1, 'prediction': 1, 'probability': 0.85, 'reason_code': 0}],
            )
            loop.tick_once(_declared_binding())
            loop.tick_once(_declared_binding())

        warned = [r.ts for r in caplog.records if r.message == 'series not served under the declared trade contract, skipping tick']
        assert warned == [_TS, _TS + 1]

    def test_declared_binding_skips_another_contract_without_params(self, tmp_path: Path) -> None:

        '''
        A binding declaring a contract is skipped under another one even when the loop is given no params.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'trade_contract_digest': 'f' * 64},
        )
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), binding=_declared_binding())

        loop.tick_once(_declared_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_binding_contract_outranks_params(self, tmp_path: Path) -> None:

        '''
        A cash_spot binding refuses a negative target even when the params passed to callbacks hold a perpetual contract.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, _ = _signed_fixture(tmp_path, now, -0.4)
        params = {'strat_a': StrategyParams(raw={'trade_contract': _PERPETUAL_CONTRACT})}
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), binding=_declared_binding(), strategy_params=params,
        )

        loop.tick_once(_declared_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_alternating_skip_reasons_warn_once_each_per_bar(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:

        '''
        Skip reasons that alternate on one bar are each warned once.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'prediction_mode': 'signed', 'trade_contract_digest': _DIGEST},
        )
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), binding=_declared_binding())

        with caplog.at_level('WARNING', logger='nexus.strategy.predict_loop'):
            loop.tick_once(_declared_binding())
            _write_manifest(conduit_dir, now, entry_fields={'trade_contract_digest': 'f' * 64})
            loop.tick_once(_declared_binding())
            _write_manifest(conduit_dir, now, entry_fields={'prediction_mode': 'signed', 'trade_contract_digest': _DIGEST})
            loop.tick_once(_declared_binding())

        assert [r.message for r in caplog.records] == [
            'unknown prediction mode, skipping tick',
            'series not served under the declared trade contract, skipping tick',
        ]

    def test_declared_strategy_resumes_when_its_contract_is_served_again(self, tmp_path: Path) -> None:

        '''
        A row skipped under another contract is dispatched once the series is served under the declared one.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'trade_contract_digest': 'f' * 64},
        )
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=_DECLARING_PARAMS,
        )

        loop.tick_once(_declared_binding())
        _write_manifest(conduit_dir, now, entry_fields={'trade_contract_digest': _DIGEST})
        loop.tick_once(_declared_binding())

        assert runner.dispatch_signal.call_count == 1


def _signed_fixture(
    tmp_path: Path,
    now: datetime,
    prediction: float,
    contract: dict[str, Any] = _CONTRACT,
) -> tuple[Path, Path, dict[str, StrategyParams]]:
    conduit_dir, arrow_dir = _build_fixture(
        tmp_path,
        now,
        entry_fields={'prediction_mode': 'target_exposure', 'trade_contract_digest': contract_digest(contract)},
    )
    _write_conduit_frame(
        conduit_dir,
        rows=[{'ts': _TS, 'prediction': prediction, 'probability': None, 'reason_code': 0}],
        prediction_dtype=pl.Float64,
    )
    return conduit_dir, arrow_dir, {'strat_a': StrategyParams(raw={'trade_contract': contract})}


_PERPETUAL_CONTRACT: dict[str, Any] = {'rule_version': 1, 'policy': {'product': {'kind': 'linear_perpetual'}}}


class TestTargetExposureIntake:

    @pytest.mark.parametrize('switch', ['signed', 'binary', 'from_binary', 'round_trip', 'refresh', 'missing', 'null'])
    def test_manifest_switch_retries_same_bar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str,
    ) -> None:
        '''A replacement during the read cannot dispatch or consume the bar, even on a round trip.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit, arrow, params = _signed_fixture(tmp_path, now, 0.35)
        binding = _declared_binding()
        if switch == 'from_binary':
            _write_manifest(conduit, now)
            binding = _binding()
            params = {}
        manifest = conduit / 'serving_manifest.json'
        original = manifest.read_bytes()
        frame = conduit / _SERIES / 'latest.arrow'
        initial = frame.read_bytes()
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit, arrow, runner, clock=_fixed_clock(now), strategy_params=params)
        read = loop._latest_usable_row

        def replace_during_read(path: str) -> dict[str, Any] | None:
            staged = conduit / 'next.json'
            manifest.rename(staged)
            if switch != 'missing':
                _write_manifest(conduit, now, include_series=False)
            if switch != 'refresh':
                prediction = {'binary': 0.0, 'from_binary': 1.0, 'null': None}.get(switch, 0.75)
                _write_conduit_frame(
                    conduit, prediction_dtype=pl.Float64,
                    rows=[{'ts': _TS, 'prediction': prediction, 'probability': None, 'reason_code': 0}],
                )
            row = read(path)
            if switch in ('round_trip', 'refresh'):
                manifest.write_bytes(original)
                frame.write_bytes(initial)
            return row

        with monkeypatch.context() as patch:
            patch.setattr(loop, '_latest_usable_row', replace_during_read)
            loop.tick_once(binding)
        runner.dispatch_signal.assert_not_called()
        manifest.write_bytes(original)
        if switch == 'from_binary':
            _write_conduit_frame(conduit)
        else:
            frame.write_bytes(initial)
        loop.tick_once(binding)
        runner.dispatch_signal.assert_called_once()

    @pytest.mark.parametrize('prediction', [0.0, 0.35, 1.0])
    def test_cash_spot_target_dispatches_as_float(self, tmp_path: Path, prediction: float) -> None:

        '''
        A target in [0, 1] on a cash_spot contract reaches the strategy unchanged, with its mode.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _signed_fixture(tmp_path, now, prediction)
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=params)

        loop.tick_once(_declared_binding())

        signal = runner.dispatch_signal.call_args[0][1]
        assert signal.get('_preds') == prediction
        assert type(signal.get('_preds')) is float
        assert signal.get('_prediction_mode') == 'target_exposure'

    @pytest.mark.parametrize('prediction', [-0.4, -1.0, 1.5, float('nan')])
    def test_cash_spot_target_out_of_bounds_skips_dispatch(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        prediction: float,
    ) -> None:

        '''
        A negative, oversized or NaN target on a cash_spot contract is skipped with one warning per bar.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _signed_fixture(tmp_path, now, prediction)
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=params)

        with caplog.at_level('WARNING', logger='nexus.strategy.predict_loop'):
            loop.tick_once(_declared_binding())
            loop.tick_once(_declared_binding())

        assert runner.dispatch_signal.call_count == 0
        assert [r.message for r in caplog.records] == ['target exposure out of bounds, skipping tick']

    def test_perpetual_negative_target_dispatches(self, tmp_path: Path) -> None:

        '''
        A negative target is accepted when the contract trades a linear perpetual.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _signed_fixture(tmp_path, now, -0.4, _PERPETUAL_CONTRACT)
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=params)

        loop.tick_once(_declared_binding(_PERPETUAL_CONTRACT))

        assert runner.dispatch_signal.call_args[0][1].get('_preds') == -0.4

    @pytest.mark.parametrize('prediction', [-1.5, 1.5])
    def test_perpetual_target_beyond_one_skips_dispatch(self, tmp_path: Path, prediction: float) -> None:

        '''
        A target beyond [-1, 1] is skipped whatever the product.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _signed_fixture(tmp_path, now, prediction, _PERPETUAL_CONTRACT)
        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=params)

        loop.tick_once(_declared_binding(_PERPETUAL_CONTRACT))

        assert runner.dispatch_signal.call_count == 0

    def test_binary_signal_carries_its_mode(self, tmp_path: Path) -> None:

        '''
        A binary series' signal names the binary mode.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_args[0][1].get('_prediction_mode') == 'binary'


def _published_signed_series(
    tmp_path: Path,
    now: datetime,
    prediction: float,
) -> tuple[Path, Path, dict[str, StrategyParams]]:

    '''
    Publish a cash_spot target_exposure series with its contract and bind it as startup does.

    Args:
        tmp_path (Path): Directory holding the conduit and arrow mounts
        now (datetime): Serving manifest generation time
        prediction (float): Target exposure of the single usable row

    Returns:
        tuple[Path, Path, dict[str, StrategyParams]]: Conduit mount, arrow mount and strategy params
    '''

    conduit_dir, arrow_dir, _ = _signed_fixture(tmp_path, now, prediction)
    (conduit_dir / _SERIES / 'trade_contract.json').write_text(json.dumps(_CONTRACT))
    contract = load_trade_contract(conduit_dir, _SERIES, _DIGEST)
    return conduit_dir, arrow_dir, {'strat_a': StrategyParams(raw={'trade_contract': contract})}


class TestSignedSeriesEndToEnd:

    def test_fractional_target_reaches_on_signal_with_its_contract(self, tmp_path: Path) -> None:

        '''
        A published fractional target reaches `on_signal` as a float, with the bound contract in params.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _published_signed_series(tmp_path, now, 0.35)
        strategy, runner = _strategy_runner()
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=params)

        loop.tick_once(_declared_binding())

        signal, received, _ = strategy.on_signal.call_args[0]
        assert signal.get('_preds') == 0.35
        assert signal.get('_prediction_mode') == 'target_exposure'
        assert dict(received.raw) == {'trade_contract': _CONTRACT}

    def test_negative_cash_spot_target_never_reaches_on_signal(self, tmp_path: Path) -> None:

        '''
        A negative target on a cash_spot contract is not passed to the strategy.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _published_signed_series(tmp_path, now, -0.4)
        strategy, runner = _strategy_runner()
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=params)

        loop.tick_once(_declared_binding())

        assert strategy.on_signal.call_count == 0

    def test_changed_served_digest_stops_dispatch(self, tmp_path: Path) -> None:

        '''
        Once Furnace serves the series under another contract, a new row is not passed to the strategy.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _published_signed_series(tmp_path, now, 0.35)
        strategy, runner = _strategy_runner()
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), strategy_params=params)

        loop.tick_once(_declared_binding())
        _write_manifest(
            conduit_dir,
            now,
            entry_fields={'prediction_mode': 'target_exposure', 'trade_contract_digest': 'f' * 64},
        )
        _write_conduit_frame(
            conduit_dir,
            rows=[{'ts': _TS + 1, 'prediction': 0.5, 'probability': None, 'reason_code': 0}],
            prediction_dtype=pl.Float64,
        )
        _write_arrow_frame(arrow_dir, rows=[{'ts': _TS + 1, 'close': _CLOSE}])
        loop.tick_once(_declared_binding())

        assert strategy.on_signal.call_count == 1
        assert strategy.on_signal.call_args[0][0].get('_preds') == 0.35

    def test_scheduler_passes_fractional_target_once(self, tmp_path: Path) -> None:

        '''
        On the scheduled path a fractional target reaches `on_signal` exactly once, with its contract.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _published_signed_series(tmp_path, now, 0.35)
        strategy, runner = _strategy_runner()
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), binding=_declared_binding(), strategy_params=params,
        )
        polled = _count_polls(loop, _POLL_COUNT)

        loop.start()
        try:
            assert polled.wait(timeout=_WAIT_SECONDS)
        finally:
            loop.stop()

        signal, received, _ = strategy.on_signal.call_args[0]
        assert strategy.on_signal.call_count == 1
        assert signal.get('_preds') == 0.35
        assert dict(received.raw) == {'trade_contract': _CONTRACT}

    def test_scheduler_skips_a_series_served_under_another_contract(self, tmp_path: Path) -> None:

        '''
        On the scheduled path a strategy never acts on its series while another contract is served.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir, params = _published_signed_series(tmp_path, now, 0.35)
        _write_manifest(
            conduit_dir,
            now,
            entry_fields={'prediction_mode': 'target_exposure', 'trade_contract_digest': 'f' * 64},
        )
        strategy, runner = _strategy_runner()
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), binding=_declared_binding(), strategy_params=params,
        )
        polled = _count_polls(loop, _POLL_COUNT)

        loop.start()
        try:
            assert polled.wait(timeout=_WAIT_SECONDS)
        finally:
            loop.stop()

        assert strategy.on_signal.call_count == 0


class TestPredictLoopTick:

    def test_emits_signal_and_dispatches(self, tmp_path: Path) -> None:
        '''A fresh manifest + usable row emits a Signal with
        `_preds`/`_probs`/`close` and dispatches it.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 1
        call = runner.dispatch_signal.call_args
        assert call[0][0] == 'strat_a'
        signal = call[0][1]
        assert isinstance(signal, Signal)
        assert signal.predictor_fn_id == f'strat_a:{_SERIES}'
        assert signal.get('_preds') == 1
        assert signal.get('_probs') == 0.85
        assert signal.get('close') == _CLOSE

    def test_action_submit_called_with_returned_actions(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        action = Action(
            action_type=ActionType.ENTER,
            direction=OrderSide.BUY,
            size=Decimal('0.01'),
            execution_mode=ExecutionMode.SINGLE_SHOT,
            order_type=OrderType.MARKET,
            deadline=300,
        )
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = [action]

        captured: list[tuple[list[Action], str]] = []

        def submitter(actions: list[Action], strategy_id: str) -> None:
            captured.append((actions, strategy_id))

        loop = _make_loop(
            conduit_dir,
            arrow_dir,
            runner,
            clock=_fixed_clock(now),
            action_submit=submitter,
        )

        loop.tick_once(_binding())

        assert captured == [([action], 'strat_a')]

    def test_action_submit_not_called_for_empty_actions(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        submitter = MagicMock()
        loop = _make_loop(
            conduit_dir,
            arrow_dir,
            runner,
            clock=_fixed_clock(now),
            action_submit=submitter,
        )

        loop.tick_once(_binding())

        assert submitter.call_count == 0

    def test_stale_manifest_skips_dispatch(self, tmp_path: Path) -> None:
        '''A manifest older than 120s yields no dispatch.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        generated_at = now - timedelta(seconds=121)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, generated_at)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_series_missing_from_manifest_skips_dispatch(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now, include_series=False)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_non_binary_prediction_skips_dispatch(self, tmp_path: Path) -> None:
        '''A prediction outside {0, 1} is rejected without dispatch.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': 2, 'probability': 0.85, 'reason_code': 0},
            ],
        )
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    @pytest.mark.parametrize('prediction', [0.7, -0.4, float('nan')])
    def test_fractional_float_prediction_skips_dispatch(
        self,
        tmp_path: Path,
        prediction: float,
    ) -> None:

        '''
        A float prediction on a binary series that is not exactly 0 or 1 is skipped rather than truncated to an int.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': prediction, 'probability': 0.85, 'reason_code': 0},
            ],
            prediction_dtype=pl.Float64,
        )
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    @pytest.mark.parametrize('prediction', [0.0, 1.0])
    def test_whole_float_prediction_dispatches_as_int(
        self,
        tmp_path: Path,
        prediction: float,
    ) -> None:

        '''
        A float prediction of exactly 0 or 1 on a binary series is dispatched as the int 0 or 1.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': prediction, 'probability': 0.85, 'reason_code': 0},
            ],
            prediction_dtype=pl.Float64,
        )
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        preds = runner.dispatch_signal.call_args[0][1].get('_preds')
        assert preds == int(prediction)
        assert type(preds) is int

    def test_null_probability_dispatches_with_none_probs(self, tmp_path: Path) -> None:

        '''
        A row without a probability reaches the strategy with `_probs` set to None.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': 1, 'probability': None, 'reason_code': 0},
            ],
        )
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 1
        signal = runner.dispatch_signal.call_args[0][1]
        assert signal.get('_preds') == 1
        assert '_probs' in signal.values
        assert signal.get('_probs') is None

    @pytest.mark.parametrize(
        ('probability', 'warnings'),
        [(None, 0), (float('nan'), 1)],
    )
    def test_null_probability_reaches_on_signal_once(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        probability: float | None,
        warnings: int,
    ) -> None:

        '''
        A row with a null or NaN probability reaches `on_signal` once however many times it is polled, and only a NaN is logged.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': 1, 'probability': probability, 'reason_code': 0},
            ],
        )

        strategy, runner = _strategy_runner()
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        binding = _binding()

        with caplog.at_level('WARNING', logger='nexus.strategy.predict_loop'):
            for _ in range(_POLL_COUNT):
                loop.tick_once(binding)

        logged = [r for r in caplog.records if r.message == _NON_FINITE_WARNING]
        assert strategy.on_signal.call_count == 1
        assert strategy.on_signal.call_args[0][0].get('_probs') is None
        assert len(logged) == warnings

    def test_null_prediction_skips_dispatch_and_is_not_retried(
        self,
        tmp_path: Path,
    ) -> None:

        '''
        A row without a prediction is skipped and its timestamp is recorded so the next tick ignores it.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': None, 'probability': 0.85, 'reason_code': 0},
            ],
        )
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        binding = _binding()

        loop.tick_once(binding)

        assert runner.dispatch_signal.call_count == 0
        assert loop._last_ts[(binding.strategy_id, binding.series)] == _TS

    def test_z_suffixed_generated_at_is_parsed(self, tmp_path: Path) -> None:
        '''A `Z`-suffixed manifest timestamp parses as UTC and dispatches.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        manifest = {
            'version': 1,
            'generated_at': '2026-01-01T00:00:00Z',
            'series': {
                _SERIES: {
                    'cohort_id': 'cohort_a',
                    'name': 'alpha',
                    'path': f'{_SERIES}/latest.arrow',
                    'rows': 1,
                    'max_ts': _TS,
                },
            },
        }
        (conduit_dir / 'serving_manifest.json').write_text(json.dumps(manifest))
        _write_conduit_frame(conduit_dir)
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 1

    def test_manifest_entry_missing_path_skips_dispatch(self, tmp_path: Path) -> None:
        '''A manifest series entry without `path` yields no dispatch.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        manifest = {
            'version': 1,
            'generated_at': now.isoformat(),
            'series': {
                _SERIES: {
                    'cohort_id': 'cohort_a',
                    'name': 'alpha',
                    'rows': 1,
                    'max_ts': _TS,
                },
            },
        }
        (conduit_dir / 'serving_manifest.json').write_text(json.dumps(manifest))
        _write_conduit_frame(conduit_dir)
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_only_usable_reason_code_rows_used(self, tmp_path: Path) -> None:
        '''Rows with reason_code != 0 are ignored; the latest rc==0 row
        is chosen even when a later-ts unusable row exists.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': 1, 'probability': 0.85, 'reason_code': 0},
                {'ts': _TS + 1, 'prediction': 0, 'probability': 0.10, 'reason_code': 3},
            ],
        )
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        signal = runner.dispatch_signal.call_args[0][1]
        assert signal.get('_preds') == 1

    def test_dedupe_same_ts_not_reemitted(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        binding = _binding()

        loop.tick_once(binding)
        loop.tick_once(binding)

        assert runner.dispatch_signal.call_count == 1

    def test_newer_ts_reemitted_after_dedupe(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        binding = _binding()

        loop.tick_once(binding)

        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS + 10, 'prediction': 0, 'probability': 0.2, 'reason_code': 0},
            ],
        )
        _write_arrow_frame(arrow_dir, rows=[{'ts': _TS + 10, 'close': 71000.0}])

        loop.tick_once(binding)

        assert runner.dispatch_signal.call_count == 2

    def test_missing_arrow_price_skips_dispatch(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(conduit_dir)
        _write_arrow_frame(arrow_dir, rows=[{'ts': _TS + 999, 'close': _CLOSE}])

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_missing_conduit_frame_file_skips_dispatch(self, tmp_path: Path) -> None:
        '''A manifest-declared series whose prediction frame file is
        absent (mid atomic-swap) warn-skips without raising.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_missing_arrow_frame_file_skips_dispatch(self, tmp_path: Path) -> None:
        '''A series whose OHLCV frame file is absent warn-skips without
        raising.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(conduit_dir)

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 0

    def test_dispatch_passes_the_strategys_params(self, tmp_path: Path) -> None:

        '''
        `on_signal` receives the bound strategy's params from the mapping.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(
            tmp_path, now, entry_fields={'trade_contract_digest': _DIGEST},
        )
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        params = _DECLARING_PARAMS['strat_a']
        loop = PredictLoop(
            runner=runner,
            signal_bindings=[_declared_binding()],
            context_provider=_context_provider,
            conduit_dir=conduit_dir,
            arrow_dir=arrow_dir,
            clock=_fixed_clock(now),
            strategy_params={'strat_a': params},
        )

        loop.tick_once(_declared_binding())

        assert runner.dispatch_signal.call_args[0][2] is params

    def test_dispatch_passes_empty_params_without_a_mapping(self, tmp_path: Path) -> None:

        '''
        `on_signal` receives empty params when no mapping is given.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)
        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert dict(runner.dispatch_signal.call_args[0][2].raw) == {}

    def test_prediction_one_maps_to_enter_preds(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_args[0][1].get('_preds') == 1

    def test_prediction_zero_maps_to_exit_preds(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        _write_manifest(conduit_dir, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': 0, 'probability': 0.10, 'reason_code': 0},
            ],
        )
        _write_arrow_frame(arrow_dir)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_args[0][1].get('_preds') == 0


class TestPredictLoopCohortLogging:

    def test_cohort_change_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now, cohort_id='cohort_a')

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        binding = _binding()

        with caplog.at_level('INFO', logger='nexus.strategy.predict_loop'):
            loop.tick_once(binding)

            _write_manifest(conduit_dir, now, cohort_id='cohort_b')
            _write_conduit_frame(
                conduit_dir,
                rows=[
                    {
                        'ts': _TS + 5,
                        'prediction': 1,
                        'probability': 0.9,
                        'reason_code': 0,
                    },
                ],
            )
            _write_arrow_frame(arrow_dir, rows=[{'ts': _TS + 5, 'close': 72000.0}])

            loop.tick_once(binding)

        changed = [r for r in caplog.records if r.message == 'cohort changed']
        assert len(changed) == 1
        assert changed[0].previous_cohort_id == 'cohort_a'
        assert changed[0].cohort_id == 'cohort_b'

    def test_cohort_does_not_gate_dispatch(self, tmp_path: Path) -> None:
        '''A cohort change is observational only: dispatch still fires.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now, cohort_id='cohort_b')

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        loop._last_cohort[('strat_a', _SERIES)] = 'cohort_a'

        loop.tick_once(_binding())

        assert runner.dispatch_signal.call_count == 1


class TestPredictLoopLogging:

    def test_logs_signal_before_dispatch(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        seen_at_dispatch: list[str] = []

        def capture(*_args: object, **_kwargs: object) -> list[Action]:
            seen_at_dispatch.extend(r.message for r in caplog.records)
            return []

        runner.dispatch_signal.side_effect = capture
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        with caplog.at_level('INFO', logger='nexus.strategy.predict_loop'):
            loop.tick_once(_binding())

        produced = [r for r in caplog.records if r.message == 'signal produced']
        assert len(produced) == 1
        assert produced[0].strategy_id == 'strat_a'
        assert produced[0].predictor_fn_id == f'strat_a:{_SERIES}'
        assert isinstance(produced[0].values, dict)
        assert 'signal produced' in seen_at_dispatch


class TestPredictLoopTickOncePropagation:

    def test_dispatch_exception_propagates(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.side_effect = RuntimeError('dispatch broke')
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        with pytest.raises(RuntimeError, match='dispatch broke'):
            loop.tick_once(_binding())

    def test_action_submit_exception_propagates(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = [
            Action(action_type=ActionType.ABORT, command_id='cmd_x'),
        ]

        def submitter(_actions: list[Action], _strategy_id: str) -> None:
            msg = 'submitter blew up'
            raise RuntimeError(msg)

        loop = _make_loop(
            conduit_dir,
            arrow_dir,
            runner,
            clock=_fixed_clock(now),
            action_submit=submitter,
        )

        with pytest.raises(RuntimeError, match='submitter blew up'):
            loop.tick_once(_binding())

    def test_raises_when_scheduler_running(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        binding = _binding(interval_seconds=3600)
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), binding=binding,
        )

        loop.start()
        try:
            with pytest.raises(RuntimeError, match='scheduler loop is running'):
                loop.tick_once(binding)
        finally:
            loop.stop()


class TestPredictLoopScheduler:

    def test_start_and_stop(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        runner.dispatch_signal.return_value = []
        binding = _binding(interval_seconds=10)
        loop = _make_loop(
            conduit_dir, arrow_dir, runner, clock=_fixed_clock(now), binding=binding,
        )

        loop.start()
        assert loop.running is True

        loop.stop()
        assert loop.running is False

    def test_scheduler_dispatches(self, tmp_path: Path) -> None:
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)

        runner = MagicMock(spec=StrategyRunner)
        dispatched = threading.Event()

        def track(*_args: Any, **_kwargs: Any) -> list[Action]:
            dispatched.set()
            return []

        runner.dispatch_signal.side_effect = track
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.start()
        try:
            assert dispatched.wait(timeout=3)
        finally:
            loop.stop()

        assert runner.dispatch_signal.call_args[0][0] == 'strat_a'

    @pytest.mark.parametrize('probability', _MISSING_PROBABILITIES)
    def test_scheduler_null_probability_reaches_on_signal_once(
        self,
        tmp_path: Path,
        probability: float | None,
    ) -> None:

        '''
        On the scheduled path a row with a null or NaN probability reaches `on_signal` exactly once.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': 1, 'probability': probability, 'reason_code': 0},
            ],
        )

        strategy, runner = _strategy_runner()
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        polled = _count_polls(loop, _POLL_COUNT)

        loop.start()
        try:
            assert polled.wait(timeout=_WAIT_SECONDS)
        finally:
            loop.stop()

        assert strategy.on_signal.call_count == 1
        assert strategy.on_signal.call_args[0][0].get('_probs') is None

    def test_scheduler_null_prediction_warns_once(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:

        '''
        On the scheduled path a row without a prediction is skipped and logged once, then left alone.
        '''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir, arrow_dir = _build_fixture(tmp_path, now)
        _write_conduit_frame(
            conduit_dir,
            rows=[
                {'ts': _TS, 'prediction': None, 'probability': 0.85, 'reason_code': 0},
            ],
        )

        runner = MagicMock(spec=StrategyRunner)
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))
        polled = _count_polls(loop, _POLL_COUNT)

        with caplog.at_level('WARNING', logger='nexus.strategy.predict_loop'):
            loop.start()
            try:
                assert polled.wait(timeout=_WAIT_SECONDS)
            finally:
                loop.stop()

        skipped = [r for r in caplog.records if r.message == 'null prediction, skipping tick']
        failed = [r for r in caplog.records if r.message == 'predict tick failed']
        assert runner.dispatch_signal.call_count == 0
        assert len(skipped) == 1
        assert failed == []

    def test_read_error_in_one_tick_does_not_stop_loop(self, tmp_path: Path) -> None:
        '''A first-tick read failure is caught; once the data appears the
        scheduler keeps polling and eventually dispatches.'''

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        conduit_dir = tmp_path / 'conduit'
        arrow_dir = tmp_path / 'arrow'
        conduit_dir.mkdir()
        arrow_dir.mkdir()
        (conduit_dir / 'serving_manifest.json').write_text('{ not valid json')

        runner = MagicMock(spec=StrategyRunner)
        dispatched = threading.Event()

        def track(*_args: Any, **_kwargs: Any) -> list[Action]:
            dispatched.set()
            return []

        runner.dispatch_signal.side_effect = track
        loop = _make_loop(conduit_dir, arrow_dir, runner, clock=_fixed_clock(now))

        loop.start()
        try:
            time.sleep(0.5)
            assert loop.running is True

            _write_manifest(conduit_dir, now)
            _write_conduit_frame(conduit_dir)
            _write_arrow_frame(arrow_dir)

            assert dispatched.wait(timeout=3)
        finally:
            loop.stop()
