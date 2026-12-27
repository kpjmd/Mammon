"""Dedupe state for "held position is not fully withdrawable" alerts.

A frozen market stays frozen for weeks while the loop runs every two hours, so
each state is alerted on once. State is persisted (like the Morpho vault guard)
so a restart does not repeat the alert. Any read failure errs towards alerting
again: a duplicate is cheaper than silence.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Collection, Dict, Optional

from src.strategies.liquidity_policy import Withdrawability
from src.utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_STATE_FILE = "data/liquidity_alerts.json"


@dataclass
class _Record:
    """Last state seen for one venue.

    `unknown` is tracked apart from `state` so an unreadable scan in the middle
    of a freeze does not make the same freeze look new afterwards.
    """

    state: Optional[str] = None
    unknown: bool = False


class HeldLiquidityAlertStore:
    """Decides whether a held venue's withdrawability is news."""

    def __init__(self, state_file: Optional[str | Path] = None) -> None:
        # Default resolved at call time so tests can redirect it.
        self.state_file = Path(state_file or DEFAULT_STATE_FILE)
        self._records = self._load()

    def _load(self) -> Dict[str, _Record]:
        try:
            if not self.state_file.exists():
                return {}
            raw = json.loads(self.state_file.read_text())
            return {
                name: _Record(state=r.get("state"), unknown=bool(r.get("unknown", False)))
                for name, r in raw.items()
            }
        except Exception as e:  # noqa: BLE001 - corrupt state means "alert again"
            logger.error(f"Failed to read liquidity alert state, starting clean: {e}")
            return {}

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({k: asdict(v) for k, v in self._records.items()}, indent=2))
            tmp.replace(self.state_file)
        except Exception as e:  # noqa: BLE001 - in-memory dedupe still holds
            logger.error(f"Failed to persist liquidity alert state: {e}")

    def observe(self, protocol: str, state: Withdrawability) -> bool:
        """Record this check's state; True if it warrants an alert."""
        record = self._records.setdefault(protocol, _Record())
        if state is Withdrawability.UNKNOWN:
            changed = not record.unknown
            record.unknown = True
            alert = changed
        else:
            changed = record.unknown or record.state != state.value
            alert = record.state != state.value and state is Withdrawability.SHORT
            record.state, record.unknown = state.value, False
        if changed:
            self._save()
        return alert

    def retain(self, protocols: Collection[str]) -> None:
        """Forget venues no longer held, so re-entering one starts fresh."""
        gone = set(self._records) - set(protocols)
        if gone:
            for name in gone:
                del self._records[name]
            self._save()
