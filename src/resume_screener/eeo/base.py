"""EEO port: the ONE interface for voluntary self-identification data.

Why a port, and why separate (ARCHITECTURE-TARGET-DESIGN §6, §12 decision 1)
--------------------------------------------------------------------------
Self-identification answers (gender, race/ethnicity, disability…) must never
reach the scoring path. Redaction strips demographics from résumés; this port
keeps the *declared* demographics out too, by construction:

- Nothing in ingest / layer1 / layer2 / critic-per-candidate imports this
  package. Only the pool-level monitor (critic.four_fifths_monitor) and the
  `adverse-impact` command do, AFTER scoring has finished.
- The data lives in its own store (the ATS's EEO module, an HRIS export, or a
  separately access-controlled file), never in the résumé batch or run output.
- A call asks for ONE category and only the candidates of one pool, and the
  monitor turns the answer into group-level counts straight away. No candidate's
  group is written to a run record, report, log or the UI.

Adapters: ``none`` (the default — the monitor says "not configured" honestly)
and ``csv`` (a long-format export: candidate_id, category, group). Production
ATS adapters (iCIMS/Greenhouse/Lever EEO endpoints) implement the same method.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Collection

# Categories the tool never collects or monitors, whatever a policy pack says
# (00-START-HERE / §6A: "caste data is never collected").
NEVER_MONITORED: frozenset[str] = frozenset({"caste"})

# Answers that mean "did not self-identify". They count as undisclosed, never as a group.
UNDISCLOSED_ANSWERS: frozenset[str] = frozenset({
    "", "declined", "decline to self-identify", "decline to answer", "prefer not to say",
    "prefer not to answer", "not disclosed", "undisclosed", "unknown", "n/a", "na",
})


class EEOError(RuntimeError):
    """The EEO source is misconfigured or was asked for something it must not give."""


def category_key(label: str) -> str:
    """'gender (voluntary self-disclosure)' -> 'gender'.

    Policy packs label categories for humans; the data is keyed by the bare
    category. The parenthetical says how it was collected, not what it is."""
    key = re.sub(r"\s*\(.*\)\s*$", "", label or "").strip().lower()
    return re.sub(r"\s+", " ", key)


def is_undisclosed(answer: str | None) -> bool:
    return answer is None or answer.strip().lower() in UNDISCLOSED_ANSWERS


class EEOSource(ABC):
    """Where self-identification answers come from. Read-only."""

    #: False only for the "none" adapter: the monitor reports "not configured".
    configured: bool = True

    def groups_for(self, category: str, candidate_ids: Collection[str]) -> dict[str, str]:
        """{candidate_id: group} for ONE category and only the given candidates.

        Candidates with no answer are simply absent. Refuses never-monitored
        categories before any adapter is asked."""
        key = category_key(category)
        if key in NEVER_MONITORED:
            raise EEOError(f"'{key}' is never collected or monitored.")
        wanted = set(candidate_ids)
        if not wanted:
            return {}
        return {cid: group for cid, group in self._fetch(key, wanted).items() if cid in wanted}

    @abstractmethod
    def _fetch(self, category: str, candidate_ids: set[str]) -> dict[str, str]:
        """Adapter hook: answers for a normalised category key."""


class NoEEOSource(EEOSource):
    """No self-identification data configured (the PoC default)."""

    configured = False

    def _fetch(self, category: str, candidate_ids: set[str]) -> dict[str, str]:
        return {}
