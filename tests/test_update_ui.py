# -*- coding: utf-8 -*-
"""真实 Tk 界面的更新功能冒烟测试（不联网、不写入真实运行配置）。"""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from tkinter import ttk
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ["YYS_AUTO_OPT_SKIP_AUTO_UPDATE"] = "1"

import paths  # noqa: E402
import updater  # noqa: E402
import version  # noqa: E402
from ui import update_ui  # noqa: E402
from ui.app import AutoClickerUI  # noqa: E402


class _SilentHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


def all_widgets(widget):
    out = [widget]
    for child in widget.winfo_children():
        out.extend(all_widgets(child))
    return out


class UpdateUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="yys-ui-test-")
        config = {
            "last_tab": 1,
            "tabs": {"1": {"tab_name": "设备1", "preset": "困28单人", "target_count": "200",
                            "match_workers": "4", "threshold": "0.8", "preset_thresholds": {},
                            "device": ""}},
        }
        cls.config_path = os.path.join(cls.tmp.name, "config.json")
        with open(cls.config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False)
        cls.usage_path = os.path.join(cls.tmp.name, "usage_records.json")
        with open(cls.usage_path, "w", encoding="utf-8") as f:
            f.write("{}")
        cls.orig_config, cls.orig_usage = paths.CONFIG_FILE, paths.USAGE_RECORDS_FILE
        paths.CONFIG_FILE, paths.USAGE_RECORDS_FILE = cls.config_path, cls.usage_path
        # 不在测试里拉起真实 adb 子进程；其余界面代码全部为真实对象。
        cls.orig_setup_devices = AutoClickerUI._setup_all_devices
        AutoClickerUI._setup_all_devices = lambda self: None
        cls.root = tk.Tk()
        cls.root.withdraw()
        cls.app = AutoClickerUI(cls.root)
        cls.root.update()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.root.destroy()
        except tk.TclError:
            pass
        AutoClickerUI._setup_all_devices = cls.orig_setup_devices
        paths.CONFIG_FILE, paths.USAGE_RECORDS_FILE = cls.orig_config, cls.orig_usage
        os.environ.pop("YYS_AUTO_OPT_SKIP_AUTO_UPDATE", None)
        cls.tmp.cleanup()

    def test_title_uses_central_version(self):
        self.assertEqual(self.root.title(), f"YYS-AUTO-OPT {version.VERSION}")
        self.assertEqual(self.root.title(), "YYS-AUTO-OPT v1.0.3-beta")

    def test_about_shows_branch_identity_only(self):
        self.app._show_about()
        self.root.update()
        tops = [w for w in all_widgets(self.root) if isinstance(w, tk.Toplevel) and w.title() == "关于"]
        self.assertEqual(len(tops), 1)
        top = tops[0]
        texts = []
        for w in all_widgets(top):
            try:
                text = w.cget("text")
            except Exception:
                continue
            if text:
                texts.append(str(text))
        self.assertIn("YYS-AUTO-OPT  v1.0.3-beta", texts)
        self.assertIn("本分支作者", texts)
        self.assertIn(version.AUTHOR, texts)
        self.assertIn("XieJinH", texts)
        self.assertTrue(any("github.com/XieJinH/YYS-AUTO-OPT" in t for t in texts))
        self.assertIn("检查更新", texts)
        self.assertFalse(any("凌ling" in t or "凌ling妻" in t for t in texts))
        self.assertFalse(any("Trae" in t for t in texts))
        self.assertFalse(any("1.0.2" in t for t in texts))
        top.grab_release()
        top.destroy()
        self.root.update()

    def test_update_panel_initial_state_and_menu(self):
        ctl = self.app.update_controller
        # 各测试共用同一个 Tk 实例，这里先恢复到刚启动时的状态。
        ctl._available = None
        ctl._checking = False
        ctl._updating = False
        ctl.status_var.set("尚未检查更新")
        ctl.detail_var.set(f"当前版本 {version.VERSION}，启动后会自动检查 GitHub 上的更新清单。")
        ctl._refresh_buttons()
        self.assertEqual(ctl.status_var.get(), "尚未检查更新")
        self.assertIn(version.VERSION, ctl.detail_var.get())
        self.assertEqual(str(self.app.settings_tab.check_update_btn["state"]), "normal")
        self.assertEqual(str(self.app.settings_tab.install_update_btn["state"]), "disabled")
        root_menu = self.root.nametowidget(str(self.root["menu"]))
        help_idx = next(i for i in range(root_menu.index("end") + 1)
                        if root_menu.type(i) == "cascade" and "帮助" in root_menu.entrycget(i, "label"))
        help_menu = self.root.nametowidget(root_menu.entrycget(help_idx, "menu"))
        labels = [help_menu.entrycget(i, "label") for i in range(help_menu.index("end") + 1)
                  if help_menu.type(i) != "separator"]
        self.assertIn("检查更新", labels)
        self.assertIn("关于 YYS-AUTO-OPT", labels)
        # 自动检查可被测试环境变量关闭
        self.assertIsNone(ctl._auto_job)

    def test_up_to_date_and_error_handlers(self):
        ctl = self.app.update_controller
        ctl._checking = True
        with mock.patch.object(update_ui.messagebox, "showinfo") as info, \
                mock.patch.object(update_ui.messagebox, "showwarning") as warn:
            ctl._manual_check = False
            ctl._handle_check_done(updater.UpdateCheck("up_to_date", version.VERSION, version.VERSION, message="已是最新版本（v1.0.3-beta）"))
            self.assertEqual(ctl.status_var.get(), "已是最新版本（v1.0.3-beta）")
            self.assertIn("已是最新", ctl.detail_var.get())
            self.assertIsNone(ctl._available)
            self.assertEqual(str(self.app.settings_tab.install_update_btn["state"]), "disabled")
            self.assertFalse(info.called)

            ctl._checking = True
            ctl._manual_check = False
            ctl._handle_check_done(updater.UpdateCheck("error", version.VERSION, message="服务器返回 HTTP 404"))
            self.assertEqual(ctl.status_var.get(), "检查更新失败")
            self.assertIn("HTTP 404", ctl.detail_var.get())
            self.assertFalse(warn.called)

            info.reset_mock(); warn.reset_mock()
            ctl._manual_check = True
            ctl._handle_check_done(updater.UpdateCheck("up_to_date", version.VERSION, version.VERSION, message="已是最新版本（v1.0.3-beta）"))
            self.assertTrue(info.called)
            ctl._checking = True
            ctl._manual_check = True
            ctl._handle_check_done(updater.UpdateCheck("error", version.VERSION, message="服务器返回 HTTP 404"))
            self.assertTrue(warn.called)

    def test_available_handler_only_prompts_and_cancel_does_not_install(self):
        ctl = self.app.update_controller
        files = {"main.py": updater.FileEntry("a" * 64, 10), "version.py": updater.FileEntry("b" * 64, 20)}
        manifest = updater.Manifest("v9.9.9-beta", "2026-12-17T00:00:00Z", ("测试说明一", "测试说明二"), files)
        plan = updater.UpdatePlan("v9.9.9-beta", (updater.FileChange("main.py", "a" * 64, 10),), (), 10, version.VERSION)
        with open(self.config_path, "rb") as f:
            config_before = f.read()
        # 自动检查拿到 available 结果时：只能弹确认框，不能启动任何安装线程。
        with mock.patch.object(ctl, "install_available") as install_called, \
                mock.patch.object(ctl, "_spawn") as spawn_called:
            ctl._checking = True
            ctl._manual_check = False
            ctl._handle_check_done(updater.UpdateCheck("available", version.VERSION, "v9.9.9-beta", manifest, plan))
            self.addCleanup(ctl.dismiss_available_dialog)
            self.root.update()
            self.assertFalse(install_called.called, "检查到新版本时绝不能绕过确认直接安装")
            self.assertFalse(spawn_called.called, "弹确认框阶段不应启动下载/替换线程")
            self.assertIn("检测到新版本 v9.9.9-beta", ctl.status_var.get())
            self.assertIn("等待确认", ctl.status_var.get())
            self.assertIn("点击「确认更新」后才会安装", ctl.detail_var.get())
            self.assertFalse(ctl._updating)
            self.assertIsNone(ctl._staging_dir)
            self.assertEqual(str(self.app.settings_tab.install_update_btn["state"]), "normal")
            self.assertIsNotNone(ctl._available_dialog)
            dialog = ctl._available_dialog
            self.assertEqual(dialog.top.title(), "检测到新版本")
            texts = []
            for w in all_widgets(dialog.top):
                try:
                    t = w.cget("text")
                except Exception:
                    continue
                if t:
                    texts.append(str(t))
            self.assertTrue(any("检测到新版本 v9.9.9-beta" in t for t in texts))
            self.assertTrue(any("测试说明一" in t for t in texts))
            self.assertTrue(any("只需下载 1 个有变化的文件" in t for t in texts))
            self.assertIn("是否立即更新？", texts)
            self.assertIn("确认更新", texts)
            self.assertIn("取消", texts)
            self.assertNotIn("立即更新", texts)
            self.assertNotIn("稍后再说", texts)
            self.assertEqual(dialog.confirm_btn.cget("text"), "确认更新")
            self.assertEqual(dialog.cancel_btn.cget("text"), "取消")
            # 点「取消」等价于下面调用；只是关闭提示，不安装、不改配置。
            ctl.dismiss_available_dialog()
            self.root.update()
            self.assertIsNone(ctl._available_dialog)
            self.assertFalse(install_called.called)
            self.assertFalse(spawn_called.called)
            self.assertFalse(ctl._updating)
            with open(self.config_path, "rb") as f:
                self.assertEqual(f.read(), config_before)
        # 取消后仍然记得有可用更新；只有用户之后在设置页主动点「立即更新」才安装。
        self.assertEqual(str(self.app.settings_tab.install_update_btn["state"]), "normal")
        with mock.patch.object(update_ui.messagebox, "showinfo"):
            ctl._manual_check = False
            ctl._checking = True
            ctl._handle_check_done(updater.UpdateCheck("up_to_date", version.VERSION, version.VERSION, message="已是最新版本（v1.0.3-beta）"))
        self.assertEqual(str(self.app.settings_tab.install_update_btn["state"]), "disabled")

    def test_running_tasks_block_install(self):
        ctl = self.app.update_controller
        # 直接设置可用状态与一个“运行中”的假标签，确认不会进入下载/替换。
        plan = updater.UpdatePlan("v9.9.9-beta", (), (), 0, version.VERSION)
        manifest = updater.Manifest("v9.9.9-beta", "", (), {"main.py": updater.FileEntry("a" * 64, 1)})
        ctl._available = (manifest, plan)
        self.app.tabs[0].running = True
        try:
            with mock.patch.object(update_ui.messagebox, "showinfo") as info, \
                    mock.patch.object(ctl, "_spawn") as spawn:
                ctl.install_available()
                self.assertTrue(info.called)
                self.assertIn("有任务正在运行", info.call_args.args[1])
                self.assertFalse(spawn.called)
                self.assertFalse(ctl._updating)
                self.assertIsNone(ctl._staging_dir)
        finally:
            self.app.tabs[0].running = False
            ctl._available = None

    def test_format_helpers(self):
        self.assertEqual(update_ui.format_size(0), "0 B")
        self.assertEqual(update_ui.format_size(1023), "1023 B")
        self.assertEqual(update_ui.format_size(1024), "1.0 KB")
        self.assertEqual(update_ui.format_size(5 * 1024 * 1024), "5.0 MB")
        m = updater.Manifest("v1", "", ("修复 A", "· 新增 B"), {"main.py": updater.FileEntry("a" * 64, 1)})
        self.assertEqual(update_ui.format_notes(m), "· 修复 A\n· 新增 B")
        m2 = updater.Manifest("v1", "", (), {"main.py": updater.FileEntry("a" * 64, 1)})
        self.assertIn("没有附带", update_ui.format_notes(m2))

    def test_real_async_check_only_prompts_and_cancel_changes_nothing(self):
        """走真实 请求→后台线程→队列→主线程 回调：只弹确认框，不下载、不替换。"""
        ctl = self.app.update_controller
        base = os.path.join(self.tmp.name, "async-check")
        remote = os.path.join(base, "remote")
        local = os.path.join(base, "local")
        os.makedirs(remote); os.makedirs(local)
        new_files = {"main.py": b"print('new main')\n", "version.py": b'VERSION = "v9.9.9-beta"\n'}
        old_files = {"main.py": b"print('old main')\n", "version.py": b'VERSION = "v1.0.3-beta"\n'}
        for rel, data in old_files.items():
            with open(os.path.join(local, rel), "wb") as f:
                f.write(data)
        manifest_obj = {
            "schema": 1, "version": "v9.9.9-beta", "published_at": "2026-12-17T00:00:00Z",
            "notes": ["测试用新版本，仅验证确认框"],
            "files": {rel: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                      for rel, data in new_files.items()},
            "removed": [],
        }
        with open(os.path.join(remote, "update_manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest_obj, f)
        handler = functools.partial(_SilentHandler, directory=remote)
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        orig_url, orig_root_dir = ctl.manifest_url, ctl.root_dir
        ctl.manifest_url = f"http://127.0.0.1:{httpd.server_address[1]}/update_manifest.json"
        ctl.root_dir = local
        ctl._available = None
        ctl._checking = False
        ctl._updating = False
        ctl.status_var.set("尚未检查更新")
        ctl._refresh_buttons()
        try:
            with mock.patch.object(ctl, "install_available") as install_called, \
                    mock.patch.object(ctl, "_spawn", wraps=ctl._spawn) as spawn_called:
                ctl.request_check(manual=False)
                deadline = time.time() + 8
                while ctl._available_dialog is None and time.time() < deadline:
                    self.root.update()
                    time.sleep(0.02)
                self.assertIsNotNone(ctl._available_dialog, f"确认框未出现，状态：{ctl.status_var.get()} / {ctl.detail_var.get()}")
                for _ in range(10):  # 再泵一小段时间，确认没有后续自动安装
                    self.root.update()
                    time.sleep(0.03)
                dialog = ctl._available_dialog
                self.assertEqual(dialog.top.title(), "检测到新版本")
                self.assertIn("检测到新版本 v9.9.9-beta", ctl.status_var.get())
                self.assertIn("等待确认", ctl.status_var.get())
                # 只启动过一次检查线程；没有第二次下载/安装线程。
                self.assertEqual(spawn_called.call_count, 1)
                self.assertFalse(install_called.called)
                self.assertFalse(ctl._updating)
                self.assertIsNone(ctl._staging_dir)
                texts = []
                for w in all_widgets(dialog.top):
                    try:
                        t = w.cget("text")
                    except Exception:
                        continue
                    if t:
                        texts.append(str(t))
                self.assertIn("是否立即更新？", texts)
                self.assertIn("确认更新", texts)
                self.assertIn("取消", texts)
                # 以下全部保持原样：两个本地文件没有被改写，没有暂存/备份目录。
                # （测试共用 Tk 根窗口，root.update() 会处理标签切换保存 last_tab 等正常事件，
                #   所以这里不断言测试配置文件的字节；提示阶段不改文件的断言见上一个用例。）
                for rel, data in old_files.items():
                    with open(os.path.join(local, rel), "rb") as f:
                        self.assertEqual(f.read(), data)
                self.assertEqual(sorted(os.listdir(local)), ["main.py", "version.py"])
                self.assertFalse(any(n.startswith(".update") for n in os.listdir(ctl.root_dir)))
                self.assertFalse(any(n.startswith(".update") for n in os.listdir(ROOT)))
                # 真正点击「取消」按钮命令：关闭提示，仍不安装、不改文件。
                dialog.cancel_btn.invoke()
                self.root.update()
                self.assertIsNone(ctl._available_dialog)
                self.assertFalse(install_called.called)
                self.assertEqual(spawn_called.call_count, 1)
                self.assertFalse(ctl._updating)
                for rel, data in old_files.items():
                    with open(os.path.join(local, rel), "rb") as f:
                        self.assertEqual(f.read(), data)
                self.assertEqual(sorted(os.listdir(local)), ["main.py", "version.py"])
        finally:
            ctl.dismiss_available_dialog()
            ctl.manifest_url, ctl.root_dir = orig_url, orig_root_dir
            ctl._available = None
            ctl._checking = False
            ctl._updating = False
            ctl._refresh_buttons()
            httpd.shutdown(); httpd.server_close(); thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
