"""What a background update tells you: once for an update or a failure, every run for a build ready to switch."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import test_switch
from varshift import cli, updates
from varshift.config import save_setting

NOON = "2026-11-09T12:00:00Z"
CLINVAR = {"artifact": "clinvar.hg19", "title": "ClinVar", "version": "2026-11-08", "reclassified": 87}


def stamp(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Notices(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.data = self.root / "data"
        (self.data / "reports").mkdir(parents=True)
        self.manifest = {"updated": stamp(0), "files": {}}

    def notices(self, manifest=None) -> list[str]:
        return updates.notice_lines(self.data, manifest or self.manifest)

    def summary(self, file_name: str, body: dict) -> str:
        (self.data / "reports" / file_name).write_text(json.dumps(body), encoding="utf-8")
        return file_name

    def ready(self, name="transcripts.hg19", title="transcripts (hg19)", mane=None) -> dict:
        entry = {"file": f"{name}.2026-11-26.sqlite", "title": title, "source": {"version": "2026-11-26"}}
        if mane is not None:
            entry["changes"] = self.summary(f"changes-2026-12-05-{name}.json", {"transcripts": {"mane_genes": [f"GENE{n}" for n in range(mane)]}})
        return {**self.manifest, "prepared": {name: entry}}


class OnceOnly(Notices):
    def test_an_update_in_the_background_is_told_once(self):
        updates.record_events(self.data, [{"kind": "switched", "time": NOON, "updates": [CLINVAR]}])
        self.assertEqual(self.notices(), ["Updated in the background on 9 November: ClinVar hg19 2026-11-08, 87 variants reclassified. See: varshift changes"])
        self.assertEqual(self.notices(), [])

    def test_several_databases_in_one_line(self):
        hgnc = {"artifact": "genes", "title": "gene tables (HGNC, ClinGen, HPO)", "version": "2026-11-07", "reclassified": None}
        one = {**CLINVAR, "reclassified": 1}
        updates.record_events(self.data, [{"kind": "switched", "time": NOON, "updates": [one, hgnc]}])
        self.assertEqual(
            self.notices(),
            ["Updated in the background on 9 November: ClinVar hg19 2026-11-08, 1 variant reclassified; gene tables (HGNC, ClinGen, HPO) 2026-11-07. See: varshift changes"],
        )

    def test_a_failure_is_told_once(self):
        updates.record_events(self.data, [{"kind": "failed", "time": NOON, "artifact": "civic", "title": "CIViC", "reason": "connection refused"}])
        self.assertEqual(self.notices(), ["The background update of CIViC failed: connection refused. It will try again tomorrow."])
        self.assertEqual(self.notices(), [])

    def test_the_news_comes_before_what_is_waiting(self):
        updates.record_events(self.data, [{"kind": "switched", "time": NOON, "updates": [CLINVAR]}])
        (self.data / updates.STATUS_FILE).write_text(json.dumps({"checked_at": stamp(0), "items": [{"artifact": "civic", "title": "CIViC", "policy": "auto"}]}), encoding="utf-8")
        lines = self.notices()
        self.assertTrue(lines[0].startswith("Updated in the background"))
        self.assertTrue(lines[1].startswith("Update available: CIViC"))

    def test_an_event_recorded_while_others_are_shown_is_kept(self):
        updates.record_events(self.data, [{"kind": "failed", "time": NOON, "artifact": "civic", "title": "CIViC", "reason": "timed out"}])
        real_read = updates._read_events
        calls = []

        def read_then_record(data_dir):
            events = real_read(data_dir)
            if not calls:
                calls.append(1)
                updates.record_events(self.data, [{"kind": "switched", "time": NOON, "updates": [CLINVAR]}])
            return events

        with mock.patch.object(updates, "_read_events", side_effect=read_then_record):
            self.assertEqual(len(self.notices()), 1)
        self.assertEqual(len(self.notices()), 1, "the update recorded meanwhile is still to be told")

    def test_switched_off_says_nothing(self):
        updates.record_events(self.data, [{"kind": "failed", "time": NOON, "artifact": "civic", "title": "CIViC", "reason": "timed out"}])
        save_setting("updates", "off")
        self.assertEqual(self.notices(), [])

    def test_a_damaged_event_is_left_out(self):
        # stamp(1), not NOON: event_lines keeps only the last 30 days, and NOON is a fixed date.
        good = {"id": "a", "seen": False, "kind": "failed", "time": stamp(1), "artifact": "civic", "title": "CIViC", "reason": "timed out"}
        damaged = [{**good, "id": "b", "time": "last Tuesday"}, {**good, "id": "c", "kind": "switched"}, {"kind": "failed"}, "text", {**good, "id": "d", "kind": "switched", "updates": [{"artifact": "civic"}]}]
        (self.data / updates.EVENTS_FILE).write_text(json.dumps({"events": [*damaged, good]}), encoding="utf-8")
        self.assertEqual(self.notices(), ["The background update of CIViC failed: timed out. It will try again tomorrow."])
        self.assertEqual(updates.event_lines(self.data)[0], "Background updates in the last 30 days:")

    def test_a_damaged_events_file_is_ignored(self):
        (self.data / updates.EVENTS_FILE).write_text("{not json", encoding="utf-8")
        self.assertEqual(self.notices(), [])
        updates.record_events(self.data, [{"kind": "failed", "time": NOON, "artifact": "civic", "title": "CIViC", "reason": "timed out"}])
        self.assertEqual(len(self.notices()), 1)


class EveryRun(Notices):
    def test_a_build_ready_to_switch_is_told_every_run(self):
        manifest = self.ready(mane=14)
        expected = ["Ready to switch: transcripts (hg19), MANE Select changes for 14 genes. To use it: varshift update approve=transcripts"]
        self.assertEqual(self.notices(manifest), expected)
        self.assertEqual(self.notices(manifest), expected)

    def test_without_a_summary_it_still_says_how_to_switch(self):
        manifest = self.ready("dbsnp.hg19", "dbSNP")
        self.assertEqual(self.notices(manifest), ["Ready to switch: dbSNP hg19. To use it: varshift update approve=dbsnp"])

    def test_one_gene(self):
        self.assertIn("MANE Select changes for 1 gene.", self.notices(self.ready(mane=1))[0])
        self.assertIn("Ready to switch: transcripts (hg19), no MANE Select changes.", self.notices(self.ready(mane=0))[0])

    def test_it_replaces_the_line_asking_for_approval(self):
        (self.data / updates.STATUS_FILE).write_text(
            json.dumps({"checked_at": stamp(0), "items": [{"artifact": "transcripts.hg19", "title": "transcripts (hg19)", "policy": "approval"}]}), encoding="utf-8"
        )
        lines = self.notices(self.ready(mane=2))
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("Ready to switch"))

    def test_once_switched_it_is_not_told(self):
        self.assertEqual(self.notices(self.manifest), [])


class FromAnUpdate(Notices):
    """update_events turns what an update did into the events above."""

    def item(self, artifact, action, detail=""):
        return SimpleNamespace(artifact=artifact, action=action, detail=detail)

    def test_each_kind(self):
        changes = self.summary("changes-2026-11-09-clinvar.hg19.json", {"clinvar": {"reclassified": 87}})
        manifest = {
            **self.ready(mane=14),
            "files": {"clinvar.hg19": {"file": "clinvar.hg19.2026-11-08.sqlite", "source": {"version": "2026-11-08"}, "changes": changes}, "genes": {"source": {"version": "2026-11-07"}}},
        }
        items = [
            self.item("clinvar.hg19", "updated", "now version 2026-11-08"),
            self.item("genes", "updated", "now version 2026-11-07"),
            self.item("transcripts.hg19", "prepared", "version 2026-11-26 built and checked"),
            self.item("civic", "failed", "kept the current data: connection refused"),
            self.item("proteins", "error", "uniprot: timed out"),
            self.item("hotspots", "none"),
            self.item("dbsnp.hg19", "needs_approval"),
        ]
        titles = {"clinvar.hg19": "ClinVar", "genes": "gene tables (HGNC, ClinGen, HPO)", "transcripts.hg19": "transcripts (hg19)", "civic": "CIViC", "proteins": "UniProt and Pfam"}
        events = updates.update_events(self.data, items, manifest, titles)
        kinds = [event["kind"] for event in events]
        self.assertEqual(kinds, ["switched", "prepared", "failed", "failed"])
        self.assertEqual(
            events[0]["updates"],
            [CLINVAR, {"artifact": "genes", "title": "gene tables (HGNC, ClinGen, HPO)", "version": "2026-11-07", "reclassified": None}],
        )
        self.assertEqual((events[1]["artifact"], events[1]["version"], events[1]["mane_genes"]), ("transcripts.hg19", "2026-11-26", 14))
        self.assertEqual((events[2]["title"], events[2]["reason"]), ("CIViC", "connection refused"))
        self.assertEqual(events[3]["reason"], "uniprot: timed out")

    def test_nothing_done_is_no_event(self):
        self.assertEqual(updates.update_events(self.data, [self.item("civic", "none")], self.manifest, {}), [])


class History(Notices):
    def test_the_last_30_days_seen_or_not(self):
        updates.record_events(
            self.data,
            [
                {"kind": "failed", "time": stamp(40), "artifact": "civic", "title": "CIViC", "reason": "old and seen"},
                {"kind": "switched", "time": stamp(2), "updates": [CLINVAR]},
                {"kind": "prepared", "time": stamp(1), "artifact": "transcripts.hg19", "title": "transcripts (hg19)", "version": "2026-11-26", "mane_genes": 14},
            ],
        )
        self.notices()  # shows the update and the old failure, and marks them seen
        updates.record_events(self.data, [{"kind": "failed", "time": stamp(0), "artifact": "civic", "title": "CIViC", "reason": "connection refused"}])
        lines = updates.event_lines(self.data)
        self.assertEqual(lines[0], "Background updates in the last 30 days:")
        body = lines[1:]
        self.assertEqual(len(body), 3, lines)
        self.assertRegex(body[0], r"^  \d{4}-\d\d-\d\d \d\d:\d\d  failed    CIViC: connection refused$")
        self.assertRegex(body[1], r"  prepared  transcripts \(hg19\) 2026-11-26, MANE Select changes for 14 genes$")
        self.assertRegex(body[2], r"  updated   ClinVar hg19 2026-11-08, 87 variants reclassified$")
        self.assertNotIn("old and seen", "\n".join(lines))

    def test_none_yet(self):
        self.assertEqual(updates.event_lines(self.data), ["Background updates in the last 30 days: none"])

    def test_listing_marks_nothing_seen(self):
        updates.record_events(self.data, [{"kind": "switched", "time": NOON, "updates": [CLINVAR]}])
        updates.event_lines(self.data)
        self.assertEqual(len(self.notices()), 1)

    def test_an_old_unseen_event_is_still_told(self):
        updates.record_events(self.data, [{"kind": "failed", "time": stamp(45), "artifact": "civic", "title": "CIViC", "reason": "timed out"}])
        updates.record_events(self.data, [])
        self.assertEqual(len(self.notices()), 1)


class InTheCommands(test_switch.OnACopy):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.copy / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_prepared_build_is_named_with_its_title(self):
        test_switch.Prepared.serve_transcripts(self, "r1")
        self.manager.update(prepare=True)
        manifest = self.manager.load_manifest()
        self.assertEqual(manifest["prepared"]["transcripts.hg19"]["title"], "transcripts (hg19)")
        self.assertEqual(
            updates.notice_lines(self.copy, manifest),
            ["Ready to switch: transcripts (hg19), no MANE Select changes. To use it: varshift update approve=transcripts"],
        )
        self.manager.update(approve=["transcripts"])
        entry = self.manager.load_manifest()["files"]["transcripts.hg19"]
        self.assertNotIn("title", entry, "the title is only for the notice")
        self.assertNotIn("prepared_at", entry)

    def test_status_lists_the_events(self):
        updates.record_events(self.copy, [{"kind": "switched", "time": stamp(1), "updates": [CLINVAR]}])
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            code = cli.main(["status", f"data={self.copy}"])
        self.assertEqual(code, 0)
        self.assertIn("Background updates in the last 30 days:", shown.getvalue())
        self.assertIn("ClinVar hg19 2026-11-08, 87 variants reclassified", shown.getvalue())
        self.assertEqual(len(updates.notice_lines(self.copy, self.manager.load_manifest())), 1, "status leaves the notice to be told")


if __name__ == "__main__":
    unittest.main()
