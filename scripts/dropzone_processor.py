"""Processes local JSON/CSV lead files dropped into dropzone/ (impossible on sandboxed n8n Cloud)."""

from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_proposal import process_onboarding
from proposal_common import DROPZONE_DIR


def scan_dropzone() -> dict:
    """Read new .json or .csv files in dropzone/, onboard leads, and archive files to dropzone/processed/."""
    DROPZONE_DIR.mkdir(parents=True, exist_ok=True)
    processed_dir = DROPZONE_DIR / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    files_handled = 0

    for item in sorted(DROPZONE_DIR.iterdir()):
        if not item.is_file() or item.suffix.lower() not in {".json", ".csv"}:
            continue
        files_handled += 1
        try:
            if item.suffix.lower() == ".json":
                raw_data = json.loads(item.read_text(encoding="utf-8"))
                leads = raw_data if isinstance(raw_data, list) else [raw_data]
            else:
                with item.open("r", encoding="utf-8", newline="") as fh:
                    leads = [dict(row) for row in csv.DictReader(fh)]

            for lead in leads:
                results.append(process_onboarding(lead, source="local-dropzone"))

            dest = processed_dir / item.name
            if dest.exists():
                dest = processed_dir / f"{item.stem}_{os.getpid()}{item.suffix}"
            os.replace(item, dest)
        except Exception as exc:
            results.append({"ok": False, "file": item.name, "error": str(exc)})

    return {
        "ok": True,
        "files_processed": files_handled,
        "leads_handled": len(results),
        "results": results,
    }


if __name__ == "__main__":
    print(json.dumps(scan_dropzone(), ensure_ascii=False))
