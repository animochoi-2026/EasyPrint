"""Mirror opted-in reports to a user-selected synced folder, including after a restart."""
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import urllib.parse
import urllib.request
import win32api
import win32process
import pywintypes

from .print_diagnostics import diagnostics_directory


FOLDER_NAME = "EasyPrint 진단"
_wake = threading.Event()
_lock = threading.Lock()
_worker = None


def find_drive_folder():
    for drive in os.listdrives():
        # Disconnected network drives may block. Custom destinations are selected explicitly.
        if ctypes.windll.kernel32.GetDriveTypeW(drive) not in (2, 3):
            continue
        for root in ("내 드라이브", "My Drive"):
            folder = Path(drive) / root / FOLDER_NAME
            if folder.is_dir():
                return folder
    return None


def load_ticket(path):
    with open(path, "rb") as stream:
        data = json.loads(stream.read(16385))
    if data.get("format") != "easyprint-drive-v1":
        raise ValueError("EasyPrint 진단 접수 파일을 선택해 주세요.")
    expiry = datetime.fromisoformat(data["expires_at"])
    if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
        raise ValueError("접수 파일의 사용 기간이 지났습니다.")
    for stage in ("initial", "warning", "final"):
        url = urllib.parse.urlsplit(data[stage])
        if (url.scheme, url.netloc, url.path) != ("https", "www.googleapis.com", "/upload/drive/v3/files") or not (
                urllib.parse.parse_qs(url.query).get("upload_id")):
            raise ValueError("진단 접수 주소를 확인할 수 없습니다.")
    ticket = {k: data[k] for k in ("initial", "warning", "final", "expires_at")}
    if ticket_claim(ticket).exists():
        raise ValueError("이미 사용한 접수 파일입니다.")
    return ticket


def ticket_claim(ticket):
    key = hashlib.sha256(ticket["final"].encode()).hexdigest()[:24]
    return diagnostics_directory() / ("used-" + key)


def enqueue(report, destination):
    pending = report.path.with_suffix(".pending")
    claim = None
    if isinstance(destination, dict):
        claim = ticket_claim(destination)
        claim.touch(exist_ok=False)
    try:
        tmp = pending.with_suffix(".pending.tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "destination": destination}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, pending)
    except OSError:
        if claim:
            claim.unlink(missing_ok=True)
        raise
    resume_sync()


def upload_snapshot(pending, ticket, stage, data):
    receipt = pending.with_suffix("." + stage + ".sent")
    if receipt.exists():
        return True
    # These dedicated Google upload sessions accept only the preassigned new file.
    request = urllib.request.Request(ticket[stage], data=data, method="PUT",
                                     headers={"Content-Type": "application/x-ndjson"})
    with urllib.request.urlopen(request, timeout=12) as response:
        if response.status not in (200, 201):
            return False
    receipt.touch()
    return True


def mirror(pending, active_names):
    state = json.loads(pending.read_text(encoding="utf-8"))
    if state["pid"] != os.getpid():
        try:
            owner = win32api.OpenProcess(0x1000, False, state["pid"])
            try:
                if win32process.GetExitCodeProcess(owner) == 259:
                    return
            finally:
                owner.Close()
        except pywintypes.error:
            pass
    destination = state["destination"]
    source = pending.with_suffix(".jsonl")
    if not source.is_file():
        return
    # A locked append is one JSON line. Ignore any incomplete last line after a crash.
    data = source.read_bytes()
    data = data[:data.rfind(b"\n") + 1]
    if not data:
        return
    finished = source.name not in active_names
    if isinstance(destination, dict):
        if datetime.fromisoformat(destination["expires_at"]) <= datetime.now(timezone.utc):
            pending.with_suffix(".expired").touch()
            pending.unlink(missing_ok=True)
            return
        # Preserve the start and most recent complete rows of prolonged captures.
        rows = data.splitlines(keepends=True)
        if len(data) > 128 * 1024:
            data = b"".join(rows[:8]) + b"".join(data[-96 * 1024:].splitlines(keepends=True)[1:])
        if finished:
            stage = "final"
        elif any(marker in data for marker in (b'"disk_warning_visible"', b'"windows_print_failure_372"')):
            stage = "warning"
        elif len(rows) >= 4:
            stage = "initial"
        else:
            return
        if upload_snapshot(pending, destination, stage, data) and finished:
            pending.unlink(missing_ok=True)
        return
    destination = Path(destination)
    if not destination.is_dir():
        return
    target = destination / source.name
    if not target.exists() or target.stat().st_size != len(data):
        with tempfile.NamedTemporaryFile(prefix=".easyprint-", suffix=".tmp",
                                         dir=destination, delete=False) as stream:
            tmp = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            except OSError:
                stream.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    if finished:
        pending.unlink(missing_ok=True)


_active_names = set()


def set_active(name, active):
    with _lock:
        if active:
            _active_names.add(name)
        else:
            _active_names.discard(name)
    _wake.set()


def sync_loop():
    global _worker
    while True:
        _wake.clear()
        try:
            pending_files = list(diagnostics_directory().glob("EasyPrint-*.pending"))
        except OSError:
            pending_files = []
        for pending in pending_files:
            try:
                with _lock:
                    active = _active_names.copy()
                mirror(pending, active)
            except (OSError, ValueError, KeyError):
                continue
        with _lock:
            if not pending_files and not _wake.is_set():
                _worker = None
                return
        _wake.wait(4)


def resume_sync():
    global _worker
    with _lock:
        _wake.set()
        if _worker is None:
            _worker = threading.Thread(target=sync_loop, name="PDF diagnostic sync", daemon=True)
            _worker.start()
