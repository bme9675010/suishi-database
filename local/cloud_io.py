"""在可終止的子程序內存取同步資料夾。"""
from __future__ import annotations

import fnmatch
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

SCAN_TIMEOUT = 60
COPY_TIMEOUT = 120
WRITE_TIMEOUT = 30
CLEANUP_TIMEOUT = 5
STOP_TIMEOUT = 3
MAX_AUDIO_BYTES = 1024 ** 3
COPY_CHUNK = 1024 ** 2

log = logging.getLogger("transcribe")


class CloudIOError(Exception):
    """同步資料夾的工作失敗，留待下次排程。"""


class CloudTimeout(CloudIOError):
    """已用完同步資料夾的工作時間。"""


class LibraryMissing(CloudIOError):
    """資料庫位置不存在或不是資料夾。"""


def _command(operation: str, result: Path, args: tuple[object, ...]) -> list[str]:
    return [sys.executable, str(Path(__file__).absolute()), str(result), operation, *map(str, args)]


def wait_for_worker(worker: subprocess.Popen, label: str, timeout: float) -> int:
    try:
        return worker.wait(timeout=timeout)
    except BaseException as exc:
        # Popen 的 context manager 可能無限期等待，明確限制中止等待時間。
        try:
            worker.kill()
            worker.wait(timeout=STOP_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            log.warning("%s的子程序未能及時確認結束（PID %d）", label, worker.pid)
        if isinstance(exc, subprocess.TimeoutExpired):
            raise CloudTimeout(f"{label}超過 {timeout:g} 秒，下次排程再試。") from None
        raise


def _stderr_summary(stderr: Path) -> str:
    # 只保留本專案的堆疊檔名、行號及例外類型，排除路徑、原始碼及例外訊息中的資料。
    with stderr.open("rb") as reader:
        size = reader.seek(0, os.SEEK_END)
        reader.seek(max(0, size - 4096))
        lines = reader.read(4096).decode("utf-8", errors="replace").splitlines()
    summary = []
    for line in lines:
        frame = re.fullmatch(
            r'  File "(?:[^"]*[/\\])?(cloud_io\.py|transcribe\.py|research_media\.py|<string>)",'
            r' line (\d+)(?:, in .*)?', line,
        )
        if frame:
            summary.append(f"{frame[1]}:{frame[2]}")
        error = re.match(r"^([A-Za-z][A-Za-z0-9]{0,48}(?:Error|Exception))(?::|$)", line)
        if error:
            summary.append(error[1])
    return "\n".join(summary[-5:])


def run(operation: str, label: str, timeout: float, *args: object) -> Any:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("時間上限必須是正數")
    with tempfile.TemporaryDirectory(prefix="suishi-io-", ignore_cleanup_errors=True) as tmp:
        result = Path(tmp) / "result.json"
        stderr = Path(tmp) / "stderr.log"
        try:
            with stderr.open("wb") as error_log:
                worker = subprocess.Popen(
                    _command(operation, result, args),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=error_log,
                )
        except OSError as exc:
            raise CloudIOError(f"{label}無法啟動：{exc}") from exc
        returncode = wait_for_worker(worker, label, timeout)
        if returncode:
            try:
                summary = _stderr_summary(stderr)
            except OSError:
                summary = ""
            detail = f"\n{summary}" if summary else ""
            raise CloudIOError(f"{label}的子程序異常結束（代碼 {returncode}）。{detail}")
        try:
            response = json.loads(result.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CloudIOError(f"{label}沒有傳回可讀的結果。") from exc
    if "error" in response:
        error_type = LibraryMissing if response.get("missing") else CloudIOError
        raise error_type(f"{label}失敗：{response['error']}")
    return response["value"]


def stage_audio(source: Path, local: Path, *, timeout: float = COPY_TIMEOUT,
                max_bytes: int = MAX_AUDIO_BYTES) -> None:
    if max_bytes <= 0:
        raise ValueError("錄音大小上限必須是正數")
    run("copy_audio", f"讀取錄音 {source.name} ", timeout, source, local, max_bytes)


def publish(source: Path, target: Path, *, timeout: float = WRITE_TIMEOUT) -> bool:
    """將完整的本機檔案發布至同步資料夾，已有同名檔時回傳 False。"""
    stage = target.with_name(f".suishi-{uuid.uuid4().hex}.part")
    with tempfile.TemporaryDirectory(prefix="suishi-publish-", ignore_cleanup_errors=True) as tmp:
        receipt = Path(tmp) / "stage-owned"
        try:
            return run("publish", f"寫入 {target.name} ", timeout, source, target, stage, receipt)
        except (CloudIOError, KeyboardInterrupt):
            # 子程序確認獨佔建立後才留下本機憑據，避免清理不屬於這一輪的檔案。
            try:
                if receipt.is_file():
                    run("cleanup", "清理同步暫存檔 ", CLEANUP_TIMEOUT, stage)
            except (OSError, CloudIOError) as exc:
                log.warning("同步暫存檔可能尚未清掉（%s）：%s", stage, exc)
            raise


def _copy_audio(source: str, local: str, max_bytes: str) -> None:
    limit = int(max_bytes)
    with open(source, "rb") as reader:
        before = os.fstat(reader.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise OSError("錄音路徑不是一般檔案")
        if before.st_size > limit:
            raise OSError(f"錄音超過本機暫存上限 {limit:,} 位元組")
        copied = 0
        with open(local, "xb") as writer:
            while chunk := reader.read(min(COPY_CHUNK, before.st_size - copied + 1)):
                copied += len(chunk)
                if copied > before.st_size:
                    raise OSError("錄音在複製時變大")
                writer.write(chunk)
        after = os.fstat(reader.fileno())
    if (Path(local).stat().st_size != before.st_size
            or after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns):
        raise OSError("錄音複製前後不一致")


def _publish(source: str, target: str, stage: str, receipt: str) -> bool:
    target_path = Path(target)
    try:
        target_path.lstat()
    except FileNotFoundError:
        pass
    else:
        return False
    target_path.parent.mkdir(parents=True, exist_ok=True)
    # 同資料夾暫存可與目標做原子發布。先獨佔建立，才取得清理權。
    writer = open(stage, "xb")
    renamed = False
    try:
        with writer:
            Path(receipt).touch()
            with open(source, "rb") as reader:
                shutil.copyfileobj(reader, writer, COPY_CHUNK)
        if Path(stage).stat().st_size != Path(source).stat().st_size:
            raise OSError("待發布的檔案大小與本機副本不一致")
        try:
            if os.name == "nt":
                os.rename(stage, target)  # Windows 在目標已存在時失敗。
                renamed = True
            else:
                os.link(stage, target)    # POSIX 的 rename 可能覆寫目標。
        except FileExistsError:
            return False
        return True
    finally:
        if not renamed:
            Path(stage).unlink(missing_ok=True)


def _scan(root: str, include_media: str) -> list[list[list[str]]]:
    # 延後引入，複製與發布子程序只載入標準函式庫。
    from transcribe import _find_jobs, research_media

    path = Path(root)
    try:
        is_dir = stat.S_ISDIR(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        is_dir = False
    if not is_dir:
        raise LibraryMissing("找不到資料庫資料夾，請確認 Google 雲端硬碟已開啟並登入")
    jobs = [[str(job.audio), str(job.transcript), job.course] for job in _find_jobs(path)]
    media = [[job.item_id, job.url, str(job.out_dir)]
             for job in research_media.find_media_jobs(path)] if include_media == "True" else []
    return [jobs, media]


def _inspect(audio: str, target: str) -> bool | None:
    try:
        mode = Path(audio).stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(mode):
        return None
    try:
        Path(target).lstat()
    except FileNotFoundError:
        return True
    return False


def _list_frames(directory: str) -> list[str]:
    Path(directory).mkdir(parents=True, exist_ok=True)
    return sorted(fnmatch.filter(os.listdir(directory), "畫面_*.jpg"))


def _worker(result: str, operation: str, *args: str) -> None:
    try:
        operations = {
            "scan": _scan,
            "inspect": _inspect,
            "list_frames": _list_frames,
            "copy_audio": _copy_audio,
            "publish": _publish,
            "cleanup": lambda path: Path(path).unlink(missing_ok=True),
        }
        response = {"value": operations[operation](*args)}
    except Exception as exc:
        response = {"error": str(exc), "missing": isinstance(exc, LibraryMissing)}
    Path(result).write_text(json.dumps(response), encoding="utf-8")


if __name__ == "__main__":
    _worker(*sys.argv[1:])
