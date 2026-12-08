"""桌面通知音效的音量 —— 0 到 100 的整数，0 = 静音。

一个数、一处定义：设置页那一格的上下限、服务端的校验、GET 缺键时的兜底
都从这里取。前端只在拿不到这个值时用同一个数兜底（`notify-volume.js`），
真值永远以服务端为准。

它不是「是否启用通知」那个开关（`cascade_notify` 管的是文件监听）：
这里只管音量，通知本身照旧按各自的开关与焦点判据决定弹不弹。
"""

from __future__ import annotations

#: `data/settings.json` 里的键名。
SETTING_KEY = "notify_volume"

#: 出厂默认（百分比）。与 `data/settings.example.json` 必须同值。
DEFAULT = 60

MINIMUM = 0
MAXIMUM = 100


def is_valid(value: object) -> bool:
    """服务端收不收这个值。

    只收真正的整数：`isinstance(True, int)` 是 True，布尔必须单独挡
    （`effort_level: true` 被当成档 1 是同一个坑）。
    """
    return (not isinstance(value, bool)
            and isinstance(value, int)
            and MINIMUM <= value <= MAXIMUM)
