"""
隨時資料庫 · 本機錄音轉逐字稿

掃描 Google 雲端硬碟同步資料夾(Drive for desktop)裡每門課的「錄音」資料夾,把還沒有逐字稿的
錄音用 faster-whisper 在本機轉成文字,寫到同一個月份底下的「逐字稿」資料夾。檔案寫進同步資料夾後,
Drive for desktop 會自己上傳;後端下次「同步 Drive」時會把它登進索引表,類型是「逐字稿」。

    課程/2026/07/錄音/錄音_20260723_1331_A課.m4a
    課程/2026/07/逐字稿/錄音_20260723_1331_A課.txt   ← 這支程式產生

設計重點:
- 冪等:逐字稿已經存在就跳過,所以中斷、重跑、排程重複觸發都安全。
- 同步資料夾的存取交給有期限的子程序。模型只讀已核對大小的本機音檔副本。
- 逐字稿先暫存，完成後才以正式檔名發布，不覆寫已有的檔案。
- 優先用 GPU(CUDA float16);GPU 環境有問題時自動退回 CPU,並在紀錄裡寫清楚原因。
- 同一個檔案連續失敗 MAX_FAILS 次就先放棄,不會每晚卡在同一個壞檔上(用 --retry-failed 重試)。

用法:
    python transcribe.py              # 處理所有還沒轉的錄音
    python transcribe.py --dry-run    # 只列出待處理清單
    python transcribe.py --limit 1    # 只處理一個(測試用)
    python transcribe.py --file 路徑   # 指定單一檔案
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cloud_io  # noqa: E402
import research_media  # noqa: E402  同資料夾的模組;工作排程器從別的目錄執行時也要找得到
# 模型、venv、紀錄檔放這裡。刻意不用 %LOCALAPPDATA%:Claude 桌面版這類封裝 App 寫進 AppData 的檔案
# 會被 Windows 重導到 App 自己的沙箱資料夾,工作排程器執行時就找不到了。
DATA_DIR = Path(os.environ.get("SUISHI_TRANSCRIBE_HOME") or (Path.home() / ".suishi-transcribe"))

AUDIO_FOLDER = "錄音"
TRANSCRIPT_FOLDER = "逐字稿"
INBOX_FOLDER = "_收件夾"
AUDIO_EXTS = {".m4a", ".mp3", ".wav", ".aac", ".caf", ".ogg", ".webm", ".flac", ".mp4"}
MAX_FAILS = 3

DEFAULT_CONFIG: dict[str, Any] = {
    "library_root": r"G:\我的雲端硬碟\隨時資料庫",
    "drive_scan_timeout_seconds": cloud_io.SCAN_TIMEOUT,
    "drive_read_timeout_seconds": cloud_io.COPY_TIMEOUT,
    "drive_write_timeout_seconds": cloud_io.WRITE_TIMEOUT,
    "audio_max_bytes": cloud_io.MAX_AUDIO_BYTES,
    "model": "large-v3-turbo",
    # 鎖定模型版本:不鎖的話,上游模型庫一更新,這台電腦跑的模型就會在沒人察覺的情況下換掉
    # (準確度可能變、也是供應鏈風險)。換模型時這裡要一起改成新模型的 commit,或留空字串用最新版。
    "model_revision": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
    "device": "cuda",
    "compute_type": "float16",
    "cpu_fallback_model": "small",
    "cpu_fallback_model_revision": "536b0662742c02347bc0e980a01041f333bce120",
    "cpu_fallback_compute_type": "int8",
    "language": "zh",
    "beam_size": 5,
    "vad_filter": True,
    # Whisper 的中文輸出常常是簡體;給一段繁體中文的開頭提示,能明顯提高輸出繁體的比例。
    # 之後再用 OpenCC 轉一次台灣用字當保險(有安裝才轉)。
    "initial_prompt": "以下是一堂課的繁體中文上課錄音逐字稿。",
    # 熱詞:每門課可以各自設定專有名詞,提高辨識準確度。"_default" 套用到所有課程。
    "hotwords": {"_default": ""},
    "model_dir": str(DATA_DIR / "models"),
    # 待研究的影片連結(research_media.py):超過這個長度就不下載,避免一支直播錄影佔掉整晚
    "media_max_hours": 3,
    "ffmpeg_path": "ffmpeg",
}

log = logging.getLogger("transcribe")


# ---------------------------------------------------------------------------
# 設定與狀態
# ---------------------------------------------------------------------------

def load_config(path: Path) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if path.is_file():
        with path.open(encoding="utf-8") as f:
            user = json.load(f)
        config.update({k: v for k, v in user.items() if not k.startswith("//")})
    return config


class FailureState:
    """記錄每個檔案失敗了幾次,存在本機(不放同步資料夾,免得被 Drive 上傳、被對帳登進索引)。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, dict[str, Any]] = {}
        if path.is_file():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log.warning("失敗紀錄 %s 讀不出來,當作空的重新開始", path)

    def fails(self, key: str) -> int:
        return int(self.data.get(key, {}).get("fails", 0))

    def last_error(self, key: str) -> str:
        return str(self.data.get(key, {}).get("last_error", ""))

    def record_failure(self, key: str, error: str) -> None:
        entry = self.data.setdefault(key, {"fails": 0})
        entry["fails"] = entry.get("fails", 0) + 1
        entry["last_error"] = error[:500]
        entry["at"] = dt.datetime.now().isoformat(timespec="seconds")
        self.save()

    def clear(self, key: str) -> None:
        if self.data.pop(key, None) is not None:
            self.save()

    def frame_progress(self, key: str) -> dict[str, Any] | None:
        return self.data.get(key, {}).get("frames")

    def save_frame_progress(self, key: str, phase: str, start: int, excluded: set[str],
                            error: str | None = None) -> None:
        entry = self.data.setdefault(key, {})
        entry["frames"] = {"phase": phase, "start": start, "excluded": sorted(excluded)}
        if error is None:
            self.save()
        else:
            self.record_failure(key, error)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 中斷寫入時，上一份狀態仍可供下次排程讀取。
        pending = self.path.with_name(self.path.name + ".tmp")
        pending.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(self.path)


class RunLock:
    """避免排程重疊時兩個轉錄同時跑(GPU 記憶體只夠一個 large 模型)。超過 6 小時的鎖視為殘留。"""

    STALE_SECONDS = 6 * 3600

    def __init__(self, path: Path) -> None:
        self.path = path
        self.acquired = False

    def __enter__(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > self.STALE_SECONDS:
            log.warning("發現超過 6 小時的殘留鎖定檔,視為上次異常結束,移除後繼續")
            self.path.unlink(missing_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise SystemExit("另一個轉錄程序正在執行中(" + str(self.path) + "),這次先跳過。")
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        self.acquired = True
        return self

    def __exit__(self, *exc: object) -> None:
        if self.acquired:
            self.path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 找出待轉錄的錄音
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Job:
    audio: Path
    transcript: Path
    course: str


def transcript_path_for(audio: Path) -> Path:
    """課程/YYYY/MM/錄音/x.m4a → 課程/YYYY/MM/逐字稿/x.txt"""
    return audio.parent.parent / TRANSCRIPT_FOLDER / (audio.stem + ".txt")


def course_name_for(audio: Path) -> str:
    """課程/YYYY/MM/錄音/x.m4a → 課程。結構不符(例如手動亂放)時回傳空字串。"""
    parts = audio.parts
    if len(parts) >= 5 and parts[-2] == AUDIO_FOLDER and parts[-3].isdigit() and parts[-4].isdigit():
        return parts[-5]
    return ""


def _scan_jobs(root: Path, timeout: float, *, include_media: bool = False
               ) -> tuple[list[Job], list[research_media.MediaJob]]:
    recordings, media = cloud_io.run("scan", f"掃描資料庫 {root} ", timeout, root, include_media)
    return ([Job(Path(audio), Path(transcript), course) for audio, transcript, course in recordings],
            [research_media.MediaJob(item_id, url, Path(out_dir)) for item_id, url, out_dir in media])


def find_jobs(root: Path) -> list[Job]:
    try:
        return _scan_jobs(root.absolute(), cloud_io.SCAN_TIMEOUT)[0]
    except cloud_io.LibraryMissing:
        return []


def _find_jobs(root: Path) -> list[Job]:
    """由掃描子程序呼叫。"""
    def raise_scan_error(error: OSError) -> None:
        raise error

    jobs: list[Job] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=raise_scan_error):
        # 收件夾裡是還沒歸檔的原始檔,不處理;歸檔後自然會出現在課程的錄音資料夾裡
        # 底線開頭是系統資料夾(_收件夾、_待研究…),不是課程
        dirnames[:] = [d for d in dirnames if d != INBOX_FOLDER and not d.startswith((".", "_"))]
        if Path(dirpath).name != AUDIO_FOLDER:
            continue
        for name in sorted(filenames):
            audio = Path(dirpath) / name
            if audio.suffix.lower() not in AUDIO_EXTS:
                continue
            transcript = transcript_path_for(audio)
            if transcript.exists():
                continue
            jobs.append(Job(audio, transcript, course_name_for(audio)))
    return jobs


# ---------------------------------------------------------------------------
# Whisper
# ---------------------------------------------------------------------------

def register_cuda_dlls() -> None:
    """
    pip 裝的 nvidia-cublas-cu12 / nvidia-cudnn-cu12 把 DLL 放在 site-packages/nvidia/*/bin,
    Windows 預設找不到。不註冊的話 ctranslate2 會在第一次辨識時才報 cublas64_12.dll 找不到。
    """
    if os.name != "nt":
        return
    try:
        import nvidia  # type: ignore[import-not-found]
    except ImportError:
        return
    for base in getattr(nvidia, "__path__", []):
        for sub in ("cublas", "cudnn", "cuda_runtime", "cuda_nvrtc"):
            bin_dir = Path(base) / sub / "bin"
            if bin_dir.is_dir():
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


def is_gpu_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(k in text for k in ("cuda", "cublas", "cudnn", "gpu", "out of memory", "device"))


ModelFactory = Callable[[str, str, str, str, str], Any]


def default_model_factory(model: str, device: str, compute_type: str, model_dir: str, revision: str) -> Any:
    # Windows 沒開開發人員模式就不能建 symlink,huggingface_hub 會改用複製檔案並每次印一大段警告;
    # 功能不受影響,只是多佔一點空間,所以關掉警告免得淹沒紀錄檔。
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    from faster_whisper import WhisperModel  # 延後載入:測試環境不需要安裝 faster-whisper

    Path(model_dir).mkdir(parents=True, exist_ok=True)
    return WhisperModel(model, device=device, compute_type=compute_type, download_root=model_dir,
                        revision=revision or None)


@dataclass
class Transcriber:
    config: dict[str, Any]
    factory: ModelFactory = default_model_factory
    model: Any = None
    profile: str = ""
    fell_back: bool = False
    fallback_reason: str = ""

    def _load(self, cpu: bool) -> None:
        c = self.config
        if cpu:
            name, device, ctype = c["cpu_fallback_model"], "cpu", c["cpu_fallback_compute_type"]
            revision = c.get("cpu_fallback_model_revision", "")
        else:
            name, device, ctype = c["model"], c["device"], c["compute_type"]
            revision = c.get("model_revision", "")
        log.info("載入模型 %s@%s(%s / %s)…", name, (revision or "最新版")[:8], device, ctype)
        self.model = self.factory(name, device, ctype, c["model_dir"], revision)
        self.profile = f"{name}@{(revision or 'latest')[:8]} / {device} / {ctype}"

    def _fallback(self, exc: BaseException) -> None:
        self.fell_back = True
        self.fallback_reason = str(exc)[:300]
        log.warning("GPU 無法使用,改用 CPU 繼續:%s", self.fallback_reason)
        self._load(cpu=True)

    def ensure_loaded(self) -> None:
        if self.model is not None:
            return
        if self.config["device"] == "cpu":
            self._load(cpu=True)
            return
        try:
            self._load(cpu=False)
        except Exception as exc:  # noqa: BLE001 - 任何 GPU 載入問題都退回 CPU
            self._fallback(exc)

    def transcribe(self, audio: Path, course: str, *, media: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """media=True 是待研究的網路影片:自動偵測語言(很多是英文),也不套「上課錄音」的提示詞和熱詞。"""
        self.ensure_loaded()
        try:
            return self._run(audio, course, media)
        except Exception as exc:  # noqa: BLE001
            # CUDA 函式庫缺檔常常要到第一次真的辨識才會爆,所以載入成功不代表 GPU 可用
            if self.fell_back or not is_gpu_error(exc):
                raise
            self._fallback(exc)
            return self._run(audio, course, media)

    def _run(self, audio: Path, course: str, media: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        c = self.config
        hotwords = "" if media else " ".join(
            h for h in (c["hotwords"].get("_default", ""), c["hotwords"].get(course, "")) if h
        ).strip()
        segments_iter, info = self.model.transcribe(
            str(audio),
            language=None if media else (c["language"] or None),
            beam_size=c["beam_size"],
            vad_filter=c["vad_filter"],
            initial_prompt=None if media else (c["initial_prompt"] or None),
            hotwords=hotwords or None,
        )
        # faster-whisper 回傳 generator,走訪時才真正開始辨識
        segments = [
            {"start": float(s.start), "end": float(s.end), "text": s.text.strip()}
            for s in segments_iter
            if s.text.strip()
        ]
        meta = {"duration": float(getattr(info, "duration", 0.0) or 0.0), "hotwords": hotwords}
        return segments, meta


# ---------------------------------------------------------------------------
# 輸出
# ---------------------------------------------------------------------------

def to_traditional(text: str) -> str:
    """有裝 OpenCC 就轉成台灣繁體用字(s2twp);沒裝就原樣回傳。"""
    try:
        from opencc import OpenCC  # type: ignore[import-not-found]
    except ImportError:
        return text
    return OpenCC("s2twp").convert(text)


def fmt_ts(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def render_transcript(job: Job, segments: list[dict[str, Any]], meta: dict[str, Any],
                      profile: str, elapsed: float) -> str:
    lines = [
        f"# 逐字稿:{job.audio.name}",
        "",
        f"- 課程:{job.course or '(無法判斷)'}",
        f"- 錄音長度:{fmt_ts(meta['duration'])}",
        f"- 轉錄模型:{profile}",
        f"- 轉錄時間:{dt.datetime.now().strftime('%Y-%m-%d %H:%M')}(耗時 {fmt_ts(elapsed)})",
    ]
    if meta.get("hotwords"):
        lines.append(f"- 熱詞:{meta['hotwords']}")
    lines += ["- 說明:本機 Whisper 自動轉錄,專有名詞與數字可能有誤,重要內容請對照原始錄音。", ""]
    if segments:
        lines += [f"[{fmt_ts(s['start'])}] {to_traditional(s['text'])}" for s in segments]
    else:
        # 還是要寫檔:否則這個檔案每晚都會被重新轉一次
        lines.append("(沒有辨識出任何語音內容)")
    return "\n".join(lines) + "\n"


def write_atomically(target: Path, content: str, *, timeout: float = cloud_io.WRITE_TIMEOUT) -> bool:
    """用本機暫存檔準備完整內容，再由子程序發布。"""
    with tempfile.TemporaryDirectory(prefix="suishi-text-", ignore_cleanup_errors=True) as tmp:
        source = Path(tmp) / "transcript.txt"
        source.write_text(content, encoding="utf-8", newline="\n")
        return cloud_io.publish(source, target.absolute(), timeout=timeout)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

@dataclass
class RunResult:
    done: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    drive_timed_out: bool = False


def process(jobs: Iterable[Job], transcriber: Transcriber, state: FailureState,
            retry_failed: bool = False) -> RunResult:
    result = RunResult()
    config = transcriber.config
    for job in jobs:
        key = str(job.audio)
        if not retry_failed and state.fails(key) >= MAX_FAILS:
            log.info("略過(已連續失敗 %d 次,用 --retry-failed 重試):%s", state.fails(key), job.audio.name)
            result.skipped.append(key)
            continue
        log.info("轉錄中:%s", job.audio)
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix="suishi-audio-", ignore_cleanup_errors=True) as tmp:
                local_audio = Path(tmp) / job.audio.name
                cloud_io.stage_audio(job.audio.absolute(), local_audio,
                                     timeout=float(config["drive_read_timeout_seconds"]),
                                     max_bytes=int(config["audio_max_bytes"]))
                segments, meta = transcriber.transcribe(local_audio, job.course)
            elapsed = time.monotonic() - started
            published = write_atomically(
                job.transcript, render_transcript(job, segments, meta, transcriber.profile, elapsed),
                timeout=float(config["drive_write_timeout_seconds"]),
            )
        except cloud_io.CloudIOError as exc:
            log.warning("%s。這次先略過 %s，下次排程會再檢查。", exc, job.audio.name)
            result.skipped.append(key)
            if isinstance(exc, cloud_io.CloudTimeout):
                result.drive_timed_out = True
                break
            continue
        except Exception as exc:  # noqa: BLE001 - 單一檔案失敗不影響其他檔案
            log.exception("轉錄失敗:%s", job.audio.name)
            state.record_failure(key, f"{type(exc).__name__}: {exc}")
            result.failed.append(key)
            continue
        state.clear(key)
        if not published:
            log.info("逐字稿已存在，保留原檔：%s", job.transcript)
            result.skipped.append(key)
            continue
        speed = meta["duration"] / elapsed if elapsed > 0 else 0
        log.info("完成:%s(錄音 %s,耗時 %s,%.1f 倍速)",
                 job.transcript.name, fmt_ts(meta["duration"]), fmt_ts(elapsed), speed)
        result.done.append(key)
    return result


def setup_logging() -> Path:
    log_dir = DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"transcribe-{dt.date.today():%Y%m}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    for handler in (logging.FileHandler(log_file, encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        handler.setFormatter(fmt)
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    return log_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="隨時資料庫:本機錄音轉逐字稿")
    parser.add_argument("--config", type=Path, default=HERE / "config.json")
    parser.add_argument("--dry-run", action="store_true", help="只列出待處理的錄音")
    parser.add_argument("--limit", type=int, default=0, help="最多處理幾個檔案(0 = 全部)")
    parser.add_argument("--file", type=Path, help="只處理這一個錄音檔")
    parser.add_argument("--retry-failed", action="store_true", help="連已放棄的檔案也重試")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # 工作排程器的主控台編碼常常不是 UTF-8
    log_file = setup_logging()
    config = load_config(args.config)
    root = Path(config["library_root"]).absolute()
    scan_timeout = float(config["drive_scan_timeout_seconds"])

    media_jobs: list[research_media.MediaJob] = []
    try:
        if args.file:
            audio = Path(os.path.abspath(args.file))
            target = transcript_path_for(audio)
            pending = cloud_io.run("inspect", f"檢查錄音 {audio.name} ", scan_timeout, audio, target)
            if pending is None:
                log.error("找不到指定的錄音檔：%s", audio)
                return 1
            jobs = [Job(audio, target, course_name_for(audio))] if pending else []
        else:
            jobs, media_jobs = _scan_jobs(root, scan_timeout, include_media=True)
    except cloud_io.LibraryMissing as exc:
        log.error("%s", exc)
        return 2
    except cloud_io.CloudIOError as exc:
        log.warning("%s。這次先結束，下次排程會再檢查。", exc)
        return 0
    if args.limit:
        jobs = jobs[: args.limit]

    log.info("待轉錄 %d 個錄音、%d 支待研究影片", len(jobs), len(media_jobs))
    if args.dry_run or not (jobs or media_jobs):
        for job in jobs:
            log.info("  %s → %s", job.audio, job.transcript.name)
        for mj in media_jobs:
            log.info("  [影片] %s → 媒體/%s/", mj.url, mj.item_id)
        return 0

    if config["device"] != "cpu":
        register_cuda_dlls()
    with RunLock(DATA_DIR / "run.lock"):
        state = FailureState(DATA_DIR / "failures.json")
        transcriber = Transcriber(config)  # 模型在第一次轉錄時才載入,沒工作就不佔 GPU
        result = process(jobs, transcriber, state, args.retry_failed)
        media_done, media_failed = [], []
        if not result.drive_timed_out:
            write_timeout = float(config["drive_write_timeout_seconds"])
            media_done, media_failed = research_media.process_media(
                media_jobs, transcriber, state, max_fails=MAX_FAILS,
                write_atomically=lambda target, content: write_atomically(target, content, timeout=write_timeout),
                fmt_ts=fmt_ts, to_traditional=to_traditional,
                max_seconds=float(config["media_max_hours"]) * 3600,
                frame_extractor=research_media.make_frame_extractor(
                    config["ffmpeg_path"],
                    directory_timeout=write_timeout,
                ),
                retry_failed=args.retry_failed)

    log.info("結束:錄音完成 %d、失敗 %d、略過 %d;影片完成 %d、失敗 %d。紀錄檔:%s",
             len(result.done), len(result.failed), len(result.skipped), len(media_done), len(media_failed), log_file)
    if transcriber.fell_back:
        log.warning("這次是用 CPU 跑的(GPU 問題:%s)", transcriber.fallback_reason)
    return 1 if (result.failed or media_failed) else 0


if __name__ == "__main__":
    sys.exit(main())
