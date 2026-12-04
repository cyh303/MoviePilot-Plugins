"""98堂（色花堂）论坛每日自动签到插件。

插件使用内嵌浏览器通过站点的 Cloudflare 校验与年龄确认页，使用账号、密码与
安全提问登录 Discuz 论坛，自动识别并解答旋转验证码后完成每日签到。
"""

import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pytz
from apscheduler.triggers.cron import CronTrigger

from app.core.event import Event, eventmanager
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import EventType, MessageType

from .signer import QUESTION_CHOICES, SehuaSigner, scan_driver_pids, terminate_pids

# 插件数据中已废弃的键，初始化时清理
_LEGACY_DATA_KEYS = ("nav", "nav_cache", "forum_driver_pids")


class SehuaSignIn(_PluginBase):
    """98堂（色花堂）论坛每日自动签到插件。"""

    # 插件名称
    plugin_name = "98堂自动签到"
    # 插件描述
    plugin_desc = "色花堂/98堂 Discuz 论坛每日自动签到，可选随机回帖维持账号活跃。"
    # 插件图标
    plugin_icon = "world.png"
    # 插件版本
    plugin_version = "2.2.0"
    # 插件作者
    plugin_author = "cyh303"
    # 插件配置项ID前缀
    plugin_config_prefix = "sehuasignin_"
    # 加载顺序
    plugin_order = 0
    # 可使用的用户级别
    auth_level = 1

    # 私有配置
    _enabled: bool = False
    _notify: bool = False
    _onlyonce: bool = False
    _cron: str = "0 8 * * *"
    _site_url: str = "https://sehuatang.org"
    _proxy: str = ""
    _username: str = ""
    _password: str = ""
    _question_id: str = "7"
    _answer: str = ""
    _captcha_retry: int = 12
    _headless: bool = True
    _timeout: int = 60

    # 随机回帖配置
    _reply_enabled: bool = False
    _reply_count: int = 5
    _reply_templates: str = ""
    _reply_boards: str = ""
    _reply_interval_min: int = 30
    _reply_interval_max: int = 90
    _reply_dedup_days: int = 30

    # 运行状态
    _running: bool = False
    _lock: Optional[threading.Lock] = None

    def init_plugin(self, config: dict = None) -> None:
        """根据插件配置初始化运行状态。

        :param config: 插件配置字典
        """
        self.stop_service()
        self._running = False
        if self._lock is None:
            self._lock = threading.Lock()

        self._enabled = False
        self._notify = False
        self._onlyonce = False
        self._cron = "0 8 * * *"
        self._site_url = "https://sehuatang.org"
        self._proxy = ""
        self._username = ""
        self._password = ""
        self._question_id = "7"
        self._answer = ""
        self._captcha_retry = 12
        self._headless = True
        self._timeout = 60
        self._reply_enabled = False
        self._reply_count = 5
        self._reply_templates = ""
        self._reply_boards = ""
        self._reply_interval_min = 30
        self._reply_interval_max = 90
        self._reply_dedup_days = 30

        if config:
            self._enabled = bool(config.get("enabled"))
            self._notify = bool(config.get("notify"))
            self._onlyonce = bool(config.get("onlyonce"))
            self._cron = str(config.get("cron") or "0 8 * * *")
            self._site_url = str(config.get("site_url") or "https://sehuatang.org").rstrip("/")
            self._proxy = str(config.get("proxy") or "")
            self._username = str(config.get("username") or "")
            self._password = str(config.get("password") or "")
            self._question_id = str(config.get("question_id") or "0")
            self._answer = str(config.get("answer") or "")
            self._captcha_retry = max(6, int(config.get("captcha_retry") or 12))
            self._headless = bool(config.get("headless", True))
            self._timeout = int(config.get("timeout") or 60)
            self._reply_enabled = bool(config.get("reply_enabled"))
            self._reply_count = max(1, min(20, int(config.get("reply_count") or 5)))
            self._reply_templates = str(config.get("reply_templates") or "")
            self._reply_boards = str(config.get("reply_boards") or "")
            self._reply_interval_min = max(
                20, int(config.get("reply_interval_min") or 30)
            )
            self._reply_interval_max = max(
                self._reply_interval_min,
                int(config.get("reply_interval_max") or 90),
            )
            self._reply_dedup_days = max(
                1, min(365, int(config.get("reply_dedup_days") or 30))
            )

        # 清理论坛浏览功能遗留的数据
        for key in _LEGACY_DATA_KEYS:
            try:
                self.save_data(key, None)
            except Exception:  # noqa: BLE001 - 清理失败不影响插件加载
                pass

        # 回收上一次插件实例遗留的浏览器进程
        self._cleanup_orphan_browsers()

        if self._onlyonce and self._enabled:
            logger.info("【98堂签到】立即运行一次")
            self._onlyonce = False
            config = dict(config or {})
            config["onlyonce"] = False
            self.update_config(config)
            threading.Thread(target=self.signin, name="SehuaSignInOnce", daemon=True).start()

    def get_state(self) -> bool:
        """获取插件启用状态。

        :return: 是否已启用
        """
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。

        :return: 命令定义列表
        """
        return [
            {
                "cmd": "/sehua_signin",
                "event": "PluginAction",
                "desc": "立即执行 98堂签到",
                "category": "签到",
                "data": {"action": "sehua_signin"},
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表。

        :return: API 定义列表
        """
        return [
            {
                "path": "/signin",
                "endpoint": self.api_signin,
                "methods": ["GET"],
                "summary": "立即执行一次 98堂签到",
                "description": "手动触发一次签到流程，返回执行结果。",
            }
        ]

    @eventmanager.register(EventType.PluginAction)
    def handle_plugin_action(self, event: Event) -> None:
        """响应远程命令 `/sehua_signin`。

        `get_command()` 只是把命令展示给前端；真正执行需要注册 PluginAction
        事件处理器。此前只声明未注册，导致点命令无任何反应。

        :param event: 事件对象
        """
        if not event or not event.event_data:
            return
        if event.event_data.get("action") != "sehua_signin":
            return
        if not self._enabled:
            logger.warning("【98堂签到】插件未启用，忽略命令")
            return
        logger.info("【98堂签到】收到命令，立即执行一次")
        threading.Thread(
            target=self.signin, name="SehuaSignInCommand", daemon=True
        ).start()

    @staticmethod
    def _envelope(success: bool, message: str, data: Any = None) -> Dict[str, Any]:
        """构造插件 API 的标准响应体。

        MoviePilot 前端要求插件接口返回恰好包含 success、message、data 三个字段的
        响应体，多一个或少一个字段都会被判定为无效响应；因此统一在此处封装。

        :param success: 是否成功
        :param message: 结果说明
        :param data: 附加数据
        :return: 标准响应字典
        """
        return {"success": bool(success), "message": str(message or ""), "data": data}

    def api_signin(self) -> Dict[str, Any]:
        """手动触发一次签到并返回结果。

        :return: 执行结果字典
        """
        success, message = self.signin()
        return self._envelope(success, message)

    def _remember_driver(self, pids: Any) -> None:
        """记录本次启动的浏览器进程 PID，便于插件重载后回收。

        :param pids: 本次启动新增的 driver 进程 PID 列表
        """
        try:
            self.save_data("driver_pids", [int(pid) for pid in pids])
        except Exception:  # noqa: BLE001 - 记录失败不影响签到
            pass

    def _cleanup_orphan_browsers(self) -> None:
        """回收上次插件实例遗留的浏览器进程。

        插件重载会丢弃运行时引用，旧浏览器进程不再被释放；这里依据上次记录的 PID
        将其关闭，避免长期占用内存。只会终止命令行确认为 playwright driver 的进程，
        并在后台线程中执行以免拖慢插件加载。
        """
        try:
            recorded = self.get_data("driver_pids") or []
        except Exception:  # noqa: BLE001 - 读取失败时跳过清理
            recorded = []
        if not recorded:
            return
        alive = scan_driver_pids()
        targets = {int(pid) for pid in recorded if int(pid) in alive}
        self.save_data("driver_pids", [])
        if not targets:
            return
        logger.info(f"【98堂签到】回收上次遗留的浏览器进程：{sorted(targets)}")

        def _worker() -> None:
            """在后台线程中回收遗留的浏览器进程。"""
            terminate_pids(targets)

        threading.Thread(
            target=_worker, name="SehuaSignInCleanup", daemon=True
        ).start()

    def get_service(self) -> List[Dict[str, Any]]:
        """返回插件的定时服务列表。

        :return: 定时服务定义列表
        """
        if self._enabled and self._cron:
            try:
                return [
                    {
                        "id": f"{self.__class__.__name__}_signin",
                        "name": "98堂自动签到",
                        "trigger": CronTrigger.from_crontab(self._cron),
                        "func": self.signin,
                        "kwargs": {},
                    }
                ]
            except Exception as error:  # noqa: BLE001 - 非法 cron 表达式时给出可见日志
                logger.error(f"【98堂签到】定时任务表达式无效：{error}")
        return []

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单与默认配置。

        :return: ``(表单结构, 默认配置)``
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {"model": "notify", "label": "发送通知"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {"model": "onlyonce", "label": "立即运行一次"}}
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {"component": "VSwitch", "props": {"model": "headless", "label": "无头浏览器"}}
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VCronField",
                                        "props": {
                                            "model": "cron",
                                            "label": "执行周期",
                                            "placeholder": "5位cron表达式，如 0 8 * * *",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "site_url",
                                            "label": "站点地址",
                                            "placeholder": "https://sehuatang.org",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {"model": "username", "label": "账号"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "password",
                                            "label": "密码",
                                            "type": "password",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSelect",
                                        "props": {
                                            "model": "question_id",
                                            "label": "安全提问",
                                            "items": QUESTION_CHOICES,
                                            "hint": "账号设置的安全提问，未设置请选择不设置",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {"model": "answer", "label": "安全提问答案"},
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "proxy",
                                            "label": "代理地址",
                                            "placeholder": "http://127.0.0.1:7890，留空则不使用代理",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "captcha_retry",
                                            "label": "验证码重试次数",
                                            "type": "number",
                                            "hint": "支持旋转与拼图（拖动）类型；遇到暂不支持的类型或站点限流时按此上限重试",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "timeout",
                                            "label": "超时（秒）",
                                            "type": "number",
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "站点需经代理访问；签到需要浏览器通过 Cloudflare 校验与年龄确认页，单次执行约需 1 分钟。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "warning",
                                            "variant": "tonal",
                                            "text": "账号密码仅保存在本机插件配置中，请勿在公共环境使用。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VDivider",
                                        "props": {"class": "my-3"},
                                    },
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "title": "随机回帖（默认关闭）",
                                            "text": "签到完成后，随机挑选若干帖子各回复一次。"
                                            "「每日回帖总量」是当天累计上限，"
                                            "重复触发签到不会超过该数量。"
                                            "自动回帖属于站点反垃圾规则重点监控的行为，"
                                            "请自行评估账号风险：建议保持较小数量与较长间隔，"
                                            "并填写符合板块主题的回复内容。",
                                        },
                                    },
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "reply_enabled",
                                            "label": "启用随机回帖",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "reply_count",
                                            "label": "每日回帖总量",
                                            "type": "number",
                                            "hint": "1-20，建议 3-5。按天累计封顶："
                                            "当天已回复够数量后，再触发签到也不会继续发帖",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "reply_interval_min",
                                            "label": "最短间隔（秒）",
                                            "type": "number",
                                            "hint": "两次回复之间的最短等待秒数",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "reply_interval_max",
                                            "label": "最长间隔（秒）",
                                            "type": "number",
                                            "hint": "实际等待时间在最短与最长之间随机",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "reply_templates",
                                            "label": "回复内容模板（每行一条）",
                                            "rows": 4,
                                            "placeholder": "感谢分享，支持一下。\n多谢楼主，辛苦了。",
                                            "hint": "留空使用内置默认模板；每次从列表中随机选取一条提交",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "reply_boards",
                                            "label": "限定板块 fid（每行一个）",
                                            "rows": 4,
                                            "placeholder": "留空表示自动从论坛首页选板块",
                                            "hint": "填写后只在指定板块内抽选帖子",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "reply_dedup_days",
                                            "label": "去重天数",
                                            "type": "number",
                                            "hint": "同一帖子在此天数内不重复回复",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "notify": False,
            "onlyonce": False,
            "headless": True,
            "cron": "0 8 * * *",
            "site_url": "https://sehuatang.org",
            "username": "",
            "password": "",
            "question_id": "7",
            "answer": "",
            "proxy": "",
            "captcha_retry": 12,
            "timeout": 60,
            "reply_enabled": False,
            "reply_count": 5,
            "reply_templates": "",
            "reply_boards": "",
            "reply_interval_min": 30,
            "reply_interval_max": 90,
            "reply_dedup_days": 30,
        }

    def get_page(self) -> Optional[List[dict]]:
        """返回插件运行状态页面。

        :return: 页面配置
        """
        status = self.get_data("status") or {}
        history = self.get_data("history") or []

        if not self._enabled:
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "插件未启用，启用后每日按设定周期自动签到。",
                    },
                }
            ]

        last_time = status.get("time") or "尚未执行"
        last_result = status.get("message") or "—"
        last_state = "成功" if status.get("success") else ("失败" if status else "—")
        rows = [
            {
                "component": "VListItem",
                "props": {
                    "title": f"{item.get('time', '')}  {'成功' if item.get('success') else '失败'}",
                    "subtitle": item.get("message", ""),
                },
            }
            for item in history[:10]
        ]
        blocks: List[dict] = [
            {
                "component": "VAlert",
                "props": {
                    "type": "success" if status.get("success") else "warning",
                    "variant": "tonal",
                    "title": f"最近一次执行：{last_state}",
                    "text": f"{last_time}　{last_result}",
                },
            },
            {
                "component": "VCard",
                "props": {"class": "mt-3", "variant": "tonal"},
                "content": [
                    {"component": "VCardTitle", "props": {"text": "执行记录"}},
                    {
                        "component": "VList",
                        "props": {"density": "compact"},
                        "content": rows,
                    },
                ],
            },
        ]
        blocks.extend(self._reply_page_blocks())
        return blocks

    def _reply_page_blocks(self) -> List[dict]:
        """构造回帖记录页面片段。

        :return: 页面配置列表；未启用回帖时返回空列表
        """
        if not self._reply_enabled:
            return []
        try:
            reply_history = list(self.get_data("reply_history") or [])
        except Exception:  # noqa: BLE001 - 读取失败时仅隐藏列表
            reply_history = []
        today = datetime.now(pytz.timezone("Asia/Shanghai")).strftime("%Y-%m-%d")
        today_items = [item for item in reply_history if item.get("date") == today]
        today_success = sum(1 for item in today_items if item.get("success"))
        rows = [
            {
                "component": "VListItem",
                "props": {
                    "title": f"{'成功' if item.get('success') else '失败'}　{item.get('title', '')}",
                    "subtitle": f"{item.get('time', '')}　{item.get('reply', '')}"
                    f"{'　' + item.get('message', '') if not item.get('success') else ''}",
                },
            }
            for item in reply_history[:10]
        ]
        return [
            {
                "component": "VAlert",
                "props": {
                    "class": "mt-3",
                    "type": "info",
                    "variant": "tonal",
                    "title": f"随机回帖：今日 {today_success}/{len(today_items)} 成功",
                    "text": f"每日上限 {self._reply_count} 个，间隔 "
                    f"{self._reply_interval_min}-{self._reply_interval_max} 秒，"
                    f"同一帖子 {self._reply_dedup_days} 天内不重复。",
                },
            },
            {
                "component": "VCard",
                "props": {"class": "mt-3", "variant": "tonal"},
                "content": [
                    {"component": "VCardTitle", "props": {"text": "回帖记录"}},
                    {
                        "component": "VList",
                        "props": {"density": "compact"},
                        "content": rows
                        or [
                            {
                                "component": "VListItem",
                                "props": {"title": "暂无回帖记录"},
                            }
                        ],
                    },
                ],
            },
        ]

    def stop_service(self) -> None:
        """停止插件后台服务并释放资源。"""
        self._running = False

    @staticmethod
    def _split_lines(raw: str) -> List[str]:
        """把多行配置拆成去空的列表。

        :param raw: 原始多行文本
        :return: 非空行列表
        """
        return [line.strip() for line in str(raw or "").splitlines() if line.strip()]

    def _recent_replied_tids(self) -> set:
        """读取去重窗口内已回复过的帖子 tid。

        :return: 需要跳过的 tid 集合
        """
        try:
            history = self.get_data("reply_history") or []
        except Exception:  # noqa: BLE001 - 读取失败时不做去重，不影响回帖
            return set()
        cutoff = datetime.now(pytz.timezone("Asia/Shanghai")) - timedelta(
            days=self._reply_dedup_days
        )
        tids = set()
        for item in history:
            if not item.get("success"):
                continue
            stamp = str(item.get("date") or "")
            try:
                record_date = datetime.strptime(stamp, "%Y-%m-%d")
            except ValueError:
                continue
            if record_date.replace(tzinfo=cutoff.tzinfo) >= cutoff:
                tids.add(str(item.get("tid")))
        return tids

    def _today_replied_count(self) -> int:
        """统计当天已成功回复的帖子数量。

        用于「每日总量封顶」：一次签到成功回复若干帖后，同一天再次触发签到
        不应继续发帖，避免单日发帖量翻倍。

        :return: 今日成功回复数
        """
        try:
            history = self.get_data("reply_history") or []
        except Exception:  # noqa: BLE001 - 读取失败时按 0 处理，交由去重兜底
            return 0
        today = datetime.now(pytz.timezone("Asia/Shanghai")).strftime("%Y-%m-%d")
        return sum(
            1 for item in history if item.get("date") == today and item.get("success")
        )

    def _reply_options(self) -> Dict[str, Any]:
        """组装传给签到执行器的回帖配置。

        「每次回帖数量」是**每日总量**：一天内无论触发几次签到，成功回复数
        都不会超过该值。这里先扣除当天已成功回帖的数量，只把剩余额度交给
        本次执行，避免手动重跑或补跑导致一天发帖数翻倍。

        :return: 回帖配置字典；未启用时 count 为 0
        """
        if not self._reply_enabled or self._reply_count <= 0:
            return {"count": 0}
        used_today = self._today_replied_count()
        remaining = max(0, self._reply_count - used_today)
        if remaining <= 0:
            logger.info(
                f"【98堂签到】今日已回复 {used_today} 个帖子，"
                f"达到每日上限 {self._reply_count}，本次跳过回帖"
            )
            return {"count": 0}
        return {
            "count": remaining,
            "templates": self._split_lines(self._reply_templates),
            "board_ids": self._split_lines(self._reply_boards),
            "interval_min": self._reply_interval_min,
            "interval_max": self._reply_interval_max,
            "exclude_tids": self._recent_replied_tids(),
        }

    def _save_reply_records(self, records: List[Dict[str, Any]], now: str) -> None:
        """把本次回帖明细并入历史记录，按 tid 覆盖同日记录。

        :param records: 回帖明细列表
        :param now: 本次执行时间，格式 ``%Y-%m-%d %H:%M:%S``
        """
        if not records:
            return
        day = now.split(" ")[0]
        try:
            history = list(self.get_data("reply_history") or [])
        except Exception:  # noqa: BLE001 - 读取失败时以新记录重建
            history = []
        for record in records:
            entry = {
                "date": day,
                "time": now,
                "tid": str(record.get("tid")),
                "fid": str(record.get("fid")),
                "title": str(record.get("title") or "")[:80],
                "reply": str(record.get("reply") or "")[:120],
                "message": str(record.get("message") or "")[:120],
                "success": bool(record.get("success")),
            }
            for index, existing in enumerate(history):
                if existing.get("date") == day and str(existing.get("tid")) == entry["tid"]:
                    history[index] = entry
                    break
            else:
                history.insert(0, entry)
        self.save_data("reply_history", history[:300])

    def signin(self) -> Tuple[bool, str]:
        """执行一次签到并记录结果。

        :return: ``(是否成功, 结果说明)``
        """
        if self._lock is None:
            self._lock = threading.Lock()
        if not self._lock.acquire(blocking=False):
            return False, "已有签到任务正在执行"
        try:
            self._running = True
            signer = SehuaSigner(
                site_url=self._site_url,
                username=self._username,
                password=self._password,
                question_id=self._question_id,
                answer=self._answer,
                proxy=self._proxy,
                captcha_retry=self._captcha_retry,
                headless=self._headless,
                timeout=self._timeout,
                log=lambda message: logger.info(f"【98堂签到】{message}"),
                on_driver=self._remember_driver,
                reply_options=self._reply_options(),
            )
            success, message = signer.run()
            reply_records = list(getattr(signer, "reply_records", []) or [])
        finally:
            self._running = False
            self._lock.release()

        now = datetime.now(pytz.timezone("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        logger.info(f"【98堂签到】执行结果：{'成功' if success else '失败'} {message}")
        self._save_reply_records(reply_records, now)
        self.save_data("status", {"time": now, "success": success, "message": message})

        history = list(self.get_data("history") or [])
        history.insert(0, {"time": now, "success": success, "message": message})
        self.save_data("history", history[:30])

        if self._notify:
            self.post_message(
                mtype=MessageType.Plugin,
                title="【98堂自动签到】成功" if success else "【98堂自动签到】失败",
                text=f"时间：{now}\n结果：{message}",
            )
        return success, message
