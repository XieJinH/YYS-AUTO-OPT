# -*- coding: utf-8 -*-
"""updater.py 与清单生成工具的自动化测试（仅标准库，不访问真实外网）。"""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import unquote, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import updater  # noqa: E402
import version  # noqa: E402
from tools import build_update_manifest as builder  # noqa: E402


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_bytes(version_text: str, files: dict, removed=None, notes=None,
                   extra: dict | None = None) -> bytes:
    """files: {相对路径: bytes}，生成合法的 update_manifest.json 字节。"""
    payload = {
        "schema": updater.SCHEMA_VERSION,
        "version": version_text,
        "published_at": "2026-12-17T08:00:00Z",
        "notes": notes if notes is not None else ["测试更新说明"],
        "files": {
            rel: {"sha256": sha(data), "size": len(data)} for rel, data in files.items()
        },
        "removed": list(removed or []),
    }
    if extra:
        payload.update(extra)
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_tree(root: str, files: dict) -> None:
    for rel, data in files.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)


def rewrite_served_file(path: str, data: bytes) -> None:
    """服务器线程刚写完响应时 Windows 可能还短暂占用文件，重试到句柄释放。"""
    deadline = time.time() + 3
    while True:
        try:
            with open(path, "wb") as handle:
                handle.write(data)
            return
        except PermissionError:
            if time.time() > deadline:
                raise
            time.sleep(0.03)


def remove_served_file(path: str) -> None:
    deadline = time.time() + 3
    while True:
        try:
            os.remove(path)
            return
        except PermissionError:
            if time.time() > deadline:
                raise
            time.sleep(0.03)


class _RecordingHandler(http.server.SimpleHTTPRequestHandler):
    requested: list = []

    def do_GET(self):
        type(self).requested.append(unquote(urlsplit(self.path).path))
        super().do_GET()

    def log_message(self, format, *args):  # noqa: A002
        pass


class LocalServer:
    """临时 HTTP 文件服务器，模拟 GitHub raw 上的更新清单和文件。"""

    def __init__(self, directory: str):
        self.directory = directory
        _RecordingHandler.requested = []

        class Handler(_RecordingHandler):
            requested = _RecordingHandler.requested

        handler = functools.partial(Handler, directory=directory)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def manifest_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/{updater.MANIFEST_FILENAME}"

    @property
    def requested(self):
        return _RecordingHandler.requested

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class VersionTests(unittest.TestCase):
    def test_ordering(self):
        self.assertEqual(updater.compare_versions("v1.0.3-beta", "v1.0.3-beta"), 0)
        self.assertEqual(updater.compare_versions("1.0.3-beta", "v1.0.3-beta"), 0)
        self.assertGreater(updater.compare_versions("v1.0.4-beta", "v1.0.3-beta"), 0)
        self.assertLess(updater.compare_versions("v1.0.2-beta", "v1.0.3-beta"), 0)
        self.assertGreater(updater.compare_versions("v1.0.10-beta", "v1.0.9-beta"), 0)
        self.assertGreater(updater.compare_versions("v1.0.3", "v1.0.3-beta"), 0)
        self.assertLess(updater.compare_versions("v1.0.4-alpha", "v1.0.4-beta"), 0)
        self.assertLess(updater.compare_versions("v1.0.4-beta.2", "v1.0.4-beta.11"), 0)
        self.assertTrue(updater.is_newer("v1.0.4-beta", "v1.0.3-beta"))
        self.assertFalse(updater.is_newer("v1.0.3-beta", "v1.0.3-beta"))

    def test_invalid(self):
        for bad in ("", "1.0", "v1.0.x", "v1.0.3-", "v1.0.3-beta..1", "v1.0.3-.beta", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    updater.parse_version(bad)

    def test_current_version_matches_metadata(self):
        self.assertEqual(version.VERSION, "v1.0.3-beta")
        self.assertEqual(version.APP_USER_MODEL_ID, "yysauto.application.v1.0.3-beta")
        updater.parse_version(version.VERSION)
        self.assertTrue(version.UPDATE_MANIFEST_URL.endswith("/main/update_manifest.json"))


class ManifestParsingTests(unittest.TestCase):
    def base(self):
        return {
            "schema": 1,
            "version": "v1.0.4-beta",
            "published_at": "2026-12-17T08:00:00Z",
            "notes": ["修复 A", "新增 B"],
            "files": {
                "main.py": {"sha256": sha(b"main"), "size": 4},
                "version.py": {"sha256": sha(b"ver"), "size": 3},
            },
            "removed": ["old.py"],
        }

    def test_valid(self):
        raw = json.dumps(self.base(), ensure_ascii=False).encode("utf-8")
        m = updater.parse_manifest(raw)
        self.assertEqual(m.version, "v1.0.4-beta")
        self.assertEqual(m.notes, ("修复 A", "新增 B"))
        self.assertEqual(m.removed, ("old.py",))
        self.assertEqual(m.files["main.py"].size, 4)
        self.assertEqual(m.raw, raw)

    def test_rejects_bad_schema_and_fields(self):
        cases = []
        d = self.base(); d["schema"] = 2; cases.append(d)
        d = self.base(); d["version"] = "abc"; cases.append(d)
        d = self.base(); d["files"] = {}; cases.append(d)
        d = self.base(); d["files"]["main.py"]["sha256"] = "xyz"; cases.append(d)
        d = self.base(); d["files"]["main.py"]["size"] = -1; cases.append(d)
        d = self.base(); d["files"]["main.py"]["size"] = True; cases.append(d)
        d = self.base(); del d["files"]["version.py"]; cases.append(d)
        d = self.base(); d["notes"] = {"x": 1}; cases.append(d)
        d = self.base(); d["removed"] = "old.py"; cases.append(d)
        d = self.base(); d["files"]["update_manifest.json"] = d["files"]["main.py"]; cases.append(d)
        for d in cases:
            with self.subTest(d=d.get("version")):
                with self.assertRaises(updater.ManifestError):
                    updater.parse_manifest(json.dumps(d).encode("utf-8"))

    def test_rejects_unsafe_paths(self):
        bad_paths = [
            "../evil.py", "a/../../evil.py", "/abs.py", "C:/x.py", "C:x.py",
            "a\\b.py", "a//b.py", "./x.py", "config.json", "usage_records.json",
            "logs/x.txt", ".git/config", "__pycache__/x.pyc", "ui/__pycache__/a.py",
            ".update_stage_x/a.py", "x.pyc", "x.log", "x.tmp", "x.part", "x.py ",
        ]
        for rel in bad_paths:
            d = self.base()
            d["files"][rel] = {"sha256": sha(b"x"), "size": 1}
            with self.subTest(rel=rel):
                with self.assertRaises(updater.ManifestError):
                    updater.parse_manifest(json.dumps(d).encode("utf-8"))
        for rel in ("../evil.py", "config.json", ".git/x", "logs/a"):
            d = self.base(); d["removed"] = [rel]
            with self.subTest(removed=rel):
                with self.assertRaises(updater.ManifestError):
                    updater.parse_manifest(json.dumps(d).encode("utf-8"))

    def test_rejects_non_json(self):
        for raw in (b"", b"{", b"[]", "不是utf8".encode("gbk")):
            with self.assertRaises(updater.ManifestError):
                updater.parse_manifest(raw)


class CheckAndDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="yys-updater-test-")
        base = self.tmp.name
        self.remote = os.path.join(base, "remote")
        self.local = os.path.join(base, "local")
        os.makedirs(self.remote); os.makedirs(self.local)
        self.server = None

    def tearDown(self):
        if self.server is not None:
            self.server.close()
        self.tmp.cleanup()

    def publish(self, version_text="v1.0.4-beta", **kwargs):
        self.remote_files = kwargs.pop("files")
        raw = manifest_bytes(version_text, self.remote_files, **kwargs)
        write_tree(self.remote, {**self.remote_files, updater.MANIFEST_FILENAME: raw})
        self.remote_raw = raw
        self.server = LocalServer(self.remote)
        return self.server

    def test_available_only_changed_files_and_not_download_unchanged(self):
        old_main = b"print('old main')\n"
        same_png = b"\x89PNG unchanged payload"
        self.local_files = {
            "main.py": old_main,
            "version.py": b'VERSION="v1.0.3-beta"\n',
            "png/same.png": same_png,
            "obsolete/old_only.py": b"old\n",
        }
        write_tree(self.local, self.local_files)
        old_raw = manifest_bytes("v1.0.3-beta", self.local_files)
        with open(os.path.join(self.local, updater.MANIFEST_FILENAME), "wb") as h:
            h.write(old_raw)
        remote_files = {
            "main.py": b"print('new main')\n",
            "version.py": b'VERSION="v1.0.4-beta"\n',
            "png/same.png": same_png,
            "ui/new ui.py": "新增 文件".encode("utf-8"),
        }
        self.publish(files=remote_files, notes=["性能优化", "新增更新器"], removed=["ancient.txt"])
        result = updater.check_for_update(self.server.manifest_url, "v1.0.3-beta", self.local)
        self.assertEqual(result.status, "available", result.message)
        self.assertEqual(result.latest_version, "v1.0.4-beta")
        plan = result.plan
        self.assertEqual([c.path for c in plan.changes],
                         ["main.py", "ui/new ui.py", "version.py"])
        self.assertEqual(plan.deletions, ("obsolete/old_only.py",))
        self.assertEqual(plan.total_bytes,
                         sum(len(remote_files[p]) for p in ("main.py", "ui/new ui.py", "version.py")))
        # Check itself writes nothing and does not request file bodies.
        self.assertEqual(result.manifest.notes, ("性能优化", "新增更新器"))
        self.assertEqual([p for p in self.server.requested if p != "/update_manifest.json"], [])

        stage = os.path.join(self.local, ".update_stage_test")
        events = []
        updater.download_updates(plan, result.manifest, self.server.manifest_url, stage,
                                 progress=events.append)
        requested = [p for p in self.server.requested if p != "/update_manifest.json"]
        self.assertEqual(sorted(requested), ["/main.py", "/ui/new ui.py", "/version.py"])
        self.assertNotIn("/png/same.png", requested)
        self.assertNotIn("/obsolete/old_only.py", requested)
        for rel in ("main.py", "ui/new ui.py", "version.py"):
            with open(os.path.join(stage, *rel.split("/")), "rb") as h:
                self.assertEqual(h.read(), remote_files[rel])
        self.assertTrue(events)
        self.assertEqual(events[-1].overall_done, plan.total_bytes)
        self.assertEqual(events[-1].file_index, events[-1].file_count)
        self.assertTrue(all(e.overall_done <= e.overall_total for e in events))
        self.assertEqual([e.overall_done for e in events], sorted(e.overall_done for e in events))

        changed = updater.apply_update(plan, stage, self.local, manifest_raw=result.manifest.raw)
        self.assertEqual(changed, ["main.py", "ui/new ui.py", "version.py"])
        for rel in remote_files:
            with open(os.path.join(self.local, *rel.split("/")), "rb") as h:
                self.assertEqual(h.read(), remote_files[rel], rel)
        self.assertFalse(os.path.exists(os.path.join(self.local, "obsolete", "old_only.py")))
        self.assertFalse(os.path.exists(os.path.join(self.local, "obsolete")))
        with open(os.path.join(self.local, updater.MANIFEST_FILENAME), "rb") as h:
            self.assertEqual(h.read(), self.remote_raw)
        self.assertFalse(os.path.exists(stage))
        self.assertEqual([n for n in os.listdir(self.local) if n.startswith(".update")], [])
        # 更新后再检查：本地文件已一致，只剩清单已是最新版本。
        result2 = updater.check_for_update(self.server.manifest_url, "v1.0.4-beta", self.local)
        self.assertEqual(result2.status, "up_to_date")

    def test_up_to_date_and_local_ahead(self):
        files = {"main.py": b"m", "version.py": b"v"}
        self.publish(version_text="v1.0.3-beta", files=files)
        write_tree(self.local, files)
        r = updater.check_for_update(self.server.manifest_url, "v1.0.3-beta", self.local)
        self.assertEqual((r.status, r.latest_version), ("up_to_date", "v1.0.3-beta"))
        self.assertIn("已是最新版本", r.message)
        self.assertIsNone(r.plan)
        r2 = updater.check_for_update(self.server.manifest_url, "v1.0.9-beta", self.local)
        self.assertEqual(r2.status, "up_to_date")
        self.assertIn("高于线上版本", r2.message)

    def test_errors_http_404_and_bad_manifest(self):
        r = updater.check_for_update("http://127.0.0.1:9/update_manifest.json", "v1.0.3-beta", self.local, timeout=0.3)
        self.assertEqual(r.status, "error")
        raw = manifest_bytes("v1.0.4-beta", {"main.py": b"m", "version.py": b"v"})
        write_tree(self.remote, {updater.MANIFEST_FILENAME: raw})
        self.server = LocalServer(self.remote)
        r = updater.check_for_update(self.server.manifest_url, "v9.0.0-beta", self.local)
        self.assertEqual(r.status, "up_to_date")
        rewrite_served_file(os.path.join(self.remote, updater.MANIFEST_FILENAME), b"{broken")
        r = updater.check_for_update(self.server.manifest_url, "v1.0.3-beta", self.local)
        self.assertEqual(r.status, "error")
        self.assertIn("JSON", r.message)
        remove_served_file(os.path.join(self.remote, updater.MANIFEST_FILENAME))
        r = updater.check_for_update(self.server.manifest_url, "v1.0.3-beta", self.local)
        self.assertEqual(r.status, "error")
        self.assertIn("404", r.message)

    def test_download_checksum_mismatch_leaves_no_files(self):
        files = {"main.py": b"good main", "version.py": b"good version", "data.bin": b"A" * 200000}
        write_tree(self.remote, files)
        write_tree(self.local, {"main.py": b"old", "version.py": b"old"})
        raw = manifest_bytes("v1.0.4-beta", files)
        with open(os.path.join(self.remote, updater.MANIFEST_FILENAME), "wb") as h:
            h.write(raw)
        # 服务器上实际内容与清单哈希不符
        with open(os.path.join(self.remote, "data.bin"), "wb") as h:
            h.write(b"B" * 200000)
        self.server = LocalServer(self.remote)
        result = updater.check_for_update(self.server.manifest_url, "v1.0.3-beta", self.local)
        self.assertEqual(result.status, "available", result.message)
        stage = os.path.join(self.local, ".update_stage_bad")
        with self.assertRaises(updater.DownloadError) as ctx:
            updater.download_updates(result.plan, result.manifest, self.server.manifest_url, stage)
        self.assertIn("SHA-256", str(ctx.exception))
        self.assertFalse(os.path.exists(stage))
        with open(os.path.join(self.local, "main.py"), "rb") as h:
            self.assertEqual(h.read(), b"old")

    def test_download_error_when_server_file_missing(self):
        self.publish(files={"main.py": b"new main", "version.py": b"new ver"})
        write_tree(self.local, {"main.py": b"old", "version.py": b"old"})
        result = updater.check_for_update(self.server.manifest_url, "v1.0.3-beta", self.local)
        os.remove(os.path.join(self.remote, "main.py"))
        stage = os.path.join(self.local, ".update_stage_missing")
        with self.assertRaises(updater.DownloadError) as ctx:
            updater.download_updates(result.plan, result.manifest, self.server.manifest_url, stage)
        self.assertIn("404", str(ctx.exception))
        self.assertFalse(os.path.exists(stage))


class ApplyRollbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="yys-apply-test-")
        self.base = self.tmp.name
        self.root = os.path.join(self.base, "app")
        os.makedirs(self.root)
        # 更新器要求暂存目录位于程序根目录内（真实控制器也用同盘的隐藏目录）。
        self.stage = os.path.join(self.root, ".update_stage_test")
        os.makedirs(self.stage)

    def tearDown(self):
        self.tmp.cleanup()

    def _change(self, rel, data):
        return (rel, data, updater.FileChange(rel, sha(data), len(data)))

    def test_success_replaces_adds_deletes_and_writes_manifest(self):
        write_tree(self.root, {"a.txt": b"old-a", "dir/old.txt": b"bye", "keep.txt": b"keep"})
        write_tree(self.stage, {"a.txt": b"new-a", "dir/new.txt": b"new-file"})
        c1 = self._change("a.txt", b"new-a")[2]
        c2 = self._change("dir/new.txt", b"new-file")[2]
        plan = updater.UpdatePlan("v1.0.4-beta", (c1, c2), ("dir/old.txt",), c1.size + c2.size)
        raw = manifest_bytes("v1.0.4-beta", {"main.py": b"m", "version.py": b"v"})
        progress = []
        changed = updater.apply_update(plan, self.stage, self.root, manifest_raw=raw,
                                       progress=lambda i, n, rel: progress.append((i, n, rel)))
        self.assertEqual(changed, ["a.txt", "dir/new.txt"])
        self.assertEqual(progress, [(1, 2, "a.txt"), (2, 2, "dir/new.txt")])
        self.assertEqual(open(os.path.join(self.root, "a.txt"), "rb").read(), b"new-a")
        self.assertEqual(open(os.path.join(self.root, "dir", "new.txt"), "rb").read(), b"new-file")
        self.assertFalse(os.path.exists(os.path.join(self.root, "dir", "old.txt")))
        self.assertEqual(open(os.path.join(self.root, "keep.txt"), "rb").read(), b"keep")
        self.assertEqual(open(os.path.join(self.root, updater.MANIFEST_FILENAME), "rb").read(), raw)
        self.assertFalse(os.path.exists(self.stage))
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".update")], [])

    def test_failure_midway_rolls_back_everything(self):
        write_tree(self.root, {"first.txt": b"old-first", "keep.txt": b"keep"})
        write_tree(self.stage, {"first.txt": b"new-first", "brandnew.txt": b"new file",
                                "zzz/blocked.txt": b"cannot place"})
        c1 = self._change("first.txt", b"new-first")[2]
        c2 = self._change("brandnew.txt", b"new file")[2]
        c3 = self._change("zzz/blocked.txt", b"cannot place")[2]
        # 让最后一个目标被目录占用：前两个已替换后才失败，必须回滚。
        os.makedirs(os.path.join(self.root, "zzz", "blocked.txt"))
        old_manifest = b'{"old":"manifest"}\n'
        with open(os.path.join(self.root, updater.MANIFEST_FILENAME), "wb") as h:
            h.write(old_manifest)
        plan = updater.UpdatePlan("v1.0.4-beta", (c1, c2, c3), (), c1.size + c2.size + c3.size)
        with self.assertRaises(updater.InstallError) as ctx:
            updater.apply_update(plan, self.stage, self.root, manifest_raw=b"{}")
        self.assertIn("已恢复", str(ctx.exception))
        self.assertEqual(open(os.path.join(self.root, "first.txt"), "rb").read(), b"old-first")
        self.assertFalse(os.path.exists(os.path.join(self.root, "brandnew.txt")))
        self.assertEqual(open(os.path.join(self.root, "keep.txt"), "rb").read(), b"keep")
        self.assertEqual(open(os.path.join(self.root, updater.MANIFEST_FILENAME), "rb").read(), old_manifest)
        self.assertTrue(os.path.isdir(os.path.join(self.root, "zzz", "blocked.txt")))
        self.assertFalse(os.path.exists(self.stage))
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".update")], [])
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".manifest_")], [])

    def test_bad_staged_checksum_aborts_before_touching_files(self):
        write_tree(self.root, {"a.txt": b"old"})
        write_tree(self.stage, {"a.txt": b"tampered"})
        fc = updater.FileChange("a.txt", sha(b"expected"), len(b"tampered"))
        plan = updater.UpdatePlan("v1.0.4-beta", (fc,), (), fc.size)
        with self.assertRaises(updater.InstallError) as ctx:
            updater.apply_update(plan, self.stage, self.root)
        self.assertIn("校验失败", str(ctx.exception))
        self.assertEqual(open(os.path.join(self.root, "a.txt"), "rb").read(), b"old")
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".update")], [])

    def test_plan_detects_differences_without_writing(self):
        files = {"main.py": b"same", "version.py": b"new-version", "added.bin": b"Z" * 100}
        write_tree(self.root, {"main.py": b"same", "version.py": b"old-version"})
        m = updater.parse_manifest(manifest_bytes("v1.0.4-beta", files))
        plan = updater.plan_update(m, self.root)
        self.assertEqual([c.path for c in plan.changes], ["added.bin", "version.py"])
        self.assertEqual(plan.total_bytes, 100 + len(b"new-version"))
        self.assertEqual(open(os.path.join(self.root, "version.py"), "rb").read(), b"old-version")
        self.assertEqual(sorted(n for n in os.listdir(self.root) if not n.startswith(".update_")),
                         ["main.py", "version.py"])


class ManifestBuilderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="yys-builder-test-")
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "ui"))
        os.makedirs(os.path.join(self.root, "tests"))
        os.makedirs(os.path.join(self.root, "tools"))
        os.makedirs(os.path.join(self.root, "logs"))
        os.makedirs(os.path.join(self.root, ".git"))
        os.makedirs(os.path.join(self.root, "使用文档第一次使用必看"))
        write_tree(self.root, {
            "main.py": b"main v1\n",
            "version.py": b'VERSION = "v1.0.9-beta"\n',
            "ui/app.py": b"app\n",
            "ui/.hidden.py": b"hidden still shipped\n",
            "ui/old.py": b"to be removed later\n",
            ".gitignore": b"logs/\n",
            "README.md": "说明\n".encode("utf-8"),
            "使用文档第一次使用必看/更新日志.txt": (
                "YYS-AUTO-OPT 更新日志\n\nV1.0.9-beta\t(2026年12月17日)\n新增自动更新\n只下载差异文件\n\n"
                "V1.0.8-beta\t(2026年12月10日)\n旧内容\n"
            ).encode("utf-8"),
            "使用文档第一次使用必看/模板 中文.png": b"\x89PNGdata",
            # 以下全部不应进入发行清单
            "config.json": b"{}", "usage_records.json": b"{}", "HANDOFF.md": b"notes",
            "tests/test_x.py": b"test", "tools/build.py": b"tool",
            "logs/x.log": b"log", ".git/config": b"git", ".vscode/settings.json": b"{}",
            "ui/__pycache__/app.cpython-314.pyc": b"pyc", "ui/app.pyc": b"pyc",
            "debug.log": b"log", "draft.tmp": b"tmp", ".update_stage_x/a.py": b"tmp update",
        })

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_manifest_includes_release_files_only_and_tracks_removed(self):
        old_version = version.VERSION
        version.VERSION = "v1.0.9-beta"
        try:
            output = os.path.join(self.root, updater.MANIFEST_FILENAME)
            first = builder.build_manifest(self.root, published_at="2026-12-17T08:00:00Z")
            builder.write_manifest(first, output)
            self.assertEqual(first["version"], "v1.0.9-beta")
            self.assertEqual(first["notes"], ["新增自动更新", "只下载差异文件"])
            self.assertEqual(first["files"].keys(), {
                ".gitignore", "README.md", "main.py", "ui/.hidden.py", "ui/app.py", "ui/old.py",
                "version.py", "使用文档第一次使用必看/更新日志.txt", "使用文档第一次使用必看/模板 中文.png",
            })
            self.assertEqual(first["removed"], [])
            parsed = updater.parse_manifest(open(output, "rb").read())
            self.assertEqual(len(parsed.files), 9)
            self.assertEqual(parsed.files["main.py"].sha256, sha(b"main v1\n"))

            # 下一版：改一个文件、删一个文件、新增一个文件、更新日志新增条目。
            write_tree(self.root, {
                "main.py": b"main v2\n",
                "ui/new.py": b"brand new\n",
                "使用文档第一次使用必看/更新日志.txt": (
                    "YYS-AUTO-OPT 更新日志\n\nV1.0.10-beta\t(2026年12月18日)\n改进更新界面\n\n"
                    "V1.0.9-beta\t(2026年12月17日)\n新增自动更新\n"
                ).encode("utf-8"),
            })
            os.remove(os.path.join(self.root, "ui/old.py"))
            version.VERSION = "v1.0.10-beta"
            second = builder.build_manifest(self.root, published_at="2026-12-18T08:00:00Z")
            builder.write_manifest(second, output)
            self.assertEqual(second["notes"], ["改进更新界面"])
            self.assertNotIn("ui/old.py", second["files"])
            self.assertIn("ui/new.py", second["files"])
            self.assertEqual(second["removed"], ["ui/old.py"])
            parsed2 = updater.parse_manifest(open(output, "rb").read())
            self.assertEqual(parsed2.version, "v1.0.10-beta")
            self.assertEqual(parsed2.removed, ("ui/old.py",))
            # 旧清单的已删除文件若重新加回，不再留在 removed。
            write_tree(self.root, {"ui/old.py": b"back again\n"})
            third = builder.build_manifest(self.root, published_at="2026-12-19T08:00:00Z")
            self.assertIn("ui/old.py", third["files"])
            self.assertNotIn("ui/old.py", third["removed"])
        finally:
            version.VERSION = old_version

    def test_build_requires_notes(self):
        old_version = version.VERSION
        version.VERSION = "v1.0.9-beta"
        try:
            os.remove(os.path.join(self.root, "使用文档第一次使用必看", "更新日志.txt"))
            with self.assertRaises(ValueError):
                builder.build_manifest(self.root)
            data = builder.build_manifest(self.root, notes="自定义说明\n第二行")
            self.assertEqual(data["notes"], ["自定义说明", "第二行"])
        finally:
            version.VERSION = old_version


if __name__ == "__main__":
    unittest.main(verbosity=2)
