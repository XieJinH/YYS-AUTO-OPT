"""结界突破场景处理。

包含两套模式：

- **退4卡57模式（card57）**：仅在满 9 未刷（识别到 ``pg0.png``）且本轮尚未退4时触发。
  1. 退4前单次检测 ``weisuoding.png`` / ``yisuoding.png``：
     未锁直接开始选点；已锁则点击一次解锁后直接开始选点，不进行多次验证。
  2. 从 1~9 号结界位置先随机抽取 2 个，再从剩余 7 个中随机抽取 2 个（共 4 个不重复位置），
     依次点击位置 -> 点击 ``jingong`` -> 进战后点击 ``tuichu``/``tuichu2`` 退出并跳过失败结算。
  3. 满足 4 次退出后单次检测锁定状态：已锁直接清票，未锁点击一次锁定后直接切入清票。
- **普通清票模式**：从 1~9 号位置随机抽取顺序清票；若任务开始时已有被攻破的结界
  （未出现 ``pg0``），则跳过退4直接清票，直到满 9 打完刷新列表再次出现 ``pg0`` 才触发退4。

绘卷模式下识别到 0q/exit 会切换到困28单人。
"""

from __future__ import annotations

import random
import time
from typing import NamedTuple

from scenes.scene_api import SceneResult
from scenes.scene_common import click_center_in_results, click_xy, log_results

# 切到困28单人的场景名
SWITCH_TARGET = "困28单人"
# 识别到数字图/选点时的识别间隔（秒）
NUMBER_SLEEP = 0.55
# 连续多少轮只识别到 jingong 就判为异常
JINGONG_ANOMALY_LIMIT = 4
# 需要退出的次数
RETREAT_TARGET = 4
# 退4等待退出/进攻弹窗的轮次上限
WAIT_JINGONG_LIMIT = 3
WAIT_EXIT_LIMIT = 12

# 退出战斗二次确认按钮坐标（1280x720）
EXIT_CONFIRM_POS = (749, 422)

# 精确匹配勋章数字模板名，避免 pg0.png / 0q.png / tuichu2.png / 100-tansuo.png 误命中
NUMBER_TEMPLATES = frozenset(f"{i}.png" for i in range(6))

# tansuo 系列图片：点击图片中心
TANSUO_NAMES = ('cixinleyuan-tansuo', 'huanxin-tansuo', 'moren-tansuo',
                '100-tansuo', 'zhimenglianting-tansuo')

# 1~9 号结界格子的中心坐标（3x3，1280x720）
SLOT_POSITIONS = (
    (300, 200), (650, 200), (1000, 200),
    (300, 350), (650, 350), (1000, 350),
    (300, 500), (650, 500), (1000, 500),
)


class Flags(NamedTuple):
    """一轮识别结果的分类汇总。"""

    has_weisuoding: bool
    has_yisuoding: bool
    has_jiangli: bool
    has_numbers: bool
    has_tansuo: bool
    has_pg0: bool
    has_jingong: bool
    has_queren: bool
    has_0q: bool
    has_exit: bool
    has_tuichu: bool
    has_shibai: bool
    has_zhunbei: bool


def _resolve_lock_flags(results):
    """根据 weisuoding / yisuoding 精确判定锁阵容状态，两者同框时取置信度更高者。"""
    wei_conf = max(
        (r.get('confidence', 1.0) for r in results if 'weisuoding' in r['name'].lower()),
        default=None,
    )
    yi_conf = max(
        (r.get('confidence', 1.0) for r in results if 'yisuoding' in r['name'].lower()),
        default=None,
    )
    if wei_conf is not None and yi_conf is not None:
        return wei_conf >= yi_conf, yi_conf > wei_conf
    return wei_conf is not None, yi_conf is not None


def detect(results):
    """把识别结果归类成若干布尔标志。"""
    def has(*keywords):
        """结果里是否出现任一关键字。"""
        return any(k in r['name'].lower() for k in keywords for r in results)

    has_weisuoding, has_yisuoding = _resolve_lock_flags(results)
    return Flags(
        has_weisuoding=has_weisuoding,
        has_yisuoding=has_yisuoding,
        has_jiangli=has('jiangli', 'shengli'),
        has_numbers=any(r['name'].lower() in NUMBER_TEMPLATES for r in results),
        has_tansuo=has('tansuo'),
        has_pg0=has('pg0'),
        has_jingong=has('jingong'),
        has_queren=has('queren'),
        has_0q=has('0q'),
        has_exit=has('exit'),
        has_tuichu=has('tuichu', 'tuichu2'),
        has_shibai=has('shibai'),
        has_zhunbei=has('zhunbei'),
    )


def _init_state(recognizer):
    """确保 recognizer 上挂着结界突破所需的全部跨轮状态。"""
    defaults = {
        'jjtp_card57_mode': False,
        'jjtp_card57_phase': '',
        'jjtp_card57_done': False,
        'jjtp_has_broken_any': False,
        'jjtp_non_pg0_rounds': 0,
        'jjtp_retreat_count': 0,
        'jjtp_retreat_plan': [],
        'jjtp_retreat_backups': [],
        'jjtp_retreat_current_slot': None,
        'jjtp_wait_jingong_rounds': 0,
        'jjtp_wait_exit_rounds': 0,
        'jjtp_clear_queue': [],
        'jjtp_clear_current_slot': None,
        'jjtp_consecutive_jingong': 0,
    }
    for attr, value in defaults.items():
        if not hasattr(recognizer, attr):
            setattr(recognizer, attr, list(value) if isinstance(value, list) else value)


def _reset_card57_active(recognizer):
    """退出 card57 活跃状态，但保留 jjtp_card57_done / jjtp_has_broken_any。"""
    recognizer.jjtp_card57_mode = False
    recognizer.jjtp_card57_phase = ''
    recognizer.jjtp_retreat_count = 0
    recognizer.jjtp_retreat_plan = []
    recognizer.jjtp_retreat_backups = []
    recognizer.jjtp_retreat_current_slot = None
    recognizer.jjtp_wait_jingong_rounds = 0
    recognizer.jjtp_wait_exit_rounds = 0


def _build_retreat_plan():
    """从 1~9 号位置中不重复抽取 4 个退4目标。

    先随机抽取 2 个位置，再从剩余 7 个位置中抽取 2 个，其余 5 个作为备用槽位。
    """
    all_slots = list(range(len(SLOT_POSITIONS)))
    first_two = random.sample(all_slots, 2)
    remaining_seven = [idx for idx in all_slots if idx not in first_two]
    next_two = random.sample(remaining_seven, 2)
    backups = [idx for idx in remaining_seven if idx not in next_two]
    random.shuffle(backups)
    return first_two + next_two, backups


def _reset_clear_queue(recognizer):
    """重新生成 1~9 随机清票队列。"""
    order = list(range(len(SLOT_POSITIONS)))
    random.shuffle(order)
    recognizer.jjtp_clear_queue = order
    recognizer.jjtp_clear_current_slot = None


def _click_tuichu_once(recognizer, results):
    """优先点击 tuichu2，否则点击 tuichu，避免两者同轮被连点两次。"""
    if click_center_in_results(recognizer, results, 'tuichu2'):
        return True
    return click_center_in_results(recognizer, results, 'tuichu')


def _handle_switch(ctx, flags):
    """处理 0q/exit：绘卷模式下切场景，否则任务完成。"""
    if not flags.has_0q and not flags.has_exit:
        return None
    recognizer = ctx.recognizer
    _reset_card57_active(recognizer)
    recognizer.jjtp_clear_current_slot = None
    if ctx.options.huijuan_mode:
        ctx.log("切换困28")
        return SceneResult(switch_to=SWITCH_TARGET)
    recognizer.stop_reason = "image"
    recognizer.stop()
    return SceneResult(stop=True)


def _update_board_refresh_state(recognizer, log, flags):
    """追踪是否离开过 0 破状态，以便满 9 刷新列表后重新允许退4。"""
    if flags.has_jiangli:
        recognizer.jjtp_has_broken_any = True
        recognizer.jjtp_non_pg0_rounds = 0
        return

    if flags.has_pg0:
        recognizer.jjtp_non_pg0_rounds = 0
        if recognizer.jjtp_card57_done and recognizer.jjtp_has_broken_any:
            log("检测到满9列表已刷新，重置退4状态")
            recognizer.jjtp_card57_done = False
            recognizer.jjtp_has_broken_any = False
            _reset_clear_queue(recognizer)
        return

    # 在结界突破主界面上连续 2 轮看到勋章图且没有 pg0，说明已有被攻破的结界
    if flags.has_numbers and not flags.has_jingong:
        recognizer.jjtp_non_pg0_rounds += 1
        if recognizer.jjtp_non_pg0_rounds >= 2:
            recognizer.jjtp_has_broken_any = True


def _maybe_enter_card57(ctx, flags):
    """满 9 未刷（pg0）且开启退4开关、本轮尚未退4时，进入退4卡57模式。"""
    if not getattr(ctx.options, 'jjtp_card57_enabled', False):
        return
    recognizer = ctx.recognizer
    if not flags.has_pg0 or recognizer.jjtp_card57_mode or recognizer.jjtp_card57_done:
        return
    plan, backups = _build_retreat_plan()
    recognizer.jjtp_card57_mode = True
    recognizer.jjtp_card57_phase = 'unlock'
    recognizer.jjtp_retreat_count = 0
    recognizer.jjtp_retreat_plan = plan
    recognizer.jjtp_retreat_backups = backups
    recognizer.jjtp_retreat_current_slot = None
    recognizer.jjtp_wait_jingong_rounds = 0
    recognizer.jjtp_wait_exit_rounds = 0
    recognizer.skip_sleep = 0.6
    slots_text = ", ".join(str(idx + 1) for idx in plan)
    ctx.log(f"检测到满9未刷，开始退4卡57（随机位置: {slots_text}）")


def _next_retreat_slot(recognizer):
    """取出下一个尚未退过的结界位置；计划用完时从备用池补抽。"""
    if recognizer.jjtp_retreat_plan:
        return recognizer.jjtp_retreat_plan.pop(0)
    if recognizer.jjtp_retreat_backups:
        return recognizer.jjtp_retreat_backups.pop(0)
    return None


def _handle_card57_unlock(recognizer, log, results, flags):
    """退4前置阶段：单次检测锁定状态，未锁直接退4，已锁点击一次解锁后直接退4。"""
    if flags.has_weisuoding:
        log("阵容未锁定，开始抽取结界退4")
        recognizer.jjtp_card57_phase = 'pick_slot'
        _handle_card57_pick_slot(recognizer, log, results, flags)
        return

    if flags.has_yisuoding:
        log("检测到已锁定阵容，点击解锁并开始退4")
        click_center_in_results(recognizer, results, 'yisuoding')
        recognizer.jjtp_card57_phase = 'pick_slot'
        recognizer.skip_sleep = 0.6
        return

    if flags.has_shibai:
        click_xy(recognizer)
        recognizer.skip_sleep = 0.5
        return

    # 已在结界突破主界面但未识别到锁定图标，直接进入选点避免死循环
    if flags.has_pg0 or flags.has_numbers:
        log("未识别到锁定图标（weisuoding/yisuoding），直接开始抽取结界退4")
        recognizer.jjtp_card57_phase = 'pick_slot'
        _handle_card57_pick_slot(recognizer, log, results, flags)


def _handle_card57_pick_slot(recognizer, log, results, flags):
    """退4选点阶段：依次点击抽取到的不重复位置。"""
    if flags.has_shibai:
        click_xy(recognizer)
        recognizer.skip_sleep = 0.6
        return

    if flags.has_tuichu:
        recognizer.jjtp_card57_phase = 'wait_exit'
        recognizer.jjtp_wait_exit_rounds = 0
        _handle_card57_wait_exit(recognizer, log, results, flags)
        return

    if flags.has_jingong:
        click_center_in_results(recognizer, results, 'jingong')
        recognizer.jjtp_card57_phase = 'wait_exit'
        recognizer.jjtp_wait_exit_rounds = 0
        recognizer.skip_sleep = 1.2
        return

    if recognizer.jjtp_retreat_count >= RETREAT_TARGET:
        recognizer.jjtp_card57_phase = 'lock'
        recognizer.skip_sleep = 0.5
        return

    slot = _next_retreat_slot(recognizer)
    if slot is None:
        log("退4可用位置已耗尽，转入锁阵容阶段")
        recognizer.jjtp_card57_phase = 'lock'
        return

    recognizer.jjtp_retreat_current_slot = slot
    recognizer.jjtp_wait_jingong_rounds = 0
    x, y = SLOT_POSITIONS[slot]
    log(f"退4({recognizer.jjtp_retreat_count + 1}/{RETREAT_TARGET})：点击位置 {slot + 1}")
    click_xy(recognizer, x, y)
    recognizer.jjtp_card57_phase = 'wait_jingong'
    recognizer.skip_sleep = NUMBER_SLEEP


def _handle_card57_wait_jingong(recognizer, log, results, flags):
    """等待选点后弹出进攻按钮并点击进入战斗。"""
    if flags.has_tuichu:
        recognizer.jjtp_card57_phase = 'wait_exit'
        recognizer.jjtp_wait_exit_rounds = 0
        _handle_card57_wait_exit(recognizer, log, results, flags)
        return

    if flags.has_jingong:
        click_center_in_results(recognizer, results, 'jingong')
        recognizer.jjtp_card57_phase = 'wait_exit'
        recognizer.jjtp_wait_exit_rounds = 0
        recognizer.skip_sleep = 1.2
        return

    recognizer.jjtp_wait_jingong_rounds += 1
    if recognizer.jjtp_wait_jingong_rounds >= WAIT_JINGONG_LIMIT:
        slot = recognizer.jjtp_retreat_current_slot
        log(f"位置 {slot + 1 if slot is not None else '?'} 未弹出进攻，换下一个位置")
        recognizer.jjtp_card57_phase = 'pick_slot'
        recognizer.skip_sleep = 0.5
        return

    # 尚未弹出进攻时补点一次当前位置
    if recognizer.jjtp_retreat_current_slot is not None:
        x, y = SLOT_POSITIONS[recognizer.jjtp_retreat_current_slot]
        click_xy(recognizer, x, y)
        recognizer.skip_sleep = NUMBER_SLEEP


def _complete_one_retreat(recognizer, log):
    """完成一次退出后的计数更新与阶段切换。"""
    recognizer.jjtp_retreat_count += 1
    recognizer.jjtp_retreat_current_slot = None
    recognizer.jjtp_wait_exit_rounds = 0
    log(f"已完成退4进度: {recognizer.jjtp_retreat_count}/{RETREAT_TARGET}")
    if recognizer.jjtp_retreat_count >= RETREAT_TARGET:
        log("退4次数已满足，开始锁定阵容")
        recognizer.jjtp_card57_phase = 'lock'
    else:
        recognizer.jjtp_card57_phase = 'pick_slot'
    recognizer.skip_sleep = 0.8


def _handle_card57_wait_exit(recognizer, log, results, flags):
    """进战后识别退出按钮并确认退出。"""
    if flags.has_queren:
        click_center_in_results(recognizer, results, 'queren')
        time.sleep(1.5)
        click_xy(recognizer)
        _complete_one_retreat(recognizer, log)
        return

    if flags.has_tuichu:
        _click_tuichu_once(recognizer, results)
        time.sleep(0.6)
        log(f"确认退出 {EXIT_CONFIRM_POS}")
        click_xy(recognizer, EXIT_CONFIRM_POS[0], EXIT_CONFIRM_POS[1])
        time.sleep(1.5)
        click_xy(recognizer)
        _complete_one_retreat(recognizer, log)
        return

    if flags.has_shibai:
        click_xy(recognizer)
        _complete_one_retreat(recognizer, log)
        return

    if flags.has_jingong:
        # 上一轮进攻未点进去，再补点一次
        click_center_in_results(recognizer, results, 'jingong')
        recognizer.jjtp_wait_exit_rounds += 1
        if recognizer.jjtp_wait_exit_rounds >= WAIT_JINGONG_LIMIT:
            log("多次点击进攻未进战，换下一个位置")
            recognizer.jjtp_card57_phase = 'pick_slot'
            recognizer.jjtp_wait_exit_rounds = 0
        recognizer.skip_sleep = 1.0
        return

    recognizer.jjtp_wait_exit_rounds += 1
    if (flags.has_pg0 or flags.has_numbers) and recognizer.jjtp_wait_exit_rounds >= 2:
        log("仍停留在突破列表，重新选择下一个退4位置")
        recognizer.jjtp_card57_phase = 'pick_slot'
        recognizer.jjtp_wait_exit_rounds = 0
        recognizer.skip_sleep = 0.5
        return

    if recognizer.jjtp_wait_exit_rounds >= WAIT_EXIT_LIMIT:
        log("等待退出超时，结束退4模式并转入锁阵容")
        recognizer.jjtp_card57_phase = 'lock'
        recognizer.jjtp_wait_exit_rounds = 0


def _finish_card57(recognizer):
    """标记本轮退4完成并切回普通清票队列。"""
    recognizer.jjtp_card57_done = True
    recognizer.jjtp_has_broken_any = False
    _reset_card57_active(recognizer)
    _reset_clear_queue(recognizer)


def _handle_card57_lock(recognizer, log, results, flags):
    """退4完成后单次检测锁定状态：已锁直接清票，未锁点击一次锁定后直接清票。"""
    if flags.has_shibai or flags.has_jiangli:
        click_xy(recognizer)
        recognizer.skip_sleep = 0.6
        return

    if flags.has_yisuoding:
        log("退4完成且阵容已锁定，开始1~9随机清票")
        _finish_card57(recognizer)
        recognizer.skip_sleep = 0.5
        return

    if flags.has_weisuoding:
        log("退4完成，点击锁定阵容并开始1~9随机清票")
        click_center_in_results(recognizer, results, 'weisuoding')
        _finish_card57(recognizer)
        recognizer.skip_sleep = 0.6
        return

    # 已回到结界突破主界面但未识别到锁定图标，直接切入清票避免死循环
    if flags.has_pg0 or flags.has_numbers:
        log("退4完成，未识别到锁定图标（weisuoding/yisuoding），直接开始1~9随机清票")
        _finish_card57(recognizer)
        recognizer.skip_sleep = 0.5


def _handle_card57_mode(ctx, results, flags):
    """推进退4卡57状态机，期间不穿透到普通模式。"""
    recognizer = ctx.recognizer
    log = ctx.log
    phase = recognizer.jjtp_card57_phase

    try:
        if phase == 'unlock':
            _handle_card57_unlock(recognizer, log, results, flags)
        elif phase == 'pick_slot':
            _handle_card57_pick_slot(recognizer, log, results, flags)
        elif phase == 'wait_jingong':
            _handle_card57_wait_jingong(recognizer, log, results, flags)
        elif phase == 'wait_exit':
            _handle_card57_wait_exit(recognizer, log, results, flags)
        elif phase == 'lock':
            _handle_card57_lock(recognizer, log, results, flags)
        else:
            _reset_card57_active(recognizer)
    except Exception as exc:
        log(f"退4模式异常，退回普通模式: {exc}")
        _reset_card57_active(recognizer)


def _pick_random_clear_slot(recognizer, log):
    """从 1~9 随机队列中取出下一个清票位置并点击。"""
    if not recognizer.jjtp_clear_queue:
        _reset_clear_queue(recognizer)
    slot = recognizer.jjtp_clear_queue.pop(0)
    recognizer.jjtp_clear_current_slot = slot
    x, y = SLOT_POSITIONS[slot]
    log(f"随机清票：点击位置 {slot + 1}")
    click_xy(recognizer, x, y)
    recognizer.skip_sleep = NUMBER_SLEEP


def _handle_normal_mode(ctx, results, flags):
    """普通清票模式的点击优先级。"""
    state = ctx.state
    recognizer = ctx.recognizer
    log = ctx.log

    for name in TANSUO_NAMES:
        if click_center_in_results(recognizer, results, name):
            return 0, False, True

    if flags.has_tansuo:
        recognizer.click(30, 37)
        return 0, False, True

    # 仅在识别到未锁定时点击锁定，已锁定（yisuoding）直接继续清票
    if flags.has_weisuoding:
        if click_center_in_results(recognizer, results, 'weisuoding'):
            recognizer.skip_sleep = 0.6
            return 0, False, True

    if flags.has_jiangli:
        click_xy(recognizer)
        recognizer.jjtp_clear_current_slot = None
        return 0, False, True

    if flags.has_shibai:
        click_xy(recognizer)
        # 打输的格子放回队列末尾，稍后再试
        if recognizer.jjtp_clear_current_slot is not None:
            if recognizer.jjtp_clear_current_slot not in recognizer.jjtp_clear_queue:
                recognizer.jjtp_clear_queue.append(recognizer.jjtp_clear_current_slot)
            recognizer.jjtp_clear_current_slot = None
        return 0, False, True

    if flags.has_queren:
        if click_center_in_results(recognizer, results, 'queren'):
            return 0, False, True

    if flags.has_jingong:
        if click_center_in_results(recognizer, results, 'jingong'):
            return 0, False, True

    if click_center_in_results(recognizer, results, 'jinru'):
        return 0, False, True

    # 在结界突破主界面且未弹出进攻时，从 1~9 随机位置选点清票
    if flags.has_numbers or flags.has_pg0 or flags.has_yisuoding:
        _pick_random_clear_slot(recognizer, log)
        return 0, False, True

    # 兜底：若偶发未锁进入战斗界面，点击右下角准备按钮
    if flags.has_zhunbei:
        if click_center_in_results(recognizer, results, 'zhunbei'):
            return 0, False, True

    return state.consecutive_challenge, state.last_clicked_tiaozhan, False


def handle_scene(ctx):
    """处理一轮识别结果，必要时切换场景。"""
    state = ctx.state
    recognizer = ctx.recognizer
    log = ctx.log
    results = ctx.results

    _init_state(recognizer)
    card57_enabled = bool(getattr(ctx.options, 'jjtp_card57_enabled', False))

    # 未开启退4开关时，若之前处于退4状态则立即退出，避免残留
    if not card57_enabled and recognizer.jjtp_card57_mode:
        _reset_card57_active(recognizer)

    # 按模式屏蔽互斥模板：普通模式忽略 tuichu，退4模式忽略 zhunbei
    if card57_enabled and recognizer.jjtp_card57_mode:
        results = [r for r in results if 'zhunbei' not in r['name'].lower()]
    else:
        results = [r for r in results
                   if 'tuichu' not in r['name'].lower() and 'tuichu2' not in r['name'].lower()]

    log_results(results, log)

    if not results:
        return SceneResult()

    # 通用弹窗（悬赏拒绝 / 超鬼王门票）在任何模式下都最先处理
    if any('jujue' in r['name'].lower() for r in results):
        click_xy(recognizer, 870, 583)
        state.consecutive_challenge = 0
        state.last_clicked_tiaozhan = False
        return SceneResult()

    if click_center_in_results(recognizer, results, 'cgw'):
        state.consecutive_challenge = 0
        state.last_clicked_tiaozhan = False
        return SceneResult()

    flags = detect(results)

    result = _handle_switch(ctx, flags)
    if result is not None:
        return result

    if card57_enabled:
        if not recognizer.jjtp_card57_mode:
            _update_board_refresh_state(recognizer, log, flags)
            _maybe_enter_card57(ctx, flags)

        if recognizer.jjtp_card57_mode:
            recognizer.jjtp_consecutive_jingong = 0
            _handle_card57_mode(ctx, results, flags)
            return SceneResult()

    if flags.has_numbers:
        recognizer.skip_sleep = NUMBER_SLEEP

    if flags.has_jingong:
        recognizer.jjtp_consecutive_jingong += 1
    else:
        recognizer.jjtp_consecutive_jingong = 0

    if recognizer.jjtp_consecutive_jingong >= JINGONG_ANOMALY_LIMIT:
        log("连续点击jingong四次，异常停止")
        recognizer.stop_reason = "anomaly"
        recognizer.stop()
        return SceneResult(stop=True)

    consecutive, last_clicked, _handled = _handle_normal_mode(ctx, results, flags)
    state.consecutive_challenge = consecutive
    state.last_clicked_tiaozhan = last_clicked
    return SceneResult()


def handle_no_recognition(ctx):
    """未识别到图片时重置 jingong 连续计数，并推进退4等待超时计数。"""
    recognizer = ctx.recognizer
    _init_state(recognizer)
    recognizer.jjtp_consecutive_jingong = 0
    if recognizer.jjtp_card57_mode and recognizer.jjtp_card57_phase == 'wait_exit':
        recognizer.jjtp_wait_exit_rounds += 1
        if recognizer.jjtp_wait_exit_rounds >= WAIT_EXIT_LIMIT:
            ctx.log("退4等待退出画面超时，转入锁阵容阶段")
            recognizer.jjtp_card57_phase = 'lock'
            recognizer.jjtp_wait_exit_rounds = 0
