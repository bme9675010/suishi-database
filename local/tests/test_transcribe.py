"""
local/transcribe.py 的回歸測試。只用標準函式庫,用假的 Whisper 模型,CI 不需要 GPU 也不需要 faster-whisper。

執行:python -m unittest discover -s local/tests
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import transcribe as t  # noqa: E402

import logging  # noqa: E402

t.log.addHandler(logging.NullHandler())
t.log.propagate = False  # 測試會故意製造失敗,不要把預期中的錯誤訊息印滿畫面


class FakeModel:
    def __init__(self, segments=None, error=None):
        self.segments = segments if segments is not None else [(0.0, 2.5, "大家好"), (65.0, 70.0, " 今天講第三章 ")]
        self.error = error
        self.calls = []

    def transcribe(self, path, **kwargs):
        self.calls.append((path, kwargs))
        if self.error:
            raise self.error
        segs = (SimpleNamespace(start=s, end=e, text=x) for s, e, x in self.segments)
        return segs, SimpleNamespace(duration=3725.0)


def make_factory(models):
    """依序回傳 models 裡的模型(或丟出例外),並記下每次載入的參數。"""
    loads = []

    def factory(name, device, compute_type, model_dir, revision):
        loads.append((name, device, compute_type))
        factory.revisions.append(revision)
        m = models[len(loads) - 1]
        if isinstance(m, Exception):
            raise m
        return m

    factory.loads = loads
    factory.revisions = []
    return factory


def config(**overrides):
    c = dict(t.DEFAULT_CONFIG)
    c["hotwords"] = {"_default": ""}
    c.update(overrides)
    return c


class LibraryTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "隨時資料庫"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def add(self, rel: str, content: bytes = b"x") -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        return p


# ---------------- 找待處理的錄音 ----------------

class FindJobsTest(LibraryTestCase):
    def test_逐字稿放在同月份的逐字稿資料夾_檔名沿用錄音(self):
        audio = self.add("A課/2026/07/錄音/錄音_20260723_1331_A課.m4a")
        [job] = t.find_jobs(self.root)
        self.assertEqual(job.audio, audio)
        self.assertEqual(job.transcript, self.root / "A課/2026/07/逐字稿/錄音_20260723_1331_A課.txt")
        self.assertEqual(job.course, "A課")

    def test_分類資料夾底下的課程也找得到_課程名稱不是分類(self):
        self.add("學習/B課/2026/08/錄音/x.mp3")
        [job] = t.find_jobs(self.root)
        self.assertEqual(job.course, "B課")

    def test_已有逐字稿的跳過_這是重跑安全的關鍵(self):
        self.add("A課/2026/07/錄音/done.m4a")
        self.add("A課/2026/07/逐字稿/done.txt")
        self.add("A課/2026/07/錄音/todo.m4a")
        self.assertEqual([j.audio.name for j in t.find_jobs(self.root)], ["todo.m4a"])

    def test_收件夾和錄音以外的資料夾都不碰(self):
        self.add("_收件夾/錄音/raw.m4a")              # 還沒歸檔
        self.add("A課/2026/07/Podcast/ep.mp3")       # Podcast 不是上課錄音
        self.add("A課/2026/07/照片/a.m4a")            # 放錯地方的也不處理
        self.assertEqual(t.find_jobs(self.root), [])

    def test_非音檔不處理(self):
        self.add("A課/2026/07/錄音/說明.txt")
        self.add("A課/2026/07/錄音/desktop.ini")
        self.assertEqual(t.find_jobs(self.root), [])

    def test_結構不符時課程名稱留空而不是亂猜(self):
        self.assertEqual(t.course_name_for(Path("隨便/錄音/x.m4a")), "")


# ---------------- 轉錄與 GPU 退回 ----------------

class TranscriberTest(unittest.TestCase):
    def test_優先用GPU設定載入(self):
        f = make_factory([FakeModel()])
        tr = t.Transcriber(config(), factory=f)
        tr.transcribe(Path("a.m4a"), "A課")
        self.assertEqual(f.loads, [("large-v3-turbo", "cuda", "float16")])
        self.assertFalse(tr.fell_back)

    def test_載入時帶上鎖定的模型版本_GPU與CPU各用自己的(self):
        f = make_factory([RuntimeError("CUDA driver version is insufficient"), FakeModel()])
        t.Transcriber(config(), factory=f).transcribe(Path("a.m4a"), "A課")
        self.assertEqual(f.revisions, [t.DEFAULT_CONFIG["model_revision"],
                                       t.DEFAULT_CONFIG["cpu_fallback_model_revision"]])
        self.assertTrue(all(f.revisions), "預設一定要鎖版本,不能是空的")

    def test_GPU載入失敗退回CPU(self):
        f = make_factory([RuntimeError("CUDA driver version is insufficient"), FakeModel()])
        tr = t.Transcriber(config(), factory=f)
        segments, _ = tr.transcribe(Path("a.m4a"), "A課")
        self.assertEqual(f.loads[1], ("small", "cpu", "int8"))
        self.assertTrue(tr.fell_back)
        self.assertEqual(len(segments), 2)

    def test_載入成功但第一次辨識才缺DLL_也要退回CPU並重跑同一個檔案(self):
        # 實際踩過:ctranslate2 載入模型不會碰 cuBLAS,第一次辨識才報 cublas64_12.dll 找不到
        broken = FakeModel(error=RuntimeError("Library cublas64_12.dll is not found or cannot be loaded"))
        good = FakeModel()
        f = make_factory([broken, good])
        tr = t.Transcriber(config(), factory=f)
        tr.transcribe(Path("a.m4a"), "A課")
        self.assertTrue(tr.fell_back)
        self.assertEqual(len(good.calls), 1)

    def test_跟GPU無關的錯誤不退回_直接丟出(self):
        f = make_factory([FakeModel(error=ValueError("Invalid data found when processing input"))])
        tr = t.Transcriber(config(), factory=f)
        with self.assertRaises(ValueError):
            tr.transcribe(Path("a.m4a"), "A課")
        self.assertEqual(len(f.loads), 1)

    def test_熱詞合併共用與該課程專屬的(self):
        model = FakeModel()
        tr = t.Transcriber(config(hotwords={"_default": "Python", "A課": "Pandas NumPy"}),
                           factory=make_factory([model]))
        tr.transcribe(Path("a.m4a"), "A課")
        self.assertEqual(model.calls[0][1]["hotwords"], "Python Pandas NumPy")

    def test_其他課程不會吃到A課的熱詞(self):
        model = FakeModel()
        tr = t.Transcriber(config(hotwords={"_default": "", "A課": "Pandas"}), factory=make_factory([model]))
        tr.transcribe(Path("a.m4a"), "B課")
        self.assertIsNone(model.calls[0][1]["hotwords"])

    def test_帶繁體中文提示與語言設定(self):
        model = FakeModel()
        tr = t.Transcriber(config(), factory=make_factory([model]))
        tr.transcribe(Path("a.m4a"), "A課")
        kwargs = model.calls[0][1]
        self.assertEqual(kwargs["language"], "zh")
        self.assertIn("繁體", kwargs["initial_prompt"])

    def test_影片模式_自動偵測語言且不套上課提示與熱詞(self):
        model = FakeModel()
        tr = t.Transcriber(config(hotwords={"_default": "Python"}), factory=make_factory([model]))
        tr.transcribe(Path("v.mp4"), "", media=True)
        kwargs = model.calls[0][1]
        self.assertIsNone(kwargs["language"])
        self.assertIsNone(kwargs["initial_prompt"])
        self.assertIsNone(kwargs["hotwords"])

    def test_空白段落被濾掉(self):
        model = FakeModel(segments=[(0, 1, "  "), (1, 2, "有內容")])
        segments, _ = t.Transcriber(config(), factory=make_factory([model])).transcribe(Path("a"), "")
        self.assertEqual([s["text"] for s in segments], ["有內容"])


# ---------------- 主流程 ----------------

class ProcessTest(LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.state = t.FailureState(Path(self._tmp.name) / "failures.json")

    def run_jobs(self, models, retry_failed=False):
        tr = t.Transcriber(config(), factory=make_factory(models))
        return t.process(t.find_jobs(self.root), tr, self.state, retry_failed)

    def test_產生帶時間戳的逐字稿(self):
        self.add("A課/2026/07/錄音/r.m4a")
        result = self.run_jobs([FakeModel()])
        text = (self.root / "A課/2026/07/逐字稿/r.txt").read_text(encoding="utf-8")
        self.assertEqual(len(result.done), 1)
        self.assertIn("- 課程:A課", text)
        self.assertIn("- 錄音長度:01:02:05", text)
        self.assertIn("[00:00:00] 大家好", text)
        self.assertIn("[00:01:05] 今天講第三章", text)

    def test_沒辨識出語音也要寫檔_否則每晚都會重轉同一個(self):
        self.add("A課/2026/07/錄音/silent.m4a")
        self.run_jobs([FakeModel(segments=[])])
        text = (self.root / "A課/2026/07/逐字稿/silent.txt").read_text(encoding="utf-8")
        self.assertIn("沒有辨識出任何語音內容", text)
        self.assertEqual(t.find_jobs(self.root), [])

    def test_一個檔案失敗不影響其他檔案_也不會留下半成品(self):
        self.add("A課/2026/07/錄音/a_bad.m4a")
        self.add("A課/2026/07/錄音/b_good.m4a")

        class Picky(FakeModel):
            def transcribe(self, path, **kw):
                if "a_bad" in path:
                    raise ValueError("壞掉的音檔")
                return super().transcribe(path, **kw)

        result = self.run_jobs([Picky()])
        self.assertEqual(len(result.done), 1)
        self.assertEqual(len(result.failed), 1)
        self.assertFalse((self.root / "A課/2026/07/逐字稿/a_bad.txt").exists())
        self.assertTrue((self.root / "A課/2026/07/逐字稿/b_good.txt").exists())

    def test_連續失敗三次就先放棄_不會每晚卡在同一個壞檔(self):
        audio = self.add("A課/2026/07/錄音/bad.m4a")
        for _ in range(t.MAX_FAILS):
            self.run_jobs([FakeModel(error=ValueError("壞"))])
        self.assertEqual(self.state.fails(str(audio)), t.MAX_FAILS)

        model = FakeModel()
        result = self.run_jobs([model])
        self.assertEqual(result.skipped, [str(audio)])
        self.assertEqual(model.calls, [], "放棄的檔案不該再被送去轉錄")

    def test_retry_failed會重試已放棄的檔案_成功後清掉失敗紀錄(self):
        audio = self.add("A課/2026/07/錄音/bad.m4a")
        for _ in range(t.MAX_FAILS):
            self.state.record_failure(str(audio), "壞")
        result = self.run_jobs([FakeModel()], retry_failed=True)
        self.assertEqual(len(result.done), 1)
        self.assertEqual(self.state.fails(str(audio)), 0)

    def test_失敗紀錄存檔後重新讀得回來(self):
        self.state.record_failure("x", "err")
        self.assertEqual(t.FailureState(self.state.path).fails("x"), 1)


class RunLockTest(unittest.TestCase):
    def test_同時只能有一個在跑(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.lock"
            with t.RunLock(path):
                with self.assertRaises(SystemExit):
                    with t.RunLock(path):
                        pass
            self.assertFalse(path.exists(), "結束後要釋放鎖")

    def test_超過6小時的殘留鎖會被清掉(self):
        import os
        import time
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.lock"
            path.write_text("123")
            old = time.time() - t.RunLock.STALE_SECONDS - 60
            os.utime(path, (old, old))
            with t.RunLock(path):
                pass


class DriveTimeoutTest(LibraryTestCase):
    def test_子程序殺掉後仍未結束_暫存清理不掩蓋逾時(self):
        cloud = t.cloud_io
        audio = self.add("A課/2026/07/錄音/x.m4a")
        original_rmtree = shutil.rmtree

        def locked_rmtree(path, *args, **kwargs):
            if Path(path).name.startswith("suishi-"):
                handler = kwargs.get("onexc") or kwargs["onerror"]
                error = PermissionError("模擬 Windows 檔案仍被占用")
                handler(shutil.rmtree, path, error if "onexc" in kwargs else (type(error), error, None))
                return
            return original_rmtree(path, *args, **kwargs)

        with patch.object(tempfile, "tempdir", self._tmp.name), \
                patch.object(cloud.subprocess, "Popen") as popen, \
                patch.object(shutil, "rmtree", side_effect=locked_rmtree):
            worker = popen.return_value
            worker.pid = 123
            worker.wait.side_effect = subprocess.TimeoutExpired("worker", 1)
            result, _ = self.run_one(audio, FakeModel())
            self.assertTrue(result.drive_timed_out)
            self.assertEqual(result.skipped, [str(audio)])
            self.assertEqual(result.failed, [])
            worker.kill.assert_called_once()
            self.assertEqual(worker.wait.call_count, 2)
            self.assertNotIn("cwd", popen.call_args.kwargs)
            worker.reset_mock()
            with self.assertRaises(cloud.CloudTimeout):
                t.write_atomically(self.root / "逐字稿.txt", "測試內容")
            worker.kill.assert_called_once()
            self.assertEqual(worker.wait.call_count, 2)

    def test_異常子程序只回傳安全的錯誤摘要(self):
        cloud = t.cloud_io
        program = 'raise ValueError("token=example-secret\\n完整筆記內容")'
        with patch.object(cloud, "_command", return_value=[sys.executable, "-c", program]):
            with self.assertRaises(cloud.CloudIOError) as raised:
                cloud.run("inspect", "檢查 ", 10)
        message = str(raised.exception)
        self.assertIn("<string>:1", message)
        self.assertIn("ValueError", message)
        self.assertNotIn("example-secret", message)
        self.assertNotIn("完整筆記內容", message)

    def test_指定不存在的錄音回傳一(self):
        audio = self.root / "missing.m4a"
        target = t.transcript_path_for(audio)
        target.parent.mkdir(parents=True, exist_ok=True)
        cfg = self.root / "test-config.json"
        cfg.write_text(json.dumps({"library_root": str(self.root)}), encoding="utf-8")
        with patch.object(t, "setup_logging", return_value=cfg):
            self.assertEqual(t.main(["--config", str(cfg), "--file", str(audio)]), 1)
            target.write_text("已有逐字稿", encoding="utf-8")
            self.assertEqual(t.main(["--config", str(cfg), "--file", str(audio)]), 1)

    def stall_worker(self, operation, script):
        # 在真實子程序內模擬卡住；父程序仍走正式的啟動、等待、中止與清理。
        cloud = t.cloud_io
        real_command = cloud._command
        worker_popen = subprocess.Popen
        workers = []
        marker = Path(self._tmp.name) / "worker-started.json"

        def command(op, result, args):
            if op != operation:
                return real_command(op, result, args)
            program = (
                "import json, os, shutil, sys, time\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, sys.argv.pop(1))\n"
                "import cloud_io\n"
                "marker = Path(sys.argv.pop(1))\n"
                "def stall():\n"
                "    marker.write_text(json.dumps(sys.argv[3:]), encoding='utf-8')\n"
                "    time.sleep(60)\n"
                + script + "\ncloud_io._worker(*sys.argv[1:])"
            )
            return [sys.executable, "-c", program, str(t.HERE), str(marker),
                    str(result), op, *map(str, args)]

        def popen(*args, **kwargs):
            worker = worker_popen(*args, **kwargs)
            workers.append(worker)
            return worker

        self.enterContext(patch.object(cloud, "_command", side_effect=command))
        self.enterContext(patch.object(cloud.subprocess, "Popen", side_effect=popen))
        return marker, workers

    def check_stopped(self, marker, workers, started):
        self.assertLess(time.monotonic() - started, 15)
        self.assertTrue(marker.is_file(), "必須走到子程序裡模擬的卡住點")
        self.assertTrue(workers)
        self.assertTrue(all(worker.poll() is not None for worker in workers))
        return json.loads(marker.read_text(encoding="utf-8"))

    def test_列目錄卡住時排程正常結束(self):
        marker, workers = self.stall_worker("scan", "os.walk = lambda *a, **kw: stall()")
        cfg = Path(self._tmp.name) / "test-config.json"
        cfg.write_text(json.dumps({"library_root": str(self.root), "drive_scan_timeout_seconds": 1.5}),
                       encoding="utf-8")
        started = time.monotonic()
        with patch.object(t, "setup_logging", return_value=cfg), self.assertLogs(t.log, level="WARNING") as logs:
            self.assertEqual(t.main(["--config", str(cfg)]), 0)
        self.assertIn("下次排程", "\n".join(logs.output))
        self.check_stopped(marker, workers, started)

    def test_單檔檢查卡住時也有上限(self):
        audio = self.add("A課/2026/07/錄音/x.m4a")
        marker, workers = self.stall_worker("inspect", "Path.lstat = lambda self: stall()")
        cfg = Path(self._tmp.name) / "test-config.json"
        cfg.write_text(json.dumps({"library_root": str(self.root), "drive_scan_timeout_seconds": 1.5}),
                       encoding="utf-8")
        started = time.monotonic()
        with patch.object(t, "setup_logging", return_value=cfg), self.assertLogs(t.log, level="WARNING"):
            self.assertEqual(t.main(["--config", str(cfg), "--file", str(audio)]), 0)
        self.check_stopped(marker, workers, started)

    def run_one(self, audio, model, **overrides):
        state = t.FailureState(Path(self._tmp.name) / "failures.json")
        lock = state.path.with_name("run.lock")
        job = t.Job(audio, t.transcript_path_for(audio), "A課")
        transcriber = t.Transcriber(config(**overrides), factory=make_factory([model]))
        with t.RunLock(lock):
            result = t.process([job], transcriber, state)
        self.assertEqual(state.fails(str(audio)), 0)
        self.assertFalse(lock.exists())
        return result, job.transcript

    def test_讀取卡住會中止子程序並清除本機副本(self):
        audio = self.add("A課/2026/07/錄音/x.m4a", b"complete audio")
        marker, workers = self.stall_worker(
            "copy_audio",
            "def copy_audio(source, local, limit):\n"
            "    with open(source, 'rb') as reader, open(local, 'xb') as writer:\n"
            "        writer.write(reader.read(1))\n"
            "        writer.flush()\n"
            "        stall()\n"
            "cloud_io._copy_audio = copy_audio",
        )
        model = FakeModel()
        started = time.monotonic()
        result, transcript = self.run_one(audio, model, drive_read_timeout_seconds=1.5)
        _, local, _ = self.check_stopped(marker, workers, started)
        self.assertEqual(result.skipped, [str(audio)])
        self.assertTrue(result.drive_timed_out)
        self.assertEqual(model.calls, [])
        self.assertFalse(Path(local).parent.exists())
        self.assertFalse(transcript.exists())
        self.assertEqual(audio.read_bytes(), b"complete audio")

    def test_寫入卡住會清掉暫存_不產生半個逐字稿(self):
        audio = self.add("A課/2026/07/錄音/x.m4a")
        marker, workers = self.stall_worker(
            "publish",
            "def copy(reader, writer, length):\n"
            "    writer.write(reader.read(1))\n"
            "    writer.flush()\n"
            "    stall()\n"
            "shutil.copyfileobj = copy",
        )
        model = FakeModel()
        started = time.monotonic()
        result, transcript = self.run_one(audio, model, drive_write_timeout_seconds=1.5)
        source, target, stage, _ = self.check_stopped(marker, workers, started)
        self.assertEqual(result.skipped, [str(audio)])
        self.assertTrue(result.drive_timed_out)
        self.assertEqual(Path(target), transcript)
        self.assertFalse(transcript.exists())
        self.assertFalse(Path(stage).exists())
        self.assertFalse(Path(source).parent.exists())
        self.assertFalse(Path(model.calls[0][0]).parent.exists())

    def test_正常只讀核對完成的本機音檔_寫完清除所有暫存(self):
        audio = self.add("A課/2026/07/錄音/x.m4a", b"complete audio")

        class LocalOnlyModel(FakeModel):
            def transcribe(self, path, **kw):
                local = Path(path)
                if local == audio or local.read_bytes() != b"complete audio":
                    raise ValueError("模型需要完整的本機音檔")
                return super().transcribe(path, **kw)

        model = LocalOnlyModel()
        result, target = self.run_one(audio, model)
        self.assertEqual(result.done, [str(audio)])
        self.assertIn("大家好", target.read_text(encoding="utf-8"))
        self.assertFalse(Path(model.calls[0][0]).parent.exists())
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.assertFalse(t.write_atomically(target, "新內容"))
        self.assertIn("大家好", target.read_text(encoding="utf-8"))

    def test_大於上限的錄音不會交給模型(self):
        audio = self.add("A課/2026/07/錄音/x.m4a", b"too large")
        model = FakeModel()
        result, target = self.run_one(audio, model, audio_max_bytes=1)
        self.assertEqual(result.skipped, [str(audio)])
        self.assertEqual(model.calls, [])
        self.assertFalse(target.exists())

    def test_逐字稿在發布前被其他程序建立時保留原檔(self):
        cloud = t.cloud_io
        real_command = cloud._command
        target = self.root / "逐字稿.txt"

        def command(operation, result, args):
            if operation != "publish":
                return real_command(operation, result, args)
            program = (
                "import os, sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, sys.argv.pop(1))\n"
                "import cloud_io\n"
                "publish_name = 'rename' if os.name == 'nt' else 'link'\n"
                "publish = getattr(os, publish_name)\n"
                "def race(stage, target):\n"
                "    Path(target).write_bytes(b'other writer')\n"
                "    publish(stage, target)\n"
                "setattr(os, publish_name, race)\n"
                "cloud_io._worker(*sys.argv[1:])"
            )
            return [sys.executable, "-c", program, str(t.HERE), str(result), operation, *map(str, args)]

        with patch.object(cloud, "_command", side_effect=command):
            self.assertFalse(t.write_atomically(target, "新逐字稿"))
        self.assertEqual(target.read_bytes(), b"other writer")
        self.assertEqual(list(self.root.iterdir()), [target])


class FormatTest(unittest.TestCase):
    def test_時間格式(self):
        self.assertEqual(t.fmt_ts(0), "00:00:00")
        self.assertEqual(t.fmt_ts(3725.9), "01:02:05")

    def test_設定檔覆蓋預設值_其餘維持預設(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text('{"model": "medium", "// 註解": "略過"}', encoding="utf-8")
            c = t.load_config(p)
            self.assertEqual(c["model"], "medium")
            self.assertEqual(c["device"], "cuda")
            self.assertNotIn("// 註解", c)


if __name__ == "__main__":
    unittest.main()
