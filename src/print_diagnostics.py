"""One PDF reproduction. Share structured measurements, never documents or the legacy print.log."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import getpass
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import platform
import shutil
import tempfile
import threading
import time
import uuid
import winreg
from xml.etree import ElementTree

import win32evtlog
import win32gui
import win32print
import win32process

from .print_log import log_event
from .version import APP_VERSION


_current = ContextVar("pdf_diagnostic", default=None)
AFTER_SUBMISSION = 40


def record(event, **fields):
    report = _current.get()
    if report is not None:
        report.write(event, **fields)


class LocalLog:
    def write(self, event, **fields):
        log_event("PDF 진단 " + json.dumps({"event": event, **fields}, ensure_ascii=False))

    def add_document(self, path):
        pass


@contextmanager
def local_capture(item):
    token = _current.set(LocalLog())
    try:
        record("pdf_start", version=APP_VERSION, pages=item.page_count, copies=item.copies,
               page_range=item.page_range or "all")
        yield
    finally:
        _current.reset(token)


def error_fields(exc):
    return {"exception": type(exc).__name__, "winerror": getattr(exc, "winerror", None),
            "errno": getattr(exc, "errno", None)}


def engine_started(pid):
    report = _current.get()
    if isinstance(report, Report):
        report.engine_pid = pid
    record("engine_started", pid=pid)


def disk_dialog_visible(engine_pid, printer):
    """Classify standard printing dialogs without storing window text or screenshots."""
    found = []
    def window(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd) or win32gui.GetClassName(hwnd) != "#32770":
            return
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        title = win32gui.GetWindowText(hwnd).casefold()
        if pid != engine_pid and not any(word in title for word in filter(None, (
                "print", "인쇄", "프린", "sumatra", "canon", "ricoh", "epson", "brother",
                "신도", "캐논", "복합기", printer.casefold()))):
            return
        parts = [title]
        def child(control, _):
            if win32gui.GetClassName(control) == "Static" and len(parts) < 20:
                buf = ctypes.create_unicode_buffer(512)
                if ctypes.windll.user32.SendMessageTimeoutW(
                        wintypes.HWND(control), 13, len(buf), ctypes.byref(buf),
                        2, 70, None):
                    parts.append(buf.value.casefold())
        win32gui.EnumChildWindows(hwnd, child, None)
        message = " ".join(parts)
        if any(w in message for w in ("디스크", "disk", "저장 공간", "저장공간")) and any(
                w in message for w in ("꽉", "가득", "부족", "full", "space", "없습니다")):
            found.append("engine" if pid == engine_pid else "printer_dialog")
    win32gui.EnumWindows(window, None)
    return found


def disk_space(path):
    try:
        return {"free_bytes": shutil.disk_usage(path).free}
    except (OSError, ValueError) as exc:
        return error_fields(exc)


def spool_directory(printer):
    base = r"SYSTEM\CurrentControlSet\Control\Print\Printers"
    for key, value in [(base + "\\" + printer, "SpoolDirectory"), (base, "DefaultSpoolDirectory")]:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
                path = winreg.QueryValueEx(handle, value)[0]
            if path:
                return os.path.expandvars(path)
        except OSError:
            continue
    return os.path.join(os.environ["SystemRoot"], "System32", "spool", "PRINTERS")


def diagnostics_directory():
    return Path(os.environ["LOCALAPPDATA"]) / "EasyPrint" / "Diagnostics"


def _number(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def parse_print_failure(xml, printer, documents, since, user):
    root = ElementTree.fromstring(xml)
    system = root.find("{*}System")
    timestamp = system.find("{*}TimeCreated").get("SystemTime")
    if datetime.fromisoformat(timestamp) < since:
        return None
    # Event 372 can use either UserData/PrintOnProcFailed or named EventData.
    params = {node.get("Name", node.tag.rsplit("}", 1)[-1]).casefold(): node.text or ""
              for node in root.iter() if not len(node)}
    if (params.get("param3", "").casefold() != printer.casefold()
            or os.path.basename(params.get("param1", "")).casefold() not in documents
            or params.get("param2", "").split("\\")[-1].casefold() != user):
        return None
    return {"record_id": _number(system.findtext("{*}EventRecordID")), "time": timestamp,
            "spool_bytes": _number(params.get("param5")), "printed_bytes": _number(params.get("param6")),
            "total_pages": _number(params.get("param7")), "printed_pages": _number(params.get("param8")),
            "winerror": _number(params.get("param10"))}


class Report:
    def __init__(self, directory, printer):
        self.started = datetime.now(timezone.utc)
        self.filename = f"EasyPrint-{self.started:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:12]}.jsonl"
        self.path = Path(directory) / self.filename
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=False)
        self.printer = printer or ""
        self.documents = set()
        self.lock = threading.Lock()
        self.user = getpass.getuser().casefold()
        self.finished_at = None
        self.seen_events = set()
        self.last_sample = None
        self.engine_pid = None
        self.on_observation_end = None

    def write(self, event, **fields):
        row = {"time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
               "event": event, **fields}
        try:
            with self.lock, self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as exc:
            log_event(f"PDF 진단 기록 실패: {error_fields(exc)}")

    def add_document(self, path):
        with self.lock:
            self.documents.add(os.path.basename(path).casefold())

    def sample(self):
        printer = self.printer or win32print.GetDefaultPrinter()
        self.printer = printer
        handle = win32print.OpenPrinter(printer)
        try:
            info = win32print.GetPrinter(handle, 2)
            jobs = win32print.EnumJobs(handle, 0, min(info["cJobs"] + 4, 512), 2)
        finally:
            win32print.ClosePrinter(handle)
        with self.lock:
            documents = self.documents.copy()
        matched = [{"id": j["JobId"], "status": j["Status"], "bytes": j["Size"],
                    "pages": j["TotalPages"], "printed": j["PagesPrinted"]}
                   for j in jobs if os.path.basename(j.get("pDocument") or "").casefold() in documents
                   and (j.get("pUserName") or "").split("\\")[-1].casefold() == self.user]
        mode = info.get("pDevMode")
        return {"printer": printer.rsplit("\\", 1)[-1], "driver": info.get("pDriverName"), "queue_status": info["Status"],
                "queue_count": info["cJobs"], "job_samples": matched,
                "print_quality": getattr(mode, "PrintQuality", None),
                "y_resolution": getattr(mode, "YResolution", None)}

    def check_events(self):
        query = win32evtlog.EvtQuery("Microsoft-Windows-PrintService/Admin",
                                     win32evtlog.EvtQueryReverseDirection,
                                     "*[System[(EventID=372) and TimeCreated[timediff(@SystemTime)<=120000]]]")
        with self.lock:
            documents = self.documents.copy()
        for handle in win32evtlog.EvtNext(query, 64):
            xml = win32evtlog.EvtRender(handle, win32evtlog.EvtRenderEventXml)
            match = parse_print_failure(xml, self.printer, documents, self.started, self.user)
            if match and match["record_id"] not in self.seen_events:
                self.seen_events.add(match["record_id"])
                self.write("windows_print_failure_372", **match)

    def observe(self):
        next_event_check = 0
        event_error = None
        try:
            spool = spool_directory(self.printer)
            self.write("disk_space", temp=disk_space(tempfile.gettempdir()), local_spool=disk_space(spool))
            previous_dialogs = []
            while True:
                try:
                    sample = self.sample()
                except Exception as exc:
                    sample = {"query_error": error_fields(exc)}
                if sample != self.last_sample:
                    self.write("windows_queue", **sample)
                    self.last_sample = sample
                try:
                    dialogs = disk_dialog_visible(self.engine_pid, self.printer)
                except Exception:
                    dialogs = []
                if dialogs and dialogs != previous_dialogs:
                    self.write("disk_warning_visible", source=dialogs, temp=disk_space(tempfile.gettempdir()),
                               local_spool=disk_space(spool))
                previous_dialogs = dialogs
                done = self.finished_at is not None and time.monotonic() - self.finished_at >= AFTER_SUBMISSION
                if time.monotonic() >= next_event_check or done:
                    try:
                        self.check_events()
                    except Exception as exc:
                        if error_fields(exc) != event_error:
                            event_error = error_fields(exc)
                            self.write("event_query_failed", **event_error)
                    next_event_check = time.monotonic() + 4
                if done:
                    self.write("observation_finished", temp=disk_space(tempfile.gettempdir()),
                               local_spool=disk_space(spool))
                    return
                time.sleep(1)
        except Exception as exc:
            self.write("observation_error", **error_fields(exc))
        finally:
            if self.on_observation_end:
                self.on_observation_end()

    @contextmanager
    def capture(self, item):
        token = _current.set(self)
        try:
            self.add_document(item.file_path)
            self.write("pdf_start", version=APP_VERSION, windows=platform.version(),
                       pages=item.page_count, copies=item.copies, page_range=item.page_range or "all")
            threading.Thread(target=self.observe, daemon=True, name="PDF diagnostics").start()
            yield
        except Exception as exc:
            self.write("exception", **error_fields(exc))
            raise
        finally:
            self.finished_at = time.monotonic()
            self.write("submission_finished")
            _current.reset(token)


def record_file(event, path):
    report = _current.get()
    if report is None:
        return
    report.add_document(path)
    try:
        record(event, size_bytes=os.path.getsize(path))
    except OSError as exc:
        record(event, **error_fields(exc))
