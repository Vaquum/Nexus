'''Single-process Conduit poller for signal generation.

One daemon scheduler thread polls each `SignalBinding` on its
`interval_seconds`. Per tick the loop re-reads the Conduit serving
manifest (the liveness authority) and the series' prediction Arrow
frame, joins the matching raw `close` from the OHLCV Arrow frame,
builds a `Signal`, and dispatches it to the strategy in this same
thread. No process pool, no Limen, no shared IPC.

Shared `ts` contract: the prediction frame (`/opt/conduit/<series>/
latest.arrow`) and the OHLCV frame (`/opt/arrow/<series>/latest.arrow`)
are produced independently upstream (Furnace and the control plane) but
share the `ts` column as UTC epoch nanoseconds anchored on the closed
bar. The price join is exact equality on `ts`, so a drift in unit
(ns/ms/s) or anchor (bar-open vs bar-close) on either producer makes the
join match nothing and the strategy never trades — surfaced per tick by
the diagnostic `no OHLCV close for prediction ts` warning, which carries
the prediction `ts` and the OHLCV `ts` range.

Every produced Signal is logged at INFO immediately before strategy
dispatch so a silent HOLD path stays distinguishable from a broken
predict path: a strategy that maps every prediction to no-action
logs nothing on its own, so without this line a HOLD-only strategy
looks identical to a dead signal source.

`tick_once` runs the same per-binding tick synchronously and
propagates exceptions, for deterministic replay.
'''

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from nexus.startup.sequencer import SignalBinding
from nexus.strategy.action import Action
from nexus.strategy.context import StrategyContext
from nexus.strategy.params import StrategyParams
from nexus.strategy.runner import StrategyRunner
from nexus.strategy.signal import Signal

__all__ = ['ActionSubmitter', 'PredictLoop']

_log = logging.getLogger(__name__)

ActionSubmitter = Callable[[list[Action], str], None]

_MAX_LOGGED_SEQUENCE_LEN = 16

_SCHEDULER_POLL_SECONDS = 0.25
_MANIFEST_NAME = 'serving_manifest.json'
_LATEST_ARROW = 'latest.arrow'
_USABLE_REASON_CODE = 0
_BINARY = 'binary'
_TARGET_EXPOSURE = 'target_exposure'
_PREDICTION_MODES = (_BINARY, _TARGET_EXPOSURE)
_CASH_SPOT = 'cash_spot'
_MAX_ABS_TARGET = 1.0
_MAX_MANIFEST_AGE_SECONDS = 120.0

_DEFAULT_CONDUIT_DIR = Path('/opt/conduit')
_DEFAULT_ARROW_DIR = Path('/opt/arrow')


def _utc_now() -> datetime:
    '''Return the current UTC time.'''

    return datetime.now(tz=timezone.utc)


def _values_for_log(values: Mapping[str, Any]) -> dict[str, Any]:
    '''Render a Signal.values mapping safe for structured logging.

    Coerces every entry to a JSON-serializable primitive (or short
    summary string) so the configured orjson renderer cannot crash on
    a non-native type and drop the log line.

    Args:
        values: A `Signal.values` mapping.

    Returns:
        A plain dict suitable for `extra=` on a `logging` call.
    '''

    out: dict[str, Any] = {}
    for key, val in values.items():
        out[key] = _coerce_value(val)
    return out


def _safe_len(val: Any) -> int | None:
    '''Return `len(val)` if it succeeds, else `None`.

    Catches `Exception` rather than just `TypeError`: a custom
    `__len__` is free to raise anything, and the "logging never
    raises" contract requires every path in `_coerce_value` to absorb
    those failures rather than let them break the tick.
    '''

    try:
        return len(val)
    except Exception:  # noqa: BLE001 - logging must not raise from a misbehaving __len__
        return None


def _coerce_value(val: Any) -> Any:  # noqa: PLR0911 - one branch per coerced type, keeping flat
    '''Coerce a single value to a JSON-serializable form for logging.

    See `_values_for_log` for the normalization contract.
    '''

    if isinstance(val, str):
        return val
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, np.generic):
        return _coerce_value(val.item())
    if isinstance(val, np.ndarray):
        size = int(val.size)
        if size > _MAX_LOGGED_SEQUENCE_LEN:
            return f'<sequence type=ndarray size={size}>'
        return [_coerce_value(x) for x in val.tolist()]
    if isinstance(val, pl.Series):
        size = val.len()
        if size > _MAX_LOGGED_SEQUENCE_LEN:
            return f'<sequence type=Series size={size}>'
        return [_coerce_value(x) for x in val.to_list()]
    if isinstance(val, dict):
        dict_len = _safe_len(val)
        if dict_len is None:
            return repr(val)
        if dict_len > _MAX_LOGGED_SEQUENCE_LEN:
            return f'<sequence type=dict len={dict_len}>'
        coerced = {str(k): _coerce_value(v) for k, v in val.items()}
        if len(coerced) != dict_len:
            return f'<sequence type=dict-key-collision len={dict_len}>'
        return coerced
    if isinstance(val, (list, tuple)):
        seq_len = _safe_len(val)
        if seq_len is None:
            return repr(val)
        if seq_len > _MAX_LOGGED_SEQUENCE_LEN:
            return f'<sequence type={type(val).__name__} len={seq_len}>'
        return [_coerce_value(x) for x in val]
    length = _safe_len(val)
    if length is not None and length > _MAX_LOGGED_SEQUENCE_LEN:
        return f'<sequence type={type(val).__name__} len={length}>'
    if isinstance(val, (int, float, bool, type(None))):
        return val
    return repr(val)


def _log_signal(strategy_id: str, series: str, signal: Signal) -> None:
    '''Log a produced Signal at INFO before strategy dispatch.

    Captures the predictor's actual output on every tick so a silent
    HOLD path is distinguishable from a broken predict path (see
    module docstring).
    '''

    _log.info(
        'signal produced',
        extra={
            'strategy_id': strategy_id,
            'series': series,
            'predictor_fn_id': signal.predictor_fn_id,
            'values': _values_for_log(signal.values),
        },
    )


class PredictLoop:
    '''Single-process Conduit poller for strategy signal bindings.

    Args:
        runner: StrategyRunner for signal dispatch.
        signal_bindings: Bindings naming the Conduit series to poll.
        context_provider: Callable returning the current
            StrategyContext for a given strategy_id.
        action_submit: Optional callback invoked with `(actions,
            strategy_id)` after each dispatch_signal. When None,
            returned actions are discarded.
        conduit_dir: Read-only mount holding the serving manifest and
            per-series prediction Arrow frames.
        arrow_dir: Read-only mount holding per-series OHLCV Arrow frames.
        clock: Callable returning the current UTC time, for tests.
        strategy_params: Params each strategy's callbacks receive, by
            strategy_id, as built by `StartupSequencer.strategy_params`.
            A strategy absent from the mapping receives empty params.
    '''

    def __init__(
        self,
        runner: StrategyRunner,
        signal_bindings: list[SignalBinding],
        context_provider: Callable[[str], StrategyContext],
        action_submit: ActionSubmitter | None = None,
        conduit_dir: Path = _DEFAULT_CONDUIT_DIR,
        arrow_dir: Path = _DEFAULT_ARROW_DIR,
        clock: Callable[[], datetime] = _utc_now,
        strategy_params: Mapping[str, StrategyParams] | None = None,
    ) -> None:
        self._runner = runner
        self._signal_bindings = list(signal_bindings)
        self._context_provider = context_provider
        self._action_submit = action_submit
        self._conduit_dir = conduit_dir
        self._arrow_dir = arrow_dir
        self._clock = clock
        self._strategy_params = dict(strategy_params or {})
        self._running = False
        self._lock = threading.Lock()
        self._scheduler_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._next_due: dict[str, float] = {}
        self._last_ts: dict[tuple[str, str], int] = {}
        self._last_cohort: dict[tuple[str, str], str] = {}
        self._last_skip: dict[tuple[str, str], tuple[int, set[str]]] = {}

    @property
    def running(self) -> bool:
        '''Whether the predict loop is currently running.'''

        return self._running

    def start(self) -> None:
        '''Start the single-thread Conduit scheduler for all bindings.

        One daemon thread polls per-binding due-times and executes due
        ticks inline. Every binding is scheduled `interval_seconds`
        after start.
        '''

        with self._lock:
            if self._running:
                return

            self._running = True
            self._stop_event.clear()

            now = time.monotonic()
            self._next_due = {
                self._key(binding): now + binding.interval_seconds
                for binding in self._signal_bindings
            }

            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                name='nexus-predict-scheduler',
                daemon=True,
            )
            self._scheduler_thread.start()

    def stop(self) -> None:
        '''Stop the scheduler thread.'''

        with self._lock:
            self._running = False
            self._stop_event.set()
            self._next_due.clear()

    def tick_once(self, binding: SignalBinding) -> None:
        '''Run one synchronous Conduit tick for a binding.

        Single-shot entry point for deterministic replay. Does not
        require `start()`, does not schedule a follow-up, and
        PROPAGATES exceptions instead of swallowing them as the
        scheduled tick does.

        Raises:
            RuntimeError: When the scheduler loop is running. The check
                takes `_lock` so it is atomic with `start()`/`stop()`,
                but it is a fail-fast guard against deliberate misuse,
                not a hard interleave barrier: callers must not invoke
                `start()` while a `tick_once` is in flight.
        '''

        with self._lock:
            if self._running:
                msg = 'tick_once must not be called while the scheduler loop is running'
                raise RuntimeError(msg)

        self._tick(binding)

    def _scheduler_loop(self) -> None:
        '''Execute due binding ticks inline until stopped.

        Wakes every `_SCHEDULER_POLL_SECONDS`, collects the bindings
        whose next-due time has passed, runs each tick inline, and arms
        the next due-time. Each tick is wrapped so a single bad read
        never kills the thread.
        '''

        while not self._stop_event.wait(timeout=_SCHEDULER_POLL_SECONDS):
            now = time.monotonic()
            due: list[SignalBinding] = []

            with self._lock:
                if not self._running:
                    return

                for binding in self._signal_bindings:
                    key = self._key(binding)
                    if self._next_due.get(key, 0.0) <= now:
                        due.append(binding)

            for binding in due:
                try:
                    self._tick(binding)
                except Exception:  # noqa: BLE001 - one bad read must not kill the scheduler
                    _log.exception(
                        'predict tick failed',
                        extra={
                            'strategy_id': binding.strategy_id,
                            'series': binding.series,
                        },
                    )
                finally:
                    with self._lock:
                        if self._running:
                            self._next_due[self._key(binding)] = (
                                time.monotonic() + binding.interval_seconds
                            )

    def _tick(self, binding: SignalBinding) -> None:
        '''Poll Conduit once for a binding and dispatch any new Signal.'''

        resolved = self._resolve_signal(binding)
        if resolved is None:
            return

        signal, ts = resolved
        key = (binding.strategy_id, binding.series)

        _log_signal(binding.strategy_id, binding.series, signal)

        context = self._context_provider(binding.strategy_id)
        actions = self._runner.dispatch_signal(
            binding.strategy_id,
            signal,
            self._strategy_params.get(binding.strategy_id, StrategyParams(raw={})),
            context,
        )

        self._last_ts[key] = ts

        if self._action_submit is not None and actions:
            self._action_submit(actions, binding.strategy_id)

    def _resolve_signal(  # noqa: PLR0911 - one return per Conduit skip condition
        self,
        binding: SignalBinding,
    ) -> tuple[Signal, int] | None:
        '''Build the Signal for this tick, or None when no fresh data.'''

        snapshot = self._read_prediction(binding)
        if snapshot is None:
            return None

        entry, row = snapshot
        series = binding.series
        ts = int(row['ts'])
        key = (binding.strategy_id, series)
        if ts <= self._last_ts.get(key, -1):
            return None

        if row['prediction'] is None:
            _log.warning(
                'null prediction, skipping tick',
                extra={'series': series, 'ts': ts},
            )
            self._last_ts[key] = ts
            return None

        mode = entry.get('prediction_mode', _BINARY)
        if mode not in _PREDICTION_MODES:
            self._warn_skip(
                key,
                ts,
                'unknown prediction mode, skipping tick',
                {'series': series, 'ts': ts, 'prediction_mode': str(mode)},
            )
            return None

        if not self._serves_declared_contract(binding, entry, mode, ts):
            return None

        prediction = self._accepted_prediction(binding, mode, row['prediction'], ts)
        if prediction is None:
            return None

        self._log_cohort(key, series, entry)

        close = self._close_for_ts(series, ts)
        if close is None:
            return None

        probability = row['probability']
        probs = None if probability is None else float(probability)
        if probs is not None and not math.isfinite(probs):
            _log.warning(
                'non-finite probability, dispatching without it',
                extra={'series': series, 'ts': ts, 'probability': str(probs)},
            )
            probs = None

        signal = Signal(
            predictor_fn_id=f'{binding.strategy_id}:{series}',
            values={
                '_preds': prediction,
                '_prediction_mode': mode,
                '_probs': probs,
                'close': float(close),
            },
            timestamp=self._clock(),
        )

        return signal, ts

    def _serves_declared_contract(
        self,
        binding: SignalBinding,
        entry: dict[str, Any],
        mode: str,
        ts: int,
    ) -> bool:
        '''Check that the series is served under the strategy's declared contract.

        A strategy that declares a trade contract acts only while the
        manifest entry names that contract's digest. A strategy that
        declares none acts only on a binary series.
        '''

        declared = binding.trade_contract_digest
        served = entry.get('trade_contract_digest')

        if declared is None and mode == _BINARY:
            return True

        if declared is not None and served == declared:
            return True

        self._warn_skip(
            (binding.strategy_id, binding.series),
            ts,
            'series not served under the declared trade contract, skipping tick',
            {
                'strategy_id': binding.strategy_id,
                'series': binding.series,
                'ts': ts,
                'prediction_mode': mode,
                'declared_digest': declared,
                'served_digest': str(served) if served is not None else None,
            },
        )
        return False

    def _accepted_prediction(
        self,
        binding: SignalBinding,
        mode: str,
        value: int | float,
        ts: int,
    ) -> int | float | None:
        '''Return the prediction to dispatch under the series' mode, or None.

        A binary series accepts exactly 0 or 1 and dispatches it as an
        int. A `target_exposure` series accepts a finite target in
        [-1, 1], and no negative target when the strategy's contract
        trades `cash_spot`, the bounds Limen's engine enforces; it
        dispatches the target as a float. Any other value is logged and
        skipped.
        '''

        if mode == _BINARY:
            if value in (0, 1):
                return int(value)
            message = 'non-binary prediction, skipping tick'
        else:
            target = float(value)
            short = target < 0 and binding.product_kind == _CASH_SPOT
            if math.isfinite(target) and abs(target) <= _MAX_ABS_TARGET and not short:
                return target
            message = 'target exposure out of bounds, skipping tick'

        self._warn_skip(
            (binding.strategy_id, binding.series),
            ts,
            message,
            {'series': binding.series, 'ts': ts, 'prediction': value},
        )
        return None

    def _warn_skip(
        self,
        key: tuple[str, str],
        ts: int,
        message: str,
        extra: dict[str, Any],
    ) -> None:
        '''Log a skipped tick once for each binding, bar and reason.

        A skip leaves the bar's ts unrecorded, so the scheduler polls the
        same bar again until it is usable; the warning is logged on the
        first poll only.
        '''

        logged_ts, reasons = self._last_skip.get(key, (ts, set()))
        if logged_ts != ts:
            reasons = set()

        if message in reasons:
            return

        reasons.add(message)
        self._last_skip[key] = (ts, reasons)
        _log.warning(message, extra=extra)

    def _read_prediction(self, binding: SignalBinding) -> tuple[dict[str, Any], dict[str, Any]] | None:
        '''Read a row only if the same manifest stayed published throughout the read.'''

        path = self._conduit_dir / _MANIFEST_NAME
        try:
            with path.open(encoding='utf-8') as handle:
                snapshot = self._read_published_row(binding, json.load(handle))
                if snapshot is None:
                    return None
                if not os.path.samestat(os.fstat(handle.fileno()), path.stat()):
                    _log.info('serving manifest replaced during prediction read, skipping tick')
                    return None
                return snapshot
        except FileNotFoundError as exc:
            _log.warning('serving manifest not found or prediction frame missing', extra={'path': exc.filename})
            return None

    def _read_published_row(  # noqa: PLR0911 - one return per Conduit skip condition
        self,
        binding: SignalBinding,
        manifest: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        '''Resolve the manifest entry and its latest usable prediction together.'''

        if not isinstance(manifest, dict):
            _log.warning('serving manifest is not a mapping')
            return None

        generated_at = self._parse_generated_at(manifest)
        if generated_at is None:
            return None

        if (self._clock() - generated_at).total_seconds() > _MAX_MANIFEST_AGE_SECONDS:
            _log.warning(
                'stale serving manifest, skipping tick',
                extra={
                    'series': binding.series,
                    'generated_at': generated_at.isoformat(),
                },
            )
            return None

        series = binding.series
        entry = manifest.get('series', {}).get(series)
        if entry is None:
            _log.warning(
                'series missing from serving manifest, skipping tick',
                extra={'series': series},
            )
            return None

        rel_path = entry.get('path')
        if not isinstance(rel_path, str) or not rel_path:
            _log.warning(
                'serving manifest entry missing path, skipping tick',
                extra={'series': series},
            )
            return None

        row = self._latest_usable_row(rel_path)
        if row is None:
            return None

        return entry, row

    def _parse_generated_at(self, manifest: dict[str, Any]) -> datetime | None:
        '''Parse the manifest `generated_at` ISO8601 timestamp as UTC.'''

        raw = manifest.get('generated_at')
        if not isinstance(raw, str):
            _log.warning('serving manifest missing generated_at')
            return None

        normalized = f'{raw[:-1]}+00:00' if raw.endswith('Z') else raw
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed.astimezone(timezone.utc)

    def _latest_usable_row(self, rel_path: str) -> dict[str, Any] | None:
        '''Return the max-ts usable prediction row for a series, or None.

        Reads the manifest-declared `rel_path` under the conduit mount.
        Rows with a non-zero `reason_code` are dropped; the surviving
        row with the greatest `ts` is returned.
        '''

        path = self._conduit_dir / rel_path
        if not path.is_file():
            _log.warning(
                'conduit prediction frame not found, skipping tick',
                extra={'path': str(path)},
            )
            return None

        df = pl.read_ipc(path, memory_map=True)
        usable = df.filter(pl.col('reason_code') == _USABLE_REASON_CODE)

        if usable.is_empty():
            return None

        return usable.sort('ts').tail(1).to_dicts()[0]

    def _close_for_ts(self, series: str, ts: int) -> float | None:
        '''Return the OHLCV `close` matching `ts` for a series, or None.

        Joins the prediction `ts` against the OHLCV frame on exact
        equality (the shared `ts` contract — see the module docstring).
        A transiently-absent frame (mid atomic-swap) and an unmatched
        `ts` (a `ts`-convention drift on the producing side) both
        warn-skip; the unmatched-`ts` warning carries the prediction
        `ts` and the OHLCV `ts` range so a drift is diagnosable from the
        log rather than a silent never-trade.
        '''

        path = self._arrow_dir / series / _LATEST_ARROW
        if not path.is_file():
            _log.warning(
                'ohlcv frame not found, skipping tick',
                extra={'series': series, 'path': str(path)},
            )
            return None

        df = pl.read_ipc(path, memory_map=True)
        matched = df.filter(pl.col('ts') == ts).select('close')

        if matched.is_empty():
            ts_col = df['ts'] if 'ts' in df.columns and not df.is_empty() else None
            _log.warning(
                'no OHLCV close for prediction ts, skipping tick',
                extra={
                    'series': series,
                    'prediction_ts': ts,
                    'ohlcv_ts_min': ts_col.min() if ts_col is not None else None,
                    'ohlcv_ts_max': ts_col.max() if ts_col is not None else None,
                },
            )
            return None

        return float(matched.to_series()[0])

    def _log_cohort(
        self,
        key: tuple[str, str],
        series: str,
        entry: dict[str, Any],
    ) -> None:
        '''Log the active cohort and emit a distinct event on change.'''

        cohort_id = entry.get('cohort_id')
        cohort_name = entry.get('name')

        _log.info(
            'cohort active',
            extra={
                'series': series,
                'cohort_id': cohort_id,
                'cohort_name': cohort_name,
            },
        )

        if not isinstance(cohort_id, str):
            return

        previous = self._last_cohort.get(key)
        if previous is not None and previous != cohort_id:
            _log.info(
                'cohort changed',
                extra={
                    'series': series,
                    'previous_cohort_id': previous,
                    'cohort_id': cohort_id,
                    'cohort_name': cohort_name,
                },
            )

        self._last_cohort[key] = cohort_id

    @staticmethod
    def _key(binding: SignalBinding) -> str:
        '''Return the scheduler key for a binding.'''

        return f'{binding.strategy_id}:{binding.series}'
