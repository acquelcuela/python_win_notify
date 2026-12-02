"""Nightly DVD (VIDEO_TS) -> MP4 conversion with HandBrakeCLI
(spec: docs/dvd_mp4_convert_spec_20261120.txt, agreed 2026-11-20).

How a night goes (kick + background job, like aws_archive_upload - a night
of x264 encoding is hours long, far past the batch's watchdog and lock):
- 23:30 run() (this module): starts `python -m modules.dvd_mp4_convert --job`
  as a separate background process and returns. If last night's job is
  still running, nothing new is started.
- What gets converted is decided by folders (user 2026-11-24): every folder
  under input_dir (any depth) that holds a VIDEO_TS is one DVD - move a DVD
  into input_dir to have it converted. Its MP4 goes to
  <output_dir>\\<same relative path>.mp4. Both paths are machine-specific
  and live in the gitignored config.local.json.
- job_main(): for every such DVD whose MP4 doesn't exist yet, runs
  HandBrakeCLI on the VIDEO_TS folder (HandBrake joins the 1GB VOB splits
  itself) with --main-feature, writing <name>.tmp.mp4 and renaming it when
  done. After the cutoff (06:00) no new DVD is started; the one being
  converted is finished. Mails a summary only on nights that did something
  (or when the HDD / marker files are missing), never in 05:00-05:15.
- `--scan`: lists every DVD's titles (length, chapters, audio, subtitles)
  without converting, to find discs whose feature is split across titles.
- split_titles (config.local.json, decided 2026-11-23 after the scan): DVDs
  whose episodes are separate titles. Every title of split_min_minutes (5) or
  longer becomes <DVD name>_tNN.mp4. They are converted last (low priority),
  and the disc counts as done once state "split_done" lists it.

Safety: input_dir is used only if it has a .dvd_root marker (the external
HDD's drive letter can change), DVD folders are only read, and MP4s are never
deleted (moving a converted DVD out of input_dir leaves its MP4 alone). A DVD that failed twice
is skipped until its entry is removed from state/dvd_mp4_convert.json.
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from modules.local_config import load_config

JST = timezone(timedelta(hours=9), "JST")
MARKER = ".dvd_root"
STATE_PATH = Path("state") / "dvd_mp4_convert.json"
LOCK_PATH = Path("state") / "dvd_mp4_convert.lock"
LOG_DIR = Path("logs")
DEFAULT_HANDBRAKE = str(
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Microsoft/WinGet/Packages/HandBrake.HandBrake.CLI_Microsoft.Winget.Source_8wekyb3d8bbwe/HandBrakeCLI.exe"
)
MAX_FAILURES = 2
MIN_OUTPUT_BYTES = 1024 * 1024
# 05:00-05:15 the internet is down (upstream router reset); mail after this.
MAIL_BLACKOUT = ((5, 0), (5, 20))

STILL_ACTIVE = 259
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def _settings(root: Path) -> dict:
    return load_config(root).get("dvd_mp4_convert") or {}


def _handbrake(settings: dict) -> str:
    return settings.get("handbrake_cli") or DEFAULT_HANDBRAKE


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


def _load_state(root: Path) -> dict:
    try:
        return json.loads((root / STATE_PATH).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(root: Path, state: dict) -> None:
    path = root / STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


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


def collect(settings: dict) -> dict:
    """{"problems": [...], "discs": [{key, video_ts, output, split}]}

    Every folder under input_dir (any depth) that holds a VIDEO_TS folder is
    one DVD. Its MP4 goes to output_dir with the same relative path:
    <input_dir>\\a\\b\\<DVD> -> <output_dir>\\a\\b\\<DVD>.mp4."""
    problems: list[str] = []
    discs: list[dict] = []
    if not settings.get("input_dir") or not settings.get("output_dir"):
        return {"problems": ["config.local.json の dvd_mp4_convert に input_dir / output_dir がありません。"],
                "discs": []}
    in_dir, out_dir = Path(settings["input_dir"]), Path(settings["output_dir"])
    if not in_dir.is_dir():
        return {"problems": [f"変換するDVDのフォルダが見つかりません(外付けHDDがつながっていない?): {in_dir}"],
                "discs": []}
    if not (in_dir / MARKER).exists():
        return {"problems": [f"目印ファイル {MARKER} がないので処理しませんでした: {in_dir}"], "discs": []}
    if not out_dir.parent.is_dir():
        return {"problems": [f"出力先の親フォルダが見つかりません: {out_dir}"], "discs": []}
    split = {s.replace("/", "\\") for s in settings.get("split_titles") or []}
    for dirpath, dirnames, _files in os.walk(in_dir):
        dirnames.sort()
        video_ts = next((d for d in dirnames if d.upper() == "VIDEO_TS"), None)
        if video_ts is None:
            continue
        dirnames.clear()  # don't look inside a DVD
        disc_dir = Path(dirpath)
        if disc_dir == in_dir:
            problems.append(f"VIDEO_TS が {in_dir} の直下にあります。DVDごとのフォルダに入れてください。")
            continue
        rel = disc_dir.relative_to(in_dir)
        discs.append({"key": str(rel), "video_ts": str(disc_dir / video_ts),
                      "output": str(out_dir / rel.parent / f"{rel.name}.mp4"), "split": str(rel) in split or rel.name in split})
    # split discs go last (user 2026-11-23: low priority, rarely watched)
    discs.sort(key=lambda d: d["split"])
    return {"problems": problems, "discs": discs}


def _disc_key(disc: dict) -> str:
    return disc["key"]


def _titles(settings: dict, video_ts: str) -> list[dict] | None:
    """[{index, seconds, chapters, audio, subtitles}] from a HandBrakeCLI scan, None if it failed."""
    proc = subprocess.run([_handbrake(settings), "-i", video_ts, "-t", "0", "--scan", "--json"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=CREATE_NO_WINDOW)
    pos = proc.stdout.find("JSON Title Set:")
    if pos < 0:
        return None
    titles = []
    for t in json.loads(proc.stdout[pos + len("JSON Title Set:"):]).get("TitleList") or []:
        d = t["Duration"]
        titles.append({"index": t["Index"], "seconds": d["Hours"] * 3600 + d["Minutes"] * 60 + d["Seconds"],
                       "chapters": len(t["ChapterList"]), "audio": len(t["AudioList"]),
                       "subtitles": len(t["SubtitleList"])})
    return titles


def _is_done(disc: dict, state: dict) -> bool:
    if disc["split"]:
        return _disc_key(disc) in (state.get("split_done") or [])
    return Path(disc["output"]).exists()


def _encode_command(settings: dict, disc: dict, tmp_out: Path, title: int | None) -> list[str]:
    pick = ["--main-feature"] if title is None else ["--title", str(title)]
    return [
        _handbrake(settings), "-i", disc["video_ts"], "-o", str(tmp_out),
        *pick, "--format", "av_mp4", "--markers",
        "--encoder", "x264", "--encoder-preset", str(settings.get("x264_preset") or "medium"),
        "--quality", str(settings.get("rf", 20)),
        "--crop-mode", "none", "--auto-anamorphic",
        "--comb-detect", "--deinterlace",
        "--all-audio", "--aencoder", "av_aac", "--ab", str(settings.get("audio_kbps", 256)),
        "--all-subtitles", "--subtitle-burned=none", "--subtitle-default=none",
    ]


def _encode(root: Path, settings: dict, disc: dict, log_path: Path, title: int | None = None,
            out: Path | None = None) -> dict:
    out = out or Path(disc["output"])
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out.with_name(out.stem + ".tmp.mp4")
    tmp_out.unlink(missing_ok=True)
    started = time.monotonic()
    with log_path.open("a", encoding="utf-8", errors="replace") as log_file:
        log_file.write(f"\n===== {datetime.now(JST):%Y-%m-%d %H:%M:%S} {out.name}\n")
        log_file.flush()
        proc = subprocess.run(_encode_command(settings, disc, tmp_out, title), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=log_file,
                              creationflags=BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW)
    seconds = int(time.monotonic() - started)
    size = tmp_out.stat().st_size if tmp_out.exists() else 0
    if proc.returncode != 0 or size < MIN_OUTPUT_BYTES:
        tmp_out.unlink(missing_ok=True)
        return {"status": "error", "seconds": seconds,
                "error": f"HandBrakeCLI 終了コード {proc.returncode}、出力 {size} バイト(詳細は {log_path.name})"}
    tmp_out.replace(out)
    return {"status": "done", "seconds": seconds, "size": size}


def _encode_split(root: Path, settings: dict, disc: dict, log_path: Path, deadline: datetime) -> dict:
    """Every title of split_min_minutes or longer -> <name>_tNN.mp4 (existing ones are kept)."""
    titles = _titles(settings, disc["video_ts"])
    if not titles:
        return {"status": "error", "seconds": 0, "error": "HandBrakeCLI でタイトルを読めませんでした"}
    min_seconds = int(float(settings.get("split_min_minutes", 5)) * 60)
    out = Path(disc["output"])
    total = {"status": "done", "seconds": 0, "size": 0}
    for t in (t for t in titles if t["seconds"] >= min_seconds):
        target = out.with_name(f"{out.stem}_t{t['index']:02d}.mp4")
        if target.exists():
            continue
        if datetime.now(JST) >= deadline:
            return {**total, "status": "partial"}
        result = _encode(root, settings, disc, log_path, title=t["index"], out=target)
        if result["status"] != "done":
            return {**result, "error": f"t{t['index']:02d}: {result['error']}"}
        total["seconds"] += result["seconds"]
        total["size"] += result["size"]
    return total


def _deadline(start: datetime, cutoff: str) -> datetime:
    hour, minute = (int(x) for x in cutoff.split(":", 1))
    target = start.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target if target > start else target + timedelta(days=1)


def _fmt_seconds(seconds: int) -> str:
    return f"{seconds // 3600}時間{seconds % 3600 // 60:02d}分"


def _mail(subject: str, html_body: str) -> None:
    from modules.mail_gmail import send_html_mail

    now = datetime.now(JST)
    (sh, sm), (eh, em) = MAIL_BLACKOUT
    start, end = now.replace(hour=sh, minute=sm, second=0), now.replace(hour=eh, minute=em, second=0)
    if start <= now < end:
        time.sleep((end - now).total_seconds())
    send_html_mail(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"], os.environ["MAIL_TO"],
                   subject, html_body)


def _summary_mail(done: list[dict], failed: list[dict], remaining: int, skipped_failed: list[str],
                  problems: list[str]) -> None:
    esc = html.escape
    parts = [f"<p>完了 {len(done)} / 失敗 {len(failed)} / 残り {remaining}</p>"]
    if problems:
        parts.append("<p><b>処理できなかったもの</b></p><ul>" + "".join(f"<li>{esc(p)}</li>" for p in problems) + "</ul>")
    if done:
        parts.append("<p><b>変換した DVD</b></p><ul>" + "".join(
            f"<li>{esc(d['key'])}({d['size'] / 1024 ** 3:.2f} GB / {_fmt_seconds(d['seconds'])})</li>" for d in done) + "</ul>")
    if failed:
        parts.append("<p><b>失敗した DVD</b>(2回失敗すると以後は飛ばします)</p><ul>" + "".join(
            f"<li>{esc(d['key'])}: {esc(d['error'])}</li>" for d in failed) + "</ul>")
    if skipped_failed:
        parts.append("<p><b>2回失敗したので飛ばしている DVD</b></p><ul>" + "".join(
            f"<li>{esc(k)}</li>" for k in skipped_failed) + "</ul>")
    status = "要確認" if problems or failed else ("全部完了" if remaining == 0 else "進行中")
    subject = f"DVD→MP4 変換 {status}: 完了{len(done)} 失敗{len(failed)} 残り{remaining}"
    _mail(subject, "".join(parts))


def job_main(root: Path) -> None:
    """The background conversion job started by run()."""
    from dotenv import load_dotenv

    load_dotenv(root / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not _acquire_lock(root):
        logging.info("[dvd_mp4_job] another job is running")
        return
    try:
        _job(root)
    finally:
        _release_lock(root)


def _job(root: Path) -> None:
    settings = _settings(root)
    start = datetime.now(JST)
    deadline = _deadline(start, str(settings.get("no_new_after") or "06:00"))
    log_path = root / LOG_DIR / f"dvd_mp4_convert_{start:%Y%m%d}.log"
    log_path.parent.mkdir(exist_ok=True)
    found = collect(settings)
    problems = list(found["problems"])
    if not Path(_handbrake(settings)).exists():
        problems.append(f"HandBrakeCLI が見つかりません: {_handbrake(settings)}")
        found["discs"] = []

    state = _load_state(root)
    failures: dict = state.setdefault("failures", {})
    split_done: list = state.setdefault("split_done", [])
    todo = [d for d in found["discs"] if not _is_done(d, state)]
    skipped_failed = [_disc_key(d) for d in todo if failures.get(_disc_key(d), {}).get("count", 0) >= MAX_FAILURES]
    todo = [d for d in todo if _disc_key(d) not in skipped_failed]
    state.update(started_at=start.isoformat(), pid=os.getpid(), status="running", current=None)
    _save_state(root, state)

    done: list[dict] = []
    failed: list[dict] = []
    for disc in todo:
        if datetime.now(JST) >= deadline:
            logging.info("[dvd_mp4_job] past %s; stopping for tonight", deadline.strftime("%H:%M"))
            break
        key = _disc_key(disc)
        state["current"] = key
        _save_state(root, state)
        logging.info("[dvd_mp4_job] converting %s", key)
        try:
            if disc["split"]:
                result = _encode_split(root, settings, disc, log_path, deadline)
            else:
                result = _encode(root, settings, disc, log_path)
        except Exception as exc:  # keep going with the next DVD
            result = {"status": "error", "seconds": 0, "error": f"予期しないエラー: {exc}"}
        logging.info("[dvd_mp4_job] %s: %s", key, result)
        if result["status"] == "partial":
            if result["size"]:
                done.append({"key": f"{key}(一部。続きは次の晩)", **result})
            break
        if result["status"] == "done":
            failures.pop(key, None)
            if disc["split"] and key not in split_done:
                split_done.append(key)
            done.append({"key": key, **result})
        else:
            entry = failures.setdefault(key, {"count": 0})
            entry.update(count=entry["count"] + 1, last_error=result["error"], at=datetime.now(JST).isoformat())
            failed.append({"key": key, **result})
        _save_state(root, state)

    remaining = sum(1 for d in found["discs"] if not _is_done(d, state))
    state.update(status="finished", current=None, finished_at=datetime.now(JST).isoformat(),
                 last_night={"done": [d["key"] for d in done], "failed": [d["key"] for d in failed],
                             "remaining": remaining})
    _save_state(root, state)
    if done or failed or problems:
        try:
            _summary_mail(done, failed, remaining, skipped_failed, problems)
        except Exception:
            logging.exception("[dvd_mp4_job] mail failed")


def run(root: Path) -> None:
    """23:30 kick: starts the conversion as a separate background process."""
    lock_pid = _lock_pid(root)
    if lock_pid is not None and _pid_alive(lock_pid):
        logging.warning("[dvd_mp4_convert] previous job (pid %s) is still running; not starting another", lock_pid)
        return
    now = datetime.now(JST)
    log_path = root / LOG_DIR / f"dvd_mp4_job_{now:%Y%m%d}.log"
    log_path.parent.mkdir(exist_ok=True)
    command = [sys.executable, "-m", "modules.dvd_mp4_convert", "--job"]
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
    with log_path.open("a", encoding="utf-8") as log_file:
        try:
            proc = subprocess.Popen(command, cwd=str(root), stdin=subprocess.DEVNULL, stdout=log_file,
                                    stderr=subprocess.STDOUT, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB,
                                    close_fds=True)
        except OSError:
            proc = subprocess.Popen(command, cwd=str(root), stdin=subprocess.DEVNULL, stdout=log_file,
                                    stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
    logging.info("[dvd_mp4_convert] started conversion job pid=%s", proc.pid)


def scan_main(root: Path) -> None:
    """Prints every DVD's titles of 1 minute or longer (no conversion)."""
    settings = _settings(root)
    found = collect(settings)
    for problem in found["problems"]:
        print("!!", problem)
    for disc in found["discs"]:
        titles = _titles(settings, disc["video_ts"])
        if titles is None:
            print(f"{_disc_key(disc)}\n   スキャン失敗")
            continue
        rows = [t for t in titles if t["seconds"] >= 60]
        longest = max((t["seconds"] for t in rows), default=0)
        print(_disc_key(disc) + ("  [split]" if disc["split"] else ""))
        for t in rows:
            secs = t["seconds"]
            mark = "*" if secs == longest else " "
            print(f"  {mark}t{t['index']:02d} {secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}"
                  f"  {t['chapters']}ch aud{t['audio']} sub{t['subtitles']}")


if __name__ == "__main__":
    project_root = Path(__file__).resolve().parents[1]
    if "--job" in sys.argv:
        job_main(project_root)
    elif "--scan" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8")
        scan_main(project_root)
    else:
        logging.basicConfig(level=logging.INFO)
        run(project_root)
