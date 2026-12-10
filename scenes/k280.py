"""困28队员场景处理。

队员不统计挑战次数，只按图片类型点击：jujue 点固定坐标 (870, 583)，
baozang 与单人/队长一致（点图片中心，0.5s 后再点预设坐标），
jieshou 点图片中心，jiangli 系列点预设坐标。

宝箱（``baoxiang.png``）刷在探索界面上、与妖气封印同一位置，不是副本内的宝藏
（``baozang.png``）；按识别到的实际坐标点击。
"""

from __future__ import annotations

import time

from scenes.scene_api import SceneResult
from scenes.scene_common import click_center, click_xy

# 点击预设坐标（recognizer.click_x / click_y）的奖励类图片
REWARD_NAMES = ['jiangli', 'jianglik28', 'shengli']
# 探索界面上刷出的宝箱（与妖气封印同位置），点开领取
CHEST_NAMES = ('baoxiang',)


def handle_scene(ctx):
    """处理一轮识别结果。"""
    state = ctx.state
    recognizer = ctx.recognizer
    log = ctx.log
    results = ctx.results

    for r in results:
        log(r['name'].replace('.png', ''))
        name_lower = r['name'].lower()

        if 'jujue' in name_lower:
            click_xy(recognizer, 870, 583)
            state.consecutive_challenge = 0
        elif 'cgw' in name_lower:
            click_center(recognizer, r)
            state.consecutive_challenge = 0
        elif 'baoxiang' in name_lower:
            click_center(recognizer, r)
            state.consecutive_challenge = 0
            state.last_clicked_tiaozhan = False
        elif 'baozang' in name_lower:
            click_center(recognizer, r)
            time.sleep(0.5)
            click_xy(recognizer)
            state.consecutive_challenge = 0
            state.last_clicked_tiaozhan = False
        elif 'jieshou' in name_lower:
            click_center(recognizer, r)
            state.consecutive_challenge = 0
            state.last_clicked_tiaozhan = False
        elif any(x in name_lower for x in REWARD_NAMES):
            click_xy(recognizer)
            state.consecutive_challenge = 0
            state.last_clicked_tiaozhan = False

    return SceneResult()
