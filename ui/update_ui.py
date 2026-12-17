"""软件更新界面：启动只检查并弹窗询问；用户确认后才增量下载、安装并自动重启。

网络、哈希和文件替换都在后台线程执行（见 :mod:`updater`）；工作线程只往
``queue.Queue`` 放事件，由主线程定时取出并更新 Tk 控件，避免跨线程操作 Tk。
"""

from __future__ import annotations

import os
import queue
import shutil
import tempfile
import threading
import time
import tkinter as tk
import traceback
from tkinter import messagebox, ttk

import paths
import updater
import version
from adb import get_gui_logger

gui_logger = get_gui_logger()

AUTO_CHECK_DELAY_MS = 1500
POLL_INTERVAL_MS = 60
RESTART_DELAY_MS = 1000


def format_size(num_bytes: int) -> str:
    """把字节数格式化为人类可读的大小。"""
    size = float(max(0, int(num_bytes)))
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB"):
        size /= 1024.0
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} GB"


def format_notes(manifest: updater.Manifest) -> str:
    """把发布说明整理成弹窗里的多行文本。"""
    if not manifest.notes:
        return "本次更新没有附带文字说明。"
    lines = []
    for note in manifest.notes:
        lines.append(note if note.startswith(("·", "-", "•")) else f"· {note}")
    return "\n".join(lines)


class UpdateAvailableDialog:
    """检测到新版本时的模态确认框：只询问是否更新，绝不在这里直接安装。

    「确认更新」才调用 ``controller.install_available()``；点「取消」、右上角关闭
    或按 Esc 都只是关闭提示，不下载、不改文件、不重启。
    """

    def __init__(self, controller: "UpdateController", manifest: updater.Manifest,
                 plan: updater.UpdatePlan):
        self.controller = controller
        self.top = tk.Toplevel(controller.root)
        self.top.title("检测到新版本")
        self.top.transient(controller.root)
        self.top.resizable(False, False)
        if paths.ICON_PATH:
            try:
                self.top.iconbitmap(paths.ICON_PATH)
            except tk.TclError:
                pass
        self.top.protocol("WM_DELETE_WINDOW", controller.dismiss_available_dialog)

        body = ttk.Frame(self.top, padding=(24, 18, 24, 16))
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            body, text=f"检测到新版本 {manifest.version}",
            font=("Microsoft YaHei", 14, "bold"),
        ).pack(anchor=tk.W)
        ttk.Label(
            body,
            text=f"当前版本 {version.VERSION}    →    最新版本 {manifest.version}",
            font=("Microsoft YaHei", 9), foreground="#666666",
        ).pack(anchor=tk.W, pady=(5, 10))
        ttk.Separator(body, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=(0, 10))

        ttk.Label(body, text="更新说明", font=("Microsoft YaHei", 9, "bold")).pack(anchor=tk.W)
        ttk.Label(
            body, text=format_notes(manifest), wraplength=440,
            justify=tk.LEFT, font=("Microsoft YaHei", 9),
        ).pack(anchor=tk.W, fill=tk.X, pady=(4, 12))

        if plan.changes:
            summary = (
                f"增量更新：只需下载 {plan.changed_count} 个有变化的文件，"
                f"共 {format_size(plan.total_bytes)}；其余文件保持不动。"
            )
        else:
            summary = "本地文件内容已与线上版本一致，无需重新下载。"
        if plan.deletions:
            summary += f"\n同时清理 {plan.deleted_count} 个已废弃的旧文件。"
        ttk.Label(
            body, text=summary, wraplength=440, justify=tk.LEFT,
            font=("Microsoft YaHei", 9), foreground="#1f6f43",
        ).pack(anchor=tk.W)

        ttk.Label(
            body, text="是否立即更新？", font=("Microsoft YaHei", 10, "bold"),
        ).pack(anchor=tk.W, pady=(12, 0))
        ttk.Label(
            body, text="只有点击「确认更新」才会下载并安装；点击「取消」不会改动任何文件。",
            wraplength=440, justify=tk.LEFT, font=("Microsoft YaHei", 8),
            foreground="#666666",
        ).pack(anchor=tk.W, pady=(3, 0))

        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(14, 0))
        self.cancel_btn = ttk.Button(buttons, text="取消", width=12,
                                     command=controller.dismiss_available_dialog)
        self.cancel_btn.pack(side=tk.RIGHT)
        self.confirm_btn = ttk.Button(buttons, text="确认更新", width=12,
                                      command=controller.install_available)
        self.confirm_btn.pack(side=tk.RIGHT, padx=(0, 8))
        self.top.bind("<Escape>", lambda _event: controller.dismiss_available_dialog())

        controller.app._center_dialog(self.top)
        self.top.grab_set()
        # 保守默认：焦点在「取消」，误按回车/空格不会触发安装。
        self.cancel_btn.focus_set()

    def destroy(self) -> None:
        try:
            self.top.grab_release()
        except tk.TclError:
            pass
        try:
            self.top.destroy()
        except tk.TclError:
            pass


class UpdateProgressDialog:
    """更新进度窗口。更新进行中不允许关闭，失败后显示原因并允许关闭。"""

    def __init__(self, controller: "UpdateController", target_version: str):
        self.controller = controller
        self.top = tk.Toplevel(controller.root)
        self.top.title("正在更新 YYS-AUTO-OPT")
        self.top.transient(controller.root)
        self.top.resizable(False, False)
        if paths.ICON_PATH:
            try:
                self.top.iconbitmap(paths.ICON_PATH)
            except tk.TclError:
                pass
        self._allow_close = False
        self._closed = False
        self.top.protocol("WM_DELETE_WINDOW", self.close)

        body = ttk.Frame(self.top, padding=(24, 18, 24, 16))
        body.pack(fill=tk.BOTH, expand=True)
        self.heading_var = tk.StringVar(master=self.top, value=f"正在更新到 {target_version}")
        self.detail_var = tk.StringVar(master=self.top, value="正在准备增量更新...")
        self.percent_var = tk.StringVar(master=self.top, value="0%")

        ttk.Label(body, textvariable=self.heading_var,
                  font=("Microsoft YaHei", 12, "bold")).pack(anchor=tk.W)
        ttk.Label(body, textvariable=self.detail_var, wraplength=420,
                  justify=tk.LEFT, font=("Microsoft YaHei", 9)).pack(
            anchor=tk.W, fill=tk.X, pady=(6, 10))
        self.bar = ttk.Progressbar(body, orient=tk.HORIZONTAL, length=420,
                                   mode="determinate", maximum=100.0)
        self.bar.pack(fill=tk.X)
        ttk.Label(body, textvariable=self.percent_var,
                  font=("Microsoft YaHei", 8), foreground="#666666").pack(
            anchor=tk.E, pady=(3, 0))
        self.close_btn = ttk.Button(body, text="关闭", width=10, state=tk.DISABLED,
                                    command=self.close)
        self.close_btn.pack(anchor=tk.E, pady=(10, 0))

        controller.app._center_dialog(self.top)
        self.top.grab_set()

    def set_progress(self, percent: float, heading: str | None = None,
                     detail: str | None = None) -> None:
        if self._closed:
            return
        if heading is not None:
            self.heading_var.set(heading)
        if detail is not None:
            self.detail_var.set(detail)
        value = max(0.0, min(100.0, float(percent)))
        self.bar["value"] = value
        self.percent_var.set(f"{int(round(value))}%")

    def show_error(self, heading: str, detail: str) -> None:
        """更新/重启失败：显示原因并允许用户关闭窗口。"""
        self._allow_close = True
        self.set_progress(self.bar["value"], heading, detail)
        if not self._closed:
            self.close_btn.config(state=tk.NORMAL)

    def close(self) -> None:
        if not self._allow_close or self._closed:
            return
        self._closed = True
        try:
            self.top.grab_release()
        except tk.TclError:
            pass
        try:
            self.top.destroy()
        except tk.TclError:
            pass
        self.controller._on_progress_closed(self)


class UpdateController:
    """自动检查、手动检查与安装更新的界面控制器。"""

    def __init__(self, app, manifest_url: str | None = None):
        self.app = app
        self.root = app.root
        self.root_dir = os.path.dirname(os.path.abspath(paths.__file__))
        self.manifest_url = manifest_url or updater.get_manifest_url()

        self.status_var = tk.StringVar(master=self.root, value="尚未检查更新")
        self.detail_var = tk.StringVar(
            master=self.root,
            value=f"当前版本 {version.VERSION}，启动后会自动检查 GitHub 上的更新清单。",
        )
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._poll_job = None
        self._auto_job = None
        self._restart_job = None
        self._prompt_job = None
        self._checking = False
        self._updating = False
        self._closed = False
        self._manual_check = False
        self._available: tuple[updater.Manifest, updater.UpdatePlan] | None = None
        self._available_dialog: UpdateAvailableDialog | None = None
        self._progress_dialog: UpdateProgressDialog | None = None
        self._check_buttons: list = []
        self._install_buttons: list = []
        self._target_version = ""
        self._staging_dir: str | None = None

    # ---------------------------- 控件注册与状态 ----------------------------

    def register_check_button(self, button) -> None:
        self._check_buttons.append(button)
        self._refresh_buttons()

    def register_install_button(self, button) -> None:
        self._install_buttons.append(button)
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        busy = self._checking or self._updating or self._closed
        check_state = tk.DISABLED if busy else tk.NORMAL
        install_state = (
            tk.NORMAL if (self._available is not None and not busy) else tk.DISABLED
        )
        for button in self._check_buttons:
            try:
                button.config(state=check_state)
            except tk.TclError:
                pass
        for button in self._install_buttons:
            try:
                button.config(state=install_state)
            except tk.TclError:
                pass

    def is_install_in_progress(self) -> bool:
        """更新正在安装或等待自动重启期间，阻止主窗口被关闭。"""
        return self._updating

    # ---------------------------- 自动/手动检查 ----------------------------

    def schedule_auto_check(self, delay_ms: int | None = None) -> None:
        """启动后延时检查一次。测试可用环境变量关闭自动联网。"""
        if self._closed:
            return
        if os.environ.get(updater.SKIP_AUTO_CHECK_ENV) == "1":
            gui_logger.info("[更新] 已通过环境变量跳过启动自动检查")
            return
        delay = AUTO_CHECK_DELAY_MS if delay_ms is None else max(0, int(delay_ms))
        try:
            self._auto_job = self.root.after(delay, self._run_auto_check)
        except tk.TclError:
            self._auto_job = None

    def _run_auto_check(self) -> None:
        self._auto_job = None
        if not self._closed:
            self.request_check(manual=False)

    def check_now(self) -> None:
        """设置页「检查更新」与帮助菜单「检查更新」的入口。"""
        self.request_check(manual=True)

    def request_check(self, manual: bool = True) -> None:
        """发起一次后台检查；结果通过队列回到主线程。"""
        if self._closed or self._checking or self._updating:
            return
        self._checking = True
        self._manual_check = bool(manual)
        self.status_var.set("正在检查更新...")
        self.detail_var.set(f"正在读取更新清单（当前版本 {version.VERSION}）。")
        self._refresh_buttons()
        gui_logger.info(f"[更新] 开始检查更新（{'手动' if manual else '启动自动'}）")
        url = self.manifest_url
        root_dir = self.root_dir
        current = version.VERSION

        def work() -> None:
            try:
                result = updater.check_for_update(
                    manifest_url=url, current_version=current, root=root_dir
                )
            except Exception as exc:  # 后台线程绝不能把异常抛给 Tk
                result = updater.UpdateCheck(
                    "error", current,
                    message=f"{type(exc).__name__}: {exc}",
                )
            self._queue.put(("check_done", result))

        self._spawn(work)

    def _handle_check_done(self, result: updater.UpdateCheck) -> None:
        self._checking = False
        self._worker = None
        manual = self._manual_check
        if result.status == "available" and result.manifest is not None and result.plan is not None:
            # 只记录可用更新并弹出确认框，等待用户选择；这里绝不调用 install_available()。
            manifest, plan = result.manifest, result.plan
            self._available = (manifest, plan)
            self.status_var.set(f"检测到新版本 {manifest.version}（当前 {version.VERSION}），等待确认")
            detail = (
                f"增量更新：需下载 {plan.changed_count} 个有变化的文件，"
                f"共 {format_size(plan.total_bytes)}"
            )
            if plan.deletions:
                detail += f"，并清理 {plan.deleted_count} 个已废弃文件"
            detail += "；点击「确认更新」后才会安装并自动重启。"
            self.detail_var.set(detail)
            gui_logger.info(
                f"[更新] 检测到新版本 {manifest.version}：将下载 {plan.changed_count} 个文件，"
                f"{plan.total_bytes} 字节，清理 {plan.deleted_count} 个旧文件；等待用户确认"
            )
            self._refresh_buttons()
            self._show_available_dialog()
            return

        if result.status == "up_to_date":
            self._available = None
            self.dismiss_available_dialog()
            self.status_var.set(result.message or f"已是最新版本（{version.VERSION}）")
            stamp = time.strftime("%H:%M:%S")
            self.detail_var.set(
                f"{result.message or '已是最新版本'} · 上次检查 {stamp} · 线上版本 {result.latest_version}"
            )
            self._refresh_buttons()
            gui_logger.info(f"[更新] {result.message or '已是最新版本'}")
            if manual:
                messagebox.showinfo(
                    "检查更新",
                    f"{result.message or '已是最新版本'}。\n\n"
                    f"当前版本：{version.VERSION}\n线上版本：{result.latest_version}",
                    parent=self.root,
                )
            return

        # 检查失败：保留原版本，不影响程序其余功能。
        self._available = None
        self.dismiss_available_dialog()
        message = result.message or "未知错误"
        self.status_var.set("检查更新失败")
        self.detail_var.set(f"{message}（当前版本 {version.VERSION}）")
        self._refresh_buttons()
        gui_logger.error(f"[更新] 检查失败：{message}")
        if manual:
            messagebox.showwarning(
                "检查更新",
                f"检查更新失败：\n{message}\n\n当前版本仍为 {version.VERSION}，可稍后重试。",
                parent=self.root,
            )

    def _show_available_dialog(self) -> None:
        if self._closed or self._updating or self._available is None:
            return
        if self._available_dialog is not None:
            return
        # 其他模态框（关于/重命名等）占用 grab 时稍后再弹，避免抢焦点失败。
        if self.root.grab_current() is not None:
            self._schedule_prompt_retry()
            return
        manifest, plan = self._available
        try:
            self._available_dialog = UpdateAvailableDialog(self, manifest, plan)
        except tk.TclError as exc:
            gui_logger.error(f"[更新] 无法显示更新提示：{exc}")
            self._available_dialog = None
            self.detail_var.set(f"检测到新版本 {manifest.version}（等待确认），请到设置页「软件更新」点击「立即更新」。")

    def _schedule_prompt_retry(self, delay_ms: int = 600) -> None:
        if self._prompt_job is not None or self._closed:
            return
        try:
            self._prompt_job = self.root.after(delay_ms, self._retry_prompt)
        except tk.TclError:
            self._prompt_job = None

    def _retry_prompt(self) -> None:
        self._prompt_job = None
        if not self._closed and self._available is not None and not self._updating:
            if self._available_dialog is not None:
                return
            if self.root.grab_current() is not None:
                self._schedule_prompt_retry()
            else:
                self._show_available_dialog()

    def dismiss_available_dialog(self) -> None:
        dialog = self._available_dialog
        self._available_dialog = None
        if dialog is not None:
            dialog.destroy()

    # ---------------------------- 安装更新 ----------------------------

    def install_available(self) -> None:
        """安装已经检查到的可用更新。

        只由用户明确点击提示框「确认更新」或设置页「立即更新」时调用；
        自动检查流程绝不调用这里。取消提示不会进入本方法。
        """
        if self._closed or self._checking or self._updating:
            return
        if self._available is None:
            self.request_check(manual=True)
            return
        running = [
            tab.tab_name for tab in getattr(self.app, "tabs", [])
            if getattr(tab, "running", False)
        ]
        if running:
            messagebox.showinfo(
                "暂时无法更新",
                f"有任务正在运行（{'、'.join(running)}）。\n"
                "请先点击「停止」，等任务停止后再点击「立即更新」。",
                parent=self._available_dialog.top if self._available_dialog else self.root,
            )
            return
        manifest, plan = self._available
        self.dismiss_available_dialog()
        try:
            self._staging_dir = tempfile.mkdtemp(prefix=".update_stage_", dir=self.root_dir)
        except OSError as exc:
            gui_logger.error(f"[更新] 无法创建更新暂存目录：{exc}")
            self.status_var.set("更新失败")
            self.detail_var.set(f"无法创建更新暂存目录：{exc}")
            messagebox.showerror(
                "更新失败",
                f"无法在程序目录创建更新暂存目录：\n{exc}\n\n当前版本仍为 {version.VERSION}。",
                parent=self.root,
            )
            return

        self._updating = True
        self._target_version = manifest.version
        self.status_var.set(f"正在更新到 {manifest.version}...")
        self.detail_var.set("正在准备增量更新...")
        self._refresh_buttons()
        gui_logger.info(
            f"[更新] 开始安装 {manifest.version}：{plan.changed_count} 个文件，"
            f"{plan.total_bytes} 字节，清理 {plan.deleted_count} 个旧文件"
        )
        try:
            self._progress_dialog = UpdateProgressDialog(self, manifest.version)
        except tk.TclError as exc:
            self._updating = False
            shutil.rmtree(self._staging_dir, ignore_errors=True)
            self._staging_dir = None
            self._refresh_buttons()
            self.status_var.set("更新失败")
            self.detail_var.set(f"无法创建更新进度窗口：{exc}")
            gui_logger.error(f"[更新] 无法创建进度窗口：{exc}")
            messagebox.showerror(
                "更新失败",
                f"无法创建更新进度窗口：{exc}\n\n当前版本仍为 {version.VERSION}，未改动任何文件。",
                parent=self.root,
            )
            return

        url = self.manifest_url
        raw_manifest = manifest.raw
        staging = self._staging_dir
        root_dir = self.root_dir
        plan_local = plan
        manifest_local = manifest

        def work() -> None:
            error: BaseException | None = None
            trace = ""
            try:
                updater.download_updates(
                    plan_local, manifest_local, url, staging,
                    progress=lambda info: self._queue.put(("progress", info)),
                )
                self._queue.put(("phase_install", None))
                touches_adb_tools = any(
                    path.startswith("platform-tools/")
                    for path in [c.path for c in plan_local.changes] + list(plan_local.deletions)
                )
                if touches_adb_tools:
                    # Windows 不允许覆盖正在运行的 adb.exe，先停掉旧实例的 adb 服务。
                    try:
                        self.app._kill_adb_server()
                    except Exception:
                        pass
                updater.apply_update(plan_local, staging, root_dir, manifest_raw=raw_manifest)
            except BaseException as exc:
                error = exc
                trace = traceback.format_exc()
            finally:
                shutil.rmtree(staging, ignore_errors=True)
            self._queue.put(("update_done", (error, trace)))

        self._spawn(work)

    def _handle_progress(self, info: updater.DownloadProgress) -> None:
        if self._closed:
            return
        if info.overall_total > 0:
            percent = min(95.0, info.overall_done / info.overall_total * 95.0)
        else:
            percent = 50.0
        downloaded = f"{format_size(info.overall_done)} / {format_size(info.overall_total)}"
        phase = f"正在下载差异文件（{info.file_index}/{info.file_count}）"
        self.status_var.set(f"正在更新到 {self._target_version}...")
        self.detail_var.set(f"{phase}：{info.path}  {downloaded}")
        if self._progress_dialog is not None:
            self._progress_dialog.set_progress(
                percent, f"正在下载到 {self._target_version}：{info.path}",
                f"{phase}，已下载 {downloaded}。",
            )

    def _handle_phase_install(self) -> None:
        if self._closed:
            return
        self.detail_var.set("下载完成，正在校验并替换差异文件...")
        if self._progress_dialog is not None:
            self._progress_dialog.set_progress(
                97.0, f"正在安装 {self._target_version}",
                "差异文件下载并校验完成，正在替换文件；旧文件已备份，失败会自动回滚。",
            )

    def _handle_update_done(self, payload) -> None:
        error, trace = payload
        self._worker = None
        self._staging_dir = None
        target = self._target_version
        if self._closed:
            self._updating = False
            return
        if error is None:
            # 保持 _updating=True：等待自动重启期间同样禁止关闭主窗口。
            self._available = None
            self.status_var.set("更新完成，正在重启程序...")
            self.detail_var.set(f"已安装 {target}，程序将自动重启以加载新版本。")
            self._refresh_buttons()
            gui_logger.info(f"[更新] 已安装 {target}，{RESTART_DELAY_MS}ms 后自动重启")
            if self._progress_dialog is not None:
                self._progress_dialog.set_progress(
                    100.0, f"更新到 {target} 完成",
                    "所有差异文件已替换，正在自动重启程序...",
                )
            self._restart_job = self.root.after(RESTART_DELAY_MS, self._restart_now)
            return

        self._updating = False
        self._refresh_buttons()
        message = str(error) or type(error).__name__
        gui_logger.error(f"[更新] 更新到 {target} 失败：{message}\n{trace}")
        self.status_var.set("更新失败")
        self.detail_var.set(f"{message}；当前版本仍为 {version.VERSION}。")
        parent = self.root
        if self._progress_dialog is not None:
            self._progress_dialog.show_error(
                "更新失败", f"{message}\n\n已保留或恢复更新前的文件，当前版本仍为 {version.VERSION}。"
            )
            parent = self._progress_dialog.top
        messagebox.showerror(
            "更新失败",
            f"更新到 {target} 失败：\n{message}\n\n"
            f"未完成的更新已回滚，当前版本仍为 {version.VERSION}。\n可稍后重试。",
            parent=parent,
        )

    def _restart_now(self) -> None:
        self._restart_job = None
        if self._closed:
            return
        gui_logger.info("[更新] 更新完成，正在自动重启程序")
        ok = self.app.restart_after_update()
        if ok:
            return  # 正常情况下进程已被新实例替换，不会回到这里
        self._updating = False
        self._refresh_buttons()
        self.status_var.set("更新完成，但自动重启失败")
        self.detail_var.set(f"已安装 {self._target_version}，请手动关闭并重新打开程序。")
        if self._progress_dialog is not None:
            self._progress_dialog.show_error(
                "自动重启失败",
                f"新版本 {self._target_version} 已安装完成，但自动重启失败。\n请手动关闭并重新打开程序。",
            )
        messagebox.showwarning(
            "自动重启失败",
            f"新版本 {self._target_version} 已安装完成，但自动重启失败。\n请手动关闭并重新打开程序。",
            parent=self._progress_dialog.top if self._progress_dialog else self.root,
        )

    def _on_progress_closed(self, dialog: UpdateProgressDialog) -> None:
        if self._progress_dialog is dialog:
            self._progress_dialog = None

    # ---------------------------- 线程与队列 ----------------------------

    def _spawn(self, work) -> None:
        self._worker = threading.Thread(target=work, name="yys-auto-update", daemon=True)
        self._worker.start()
        self._schedule_poll()

    def _schedule_poll(self) -> None:
        if self._closed or self._poll_job is not None:
            return
        try:
            self._poll_job = self.root.after(POLL_INTERVAL_MS, self._poll_queue)
        except tk.TclError:
            self._poll_job = None

    def _poll_queue(self) -> None:
        self._poll_job = None
        if self._closed:
            return
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            if kind == "check_done":
                self._handle_check_done(payload)
            elif kind == "progress":
                self._handle_progress(payload)
            elif kind == "phase_install":
                self._handle_phase_install()
            elif kind == "update_done":
                self._handle_update_done(payload)
        if self._closed:
            return
        if self._worker is not None or not self._queue.empty():
            self._schedule_poll()
