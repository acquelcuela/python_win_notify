"""Nightly FLAC -> AAC (.m4a) mirror with ffmpeg
(spec: docs/flac_aac_mirror_spec_20261120.txt, agreed 2026-11-20).

<base>\\<source>\\Artist\\Album\\01 Song.flac  ->  <base>\\aac\\<source>\\Artist\\Album\\01 Song.m4a

FLAC is the parent; every night the AAC side is made to follow it:
- added   (FLAC, no m4a)                -> convert
- changed (FLAC mtime != m4a mtime, >2s) -> convert again
- removed (m4a whose FLAC is gone)       -> delete the m4a (and folders left empty)
A rename / move is a delete + add. After a conversion the m4a's mtime is set
to the FLAC's, which is what the next night compares; there is no state file.

How a night goes (kick + background job like dvd_mp4_convert, since the first
full conversion takes ~30-40 min, past the batch watchdog and lock):
- 02:00 run(): starts `python -m modules.flac_aac_mirror --job` in the
  background and returns. Nothing new is started while a job still runs.
- job: plans, converts in parallel (ffmpeg's AAC encoder, 256 kbps, tags and
  embedded cover kept), deletes, then mails a summary with the full list as
  a .txt attachment. No mail on nights with nothing to do, never in 05:00-05:20.
- `--dry-run`: plans only and mails what it would do (always mails).

Safety: a source folder is used only if it holds a .flac_root marker (the
external HDD's drive letter can change); a missing HDD / marker skips that
folder and is mailed. FLAC folders are only read. Deletions are cancelled
for the night (and mailed) when a source folder has no FLAC at all or when
there are more than max_deletes of them. Output is written as .m4a.tmp and
renamed when complete; a lock file stops two jobs at once.
"""
from __future__ import annotations

import ctypes
import html
import json
import logging
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from modules.local_config import load_config

JST = timezone(timedelta(hours=9), "JST")
MARKER = ".flac_root"
OUTPUT_DIR_NAME = "aac"
TMP_SUFFIX = ".m4a.tmp"
LOCK_PATH = Path("state") / "flac_aac_mirror.lock"
LOG_DIR = Path("logs")
DEFAULT_FFMPEG_DIR = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Microsoft/WinGet/Packages/Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe/ffmpeg-9.1-full_build/bin"
)
MTIME_TOLERANCE = 2.0  # exFAT keeps coarse timestamps
DEFAULT_MAX_DELETES = 50
MIN_OUTPUT_BYTES = 1024
# AAC players expect <= 48 kHz; hi-res sources are resampled to the same family.
RESAMPLE = {88200: 44100, 176400: 44100, 352800: 44100, 96000: 48000, 192000: 48000, 384000: 48000}
# 05:00-05:15 the internet is down (upstream router reset); mail after this.
MAIL_BLACKOUT = ((5, 0), (5, 20))

STILL_ACTIVE = 259
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def _settings(root: Path) -> dict:
    return load_config(root).get("flac_aac_mirror") or {}


def _tool(settings: dict, name: str) -> str:
    directory = settings.get("ffmpeg_dir")
    return str(Path(directory) / f"{name}.exe") if directory else str(DEFAULT_FFMPEG_DIR / f"{name}.exe")


# ---------------------------------------------------------------- lock

def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _lock_pid(root: Path) -> int | None:
    try:
        return int((root / LOCK_PATH).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _acquire_lock(root: Path) -> bool:
    path = root / LOCK_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    pid = _lock_pid(root)
    if pid is not None and pid != os.getpid() and _pid_alive(pid):
        return False
    path.write_text(str(os.getpid()), encoding="utf-8")
    return True


def _release_lock(root: Path) -> None:
    if _lock_pid(root) == os.getpid():
        (root / LOCK_PATH).unlink(missing_ok=True)


# ---------------------------------------------------------------- plan

def _walk(directory: Path, suffix: str) -> dict[str, Path]:
    """{relative path without suffix, lower-cased: path} of files ending in suffix."""
    found: dict[str, Path] = {}
    for dirpath, _dirnames, filenames in os.walk(directory):
        for name in filenames:
            if name.lower().endswith(suffix):
                path = Path(dirpath) / name
                rel = path.relative_to(directory)
                found[str(rel)[: -len(suffix)].lower()] = path
    return found


def plan(settings: dict) -> dict:
    """{"problems", "abort_deletes", "convert": [{flac, m4a, reason}], "delete": [m4a], "stale_tmp": [tmp],
    "unchanged": n, "out_dirs": [aac source dirs]}"""
    base = Path(settings.get("base_dir") or "")
    out_base = base / OUTPUT_DIR_NAME
    result = {"problems": [], "abort_deletes": [], "convert": [], "delete": [], "stale_tmp": [],
              "unchanged": 0, "out_dirs": []}
    if not settings.get("base_dir") or not base.is_dir():
        result["problems"].append(f"音楽フォルダが見つかりません(外付けHDDがつながっていない?): {base}")
        return result
    for source in settings.get("source_folders") or []:
        src_dir = base / source
        if not src_dir.is_dir():
            result["problems"].append(f"元フォルダがありません: {source}")
            continue
        if not (src_dir / MARKER).exists():
            result["problems"].append(f"目印ファイル {MARKER} がないので処理しませんでした: {source}")
            continue
        out_dir = out_base / source
        result["out_dirs"].append(out_dir)
        flacs = _walk(src_dir, ".flac")
        m4as = _walk(out_dir, ".m4a") if out_dir.is_dir() else {}
        if out_dir.is_dir():
            result["stale_tmp"] += [p for p in _walk(out_dir, TMP_SUFFIX).values()]
        if not flacs:
            result["abort_deletes"].append(f"{source} に FLAC が1つもないので、削除をすべて取りやめました")
        for key, flac in sorted(flacs.items()):
            m4a = out_dir / flac.relative_to(src_dir).with_suffix(".m4a")
            existing = m4as.get(key)
            if existing is None:
                result["convert"].append({"flac": flac, "m4a": m4a, "reason": "追加", "source": source})
            elif abs(existing.stat().st_mtime - flac.stat().st_mtime) > MTIME_TOLERANCE:
                result["convert"].append({"flac": flac, "m4a": existing, "reason": "更新", "source": source})
            else:
                result["unchanged"] += 1
        result["delete"] += [p for key, p in sorted(m4as.items()) if key not in flacs]
    max_deletes = int(settings.get("max_deletes", DEFAULT_MAX_DELETES))
    if len(result["delete"]) > max_deletes:
        result["abort_deletes"].append(
            f"削除が {len(result['delete'])} 件あり、上限 {max_deletes} 件を超えたので、削除をすべて取りやめました"
            "(意図した削除なら config の max_deletes を一時的に上げて実行してください)")
    return result


# ---------------------------------------------------------------- convert

def _sample_rate(settings: dict, flac: Path) -> int:
    proc = subprocess.run([_tool(settings, "ffprobe"), "-v", "error", "-select_streams", "a:0",
                           "-show_entries", "stream=sample_rate", "-of", "csv=p=0", str(flac)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=CREATE_NO_WINDOW)
    try:
        return int(proc.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0


def _ffmpeg_command(settings: dict, flac: Path, tmp: Path, rate: int, with_cover: bool) -> list[str]:
    cmd = [_tool(settings, "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(flac), "-map", "0:a:0"]
    if with_cover:
        cmd += ["-map", "0:v:0?", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    cmd += ["-c:a", "aac", "-b:a", f"{int(settings.get('bitrate_kbps', 256))}k"]
    if rate in RESAMPLE:
        cmd += ["-ar", str(RESAMPLE[rate])]
    cmd += ["-map_metadata", "0", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    return cmd


def _convert(settings: dict, item: dict) -> dict:
    flac, m4a = item["flac"], item["m4a"]
    tmp = m4a.with_name(m4a.stem + TMP_SUFFIX)
    try:
        m4a.parent.mkdir(parents=True, exist_ok=True)
        rate = _sample_rate(settings, flac)
        error = ""
        # An embedded picture ffmpeg can't put in MP4 (BMP, GIF...) fails the
        # first try; the second try converts the audio without it.
        for with_cover in (True, False):
            tmp.unlink(missing_ok=True)
            proc = subprocess.run(_ffmpeg_command(settings, flac, tmp, rate, with_cover),
                                  capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  creationflags=CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS)
            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size >= MIN_OUTPUT_BYTES:
                break
            error = (proc.stderr.strip().splitlines() or [f"終了コード {proc.returncode}"])[-1]
        else:
            tmp.unlink(missing_ok=True)
            return {**item, "ok": False, "error": error}
        note = "" if with_cover else "ジャケット画像なしで変換"
        tmp.replace(m4a)
        stat = flac.stat()
        os.utime(m4a, (stat.st_atime, stat.st_mtime))
        if rate in RESAMPLE:
            note = (note + "、" if note else "") + f"{rate} Hz→{RESAMPLE[rate]} Hz"
        return {**item, "ok": True, "note": note}
    except Exception as exc:  # one bad file must not stop the night
        tmp.unlink(missing_ok=True)
        return {**item, "ok": False, "error": f"予期しないエラー: {exc}"}


def _remove_empty_dirs(out_dir: Path) -> int:
    removed = 0
    if not out_dir.is_dir():
        return 0
    for dirpath, _dirnames, _filenames in sorted(os.walk(out_dir), key=lambda w: -len(w[0])):
        path = Path(dirpath)
        if path != out_dir and not any(path.iterdir()):
            path.rmdir()
            removed += 1
    return removed


# ---------------------------------------------------------------- mail

def _send(subject: str, html_body: str, attachment_name: str, attachment_text: str) -> None:
    from modules.mail_gmail import send_html_mail

    now = datetime.now(JST)
    (sh, sm), (eh, em) = MAIL_BLACKOUT
    start, end = now.replace(hour=sh, minute=sm, second=0), now.replace(hour=eh, minute=em, second=0)
    if start <= now < end:
        time.sleep((end - now).total_seconds())
    send_html_mail(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"], os.environ["MAIL_TO"],
                   subject, html_body, attachments=[(attachment_name, attachment_text)])


def _rel(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _report(base: Path, found: dict, results: list[dict], deleted: list[Path], dry_run: bool,
            seconds: int) -> tuple[str, str, str]:
    esc = html.escape
    added = [r for r in results if r["reason"] == "追加" and r.get("ok", True)]
    updated = [r for r in results if r["reason"] == "更新" and r.get("ok", True)]
    failed = [r for r in results if r.get("ok") is False]
    verb = "予定" if dry_run else ""
    deletes_blocked = bool(found["abort_deletes"])
    parts = [f"<p>追加{verb} {len(added)} / 更新{verb} {len(updated)} / "
             f"削除{verb} {0 if deletes_blocked else len(deleted)} / 失敗 {len(failed)} / "
             f"変更なし {found['unchanged']}"
             + ("" if dry_run else f"(所要 {seconds // 60}分{seconds % 60:02d}秒)") + "</p>"]
    if dry_run:
        parts.append("<p><b>ドライランです。変換も削除もしていません。</b>やる予定の内容は添付の一覧を見てください。</p>")
    problems = found["problems"] + found["abort_deletes"]
    if problems:
        parts.append("<p><b>要確認</b></p><ul>" + "".join(f"<li>{esc(p)}</li>" for p in problems) + "</ul>")
    if failed:
        parts.append("<p><b>変換に失敗したファイル</b>(次の晩にもう一度試します)</p><ul>" + "".join(
            f"<li>{esc(_rel(r['flac'], base))}: {esc(r['error'])}</li>" for r in failed) + "</ul>")
    notes = [r for r in results if r.get("note")]
    if notes and not dry_run:
        parts.append(f"<p>注記つきの変換 {len(notes)} 件(サンプリング周波数の変更など)は添付の一覧にあります。</p>")

    lines = [f"FLAC→AAC ミラー {'ドライラン' if dry_run else '実行'} {datetime.now(JST):%Y-%m-%d %H:%M}", ""]
    for r in results:
        status = "失敗" if r.get("ok") is False else r["reason"] + verb
        extra = f"\t{r['error']}" if r.get("ok") is False else (f"\t{r['note']}" if r.get("note") else "")
        lines.append(f"{status}\t{_rel(r['flac'], base)}\t→ {_rel(r['m4a'], base)}{extra}")
    for path in deleted:
        lines.append(f"{'削除取りやめ' if deletes_blocked else '削除' + verb}\t{_rel(path, base)}")
    for path in found["stale_tmp"]:
        lines.append(f"{'書きかけ削除' + verb}\t{_rel(path, base)}")

    if dry_run:
        status = "ドライラン"
    elif problems or failed:
        status = "要確認"
    else:
        status = "完了"
    subject = (f"FLAC→AAC ミラー {status}: 追加{len(added)} 更新{len(updated)} "
               f"削除{0 if deletes_blocked else len(deleted)} 失敗{len(failed)}")
    return subject, "".join(parts), "\n".join(lines) + "\n"


# ---------------------------------------------------------------- job

def job_main(root: Path, dry_run: bool = False) -> None:
    from dotenv import load_dotenv

    load_dotenv(root / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not _acquire_lock(root):
        logging.info("[flac_aac_mirror] another job is running")
        return
    try:
        _job(root, dry_run)
    finally:
        _release_lock(root)


def _job(root: Path, dry_run: bool) -> None:
    settings = _settings(root)
    started = time.monotonic()
    base = Path(settings.get("base_dir") or "")
    found = plan(settings)
    if found["convert"] and not Path(_tool(settings, "ffmpeg")).exists():
        found["problems"].append(f"ffmpeg が見つかりません: {_tool(settings, 'ffmpeg')}")
        found["convert"] = []
    logging.info("[flac_aac_mirror] plan: convert %d, delete %d, unchanged %d, problems %s",
                 len(found["convert"]), len(found["delete"]), found["unchanged"],
                 found["problems"] + found["abort_deletes"])

    if dry_run:
        results = [dict(item) for item in found["convert"]]
    else:
        for tmp in found["stale_tmp"]:
            tmp.unlink(missing_ok=True)
        workers = int(settings.get("workers") or 0) or max(1, (os.cpu_count() or 2) - 1)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda item: _convert(settings, item), found["convert"]))
        if not found["abort_deletes"]:
            for m4a in found["delete"]:
                m4a.unlink(missing_ok=True)
            for out_dir in found["out_dirs"]:
                _remove_empty_dirs(out_dir)

    seconds = int(time.monotonic() - started)
    subject, body, listing = _report(base, found, results, found["delete"], dry_run, seconds)
    log_dir = root / LOG_DIR
    log_dir.mkdir(exist_ok=True)
    name = f"flac_aac_mirror_{'dryrun_' if dry_run else ''}{datetime.now(JST):%Y%m%d_%H%M}.txt"
    (log_dir / name).write_text(listing, encoding="utf-8")
    logging.info("[flac_aac_mirror] %s (%ds)", subject, seconds)

    something = results or found["delete"] or found["problems"] or found["abort_deletes"]
    if dry_run or something:
        try:
            _send(subject, body, name, listing)
        except Exception:
            logging.exception("[flac_aac_mirror] mail failed")


def run(root: Path) -> None:
    """02:00 kick: starts the mirror job as a separate background process."""
    lock_pid = _lock_pid(root)
    if lock_pid is not None and _pid_alive(lock_pid):
        logging.warning("[flac_aac_mirror] previous job (pid %s) is still running; not starting another", lock_pid)
        return
    log_path = root / LOG_DIR / f"flac_aac_mirror_job_{datetime.now(JST):%Y%m%d}.log"
    log_path.parent.mkdir(exist_ok=True)
    command = [sys.executable, "-X", "utf8", "-m", "modules.flac_aac_mirror", "--job"]
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
    with log_path.open("a", encoding="utf-8") as log_file:
        try:
            proc = subprocess.Popen(command, cwd=str(root), stdin=subprocess.DEVNULL, stdout=log_file,
                                    stderr=subprocess.STDOUT, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB,
                                    close_fds=True)
        except OSError:
            proc = subprocess.Popen(command, cwd=str(root), stdin=subprocess.DEVNULL, stdout=log_file,
                                    stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
    logging.info("[flac_aac_mirror] started mirror job pid=%s", proc.pid)


if __name__ == "__main__":
    project_root = Path(__file__).resolve().parents[1]
    if "--dry-run" in sys.argv:
        job_main(project_root, dry_run=True)
    elif "--job" in sys.argv:
        job_main(project_root)
    else:
        logging.basicConfig(level=logging.INFO)
        run(project_root)
