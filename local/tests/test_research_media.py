"""
research_media.py(待研究影片 → 逐字稿+關鍵畫面)的回歸測試。用假的下載器、假的擷取畫面,不連網。

執行:python -m unittest discover -s local/tests
"""
from __future__ import annotations

import json
import logging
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
    def extract(video, out_dir, duration):
        if error:
            raise error
        out_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for i in range(1, count + 1):
            p = out_dir / f"畫面_{i:02d}.jpg"
            p.write_bytes(b"jpg")
            paths.append(p)
        return paths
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

    def run_process(self, downloader, transcriber=None, frames=None):
        return rm.process_media(
            rm.find_media_jobs(self.root), transcriber or FakeTranscriber(), self.state,
            max_fails=t.MAX_FAILS, write_atomically=t.write_atomically, fmt_ts=t.fmt_ts,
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
            n = scene_count if len(calls) == 1 else rm.EVEN_FRAMES
            for i in range(1, n + 1):
                (target.parent / (target.name % i)).write_bytes(b"jpg")

        with tempfile.TemporaryDirectory() as d, \
                patch.object(rm, "run_ffmpeg", side_effect=fake_ffmpeg), \
                patch.object(Path, "unlink", side_effect=AssertionError("不可刪除圖片")), \
                patch.object(rm.shutil, "copyfile", side_effect=AssertionError("不可複製圖片")):
            out = Path(d) / "媒體"
            frames = rm.make_frame_extractor()(Path(d) / "v.mp4", out, 60)
            return [f.name for f in frames], calls, out

    def test_畫面切換夠多_直接用最終檔名(self):
        names, calls, out = self.run_extract(4)
        self.assertEqual(names, ["畫面_01.jpg", "畫面_02.jpg", "畫面_03.jpg", "畫面_04.jpg"])
        self.assertEqual(calls, [out / rm.FRAME_PATTERN])

    def test_畫面切換太少_平均取樣直接覆蓋不刪檔(self):
        names, calls, out = self.run_extract(1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(names, [f"畫面_{i:02d}.jpg" for i in range(1, rm.EVEN_FRAMES + 1)])

class ProcessMediaTest(Base):
    def test_排程版擷取器用本機畫面發布且保留既有原圖(self):
        out = self.media_dir()
        out.mkdir(parents=True)
        existing = out / "畫面_01.jpg"
        existing.write_bytes(b"existing image")
        outputs = []

        def fake_ffmpeg(ffmpeg, args):
            template = Path(args[-1])
            outputs.append(template.parent)
            for index in range(1, 4):
                (template.parent / (template.name % index)).write_bytes(b"new image")

        with patch.object(rm, "run_ffmpeg", side_effect=fake_ffmpeg):
            extract = rm.make_frame_extractor(publish=t.cloud_io.publish)
            frames = extract(Path("local.mp4"), out, 60)

        self.assertEqual(frames, [out / f"畫面_{index:02d}.jpg" for index in range(1, 4)])
        self.assertEqual(existing.read_bytes(), b"existing image")
        self.assertEqual(frames[1].read_bytes(), b"new image")
        self.assertEqual(list(out.glob("*.part")), [])
        self.assertTrue(all(path != out and not path.exists() for path in outputs))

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

        def frames(video, out_dir, duration):
            seen.append(out_dir)
            return fake_frames()(video, out_dir, duration)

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
