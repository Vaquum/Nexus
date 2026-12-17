'''Startup sequencer for Manager instance initialization.'''

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import structlog

from nexus.core.domain.enums import OperationalMode, OrderSide
from nexus.core.domain.instance_state import InstanceState
from nexus.core.domain.position import Position
from nexus.core.health_evaluator import HealthEvaluator, HealthSnapshot
from nexus.infrastructure.praxis_connector.praxis_outbound import PraxisOutbound
from nexus.infrastructure.manifest import Manifest, TimerSpec, load_manifest
from nexus.infrastructure.state_store import StateStore
from nexus.startup.error import StartupError
from nexus.strategy.action import Action
from nexus.strategy.context import StrategyContext
from nexus.strategy.executor import StrategyExecutor
from nexus.strategy.loader import instantiate_strategy
from nexus.strategy.params import StrategyParams
from nexus.strategy.runner import StrategyRunner
from nexus.strategy.trade_contract import (
    contract_product_kind,
    frozen_contract,
    load_trade_contract,
)

_ZERO = Decimal(0)
_HUNDRED = Decimal('100')
_DEFAULT_CONDUIT_DIR = Path('/opt/conduit')
_log = structlog.get_logger()

__all__ = ['SignalBinding', 'StartupSequencer']


@dataclass(frozen=True)
class SignalBinding:
    '''A strategy bound to a Conduit prediction series.

    Args:
        strategy_id: Strategy this binding feeds signals to.
        series: Conduit series identifier read from the serving manifest.
        interval_seconds: How often to poll Conduit for a new prediction.
        name: Optional human-readable cohort/series label for logs.
        trade_contract_digest: Digest of the trade contract the strategy
            declares, or None when it declares none.
        product_kind: Product kind of the declared trade contract, such
            as `cash_spot`, or None when the strategy declares none.
    '''

    strategy_id: str
    series: str
    interval_seconds: int
    name: str | None = None
    trade_contract_digest: str | None = None
    product_kind: str | None = None


class StartupSequencer:
    '''Orchestrates the startup sequence for a Manager instance.

    Executes steps in order: load manifest (source of account_id and
    allocated_capital) → bind trade contracts → recover state (snapshot + WAL) → register with
    Trading → reconcile capital → instantiate strategies → restore
    strategy state → replay strategy events → build signal bindings →
    register timers → determine mode → dispatch on_startup.

    Args:
        state_store: Persistence facade for state recovery.
        manifest_path: Path to the strategy manifest YAML file.
        strategies_base_path: Base path for resolving strategy file paths.
        strategy_state_path: Directory for strategy state blob files.
        praxis_outbound: Outbound connector for Praxis Trading operations.
        health_evaluator: `HealthEvaluator` consulted by `_determine_mode`
            to start the instance in REDUCE_ONLY/HALTED when boot-time
            health is degraded. Falls back to a default-thresholds
            evaluator when omitted.
        health_snapshot: Optional `HealthSnapshot` driving the
            boot-time mode decision; `_determine_mode` synthesizes a
            healthy default when omitted.
        action_submit: Optional callback invoked with `(actions,
            strategy_id)` for actions that strategies return from
            `on_startup`. When omitted at construction the actions
            are buffered into `_pending_startup_actions` for the
            launcher to drain via `drain_pending_startup_actions`
            once the runtime submitter is wired.
        conduit_dir: Mount holding the Conduit serving manifest and each
            series' published trade contract. Read only for strategies
            that declare a `trade_contract_digest`.
    '''

    def __init__(
        self,
        state_store: StateStore,
        manifest_path: Path,
        strategies_base_path: Path,
        strategy_state_path: Path | None = None,
        praxis_outbound: PraxisOutbound | None = None,
        health_evaluator: HealthEvaluator | None = None,
        health_snapshot: HealthSnapshot | None = None,
        action_submit: Callable[[list[Action], str], None] | None = None,
        conduit_dir: Path = _DEFAULT_CONDUIT_DIR,
    ) -> None:
        if not isinstance(state_store, StateStore):
            msg = 'state_store must be a StateStore instance'
            raise ValueError(msg)

        if not isinstance(manifest_path, Path):
            msg = 'manifest_path must be a Path'
            raise ValueError(msg)

        if not isinstance(strategies_base_path, Path):
            msg = 'strategies_base_path must be a Path'
            raise ValueError(msg)

        if strategy_state_path is not None and not isinstance(strategy_state_path, Path):
            msg = 'strategy_state_path must be a Path or None'
            raise ValueError(msg)

        self._state_store = state_store
        self._manifest_path = manifest_path
        self._strategies_base_path = strategies_base_path
        self._strategy_state_path = strategy_state_path
        self._praxis_outbound = praxis_outbound
        self._health_evaluator = health_evaluator
        self._health_snapshot = health_snapshot
        self._action_submit = action_submit
        self._conduit_dir = conduit_dir

        self._state: InstanceState | None = None
        self._manifest: Manifest | None = None
        self._runner: StrategyRunner | None = None
        self._mode: OperationalMode | None = None
        self._signal_bindings: list[SignalBinding] = []
        self._timer_specs: dict[str, tuple[TimerSpec, ...]] = {}
        self._pending_startup_actions: dict[str, list[Action]] = {}
        self._strategy_params: dict[str, StrategyParams] = {}
        self._product_kinds: dict[str, str] = {}

    @property
    def timer_specs(self) -> dict[str, tuple[TimerSpec, ...]]:
        '''Return registered timer specs by strategy_id.'''

        return dict(self._timer_specs)

    @property
    def strategy_params(self) -> dict[str, StrategyParams]:
        '''Return the params each strategy's callbacks receive, by strategy_id.

        A strategy that declares a `trade_contract_digest` receives its
        contract under `trade_contract`; every other strategy receives
        empty params.
        '''

        return dict(self._strategy_params)

    @property
    def signal_bindings(self) -> list[SignalBinding]:
        '''Return Conduit signal bindings built during startup.'''

        return list(self._signal_bindings)

    @property
    def instance_state(self) -> InstanceState | None:
        '''Return the live `InstanceState` after `_recover_state` has run.

        Returns the actual mutable state object — not a copy — so callers
        (notably the launcher's runtime `context_provider` and OutcomeLoop)
        observe reservations, position changes, and operational-mode
        transitions made by validator stages and outcome processing.

        `None` before `start()` (or before `_recover_state()`) has run.
        '''

        return self._state

    @property
    def manifest(self) -> Manifest | None:
        '''Return the loaded `Manifest`, or `None` before `_load_manifest()`.

        Exposed alongside `instance_state` so the launcher's runtime
        `context_provider` can derive per-strategy budgets from
        `manifest.capital_pool` × `strategy.capital_pct` without
        reaching into private attrs.
        '''

        return self._manifest

    def start(self) -> StrategyRunner:
        '''Execute the full startup sequence.

        Returns:
            Configured StrategyRunner ready for event dispatch.

        Raises:
            StartupError: If any step fails.
        '''

        self._load_manifest()
        self._bind_trade_contracts()
        self._recover_state()
        self._register_with_trading()
        self._reconcile_capital()
        self._instantiate_strategies()
        self._restore_strategy_state()
        self._replay_strategy_events()
        self._build_signal_bindings()
        self._register_timers()
        self._determine_mode()
        self._dispatch_startup()

        if self._runner is None:
            raise StartupError('start', 'runner not initialized')

        return self._runner

    def drain_pending_startup_actions(
        self,
        submitter: Callable[[list[Action], str], None],
    ) -> None:

        '''Forward buffered `on_startup` actions through `submitter`.

        `_dispatch_startup` runs inside `start()` before the launcher
        has assembled the validation pipeline / capital controller /
        submitter (those depend on `instance_state`, which only
        materialises during `start()` itself). Strategy actions
        captured at that point are stashed in
        `_pending_startup_actions` until the launcher finishes wiring
        and calls this method, which submits them in arrival order.
        Idempotent: subsequent calls find an empty buffer and no-op.
        Submitter exceptions per strategy are caught and logged so
        one bad strategy does not block the rest.
        '''

        if not self._pending_startup_actions:
            return

        pending = self._pending_startup_actions
        self._pending_startup_actions = {}

        for strategy_id, actions in pending.items():
            if not actions:
                continue
            try:
                submitter(actions, strategy_id)
            except Exception:  # noqa: BLE001 - submitter must not abort drain
                _log.exception(
                    'pending on_startup action submission raised',
                    strategy_id=strategy_id,
                )

    def _recover_state(self) -> None:
        '''Recover InstanceState from snapshot and WAL.

        Delegates to StateStore.recover() which loads the latest snapshot
        and replays STATE_MUTATION entries from WAL atomically. If no
        persisted state exists (fresh start), creates initial state from
        manifest capital_pool (the operational allocation — NOT
        allocated_capital, which is the infrastructure ceiling). Same
        code path for fresh start and crash recovery.
        '''

        try:
            self._state = self._state_store.recover()
            if self._state is None:
                if self._manifest is None:
                    raise StartupError(
                        'recover_state',
                        'manifest not loaded; cannot bootstrap fresh InstanceState',
                    )
                self._state = InstanceState.fresh(self._manifest.capital_pool)
        except StartupError:
            raise
        except Exception as e:
            raise StartupError('recover_state', str(e)) from e

    def _register_with_trading(self) -> None:
        '''Register this account with Trading sub-system via PraxisOutbound.'''

        if self._praxis_outbound is None or self._manifest is None:
            _log.warning('praxis_outbound or manifest not configured, skipping registration')
            return

        try:
            self._praxis_outbound.register_account(self._manifest.account_id)
        except Exception as e:
            raise StartupError('register_with_trading', str(e)) from e

    def _import_praxis_position(
        self,
        trade_id: str,
        praxis_pos: Any,
        qty: Decimal,
        price: Decimal,
    ) -> Position | None:
        '''Build a Nexus Position from a Praxis-only position when possible.

        Returns the imported Position, or None if the Praxis position lacks
        the fields Nexus requires (e.g. strategy_id, symbol, side).
        '''

        resolved = self._resolve_imported_position_fields(trade_id, praxis_pos, qty)
        if resolved is None:
            return None
        strategy_id, symbol, side = resolved

        try:
            imported = Position(
                trade_id=trade_id,
                strategy_id=strategy_id,
                symbol=symbol,
                side=side,
                size=qty,
                entry_price=price,
                avg_cost_basis=price,
            )
        except ValueError as e:
            _log.warning(
                'cannot import Praxis-only position with invalid fields',
                trade_id=trade_id,
                error=str(e),
            )
            return None

        _log.info(
            'imported Praxis-only position',
            trade_id=trade_id,
            strategy_id=strategy_id,
            symbol=symbol,
            size=str(qty),
        )
        return imported

    def _resolve_imported_position_fields(
        self,
        trade_id: str,
        praxis_pos: Any,
        qty: Decimal,
    ) -> tuple[str, str, OrderSide] | None:
        '''Extract and validate strategy_id / symbol / side from a Praxis position.'''

        strategy_id = getattr(praxis_pos, 'strategy_id', None)
        if not isinstance(strategy_id, str) or not strategy_id.strip():
            _log.warning(
                'cannot import Praxis-only position without strategy_id',
                trade_id=trade_id,
                praxis_qty=str(qty),
            )
            return None

        symbol = getattr(praxis_pos, 'symbol', None)
        if not isinstance(symbol, str) or not symbol.strip():
            _log.warning(
                'cannot import Praxis-only position without symbol',
                trade_id=trade_id,
            )
            return None

        praxis_side = getattr(praxis_pos, 'side', None)
        side_value = getattr(praxis_side, 'value', None)
        try:
            side = OrderSide(side_value)
        except ValueError:
            _log.warning(
                'cannot import Praxis-only position with invalid side',
                trade_id=trade_id,
                side=repr(praxis_side),
            )
            return None

        return strategy_id, symbol, side

    def _reconcile_capital(self) -> None:
        '''Reconcile capital state against Trading positions.

        Pulls positions from Praxis, compares against Nexus state by trade_id,
        updates position_notional to match actual venue state. Logs discrepancies.
        '''

        if self._praxis_outbound is None or self._manifest is None:
            _log.warning('praxis_outbound or manifest not configured, skipping reconciliation')
            return

        if self._state is None:
            raise StartupError('reconcile_capital', 'state not recovered')

        try:
            praxis_positions = self._praxis_outbound.pull_positions(self._manifest.account_id)
        except Exception as e:
            raise StartupError('reconcile_capital', str(e)) from e

        praxis_by_trade_id: dict[str, Any] = {}

        try:
            for key, pos in praxis_positions.items():
                trade_id = getattr(pos, 'trade_id', None)
                if not isinstance(trade_id, str):
                    _log.warning(
                        'skipping Praxis position without a string trade_id',
                        key=repr(key),
                    )
                    continue
                praxis_by_trade_id[trade_id] = pos
        except Exception as e:
            raise StartupError('reconcile_capital', f'failed to parse Praxis positions: {e}') from e

        nexus_only_trade_ids = [
            trade_id for trade_id in self._state.positions
            if trade_id not in praxis_by_trade_id
        ]
        if nexus_only_trade_ids:
            nexus_only = {
                trade_id: {
                    'strategy_id': self._state.positions[trade_id].strategy_id,
                    'size': str(self._state.positions[trade_id].size),
                    'entry_price': str(self._state.positions[trade_id].entry_price),
                }
                for trade_id in nexus_only_trade_ids
            }
            _log.error(
                'boot reconciliation found Nexus positions absent from the '
                'Praxis snapshot; preserving Nexus state and failing closed '
                'rather than deleting live positions — a silent deletion here '
                'would orphan the venue holding the position. Investigate the '
                'divergence (e.g. a Praxis replay that did not rebuild the '
                'position) before restarting',
                nexus_only=nexus_only,
            )
            raise StartupError(
                'reconcile_capital',
                'Nexus-only positions not present in Praxis snapshot: '
                f'{sorted(nexus_only_trade_ids)}',
            )

        praxis_total_notional = _ZERO

        for trade_id, praxis_pos in praxis_by_trade_id.items():
            try:
                qty = Decimal(str(praxis_pos.qty))
                price = Decimal(str(praxis_pos.avg_entry_price))
            except (AttributeError, ArithmeticError) as e:
                _log.warning('skipping position with invalid fields', trade_id=trade_id, error=str(e))
                continue

            nexus_pos = self._state.positions.get(trade_id)

            if nexus_pos is None:
                imported = self._import_praxis_position(trade_id, praxis_pos, qty, price)
                if imported is None:
                    _log.warning(
                        'Praxis-only position rejected by import — skipping '
                        'qty * price contribution to position_notional so '
                        'reconcile_at_boot per_strategy_deployed rebuild '
                        '(which sources only from state.positions) does not '
                        'leave position_notional > sum(per_strategy_deployed) '
                        'and trip the attribution-mismatch denial',
                        trade_id=trade_id,
                        qty=str(qty),
                        praxis_avg_entry_price=str(price),
                    )
                    continue
                self._state.positions[trade_id] = imported
                praxis_total_notional += qty * price
                continue

            if nexus_pos.size != qty:
                _log.warning(
                    'position size mismatch — adopting Praxis qty as truth',
                    trade_id=trade_id,
                    nexus_size=str(nexus_pos.size),
                    praxis_qty=str(qty),
                )
                nexus_pos.size = qty

            basis_price = nexus_pos.avg_cost_basis
            if basis_price == _ZERO:
                fallback_price = price if price != _ZERO else nexus_pos.entry_price
                _log.warning(
                    'nexus avg_cost_basis is zero during reconciliation; '
                    'using fallback price and persisting it onto the '
                    'position so reconcile_at_boot, _compute_exit_cost_basis, '
                    'and the next EXIT fill all see a consistent non-zero '
                    'cost basis',
                    trade_id=trade_id,
                    nexus_avg_cost_basis=str(nexus_pos.avg_cost_basis),
                    praxis_avg_entry_price=str(price),
                    nexus_entry_price=str(nexus_pos.entry_price),
                    fallback_price=str(fallback_price),
                )
                basis_price = fallback_price
                nexus_pos.avg_cost_basis = fallback_price

            praxis_total_notional += qty * basis_price

        old_notional = self._state.capital.position_notional

        if old_notional != praxis_total_notional:
            _log.warning(
                'position_notional adjusted',
                old=str(old_notional),
                new=str(praxis_total_notional),
            )
            self._state.capital.position_notional = praxis_total_notional

            try:
                self._state_store.checkpoint(self._state)
            except Exception as e:
                raise StartupError('reconcile_capital', f'checkpoint after reconciliation failed: {e}') from e

        _log.info(
            'capital reconciliation complete',
            nexus_positions=len(self._state.positions),
            praxis_positions=len(praxis_by_trade_id),
            position_notional=str(self._state.capital.position_notional),
        )

    def _load_manifest(self) -> None:
        '''Load and validate strategy manifest.'''

        try:
            self._manifest = load_manifest(self._manifest_path)
        except Exception as e:
            raise StartupError('load_manifest', str(e)) from e

    def _instantiate_strategies(self) -> None:
        '''Instantiate strategy classes and build StrategyRunner.'''

        if self._manifest is None:
            raise StartupError('instantiate_strategies', 'manifest not loaded')

        try:
            executors: dict[str, StrategyExecutor] = {}

            for spec in self._manifest.strategies:
                strategy_id = spec.strategy_id.strip()
                strategy = instantiate_strategy(spec, self._strategies_base_path)
                executors[strategy_id] = StrategyExecutor(strategy)

            self._runner = StrategyRunner(executors)
        except Exception as e:
            raise StartupError('instantiate_strategies', str(e)) from e

    def _restore_strategy_state(self) -> None:
        '''Call on_load(bytes) on each strategy for state restoration.

        Loads strategy state from {strategy_state_path}/{strategy_id}.bin
        if the file exists, otherwise passes empty bytes. Same code path
        for fresh start (no files) and crash recovery (files exist).
        '''

        if self._runner is None:
            raise StartupError('restore_strategy_state', 'runner not initialized')

        if self._manifest is None:
            raise StartupError('restore_strategy_state', 'manifest not loaded')

        if self._strategy_state_path is None:
            _log.warning('strategy_state_path not configured, skipping state restoration')
            return

        for spec in self._manifest.strategies:
            strategy_id = spec.strategy_id.strip()

            if '/' in strategy_id or '\\' in strategy_id:
                _log.error('unsafe strategy_id rejected', strategy_id=strategy_id)
                continue

            state_file = self._strategy_state_path / f'{strategy_id}.bin'

            if state_file.exists():
                try:
                    data = state_file.read_bytes()
                except OSError:
                    _log.exception('failed to read strategy state', strategy_id=strategy_id)
                    data = b''
            else:
                data = b''

            try:
                self._runner.dispatch_load(strategy_id, data)
            except Exception:  # noqa: BLE001 - intentional catch-all for strategy code
                _log.exception('on_load failed', strategy_id=strategy_id)

    def _replay_strategy_events(self) -> None:
        '''Replay strategy events from WAL for state reconstruction.

        Reads STRATEGY_EVENT entries from WAL via StateStore and dispatches
        them to the appropriate strategies. Strategies can use these events
        to rebuild internal state (e.g., P&L tracking, position history).
        Same code path for fresh start (no events) and crash recovery (events exist).
        '''

        if self._runner is None:
            raise StartupError('replay_strategy_events', 'runner not initialized')

        if self._manifest is None:
            raise StartupError('replay_strategy_events', 'manifest not loaded')

        try:
            events = self._state_store.read_events()
        except Exception as e:
            raise StartupError('replay_strategy_events', str(e)) from e

        if not events:
            return

        known_strategies = {spec.strategy_id.strip() for spec in self._manifest.strategies}

        for event in events:
            strategy_id = event.strategy_id.strip()

            if strategy_id not in known_strategies:
                _log.warning('skipping event for unknown strategy', strategy_id=strategy_id)
                continue

            try:
                self._runner.dispatch_event_replay(strategy_id, event)
            except Exception:  # noqa: BLE001 - intentional catch-all for strategy code
                _log.exception('on_event_replay failed', strategy_id=strategy_id)

    def _build_signal_bindings(self) -> None:
        '''Build one SignalBinding per manifest strategy.

        Each strategy's `signal` spec names the Conduit series the
        PredictLoop polls for that strategy. No filesystem access, no
        model reconstruction, no cache — the binding is a plain
        descriptor consumed by the runtime poller.
        '''

        if self._manifest is None:
            raise StartupError('build_signal_bindings', 'manifest not loaded')

        self._signal_bindings = [
            SignalBinding(
                strategy_id=spec.strategy_id,
                series=spec.signal.series,
                interval_seconds=spec.signal.interval_seconds,
                name=spec.signal.name,
                trade_contract_digest=spec.trade_contract_digest,
                product_kind=self._product_kinds.get(spec.strategy_id),
            )
            for spec in self._manifest.strategies
        ]

        for binding in self._signal_bindings:
            _log.info(
                'signal binding',
                strategy_id=binding.strategy_id,
                series=binding.series,
                interval_seconds=binding.interval_seconds,
                name=binding.name,
            )

    def _bind_trade_contracts(self) -> None:
        '''Load each declaring strategy's trade contract from the Conduit.

        A strategy that declares a `trade_contract_digest` starts only
        when its series' serving manifest entry names that digest and
        the published contract hashes to it.
        '''

        if self._manifest is None:
            raise StartupError('bind_trade_contracts', 'manifest not loaded')

        for spec in self._manifest.strategies:
            if spec.trade_contract_digest is None:
                self._strategy_params[spec.strategy_id] = StrategyParams(raw={})
                continue

            try:
                contract = load_trade_contract(
                    self._conduit_dir, spec.signal.series, spec.trade_contract_digest,
                )
            except (OSError, ValueError) as e:
                msg = f'strategy {spec.strategy_id} trade contract refused: {e}'
                raise StartupError('bind_trade_contracts', msg) from e

            self._product_kinds[spec.strategy_id] = contract_product_kind(contract)
            self._strategy_params[spec.strategy_id] = StrategyParams(
                raw={'trade_contract': frozen_contract(contract)},
            )
            _log.info(
                'trade contract bound',
                strategy_id=spec.strategy_id,
                series=spec.signal.series,
                trade_contract_digest=spec.trade_contract_digest,
            )

    def _register_timers(self) -> None:
        '''Register strategy timers from manifest.

        Collects timer specs per strategy from the manifest. The caller
        creates and starts a TimerLoop from the stored specs.
        '''

        if self._manifest is None:
            raise StartupError('register_timers', 'manifest not loaded')

        strategy_timers: dict[str, tuple[TimerSpec, ...]] = {}

        for spec in self._manifest.strategies:
            if spec.timers:
                strategy_timers[spec.strategy_id] = spec.timers
                for t in spec.timers:
                    _log.info(
                        'registered timer',
                        strategy_id=spec.strategy_id,
                        timer_id=t.timer_id,
                        interval_seconds=t.interval_seconds,
                    )

        self._timer_specs = strategy_timers

    def _determine_mode(self) -> None:
        '''Determine operational mode based on health.

        Evaluates health snapshot against thresholds if a health_evaluator
        and health_snapshot are configured. When health data is
        unavailable (no `health_snapshot` wired at boot, before the first
        HealthLoop tick lands), defaults to `REDUCE_ONLY` instead of
        `ACTIVE` (PT-FIX-26). The HealthLoop's first tick promotes the
        mode to `ACTIVE` if Praxis health is good — but until then any
        `on_startup` ENTER action gets blocked by the validator's
        `_check_operational_mode` stage rather than landing on the venue
        in a permissive ~5 s window before health is known.

        Writes the resolved mode into `state.health_mode` (the health
        input); `ModeController.reconcile`, run by the launcher after
        `start`, commits it to `state.mode` alongside the recovered holds,
        so the controller stays the sole writer of `state.mode`.
        '''

        if self._health_evaluator is not None and self._health_snapshot is not None:
            self._mode = self._health_evaluator.evaluate(self._health_snapshot)
            _log.info('mode determined from health', mode=self._mode.value)
        else:
            self._mode = OperationalMode.REDUCE_ONLY
            _log.warning(
                'no health data available, defaulting to REDUCE_ONLY '
                'until first HealthLoop tick',
            )

        if self._state is not None:
            self._state.health_mode = self._mode

    def _dispatch_startup(self) -> None:
        '''Dispatch on_startup to all strategies.

        Calls dispatch_startup on each strategy with context. Actions
        returned by `Strategy.on_startup` are routed in one of two
        ways depending on whether `self._action_submit` was supplied
        at construction:

        * Submitter wired (production launcher path) — actions are
          forwarded directly through the submitter, which runs them
          through the full validation pipeline before
          `PraxisOutbound.send_command`.
        * Submitter unset — actions are stashed per-strategy in
          `self._pending_startup_actions` so the launcher can drain
          them via `drain_pending_startup_actions(submitter)` once
          the runtime submitter is wired (the validation pipeline
          depends on `instance_state`, which only exists after
          `start()` runs).

        Either way the actions reach the validator before any venue
        contact; the buffered path just defers the submission until
        the launcher finishes assembly.
        '''

        if self._runner is None:
            raise StartupError('dispatch_startup', 'runner not initialized')

        if self._manifest is None:
            raise StartupError('dispatch_startup', 'manifest not loaded')

        if self._mode is None:
            raise StartupError('dispatch_startup', 'mode not determined')

        mode = self._mode

        for spec in self._manifest.strategies:
            capital_available = self._manifest.capital_pool * spec.capital_pct / _HUNDRED
            params = self._strategy_params[spec.strategy_id]
            context = StrategyContext(
                positions=(),
                capital_available=capital_available,
                operational_mode=mode,
            )
            try:
                actions = self._runner.dispatch_startup(
                    spec.strategy_id,
                    params,
                    context,
                )
            except Exception as e:
                msg = f'strategy {spec.strategy_id} on_startup failed: {e}'
                raise StartupError('dispatch_startup', msg) from e

            if not actions:
                continue

            if self._action_submit is None:
                self._pending_startup_actions.setdefault(
                    spec.strategy_id,
                    [],
                ).extend(actions)
                continue

            try:
                self._action_submit(actions, spec.strategy_id)
            except Exception:  # noqa: BLE001 - submitter must not abort startup
                _log.exception(
                    'on_startup action submission raised',
                    strategy_id=spec.strategy_id,
                )
