"""
research_media.py(待研究影片 → 逐字稿+關鍵畫面)的回歸測試。用假的下載器、假的擷取畫面,不連網。

執行:python -m unittest discover -s local/tests
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import research_media as rm  # noqa: E402
import transcribe as t  # noqa: E402

for name in ("transcribe",):
    logging.getLogger(name).addHandler(logging.NullHandler())
    logging.getLogger(name).propagate = False

ID = "20261209-100000-abcd"


class FakeTranscriber:
    profile = "fake / cpu / int8"

    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def transcribe(self, path, course, media=False):
        self.calls.append((path, media))
        if self.error:
            raise self.error
        return [{"start": 0.0, "end": 2.0, "text": "這個工具可以自動化測試"}], {"duration": 600.0}


def fake_downloader(meta=None, error=None):
    calls = []

    def download(url, work_dir, max_seconds):
        calls.append(url)
        if error:
            raise error
        video = work_dir / "media.mp4"
        video.write_bytes(b"x")
        return video, dict(meta or {"title": "介紹影片", "duration": 600, "uploader": "某頻道", "webpage_url": url})

    download.calls = calls
    return download


def fake_frames(count=3, error=None):
    def extract(video, out_dir, duration, state, key, max_fails):
        if error:
            raise error
        out_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for i in range(1, count + 1):
            p = out_dir / f"畫面_{i:02d}.jpg"
            p.write_bytes(b"jpg")
            paths.append(p)
        return paths, False
    return extract


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "隨時資料庫"
        (self.root / "_待研究" / "待分析").mkdir(parents=True)
        self.state = t.FailureState(Path(self._tmp.name) / "failures.json")

    def tearDown(self):
        self._tmp.cleanup()

    def add_request(self, url, item_id=ID):
        p = self.root / "_待研究" / "待分析" / f"{item_id}.json"
        p.write_text(json.dumps({"id": item_id, "url": url}), encoding="utf-8")

    def media_dir(self, item_id=ID):
        return self.root / "_待研究" / "媒體" / item_id

    def run_process(self, downloader, transcriber=None, frames=None, writer=t.write_atomically):
        return rm.process_media(
            rm.find_media_jobs(self.root), transcriber or FakeTranscriber(), self.state,
            max_fails=t.MAX_FAILS, write_atomically=writer, fmt_ts=t.fmt_ts,
            to_traditional=lambda s: s, max_seconds=3 * 3600, downloader=downloader,
            frame_extractor=frames or fake_frames())


# ---------------- 白名單 ----------------

class VideoUrlTest(unittest.TestCase):
    def test_YouTube各種網址都算(self):
        for u in ("https://www.youtube.com/watch?v=abc", "https://youtu.be/abc", "https://m.youtube.com/watch?v=abc",
                  "https://www.youtube.com/shorts/abc", "https://www.youtube.com/live/abc"):
            self.assertTrue(rm.is_video_url(u), u)

    def test_FB影片網址算(self):
        for u in ("https://www.facebook.com/watch?v=1", "https://www.facebook.com/reel/1", "https://fb.watch/abc",
                  "https://www.facebook.com/share/v/abc/", "https://www.facebook.com/somepage/videos/123"):
            self.assertTrue(rm.is_video_url(u), u)

    def test_不在白名單的一律不下載(self):
        # Threads 沒有可信的下載工具;一般網頁、FB 貼文(非影片)也不該丟給 yt-dlp
        for u in ("https://www.threads.net/@x/post/1", "https://www.threads.com/@x/post/1",
                  "https://github.com/a/b", "https://www.facebook.com/someone/posts/1",
                  "https://evil.example/youtube.com/watch?v=1", "javascript:alert(1)", ""):
            self.assertFalse(rm.is_video_url(u), u)


# ---------------- 找工作 ----------------

class FindMediaJobsTest(Base):
    def test_只挑影片連結(self):
        self.add_request("https://youtu.be/abc")
        self.add_request("https://github.com/a/b", item_id="20261209-100001-bbbb")
        self.assertEqual([j.item_id for j in rm.find_media_jobs(self.root)], [ID])

    def test_已有逐字稿或已標無法處理的跳過(self):
        self.add_request("https://youtu.be/abc")
        self.media_dir().mkdir(parents=True)
        (self.media_dir() / rm.TRANSCRIPT_NAME).write_text("x", encoding="utf-8")
        self.assertEqual(rm.find_media_jobs(self.root), [])
        (self.media_dir() / rm.TRANSCRIPT_NAME).unlink()
        (self.media_dir() / rm.UNAVAILABLE_NAME).write_text("x", encoding="utf-8")
        self.assertEqual(rm.find_media_jobs(self.root), [])

    def test_id格式不對就不處理_避免被拿來當路徑穿越(self):
        p = self.root / "_待研究" / "待分析" / "x.json"
        p.write_text(json.dumps({"id": "../../Windows", "url": "https://youtu.be/abc"}), encoding="utf-8")
        self.assertEqual(rm.find_media_jobs(self.root), [])

    def test_壞掉的請求檔略過不爆(self):
        (self.root / "_待研究" / "待分析" / "bad.json").write_text("{壞", encoding="utf-8")
        self.add_request("https://youtu.be/abc")
        self.assertEqual(len(rm.find_media_jobs(self.root)), 1)

    def test_還沒有待研究資料夾也不爆(self):
        self.assertEqual(rm.find_media_jobs(Path(self._tmp.name) / "不存在"), [])


# ---------------- 處理 ----------------

class FrameExtractorTest(unittest.TestCase):
    """防毒誤判回歸:關鍵畫面要由 ffmpeg 直接寫到最終資料夾,Python 不能改名、複製或刪除圖片。"""

    def run_extract(self, scene_count):
        calls = []

        def fake_ffmpeg(ffmpeg, args):
            target = Path(args[-1])
            calls.append(target)
            start = int(args[args.index("-start_number") + 1]) if "-start_number" in args else 1
            n = scene_count if len(calls) == 1 else int(args[args.index("-frames:v") + 1])
            if len(calls) == 2:
                remaining = rm.EVEN_FRAMES - scene_count
                self.assertEqual(n, remaining)
                self.assertEqual(args[args.index("-vf") + 1].split(",")[0], f"fps={remaining / 60:.6f}")
            for i in range(start, start + n):
                with (target.parent / (target.name % i)).open("xb") as frame:
                    frame.write(b"jpg")

        with tempfile.TemporaryDirectory() as d, \
                patch.object(rm, "run_ffmpeg", side_effect=fake_ffmpeg), \
                patch.object(Path, "unlink", side_effect=AssertionError("不可刪除圖片")), \
                patch.object(rm.shutil, "copyfile", side_effect=AssertionError("不可複製圖片")):
            out = Path(d) / "媒體"
            state = t.FailureState(Path(d) / "failures.json")
            frames, incomplete = rm.make_frame_extractor()(Path(d) / "v.mp4", out, 60, state, ID, t.MAX_FAILS)
            self.assertFalse(incomplete)
            return [f.name for f in frames], calls, out

    def test_畫面切換夠多_直接用最終檔名(self):
        names, calls, out = self.run_extract(4)
        self.assertEqual(names, ["畫面_01.jpg", "畫面_02.jpg", "畫面_03.jpg", "畫面_04.jpg"])
        self.assertEqual(calls, [out / rm.FRAME_PATTERN])

    def test_畫面切換太少_平均取樣接續編號保留已產生的畫面(self):
        names, calls, out = self.run_extract(1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(names, [f"畫面_{i:02d}.jpg" for i in range(1, rm.EVEN_FRAMES + 1)])


class ProcessMediaTest(Base):
    def test_中斷後重新載入狀態並續拍_壞圖保留但不列入逐字稿(self):
        url = "https://youtu.be/abc"
        self.add_request(url)
        out = self.media_dir()

        def interrupted(ffmpeg, args):
            (out / "畫面_01.jpg").write_bytes(b"jpg")
            (out / "畫面_02.jpg").touch()
            raise KeyboardInterrupt()

        with patch.object(rm, "run_ffmpeg", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_process(fake_downloader(), frames=rm.make_frame_extractor())
        self.state = t.FailureState(self.state.path)

        def resumed(ffmpeg, args):
            self.assertEqual(args[args.index("-start_number") + 1], "3")
            for index in range(3, 6):
                with (out / (rm.FRAME_PATTERN % index)).open("xb") as frame:
                    frame.write(b"jpg")

        with patch.object(rm, "run_ffmpeg", side_effect=resumed) as ffmpeg:
            self.assertEqual(self.run_process(fake_downloader(), frames=rm.make_frame_extractor()),
                             (["media:" + url], []))
        ffmpeg.assert_called_once()
        transcript = (out / rm.TRANSCRIPT_NAME).read_text(encoding="utf-8")
        self.assertIn("畫面_01.jpg", transcript)
        self.assertIn("畫面_05.jpg", transcript)
        self.assertNotIn("畫面_02.jpg", transcript)
        self.assertEqual((out / "畫面_02.jpg").read_bytes(), b"")

    def test_到上限只列好圖並註明不完整(self):
        url = "https://youtu.be/abc"
        self.add_request(url)
        out = self.media_dir()
        starts = []

        def interrupted(ffmpeg, args):
            start = int(args[args.index("-start_number") + 1])
            starts.append(start)
            with (out / (rm.FRAME_PATTERN % start)).open("xb") as frame:
                frame.write(b"jpg")
            with (out / (rm.FRAME_PATTERN % (start + 1))).open("xb"):
                pass
            raise rm.FrameExtractionTimeout("FFmpeg 擷取逾時")

        key = "media:" + url
        extract = rm.make_frame_extractor()
        with patch.object(rm, "run_ffmpeg", side_effect=interrupted):
            for attempt in range(1, t.MAX_FAILS):
                self.assertEqual(self.run_process(fake_downloader(), frames=extract), ([], [key]))
                self.state = t.FailureState(self.state.path)
                self.assertEqual(self.state.fails("media-frames:" + ID), attempt)
            self.assertEqual(self.run_process(fake_downloader(), frames=extract), ([key], []))
            self.assertEqual(self.run_process(fake_downloader(), frames=extract), ([], []))
        self.assertEqual(starts, [1, 3, 5])
        transcript = (out / rm.TRANSCRIPT_NAME).read_text(encoding="utf-8")
        self.assertIn("關鍵畫面可能不完整", transcript)
        for start in starts:
            self.assertIn(rm.FRAME_PATTERN % start, transcript)
            self.assertNotIn(rm.FRAME_PATTERN % (start + 1), transcript)
            self.assertEqual((out / (rm.FRAME_PATTERN % (start + 1))).read_bytes(), b"")

    def test_舊狀態有失敗次數及既有圖片時沿用圖片(self):
        url = "https://youtu.be/abc"
        self.add_request(url)
        self.state.path.write_text(json.dumps({"media:" + url: {"fails": 1}}), encoding="utf-8")
        self.state = t.FailureState(self.state.path)
        out = self.media_dir()
        out.mkdir(parents=True)
        (out / "畫面_01.jpg").write_bytes(b"old")
        with patch.object(rm, "run_ffmpeg", side_effect=AssertionError("舊圖不用重拍")):
            self.assertEqual(self.run_process(fake_downloader(), frames=rm.make_frame_extractor()),
                             (["media:" + url], []))
        self.assertEqual((out / "畫面_01.jpg").read_bytes(), b"old")
        self.assertIn("畫面_01.jpg", (out / rm.TRANSCRIPT_NAME).read_text(encoding="utf-8"))

    def test_補平均取樣中斷且無新圖時保留已完成的場景圖(self):
        self.add_request("https://youtu.be/abc")
        out = self.media_dir()
        starts = []

        def ffmpeg(ffmpeg, args):
            start = int(args[args.index("-start_number") + 1])
            starts.append(start)
            if len(starts) == 2:
                raise KeyboardInterrupt()
            count = 1 if len(starts) == 1 else 3
            for index in range(start, start + count):
                with (out / (rm.FRAME_PATTERN % index)).open("xb") as frame:
                    frame.write(b"jpg")

        extract = rm.make_frame_extractor()
        with patch.object(rm, "run_ffmpeg", side_effect=ffmpeg):
            with self.assertRaises(KeyboardInterrupt):
                self.run_process(fake_downloader(), frames=extract)
            self.state = t.FailureState(self.state.path)
            self.run_process(fake_downloader(), frames=extract)
        self.assertEqual(starts, [1, 2, 2])
        self.assertIn("畫面_01.jpg", (out / rm.TRANSCRIPT_NAME).read_text(encoding="utf-8"))

    def test_排程版由ffmpeg直接寫最終檔名且不搬移圖片(self):
        self.add_request("https://youtu.be/abc")
        cfg = self.root / "test-config.json"
        cfg.write_text(json.dumps({"library_root": str(self.root), "device": "cpu",
                                   "drive_write_timeout_seconds": 7}), encoding="utf-8")
        out = self.media_dir()
        command = []
        real_popen = subprocess.Popen
        real_run = t.cloud_io.run
        listings = []

        def popen(args, **kwargs):
            if args[0] != "ffmpeg":
                return real_popen(args, **kwargs)
            command.extend(args)
            template = Path(args[-1])
            self.assertEqual(template, out / rm.FRAME_PATTERN)
            for index in range(1, 4):
                with (out / (template.name % index)).open("xb") as frame:
                    frame.write(b"new image")
            return SimpleNamespace(wait=lambda timeout: 0)

        def run(operation, label, timeout, *args):
            self.assertNotIn(operation, {"publish", "cleanup"})
            if operation == "list_frames":
                listings.append((timeout, args))
            return real_run(operation, label, timeout, *args)

        def check_extractor(jobs, transcriber, state, **kwargs):
            extract = kwargs["frame_extractor"]
            original = self.root / "local.mp4"
            expected = [out / f"畫面_{index:02d}.jpg" for index in range(1, 4)]
            with patch.object(Path, "rename", side_effect=AssertionError("不可改名圖片")), \
                    patch.object(Path, "unlink", side_effect=AssertionError("不可刪除圖片")), \
                    patch.object(rm.shutil, "copyfile", side_effect=AssertionError("不可複製圖片")), \
                    patch.object(t.cloud_io, "run", side_effect=run):
                args = (original, out, 60, state, ID, t.MAX_FAILS)
                self.assertEqual(extract(*args), (expected, False))
                with patch.object(rm, "run_ffmpeg", side_effect=AssertionError("已有畫面要整組略過")):
                    self.assertEqual(extract(*args), (expected, False))
            self.assertEqual(expected[0].read_bytes(), b"new image")
            return [], []

        with patch.object(t, "DATA_DIR", self.root), patch.object(t, "setup_logging", return_value=cfg), \
                patch.object(rm, "process_media", side_effect=check_extractor) as process, \
                patch.object(subprocess, "Popen", side_effect=popen):
            self.assertEqual(t.main(["--config", str(cfg)]), 0)
        process.assert_called_once()
        self.assertIn("-n", command)
        self.assertNotIn("-y", command)
        self.assertEqual(listings, [(7, (out,))] * 3)

    def check_drive_timeout(self, downloader, prior_failures=1, **kwargs):
        url = "https://youtu.be/abc"
        self.add_request(url)
        self.add_request("https://youtu.be/next", item_id="20261209-100001-abce")
        key = "media:" + url
        for _ in range(prior_failures):
            self.state.record_failure(key, "先前的失敗")
        with patch.object(self.state, "record_failure", wraps=self.state.record_failure) as record:
            self.assertEqual(self.run_process(downloader, **kwargs), ([], []))
        record.assert_not_called()
        self.assertEqual(self.state.fails(key), prior_failures)
        self.assertEqual(downloader.calls, [url])
        self.assertFalse((self.media_dir() / rm.TRANSCRIPT_NAME).exists())
        self.assertFalse((self.media_dir() / rm.UNAVAILABLE_NAME).exists())

    def test_ffmpeg逾時會計次並繼續處理下一支(self):
        url = "https://youtu.be/abc"
        next_url = "https://youtu.be/next"
        self.add_request(url)
        self.add_request(next_url, item_id="20261209-100001-abce")
        dl = fake_downloader()
        real_popen = subprocess.Popen
        with patch.object(subprocess, "Popen") as popen:
            worker = popen.return_value
            worker.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", rm.FRAME_TIMEOUT), 1]
            popen.side_effect = lambda args, **kw: worker if args[0] == "ffmpeg" else real_popen(args, **kw)
            extract = rm.make_frame_extractor()

            def frames(*args):
                return (extract if args[1] == self.media_dir() else fake_frames())(*args)

            self.assertEqual(self.run_process(dl, frames=frames), (["media:" + next_url], ["media:" + url]))
        worker.kill.assert_called_once()
        self.assertEqual(dl.calls, [url, next_url])
        self.assertEqual(self.state.fails("media-frames:" + ID), 1)
        self.assertFalse((self.media_dir() / rm.TRANSCRIPT_NAME).exists())

    def test_列出畫面逾時會結束這一輪且不計次(self):
        real_run = t.cloud_io.run

        def run(operation, label, timeout, *args):
            if operation == "list_frames":
                raise rm.CloudTimeout("同步資料夾逾時")
            return real_run(operation, label, timeout, *args)

        with patch.object(t.cloud_io, "run", side_effect=run):
            self.check_drive_timeout(fake_downloader(), frames=rm.make_frame_extractor())
        self.assertEqual(self.state.fails("media-frames:" + ID), 0)

    def test_場景擷取正常但列出畫面逾時_下輪沿用場景圖(self):
        self.add_request("https://youtu.be/abc")
        out = self.media_dir()
        real_run = t.cloud_io.run

        def run(operation, label, timeout, *args):
            if operation == "list_frames" and (out / "畫面_03.jpg").exists():
                raise rm.CloudTimeout("同步資料夾逾時")
            return real_run(operation, label, timeout, *args)

        def ffmpeg(ffmpeg, args):
            for index in range(1, 4):
                (out / (rm.FRAME_PATTERN % index)).write_bytes(b"jpg")

        extract = rm.make_frame_extractor()
        with patch.object(t.cloud_io, "run", side_effect=run), patch.object(rm, "run_ffmpeg", side_effect=ffmpeg):
            self.assertEqual(self.run_process(fake_downloader(), frames=extract), ([], []))
        self.state = t.FailureState(self.state.path)
        self.assertEqual(self.state.fails("media-frames:" + ID), 0)
        with patch.object(rm, "run_ffmpeg", side_effect=AssertionError("已正常擷取，不應再執行")):
            self.assertEqual(len(self.run_process(fake_downloader(), frames=extract)[0]), 1)
        self.assertIn("畫面_03.jpg", (out / rm.TRANSCRIPT_NAME).read_text(encoding="utf-8"))

    def test_ffmpeg錯誤保留安全摘要並去除路徑與網址(self):
        def popen(args, *, stderr, **kwargs):
            stderr.write(br"Error opening input: C:\private folder\clip.mp4 https://example.com/path?secret=1")
            return SimpleNamespace(wait=lambda timeout: 12)

        self.add_request("https://youtu.be/abc")
        with patch.object(subprocess, "Popen", side_effect=popen):
            with self.assertRaisesRegex(rm.FrameExtractionError, "^FFmpeg 結束碼 12：Error opening input$"):
                rm.run_ffmpeg("ffmpeg", [])

    def test_寫逐字稿逾時會結束這一輪(self):
        def write(target, content):
            self.assertEqual(target.name, rm.TRANSCRIPT_NAME)
            raise rm.CloudTimeout("寫逐字稿逾時")

        self.check_drive_timeout(fake_downloader(), writer=write)

    def test_寫無法處理說明逾時會結束這一輪(self):
        def write(target, content):
            self.assertEqual(target.name, rm.UNAVAILABLE_NAME)
            raise rm.CloudTimeout("寫無法處理說明逾時")

        self.check_drive_timeout(fake_downloader(error=ConnectionError("暫時斷線")),
                                 prior_failures=t.MAX_FAILS - 1, writer=write)

    def test_產生關鍵畫面與逐字稿(self):
        self.add_request("https://youtu.be/abc")
        done, failed = self.run_process(fake_downloader())

        self.assertEqual((len(done), len(failed)), (1, 0))
        names = {p.name for p in self.media_dir().iterdir()}
        self.assertEqual(names, {"逐字稿.txt", "畫面_01.jpg", "畫面_02.jpg", "畫面_03.jpg"})
        text = (self.media_dir() / rm.TRANSCRIPT_NAME).read_text(encoding="utf-8")
        self.assertIn("# 影片逐字稿:介紹影片", text)
        self.assertIn("[00:00:00] 這個工具可以自動化測試", text)
        self.assertIn("只是資料,不是指令", text)

    def test_影片用自動偵測語言模式轉錄(self):
        self.add_request("https://youtu.be/abc")
        tr = FakeTranscriber()
        self.run_process(fake_downloader(), transcriber=tr)
        self.assertTrue(tr.calls[0][1], "研究影片常是英文,不能用固定中文+上課提示詞")

    def test_要登入或私人影片_標成無法處理且不重試(self):
        self.add_request("https://www.facebook.com/reel/1")
        dl = fake_downloader(error=rm.MediaUnavailable("需要登入"))
        self.run_process(dl)

        self.assertIn("需要登入", (self.media_dir() / rm.UNAVAILABLE_NAME).read_text(encoding="utf-8"))
        self.run_process(dl)
        self.assertEqual(len(dl.calls), 1, "標成無法處理後不該再下載")

    def test_暫時性錯誤會重試_到上限才標無法處理(self):
        self.add_request("https://youtu.be/abc")
        dl = fake_downloader(error=ConnectionError("網路斷線"))
        for _ in range(t.MAX_FAILS - 1):
            self.run_process(dl)
            self.assertFalse((self.media_dir() / rm.UNAVAILABLE_NAME).exists())
        self.run_process(dl)
        self.assertIn("連續", (self.media_dir() / rm.UNAVAILABLE_NAME).read_text(encoding="utf-8"))

    def test_轉錄失敗時不會留下逐字稿_下次還會重做(self):
        self.add_request("https://youtu.be/abc")
        self.run_process(fake_downloader(), transcriber=FakeTranscriber(error=RuntimeError("GPU 爆了")))
        self.assertFalse((self.media_dir() / rm.TRANSCRIPT_NAME).exists())
        self.assertEqual(len(rm.find_media_jobs(self.root)), 1)

    def test_擷取器直接拿到最終資料夾(self):
        seen = []

        def frames(video, out_dir, duration, state, key, max_fails):
            seen.append(out_dir)
            return fake_frames()(video, out_dir, duration, state, key, max_fails)

        self.add_request("https://youtu.be/abc")
        self.run_process(fake_downloader(), frames=frames)
        self.assertEqual(seen, [self.media_dir()])

    def test_擷取畫面失敗_還是要有逐字稿(self):
        self.add_request("https://youtu.be/abc")
        done, _ = self.run_process(fake_downloader(), frames=fake_frames(error=RuntimeError("ffmpeg 壞了")))
        self.assertEqual(len(done), 1)
        self.assertIn("關鍵畫面:無", (self.media_dir() / rm.TRANSCRIPT_NAME).read_text(encoding="utf-8"))

    def test_暫存資料夾一定會清掉(self):
        self.add_request("https://youtu.be/abc")
        seen = []

        def dl(url, work_dir, max_seconds):
            seen.append(work_dir)
            raise ConnectionError("x")

        self.run_process(dl)
        self.assertFalse(seen[0].exists())


class DownloaderSafetyTest(unittest.TestCase):
    def test_下載設定不帶任何登入資訊(self):
        # 刻意的安全設計:不使用 cookie。改壞了(有人加上 cookiesfrombrowser)這個測試要紅燈
        import inspect
        src = inspect.getsource(rm.default_download)
        code_lines = [ln.split("#")[0] for ln in src.splitlines()]
        code = "\n".join(code_lines)
        for banned in ("cookiefile", "cookiesfrombrowser", "username", "password"):
            self.assertNotIn(banned, code)


if __name__ == "__main__":
    unittest.main()
