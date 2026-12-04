import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import diagnostic_sync as sync
from src import print_diagnostics as diag
from src.models import PrintItem
from src.print_process import run_print_process


class DiagnosticsTests(unittest.TestCase):
    def test_process_result_and_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            report = diag.Report(directory, "Microsoft Print to PDF")
            item = PrintItem(os.path.join(directory, "student-personal.pdf"), page_count=2)
            with patch.object(diag.threading.Thread, "start"), report.capture(item):
                diag.record_file("source_pdf", item.file_path)
                ok, _, _ = run_print_process([sys.executable, "-c", "raise SystemExit(5)"], 5, None)
            self.assertFalse(ok)
            data = report.path.read_text(encoding="utf-8")
            self.assertNotIn(item.file_name, data)
            self.assertNotIn(directory, data)
            self.assertEqual(next(json.loads(s)["exit_code"] for s in data.splitlines()
                                  if json.loads(s)["event"] == "engine_exit"), 5)

    def test_windows_event_matches_job_and_owner(self):
        now = datetime.now(timezone.utc)
        values = ["private.pdf", r"domain\teacher", "Test", "RAW", "102400", "0", "3", "0", "PC", "112", "disk full"]
        fields = "".join(f"<Param{i}>{v}</Param{i}>" for i, v in enumerate(values, 1))
        xml = (f'<Event xmlns="urn:test"><System><TimeCreated SystemTime="{now.isoformat()}"/>'
               f'<EventRecordID>9</EventRecordID></System><UserData><PrintOnProcFailed>{fields}'
               '</PrintOnProcFailed></UserData></Event>')
        args = (xml, "Test", {"private.pdf"}, now - timedelta(seconds=1))
        event = diag.parse_print_failure(*args, "teacher")
        self.assertEqual((event["winerror"], event["spool_bytes"]), (112, 102400))
        self.assertNotIn("private", json.dumps(event))
        self.assertIsNone(diag.parse_print_failure(*args, "other"))
        self.assertIsNone(diag.parse_print_failure(xml, "Test", {"other.pdf"}, now, "teacher"))

    def test_offline_folder_and_crash_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "offline"
            report = diag.Report(temp, "Test")
            with patch.object(sync, "resume_sync"):
                sync.enqueue(report, str(dest))
            pending = report.path.with_suffix(".pending")
            report.write("pdf_start")
            sync.mirror(pending, set())
            self.assertTrue(pending.exists())
            dest.mkdir()
            sync.mirror(pending, {report.filename})
            self.assertTrue(pending.exists())
            report.write("observation_finished")
            sync.mirror(pending, set())
            self.assertFalse(pending.exists())
            self.assertEqual((dest / report.filename).read_bytes(), report.path.read_bytes())

    def test_ticket_stages_retry_and_single_use(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(sync, "diagnostics_directory", return_value=Path(temp)):
            report = diag.Report(temp, "Test")
            data = {k: "https://www.googleapis.com/upload/drive/v3/files?upload_id=" + k
                    for k in ("initial", "warning", "final")}
            data.update(format="easyprint-drive-v1", expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
            path = Path(temp) / "test.epdiag"
            path.write_text(json.dumps(data))
            ticket = sync.load_ticket(path)
            with patch.object(sync, "resume_sync"):
                sync.enqueue(report, ticket)
            with self.assertRaises(ValueError):
                sync.load_ticket(path)
            pending = report.path.with_suffix(".pending")
            for _ in range(4):
                report.write("sample")
            with patch("urllib.request.urlopen", side_effect=OSError("offline")), self.assertRaises(OSError):
                sync.mirror(pending, {report.filename})
            self.assertTrue(pending.exists())
            with patch("urllib.request.urlopen") as opener:
                opener.return_value.__enter__.return_value.status = 200
                sync.mirror(pending, {report.filename})
                sync.mirror(pending, {report.filename})
                report.write("disk_warning_visible")
                sync.mirror(pending, {report.filename})
                sync.mirror(pending, set())
            self.assertEqual([c.args[0].full_url for c in opener.call_args_list],
                             [ticket[k] for k in ("initial", "warning", "final")])
            self.assertFalse(pending.exists())
            data["final"] = "https://invalid.example/"
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                sync.load_ticket(path)
