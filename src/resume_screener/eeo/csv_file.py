"""CSV adapter for the EEO port: a long-format self-identification export.

Columns (header required, extra columns ignored):
    candidate_id, category, group

One row per candidate per category. ``category`` may be the bare key ("gender")
or the policy label ("gender (voluntary self-disclosure)"); both normalise to
the same key. The file is read on every call and only the asked category's rows
for the asked candidates are kept, so nothing else is held in memory.

The file must live OUTSIDE the data root (résumés, run output) — put it in its
own access-controlled location; config.yaml only names the path.
"""

from __future__ import annotations

import csv
from pathlib import Path

from resume_screener.eeo.base import EEOError, EEOSource, category_key

REQUIRED_COLUMNS = ("candidate_id", "category", "group")


class CsvEEOSource(EEOSource):
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _fetch(self, category: str, candidate_ids: set[str]) -> dict[str, str]:
        if not self.path.is_file():
            raise EEOError(f"EEO file not found: {self.path}")
        out: dict[str, str] = {}
        with self.path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
            if missing:
                raise EEOError(f"EEO file {self.path.name} is missing column(s): {', '.join(missing)}")
            for row in reader:
                cid = (row.get("candidate_id") or "").strip()
                if cid not in candidate_ids or category_key(row.get("category") or "") != category:
                    continue
                if cid in out:
                    raise EEOError(f"EEO file {self.path.name} has two '{category}' answers for one "
                                   "candidate; fix the export.")
                out[cid] = (row.get("group") or "").strip()
        return out
