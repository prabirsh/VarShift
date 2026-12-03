#!/usr/bin/env python3
"""Rebuild docs/sample: the report, workbook and TSV anyone can open from the VarShift web page.

Maintainers only. It builds the 12-gene demo data set, annotates demo/sample-list.txt on hg19 and
writes the three files into docs/sample, replacing what is there. The list has variants at every
review priority, so the sample shows all four. Run it after anything changes the report or
its columns: tests/test_story.py fails until you do.

    python tools/build_sample.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from varshift import __version__  # noqa: E402
from varshift.annotate import Annotator  # noqa: E402
from varshift.batch import annotate_list  # noqa: E402
from varshift.output import ReportContext, ReportFolder  # noqa: E402
from varshift.pipeline.demo import build_demo_store  # noqa: E402
from varshift.store import DataStore  # noqa: E402

SAMPLE = ROOT / "docs" / "sample"
LIST = ROOT / "demo" / "sample-list.txt"
NOTICE = "Sample data: 12 genes of public data, not from a patient."


def main() -> int:
    SAMPLE.mkdir(parents=True, exist_ok=True)
    # The demo data is built beside the sample, never in the system temp folder, and removed afterwards.
    work = Path(tempfile.mkdtemp(prefix="varshift-sample-", dir=SAMPLE.parent))
    try:
        build_demo_store(ROOT / "demo", work)
        store = DataStore(work)
        try:
            context = ReportContext(
                input_name=LIST.name,
                installed=store.installed(),
                versions=store.versions(),
                notices=[f"{NOTICE} Made by VarShift {__version__}."],
            )
            folder = ReportFolder(SAMPLE, context, replace=True)
            counts = annotate_list(Annotator(store), LIST, folder, "hg19")
            folder.close()
        finally:
            store.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"{counts['results']} results, {counts['errors']} not annotated")
    for path in folder.paths:
        print(f"Wrote {Path(path).relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
