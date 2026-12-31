"""Updates: is there a newer Halo Battery release on GitHub, and installing it.

Once a day the app asks GitHub for the latest release (the public REST API, no token,
one small request); "Check for updates now" in the menu asks at once. When a newer
release exists, the tray shows a notification once for that version and the menu gets
an "Update to vX.Y.Z" item. The automatic check can be turned off in Preferences
("Check for updates").

Installing (the built app only; from source the item opens the release page):

1. download() fetches the release zip (HaloBattery-<ver>.zip, the HaloBattery folder that
   the GitHub workflow builds) into a staging folder in %TEMP%, checks its size and the
   SHA-256 that GitHub lists for the asset, and unpacks it next to the download.
2. The running app copies its OWN program files into the staging folder (the "runner"),
   starts that copy with --finish-update and exits. The installing is done by the version
   that is already installed and known to work, never by the download, so a release with
   a broken installer cannot break updating. No script, no PowerShell, no admin rights.
3. finish_update(), in the runner, waits for the old process to end, moves the old
   HaloBattery.exe and _internal folder into a private rollback directory, copies the
   new ones in, and starts the app from its usual folder. If copying fails, the old
   files are put back and the old app is started again.
4. The updated app removes its staging folder (cleanup()) and
   shows the "What's new" window (whatsnew.py).

Only the program files are replaced; settings, the log, the battery history and
portable.txt (portable mode keeps them in the app folder) are never touched.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

log = logging.getLogger("halo_battery")

REPO = "DrFanghaiz/HaloBattery"
TAG_PREFIX = "personal-"          # this personal fork tags releases personal-<version>
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
TAG_URL = f"https://api.github.com/repos/{REPO}/releases/tags/{TAG_PREFIX}{{version}}"
RELEASES_URL = f"https://github.com/{REPO}/releases/latest"
CHECK_EVERY = 24 * 3600          # seconds between checks
# settings that remember what the last check found; they belong to one repository
CACHE_KEYS = ("update_latest", "update_url", "update_notified", "update_last")


def invalidate_cache_for_repo(cfg: dict, repo: Optional[str] = None) -> bool:
    """Drop the remembered update offer when it came from another repository.

    The cache is tagged with the repository it was fetched from ("update_repo").
    A settings file written by a build that checked a different repository (a
    community fork, before returning upstream) would otherwise show that repository's
    offer and link until the next check. Returns True when `cfg` was changed."""
    repo = repo or REPO
    if cfg.get("update_repo") == repo:
        return False
    for key in CACHE_KEYS:
        cfg.pop(key, None)
    cfg["update_repo"] = repo
    return True
TIMEOUT = 10
DOWNLOAD_TIMEOUT = 30            # per read of the zip, not the whole download
DOWNLOAD_RETRIES = 3             # automatic attempts on transient network errors
DOWNLOAD_RETRY_BACKOFF = (1.5, 3.0)
CHUNK = 64 * 1024


class DownloadCancelled(Exception):
    """Raised when the user cancels an in-progress update download."""


def format_bytes(num_bytes: int) -> str:
    """Human-readable byte count ('16.8 MB', '420 KB', '0 B')."""
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def format_speed(bytes_per_sec: float) -> str:
    """Human-readable transfer rate ('1.4 MB/s', '320 KB/s')."""
    bps = max(0.0, float(bytes_per_sec))
    if bps < 1024:
        return f"{bps:.0f} B/s"
    if bps < 1024 * 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{bps / (1024 * 1024):.1f} MB/s"

EXE_NAME = "HaloBattery.exe"
INTERNAL = "_internal"           # PyInstaller's folder with Python and the libraries
PROGRAM_FILES = (EXE_NAME, INTERNAL)
STAGING_NAME = "HaloBattery-update"
FINISH_FLAG = "--finish-update"
WAIT_EXIT_S = 30                 # how long the staged copy waits for the old app to end
RETRY_S = 10                     # antivirus scanners can hold a file for a moment


@dataclass
class Release:
    version: str                 # "1.15.0", without the "v"
    url: str                     # the release page
    notes: str = ""              # the release text (the CHANGELOG section, Markdown)
    zip_url: str = ""            # HaloBattery-<ver>.zip, "" when the release has none
    zip_size: int = 0
    sha256: str = ""             # from GitHub's asset digest, "" when it lists none
    published: str = ""          # "2026-10-05"


def parse_version(text: str) -> Optional[Tuple[int, ...]]:
    """'v1.11.0' / '1.11.0' / 'personal-1.17.1' -> (1, 11, 0); anything else -> None."""
    if not isinstance(text, str):          # a hand-edited settings file can hold any JSON
        return None
    m = re.match(r"^\s*(?:personal-)?v?(\d+(?:\.\d+)*)\s*$", text)
    if not m:
        return None
    return tuple(int(p) for p in m.group(1).split("."))


def is_newer(latest: str, current: str) -> bool:
    a, b = parse_version(latest), parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def parse_release(data: dict) -> Release:
    """A release from GitHub's REST API -> Release. Raises ValueError on a tag that is
    not a version."""
    if not isinstance(data, dict):
        raise ValueError(f"unexpected release data {type(data).__name__}")
    tag = str(data.get("tag_name") or "")
    if parse_version(tag) is None:
        raise ValueError(f"unexpected tag name {tag!r}")
    version = tag.strip()
    if version.lower().startswith(TAG_PREFIX):
        version = version[len(TAG_PREFIX):]
    version = version.lstrip("vV")
    rel = Release(version=version, url=str(data.get("html_url") or RELEASES_URL),
                  notes=str(data.get("body") or ""),
                  published=str(data.get("published_at") or "")[:10])
    want = {f"halobattery-{version}.zip", f"halobattery-{version}-personal.zip"}
    assets = data.get("assets")
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict) or str(asset.get("name") or "").lower() not in want:
            continue
        rel.zip_url = str(asset.get("browser_download_url") or "")
        try:
            rel.zip_size = int(asset.get("size") or 0)
        except (TypeError, ValueError):
            rel.zip_size = 0
        digest = str(asset.get("digest") or "")
        if digest.lower().startswith("sha256:"):
            rel.sha256 = digest.split(":", 1)[1].strip().lower()
        break
    return rel


def _get_json(url: str, current: str) -> dict:
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"HaloBattery/{current}",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_latest(current: str) -> Release:
    """The latest release. Raises on network or API errors."""
    return parse_release(_get_json(API_URL, current))


def fetch_release(version: str, current: str) -> Release:
    """The release of one version (its notes for the "What's new" window)."""
    return parse_release(_get_json(TAG_URL.format(version=version), current))


# ------------------------------------------------------------------ installing
def can_install(frozen: bool, app_dir: str) -> Tuple[bool, str]:
    """(True, "") when this copy can update itself, else (False, why). Only the built
    app (HaloBattery.exe next to its _internal folder) in a folder it can write to."""
    if not frozen:
        return False, "running from source"
    if not os.path.isfile(os.path.join(app_dir, EXE_NAME)):
        return False, f"{EXE_NAME} not found in {app_dir}"
    # On Windows tempfile retries PermissionError when os.access says the directory
    # is writable, even if its ACL denies creating/deleting files (Program Files).
    # One exclusive open gives the real answer without blocking application startup.
    probe = os.path.join(app_dir, f".halobattery-write-{uuid.uuid4().hex}.tmp")
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_TEMPORARY", 0)
    try:
        fd = os.open(probe, flags, 0o600)
        os.close(fd)
        if os.name != "nt":
            os.unlink(probe)
    except OSError:
        return False, f"{app_dir} cannot be written"
    return True, ""


def staging_dir() -> str:
    return os.path.join(tempfile.gettempdir(), f"{STAGING_NAME}-{uuid.uuid4().hex}")


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.remove(path)
        except OSError:
            pass


def _sleep_cancelable(seconds: float, cancel: Optional[threading.Event],
                      sleep: Callable[[float], None]) -> None:
    if seconds <= 0:
        return
    if cancel is not None:
        if cancel.wait(seconds):
            raise DownloadCancelled("cancelled")
    else:
        sleep(seconds)


def download(rel: Release, dest_dir: str, current: str,
             progress: Optional[Callable[[int], None]] = None,
             opener: Callable = urllib.request.urlopen,
             *, cancel: Optional[threading.Event] = None,
             on_detail: Optional[Callable[[int, int, float], None]] = None,
             on_phase: Optional[Callable[[str], None]] = None,
             retries: int = DOWNLOAD_RETRIES,
             sleep: Callable[[float], None] = time.sleep) -> str:
    """Download the release zip into a fresh dest_dir, check it and unpack it.
    -> the unpacked app folder (the one with HaloBattery.exe).

    Retries transient network errors automatically (up to `retries` attempts) and
    resumes with HTTP Range when supported by the server. `cancel` aborts cleanly
    and removes partial files. `progress(percent)` and optional `on_detail(done,
    total, bytes_per_sec)` / `on_phase(name)` drive UI feedback.
    """
    if not rel.zip_url:
        raise ValueError(f"release v{rel.version} has no HaloBattery-{rel.version}.zip")
    os.makedirs(dest_dir)
    zip_path = os.path.join(dest_dir, f"HaloBattery-{rel.version}.zip")
    sha = hashlib.sha256()
    done = 0
    last_pct = -1
    attempts = max(1, int(retries))
    speed_bps = 0.0
    total = rel.zip_size

    def _emit_phase(phase: str) -> None:
        if on_phase is not None:
            on_phase(phase)

    def _check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled("cancelled")

    try:
        _emit_phase("downloading")
        for attempt in range(attempts):
            _check_cancel()
            headers = {"User-Agent": f"HaloBattery/{current}"}
            if done > 0:
                headers["Range"] = f"bytes={done}-"
            req = urllib.request.Request(rel.zip_url, headers=headers)
            try:
                with opener(req, timeout=DOWNLOAD_TIMEOUT) as resp:
                    status = getattr(resp, "status", None)
                    if status is None and hasattr(resp, "getcode"):
                        try:
                            status = resp.getcode()
                        except Exception:
                            status = None
                    resuming = done > 0 and status == 206
                    if not resuming:
                        done = 0
                        last_pct = -1
                        sha = hashlib.sha256()
                        mode = "wb"
                        content_len = int(resp.headers.get("Content-Length") or 0)
                        total = rel.zip_size or content_len
                    else:
                        mode = "ab"
                        if not total:
                            content_len = int(resp.headers.get("Content-Length") or 0)
                            if content_len:
                                total = done + content_len
                    win_t = time.monotonic()
                    win_b = 0
                    last_detail_t = 0.0
                    with open(zip_path, mode) as f:
                        while True:
                            _check_cancel()
                            chunk = resp.read(CHUNK)
                            if not chunk:
                                break
                            f.write(chunk)
                            sha.update(chunk)
                            n = len(chunk)
                            done += n
                            win_b += n
                            now_m = time.monotonic()
                            dt = now_m - win_t
                            if dt >= 0.35:
                                inst = win_b / dt
                                speed_bps = inst if speed_bps <= 0 else (speed_bps * 0.6 + inst * 0.4)
                                win_t = now_m
                                win_b = 0
                            if progress is not None and total:
                                pct = min(99, done * 100 // total)
                                if pct != last_pct:
                                    last_pct = pct
                                    progress(pct)
                            if on_detail is not None and (now_m - last_detail_t >= 0.12 or (total and done >= total)):
                                last_detail_t = now_m
                                on_detail(done, total, speed_bps)
                    if on_detail is not None:
                        on_detail(done, total, speed_bps)
                # A server closing early can return EOF instead of raising on read(n).
                # Resume at the number of bytes written, just as for a reset.
                _check_cancel()
                if done < total and attempt + 1 < attempts:
                    raise http.client.IncompleteRead(b"", total - done)
                break
            except DownloadCancelled:
                raise
            except (urllib.error.HTTPError,) as e:
                code = e.code
                try:
                    e.close()
                except Exception:
                    pass
                if code == 416 and done > 0 and attempt + 1 < attempts:
                    log.info("update: HTTP 416 on resume (%d bytes), restarting download from byte 0", done)
                    done = 0
                    last_pct = -1
                    sha = hashlib.sha256()
                    _emit_phase("retrying")
                    _sleep_cancelable(DOWNLOAD_RETRY_BACKOFF[0], cancel, sleep)
                    _emit_phase("downloading")
                    continue
                if code in (400, 401, 403, 404, 410, 416) or attempt + 1 >= attempts:
                    raise
                delay = DOWNLOAD_RETRY_BACKOFF[min(attempt, len(DOWNLOAD_RETRY_BACKOFF) - 1)]
                log.info("update: download HTTP %s (attempt %d/%d), retrying in %.1f s",
                         code, attempt + 1, attempts, delay)
                _emit_phase("retrying")
                _sleep_cancelable(delay, cancel, sleep)
                _emit_phase("downloading")
            except (OSError, http.client.HTTPException) as e:
                if attempt + 1 >= attempts:
                    raise
                delay = DOWNLOAD_RETRY_BACKOFF[min(attempt, len(DOWNLOAD_RETRY_BACKOFF) - 1)]
                log.info("update: download interrupted (%s, attempt %d/%d, %d bytes kept), retrying in %.1f s",
                         e, attempt + 1, attempts, done, delay)
                _emit_phase("retrying")
                _sleep_cancelable(delay, cancel, sleep)
                _emit_phase("downloading")

        _check_cancel()
        _emit_phase("verifying")
        if total and done != total:
            raise ValueError(f"download incomplete: {done} of {total} bytes")
        if rel.sha256 and sha.hexdigest() != rel.sha256:
            raise ValueError("download damaged: SHA-256 does not match the release")
        _check_cancel()
        _emit_phase("unpacking")
        app = unpack(zip_path, os.path.join(dest_dir, "new"))
        _remove(zip_path)
        if progress is not None:
            progress(100)
        if on_detail is not None:
            on_detail(total or done, total or done, speed_bps)
        return app
    except Exception:
        _remove(dest_dir)
        raise


_REAL_DOWNLOAD = download


def unpack(zip_path: str, dest: str) -> str:
    """Unpack the release zip -> the folder that holds HaloBattery.exe. The zip from the
    workflow has a HaloBattery folder at the top; a zip without it works too."""
    _remove(dest)
    os.makedirs(dest, exist_ok=True)
    root_real = os.path.realpath(dest)
    with zipfile.ZipFile(zip_path) as z:
        names = [n.replace("\\", "/") for n in z.namelist()]
        exe = [n for n in names if n.rsplit("/", 1)[-1].lower() == EXE_NAME.lower()]
        if not exe:
            raise ValueError(f"{EXE_NAME} not found in the download")
        prefix = min(exe, key=len)[:-len(EXE_NAME)]           # "HaloBattery/" or ""
        for info, name in zip(z.infolist(), names):
            if not name.startswith(prefix) or name == prefix:
                continue
            rel = name[len(prefix):]
            target = os.path.realpath(os.path.join(dest, *rel.split("/")))
            if not (target == root_real or target.startswith(root_real + os.sep)):
                raise ValueError(f"unsafe path in the download: {name}")
            if name.endswith("/"):
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    if not os.path.isfile(os.path.join(dest, EXE_NAME)):
        raise ValueError(f"{EXE_NAME} not found in the download")
    return dest


def prepare_runner(app_dir: str, staging: str) -> str:
    """Copy the running app's program files into staging/runner -> that folder."""
    runner = os.path.join(staging, "runner")
    os.makedirs(runner)
    for e in PROGRAM_FILES:
        src = os.path.join(app_dir, e)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(runner, e))
        else:
            shutil.copy2(src, os.path.join(runner, e))
    return runner


def finish_command(runner: str, new_app: str, app_dir: str, pid: int) -> List[str]:
    """The command the running app starts before it exits."""
    return [os.path.join(runner, EXE_NAME), FINISH_FLAG, "--app-dir", app_dir,
            "--new", new_app, "--pid", str(pid)]


def start_detached(cmd: List[str], cwd: Optional[str] = None) -> None:
    flags = 0
    if sys.platform == "win32":
        flags = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(cmd, cwd=cwd, creationflags=flags, close_fds=True)


def parse_finish_args(argv: List[str]) -> Optional[Tuple[str, str, int]]:
    """argv with --finish-update -> (app folder, new files, old pid); None without it."""
    if FINISH_FLAG not in argv:
        return None
    app_dir, new_app, pid = "", "", 0
    for i, a in enumerate(argv):
        if i + 1 >= len(argv):
            break
        if a == "--app-dir":
            app_dir = argv[i + 1]
        elif a == "--new":
            new_app = argv[i + 1]
        elif a == "--pid":
            try:
                pid = int(argv[i + 1])
            except ValueError:
                pid = 0
    if not app_dir or not new_app:
        raise ValueError("--finish-update needs --app-dir and --new")
    return app_dir, new_app, pid


def wait_for_exit(pid: int, timeout: float = WAIT_EXIT_S) -> None:
    """Wait for the old app to end; after the timeout it is ended."""
    if not pid or sys.platform != "win32":
        return
    import ctypes
    k = ctypes.WinDLL("kernel32")
    k.OpenProcess.restype = ctypes.c_void_p
    k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k.OpenProcess(0x00100000 | 0x0001, 0, pid)        # SYNCHRONIZE | PROCESS_TERMINATE
    if not h:
        return                                             # already gone
    try:
        if k.WaitForSingleObject(h, int(timeout * 1000)) != 0:
            log.warning("update: the old app (pid %d) did not exit, ending it", pid)
            k.TerminateProcess(h, 1)
            k.WaitForSingleObject(h, 5000)
    finally:
        k.CloseHandle(h)


def _retry(fn, *args, seconds: Optional[float] = None, sleep=time.sleep):
    end = time.monotonic() + (RETRY_S if seconds is None else seconds)
    while True:
        try:
            return fn(*args)
        except OSError:
            if time.monotonic() >= end:
                raise
            sleep(0.5)


def swap_files(new_app: str, app_dir: str, sleep=time.sleep) -> str:
    """Replace the two program entries and return the previous build's private folder."""
    backup = tempfile.mkdtemp(prefix=".HaloBattery-rollback-", dir=app_dir)
    moved: List[Tuple[str, str]] = []
    copied: List[str] = []
    try:
        for e in PROGRAM_FILES:
            dst = os.path.join(app_dir, e)
            if os.path.exists(dst):
                old = os.path.join(backup, e)
                _retry(os.replace, dst, old, sleep=sleep)
                moved.append((dst, old))
        for e in PROGRAM_FILES:
            src, dst = os.path.join(new_app, e), os.path.join(app_dir, e)
            copied.append(dst)
            if os.path.isdir(src):
                _retry(shutil.copytree, src, dst, sleep=sleep)
            else:
                _retry(shutil.copy2, src, dst, sleep=sleep)
    except Exception:
        for dst in copied:
            _remove(dst)
        for dst, old in reversed(moved):
            try:
                os.replace(old, dst)
            except OSError as e:
                log.error("update: could not restore %s: %s", dst, e)
        if not os.listdir(backup):
            os.rmdir(backup)
        raise
    return backup


def finish_update(app_dir: str, pid: int, new_app: str,
                  start: Callable[[List[str]], None] = None, sleep=time.sleep,
                  wait: Callable[[int], None] = wait_for_exit) -> bool:
    """Run by the runner: swap the files and start the app from app_dir.
    -> True when the new version was installed."""
    start = start or (lambda cmd: start_detached(cmd, cwd=app_dir))
    exe = os.path.join(app_dir, EXE_NAME)
    wait(pid)
    try:
        backup = swap_files(new_app, app_dir, sleep=sleep)
        ok = True
        log.info("update: installed into %s", app_dir)
    except Exception as e:
        ok = False
        log.error("update: could not replace the files in %s: %s", app_dir, e)
    try:
        start([exe])
    except OSError as e:
        log.error("update: could not start %s: %s", exe, e)
        return False
    if ok:
        _remove(backup)
    return ok


def cleanup(app_dir: str, staging: Optional[str] = None) -> None:
    """The staging path comes from editable settings. Only remove our own work area."""
    if not isinstance(staging, str) or not os.path.isabs(staging):
        return
    name = os.path.basename(os.path.abspath(staging))
    # Also accept the fixed temporary folder used by the pre-1.18.5 runner.
    if not re.fullmatch(rf"{STAGING_NAME}(?:-[0-9a-f]{{32}})?", name):
        return
    root = os.path.normcase(os.path.realpath(staging))
    temp_root = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
    if root != os.path.join(temp_root, os.path.normcase(name)):
        return
    if not all(os.path.isfile(os.path.join(root, sub, EXE_NAME)) for sub in ("new", "runner")):
        return
    if (os.path.normcase(os.path.realpath(app_dir)) + os.sep).startswith(root + os.sep):
        return
    if set(os.listdir(root)) == {"new", "runner"}:
        _remove(root)
