"""版本与发布信息（程序内唯一来源）。

改版本时只改这里的 ``VERSION``；窗口标题、关于框、通知 AppID、更新清单
生成脚本都从它读取。发布新版本还需要同步更新 README、更新日志及网页文档。
"""

APP_NAME = "YYS-AUTO-OPT"
VERSION = "v1.0.3-beta"

# Windows 任务栏 / 系统通知使用的 AppUserModelID，必须与版本号同步。
APP_USER_MODEL_ID = f"yysauto.application.{VERSION}"

# 本分支的维护者与仓库信息（关于框、设置页、更新器使用）。
AUTHOR = "XieJinH"
REPO_URL = "https://github.com/XieJinH/YYS-AUTO-OPT"

# 更新清单固定从默认分支读取。发布新版本时先推送最新的 update_manifest.json。
UPDATE_MANIFEST_URL = (
    "https://raw.githubusercontent.com/XieJinH/YYS-AUTO-OPT/main/update_manifest.json"
)
