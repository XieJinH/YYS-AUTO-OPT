"""定时停止：在指定时段暂停运行，模拟真人作息。

包含两部分：

1. 运行期逻辑：``run_loop_thread`` 每轮顶部调用 :func:`handle`，处于停止时段时
   原地等待（不截图、不点击），时段结束后自动恢复，任务状态不丢。
2. 设置页 UI：启用开关 + 停止时段（支持跨零点，例如 ``23:30 ~ 07:00``）。

时间一律按本机系统时间（北京时间）计算；``start == end`` 视为不设限。
"""

import time
import tkinter as tk
from tkinter import ttk

from adb import get_gui_logger

gui_logger = get_gui_logger()

DEFAULT_ENABLED = False
DEFAULT_START = "02:00"
DEFAULT_END = "08:00"

# 停止时段内每隔多少秒补一条剩余时间日志
STATUS_LOG_INTERVAL = 300
# 等待循环检查 tab.running 的间隔（秒）
WAIT_STEP = 0.5
MINUTES_PER_DAY = 24 * 60


def parse_hhmm(text):
    """把 ``"HH:MM"`` 解析成当天分钟数；非法输入返回 None。"""
    if text is None:
        return None
    try:
        raw = str(text).strip().replace('：', ':')
        hour_text, minute_text = raw.split(':')
        hour, minute = int(hour_text), int(minute_text)
    except (ValueError, TypeError):
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return None


def format_hhmm(minutes):
    """把当天分钟数格式化回 ``"HH:MM"``。"""
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def get_window(parent):
    """读取配置，返回 ``(启用, 开始分钟, 结束分钟)``；非法值回退默认。"""
    enabled = bool(getattr(parent, 'schedule_enabled', DEFAULT_ENABLED))
    start = parse_hhmm(getattr(parent, 'schedule_start', DEFAULT_START))
    end = parse_hhmm(getattr(parent, 'schedule_end', DEFAULT_END))
    if start is None:
        start = parse_hhmm(DEFAULT_START)
    if end is None:
        end = parse_hhmm(DEFAULT_END)
    return enabled, start, end


def in_window(minutes, start, end):
    """判断当天第 ``minutes`` 分钟是否落在停止时段内（支持跨零点）。"""
    if start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def seconds_until_exit(start, end, now=None):
    """距离离开停止时段还有多少秒（一天内取模）。"""
    stamp = time.localtime() if now is None else now
    current = stamp.tm_hour * 3600 + stamp.tm_min * 60 + stamp.tm_sec
    return (end * 60 - current) % (24 * 3600)


def describe_status(parent, now=None):
    """当前处于停止时段还是运行时段，用于设置页状态标签。"""
    enabled, start, end = get_window(parent)
    if not enabled:
        return "未启用"
    stamp = time.localtime() if now is None else now
    minutes = stamp.tm_hour * 60 + stamp.tm_min
    if in_window(minutes, start, end):
        remain = seconds_until_exit(start, end, stamp)
        return "当前：停止时段，约 %d 分钟后自动恢复" % max(1, remain // 60)
    return "当前：运行时段，%s 起停止" % format_hhmm(start)


def handle(tab):
    """运行循环顶部的定时停止检查。

    处于停止时段时原地等待（不截图、不点击），时段结束后自动返回。
    返回 True 表示等待期间标签被停止，调用方应退出循环。
    """
    enabled, start, end = get_window(tab.parent)
    if not enabled:
        return False

    paused = False
    last_report = 0.0
    while tab.running:
        now = time.localtime()
        minutes = now.tm_hour * 60 + now.tm_min
        if not in_window(minutes, start, end):
            if paused:
                tab.log("定时停止：已进入运行时段，恢复任务")
                gui_logger.info("[定时停止] 时段结束，恢复任务")
            return False

        remain = seconds_until_exit(start, end, now)
        if not paused:
            tab.log(
                "定时停止：进入停止时段（%s~%s），暂停识别与点击，约 %d 分钟后自动恢复"
                % (format_hhmm(start), format_hhmm(end), max(1, remain // 60)))
            gui_logger.info(
                "[定时停止] 进入停止时段 %s~%s，剩余 %d 秒"
                % (format_hhmm(start), format_hhmm(end), remain))
            paused = True
            last_report = time.time()
        elif time.time() - last_report >= STATUS_LOG_INTERVAL:
            tab.log("定时停止：仍在停止时段，剩余约 %d 分钟" % max(1, remain // 60))
            last_report = time.time()

        time.sleep(WAIT_STEP)
    return True


# ---------------------------- 设置页 ----------------------------

def create_variables(settings_tab):
    """创建设置页定时停止参数变量。"""
    parent = settings_tab.parent
    settings_tab.settings_schedule_enabled_var = tk.BooleanVar(
        value=bool(getattr(parent, 'schedule_enabled', DEFAULT_ENABLED)))
    settings_tab.settings_schedule_start_var = tk.StringVar(
        value=getattr(parent, 'schedule_start', DEFAULT_START))
    settings_tab.settings_schedule_end_var = tk.StringVar(
        value=getattr(parent, 'schedule_end', DEFAULT_END))


def apply_settings(settings_tab):
    """把设置页的定时停止参数写回父对象。"""
    parent = settings_tab.parent

    old_enabled = getattr(parent, 'schedule_enabled', DEFAULT_ENABLED)
    parent.schedule_enabled = settings_tab.settings_schedule_enabled_var.get()
    settings_tab._log_change(old_enabled, parent.schedule_enabled,
                             "定时停止已启用", "定时停止已关闭")

    for var, attr, label in (
        (settings_tab.settings_schedule_start_var, 'schedule_start', "停止时段开始时间"),
        (settings_tab.settings_schedule_end_var, 'schedule_end', "停止时段结束时间"),
    ):
        minutes = parse_hhmm(var.get())
        if minutes is None:
            # 非法格式：恢复成旧值，不覆盖用户原设置
            var.set(getattr(parent, attr, DEFAULT_START))
            if len(parent.tabs) > 0:
                parent.tabs[0].log(f"{label}格式无效（应为 HH:MM），已保留原值")
            continue
        normalized = format_hhmm(minutes)
        var.set(normalized)
        if getattr(parent, attr, None) != normalized:
            setattr(parent, attr, normalized)
            if len(parent.tabs) > 0:
                parent.tabs[0].log(f"{label}已设置为 {normalized}")

    refresh_status(settings_tab)


def refresh_status(settings_tab):
    """刷新设置页里的当前状态文字。"""
    label = getattr(settings_tab, 'schedule_status_label', None)
    if label is None:
        return
    try:
        label.config(text=describe_status(settings_tab.parent))
    except tk.TclError:
        pass


def reset_defaults(settings_tab):
    """恢复默认定时停止参数（默认关闭）。"""
    gui_logger.info("[设置] 点击按钮: 重置定时停止默认值")
    parent = settings_tab.parent
    parent.schedule_enabled = DEFAULT_ENABLED
    parent.schedule_start = DEFAULT_START
    parent.schedule_end = DEFAULT_END
    settings_tab.settings_schedule_enabled_var.set(DEFAULT_ENABLED)
    settings_tab.settings_schedule_start_var.set(DEFAULT_START)
    settings_tab.settings_schedule_end_var.set(DEFAULT_END)
    settings_tab.save_settings()
    refresh_status(settings_tab)
    if len(parent.tabs) > 0:
        parent.tabs[0].log(
            f"已重置定时停止（%s~%s，默认关闭）" % (DEFAULT_START, DEFAULT_END))


def _schedule_status_tick(settings_tab):
    """每 30 秒刷新一次状态文字，面板销毁后自动停止。"""
    refresh_status(settings_tab)
    try:
        settings_tab.parent.root.after(
            30000, lambda: _schedule_status_tick(settings_tab))
    except tk.TclError:
        pass


def create_section(settings_tab, parent_frame):
    """构建设置页的定时停止设置区。"""
    group = settings_tab._create_group(
        parent_frame, "定时停止（北京时间）",
        "在指定时段内暂停标签页的识别与点击，模拟真人作息；时段结束后自动恢复继续任务。\n"
        "结束时间早于开始时间时按跨零点处理，例如 23:30 ~ 07:00 表示夜间停机。\n"
        "开始与结束填成同一时间视为不设限（全天运行）。\n"
        "暂停期间点“停止”或“重启ADB”会立即中断等待。")

    top_row = ttk.Frame(group, style="Card.TFrame")
    top_row.pack(fill=tk.X, pady=2)
    ttk.Checkbutton(top_row, text="启用定时停止", variable=settings_tab.settings_schedule_enabled_var,
                    style="Card.TCheckbutton",
                    command=settings_tab.save_settings).pack(side=tk.LEFT)
    ttk.Button(top_row, text="重置默认", width=9,
               command=lambda: reset_defaults(settings_tab)).pack(side=tk.LEFT, padx=(8, 0))
    ttk.Button(top_row, text="刷新状态", width=9,
               command=lambda: refresh_status(settings_tab)).pack(side=tk.LEFT, padx=(6, 0))

    settings_tab._add_row_separator(group)

    span_row = ttk.Frame(group, style="Card.TFrame")
    span_row.pack(fill=tk.X, pady=2)
    ttk.Label(span_row, text="停止时段:", style="Card.TLabel").pack(side=tk.LEFT, padx=2)
    settings_tab.schedule_start_entry = ttk.Entry(
        span_row, textvariable=settings_tab.settings_schedule_start_var, width=7)
    settings_tab.schedule_start_entry.pack(side=tk.LEFT, padx=2)
    settings_tab.schedule_start_entry.bind('<FocusOut>', lambda e: settings_tab.save_settings())
    settings_tab.schedule_start_entry.bind('<Return>', lambda e: settings_tab.save_settings())
    ttk.Label(span_row, text="~", style="Card.TLabel").pack(side=tk.LEFT)
    settings_tab.schedule_end_entry = ttk.Entry(
        span_row, textvariable=settings_tab.settings_schedule_end_var, width=7)
    settings_tab.schedule_end_entry.pack(side=tk.LEFT, padx=2)
    settings_tab.schedule_end_entry.bind('<FocusOut>', lambda e: settings_tab.save_settings())
    settings_tab.schedule_end_entry.bind('<Return>', lambda e: settings_tab.save_settings())
    ttk.Label(span_row, text="（24 小时制）", style="Card.TLabel").pack(side=tk.LEFT, padx=(4, 0))

    settings_tab._add_row_separator(group)

    status_row = ttk.Frame(group, style="Card.TFrame")
    status_row.pack(fill=tk.X, pady=2)
    ttk.Label(status_row, text="当前状态:", style="Card.TLabel").pack(side=tk.LEFT, padx=2)
    settings_tab.schedule_status_label = ttk.Label(
        status_row, text=describe_status(settings_tab.parent), style="Card.TLabel")
    settings_tab.schedule_status_label.pack(side=tk.LEFT, padx=2)

    _schedule_status_tick(settings_tab)
