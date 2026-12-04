"""98堂论坛随机回帖（复用签到已建立的浏览器会话）。

签到流程完成登录后，按配置随机挑选若干帖子各回复一次，用于维持账号活跃度。
设计要点：

* 复用签到已经通过的 Cloudflare 校验与登录态，不重复启动浏览器；
* 只读取板块与帖子列表做随机抽选，避免固定目标被识别为脚本行为；
* 回复内容从配置模板中随机选取，并在两次回复之间插入随机间隔；
* 已回复的帖子按 tid 记录，可在设定天数内不再重复回复；
* 任何一步失败都只记录到结果列表，不影响签到本身的结论。
"""

import html
import json
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# 板块链接：forum.php?mod=forumdisplay&fid=NNN
BOARD_LINK_RE = re.compile(
    r'forum\.php\?mod=forumdisplay&(?:amp;)?fid=(\d+)[^"\']*["\'][^>]*>\s*([^<>]{1,80}?)\s*</a>'
)
# 版块分区标题（如「[综合讨论区]」）也带 forumdisplay 链接，但没有帖子，需要排除
BOARD_GROUP_RE = re.compile(r"^\s*[\[【][^\]】]{1,30}[\]】]\s*$")
# 不适合自动回复的板块关键字
UNSUITABLE_BOARD_KEYWORDS = (
    "投诉",
    "建议",
    "申诉",
    "禁言",
    "公告",
    "版规",
    "站务",
    "事务",
    "申请",
    "举报",
    "求片",
)
# 普通帖子行；置顶帖为 stickthread_，不参与抽选
NORMAL_THREAD_RE = re.compile(r'<tbody id="normalthread_(\d+)".*?</tbody>', re.S)
STICKY_THREAD_RE = re.compile(r'<tbody id="stickthread_(\d+)"', re.S)
# 帖子标题；标题内可能含 <b> 等高亮标签，先整体取出再剥离标签
THREAD_TITLE_RE = re.compile(r'class="s[^"]*xst[^"]*"[^>]*>(.+?)</a>', re.S)
# 表单校验值
FORMHASH_RE = re.compile(r'name="formhash"\s+value="([^"]+)"')

# 默认回复模板；用户可在配置中覆盖
DEFAULT_TEMPLATES = (
    "感谢分享，支持一下。",
    "多谢楼主，辛苦了。",
    "这个不错，收藏了。",
    "感谢发帖，先回个帖支持。",
    "支持一下，谢谢分享。",
)

# 与帖子标题语言不匹配时可能显得突兀的判定：标题含日文假名时优先用日文模板
JAPANESE_KANA_RE = re.compile(r"[\u3040-\u30ff]")

# 两次回复的最短间隔秒数：站点限制 15 秒内不能连续发帖，留出余量
MIN_REPLY_INTERVAL = 20

# 连续失败达到该次数即提前结束，避免网络异常时反复重试
MAX_CONSECUTIVE_FAILURES = 2


class SehuaForumReplyError(Exception):
    """回帖流程中可直接呈现给用户的异常。"""


class SehuaForumReply:
    """在已登录的浏览器会话中执行随机回帖。"""

    # 板块页地址
    BOARD_PAGE = "/forum.php?mod=forumdisplay&fid={fid}&page={page}"
    # 回帖提交接口（Discuz 快速回复，本站无需验证码）
    REPLY_ACTION = (
        "/forum.php?mod=post&action=reply&fid={fid}&tid={tid}"
        "&replysubmit=yes&infloat=yes&handlekey=fastpost&inajax=1"
    )

    def __init__(
        self,
        site_url: str,
        page: Any,
        log: Optional[Callable[[str], None]] = None,
        templates: Optional[List[str]] = None,
        exclude_tids: Optional[Set[str]] = None,
        count: int = 5,
        board_ids: Optional[List[str]] = None,
        interval_min: int = 30,
        interval_max: int = 90,
        max_boards: int = 6,
        max_pages: int = 2,
        timeout: int = 60,
    ) -> None:
        """初始化回帖执行器。

        :param site_url: 站点地址
        :param page: 已登录的浏览器页面对象
        :param log: 日志输出回调
        :param templates: 回复内容模板列表
        :param exclude_tids: 需要跳过的帖子 tid 集合（已回复过）
        :param count: 本次计划回复的帖子数量
        :param board_ids: 指定板块 fid 列表，留空时自动从论坛首页获取
        :param interval_min: 两次回复之间的最短间隔秒数
        :param interval_max: 两次回复之间的最长间隔秒数
        :param max_boards: 自动选板块时最多遍历的板块数
        :param max_pages: 每个板块最多读取的页数
        :param timeout: 页面超时秒数
        """
        self.site_url = (site_url or "").strip().rstrip("/")
        self.page = page
        self._log = log
        self.templates = [
            line.strip() for line in (templates or DEFAULT_TEMPLATES) if line.strip()
        ] or list(DEFAULT_TEMPLATES)
        self.exclude_tids = {str(tid) for tid in (exclude_tids or set())}
        self.count = max(1, min(20, int(count or 5)))
        self.board_ids = [str(item).strip() for item in (board_ids or []) if str(item).strip()]
        # 站点限制 15 秒内不能连续发帖，下限至少留到 20 秒
        self.interval_min = max(MIN_REPLY_INTERVAL, int(interval_min or 30))
        self.interval_max = max(self.interval_min, int(interval_max or 90))
        self.max_boards = max(1, min(20, int(max_boards or 6)))
        self.max_pages = max(1, min(5, int(max_pages or 2)))
        self.timeout = max(20, int(timeout or 60))
        # 记录每个板块贡献的候选数量，便于排查「抽不到帖子」的原因
        self._board_counter: Dict[Tuple[str, str], int] = {}

    def _log_info(self, message: str) -> None:
        """输出流程日志。

        :param message: 日志内容
        """
        if self._log:
            self._log(message)

    def _safe_goto(self, url: str, retries: int = 2) -> Tuple[bool, str]:
        """带重试与清场的页面跳转。

        站点响应慢或代理抖动时，上一次导航可能仍在进行，直接发起下一次会得到
        ``interrupted by another navigation`` 或 ``ERR_CONNECTION_CLOSED``。
        这里在失败后先跳转到 about:blank 清空导航状态，再重试。

        :param url: 目标地址
        :param retries: 失败后的额外重试次数
        :return: ``(是否成功, 失败说明)``
        """
        last_error = ""
        for attempt in range(retries + 1):
            try:
                self.page.goto(
                    url, wait_until="domcontentloaded", timeout=self.timeout * 1000
                )
                return True, ""
            except Exception as error:  # noqa: BLE001 - 交由调用方决定后续处理
                last_error = f"{type(error).__name__}: {error}"
                if attempt < retries:
                    # 上一次导航可能仍未结束，先清场再重试
                    try:
                        self.page.goto("about:blank", timeout=15000)
                    except Exception:  # noqa: BLE001 - 清场失败不阻塞重试
                        pass
                    time.sleep(3 + attempt * 2)
        return False, last_error

    def run(self) -> Tuple[str, List[Dict[str, Any]]]:
        """执行一次随机回帖。

        :return: ``(结果说明, 回帖明细列表)``
        """
        records: List[Dict[str, Any]] = []
        try:
            boards = self._resolve_boards()
        except SehuaForumReplyError as error:
            return str(error), records
        if not boards:
            return "未获取到可回复的板块", records

        candidates = self._collect_threads(boards)
        if not candidates:
            return "未找到可回复的帖子", records
        tally = self._tally()
        if tally:
            self._log_info(f"各板块候选分布：{tally}")

        picked = random.sample(candidates, min(self.count, len(candidates)))
        self._log_info(
            f"从 {len(candidates)} 个候选帖子中随机抽取 {len(picked)} 个准备回复"
        )

        succeeded = 0
        consecutive_failures = 0
        for index, thread in enumerate(picked, start=1):
            if index > 1:
                # 回复之间插入随机间隔，降低被识别为脚本行为的概率
                wait = random.randint(self.interval_min, self.interval_max)
                self._log_info(f"等待 {wait} 秒后回复下一个帖子")
                time.sleep(wait)
            ok, message, reply_text = self._reply_one(thread)
            record = {
                "tid": thread["tid"],
                "fid": thread["fid"],
                "title": thread["title"],
                "board": thread.get("board", ""),
                "message": message,
                "reply": reply_text,
                "success": ok,
            }
            records.append(record)
            if ok:
                succeeded += 1
                consecutive_failures = 0
                self._log_info(f"第 {index}/{len(picked)} 个回复成功：{thread['title']}")
            else:
                consecutive_failures += 1
                self._log_info(
                    f"第 {index}/{len(picked)} 个回复失败：{thread['title']} - {message}"
                )
                if consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES:
                    # 连续失败多为网络或代理异常，继续只会浪费时间与请求
                    self._log_info(
                        f"连续 {consecutive_failures} 个回复失败，提前结束本轮回帖"
                    )
                    break
        return f"随机回帖完成：成功 {succeeded}/{len(picked)}", records

    def _resolve_boards(self) -> List[Tuple[str, str]]:
        """确定要抽取帖子的板块列表。

        :return: ``[(fid, 板块名)]``
        """
        if self.board_ids:
            return [(fid, "") for fid in self.board_ids]
        ok, error = self._safe_goto(self.site_url + "/forum.php")
        if not ok:
            raise SehuaForumReplyError(f"论坛首页打开失败：{error}")
        time.sleep(3)
        content = self.page.content()
        boards = self._parse_boards(content)
        if not boards:
            raise SehuaForumReplyError("论坛首页未解析到可回复的板块")
        random.shuffle(boards)
        boards = boards[: self.max_boards]
        self._log_info(
            "自动选取板块：" + "、".join(f"{name}({fid})" for fid, name in boards)
        )
        return [(fid, name) for fid, name in boards]

    @staticmethod
    def _parse_boards(content: str) -> List[Tuple[str, str]]:
        """从论坛首页 HTML 解析可回复的板块列表。

        排除分区标题（形如 ``[综合讨论区]``，本身没有帖子）与投诉、建议、
        公告等不适合自动回复的板块。

        :param content: 论坛首页 HTML
        :return: ``[(fid, 板块名)]``
        """
        seen: Dict[str, str] = {}
        for match in BOARD_LINK_RE.finditer(content):
            fid = match.group(1)
            name = html.unescape(match.group(2)).strip()
            if not name or fid in seen:
                continue
            # 跳过无意义的导航项
            if len(name) < 2:
                continue
            # 分区标题只用于分组，本身没有帖子
            if BOARD_GROUP_RE.match(name):
                continue
            # 投诉/建议/公告等板块不适合自动回复
            if any(keyword in name for keyword in UNSUITABLE_BOARD_KEYWORDS):
                continue
            seen[fid] = name
        return list(seen.items())

    def _tally(self) -> str:
        """汇总各板块贡献的候选帖子数量，便于排查抽选结果。

        :return: 形如「国产原创(2):12、亚洲无码原创(36):27」的说明
        """
        if not self._board_counter:
            return ""
        parts = [
            f"{name}({fid}):{count}"
            for (fid, name), count in self._board_counter.items()
            if count
        ]
        return "、".join(parts)

    def _collect_threads(self, boards: List[Tuple[str, str]]) -> List[Dict[str, Any]]:
        """遍历板块读取候选帖子。

        :param boards: ``[(fid, 板块名)]``
        :return: 候选帖子列表
        """
        candidates: List[Dict[str, Any]] = []
        # 跨板块、跨页可能出现同一 tid，抽选前必须去重
        seen_tids: Set[str] = set()
        failed_boards = 0
        for fid, board_name in boards:
            for page_no in range(1, self.max_pages + 1):
                url = self.site_url + self.BOARD_PAGE.format(fid=fid, page=page_no)
                ok, error = self._safe_goto(url)
                if not ok:
                    self._log_info(f"板块 {fid} 第 {page_no} 页打开失败：{error}")
                    failed_boards += 1
                    # 连续多个板块失败说明网络或代理异常，提前结束扫描
                    if failed_boards >= 3:
                        self._log_info("连续多个板块打开失败，提前结束候选收集")
                        return candidates
                    break
                failed_boards = 0
                time.sleep(2)
                content = self.page.content()
                sticky = set(STICKY_THREAD_RE.findall(content))
                found = 0
                for match in NORMAL_THREAD_RE.finditer(content):
                    tid = match.group(1)
                    if tid in sticky or tid in self.exclude_tids or tid in seen_tids:
                        # 置顶帖与已回复帖子不参与抽选
                        continue
                    title_match = THREAD_TITLE_RE.search(match.group(0))
                    if not title_match:
                        continue
                    title = html.unescape(re.sub(r"<[^>]+>", "", title_match.group(1))).strip()
                    if not title:
                        continue
                    seen_tids.add(tid)
                    candidates.append(
                        {"tid": tid, "fid": fid, "title": title, "board": board_name}
                    )
                    found += 1
                if found:
                    key = (fid, board_name)
                    self._board_counter[key] = self._board_counter.get(key, 0) + found
                if found == 0:
                    # 本页没有可回复帖子，后续页通常也不会更多，换下一个板块
                    break
        return candidates

    def _reply_one(self, thread: Dict[str, Any]) -> Tuple[bool, str, str]:
        """回复单个帖子。

        :param thread: 帖子信息
        :return: ``(是否成功, 结果说明, 实际提交的回复内容)``
        """
        reply_text = random.choice(self.templates)
        tid = thread["tid"]
        fid = thread["fid"]
        try:
            ok, error = self._safe_goto(
                f"{self.site_url}/forum.php?mod=viewthread&tid={tid}"
            )
            if not ok:
                return False, f"帖子页打开失败：{error}", reply_text
            time.sleep(2)
            content = self.page.content()
            formhash_match = FORMHASH_RE.search(content)
            if not formhash_match:
                return False, "帖子页未取到 formhash（可能是权限或登录态问题）", reply_text
            formhash = formhash_match.group(1)
            body = self.page.inner_text("body")
            for hint in ("您需要登录后才可以回帖", "抱歉，您没有权限", "该帖仅作者可见"):
                if hint in body:
                    return False, hint, reply_text

            script = """
            async ([url, formhash, message]) => {
              const params = new URLSearchParams({
                formhash: formhash,
                handlekey: 'fastpost',
                subject: '',
                message: message,
                usesig: '1',
                posttime: String(Math.floor(Date.now() / 1000))
              });
              const response = await fetch(url, {
                method: 'POST',
                headers: {
                  'Content-Type': 'application/x-www-form-urlencoded',
                  'X-Requested-With': 'XMLHttpRequest'
                },
                body: params.toString(),
                credentials: 'include'
              });
              return (await response.text()).slice(0, 600);
            }
            """
            result = self.page.evaluate(
                script,
                [
                    self.site_url
                    + self.REPLY_ACTION.format(fid=fid, tid=tid),
                    formhash,
                    reply_text,
                ],
            )
        except Exception as error:  # noqa: BLE001 - 网络与浏览器异常统一转为可见结果
            return False, f"{type(error).__name__}: {error}", reply_text

        ok, message = self._parse_reply_result(str(result))
        return ok, message, reply_text

    @staticmethod
    def _parse_reply_result(result: str) -> Tuple[bool, str]:
        """解析 Discuz 回帖响应。

        :param result: 响应文本
        :return: ``(是否成功, 结果说明)``
        """
        if "succeedhandle" in result or "回复成功" in result:
            return True, "回复成功"
        error_match = re.search(r"errorhandle_[a-z]*\('([^']*)'\)", result)
        if error_match:
            return False, error_match.group(1)[:120]
        if "抱歉" in result or "无法" in result:
            text = re.sub(r"<[^>]+>", "", result).strip()
            return False, text[:120] or "站点拒绝回复"
        # 部分成功响应不带 succeedhandle，只返回楼层片段
        try:
            payload = json.loads(result)
            if isinstance(payload, dict) and payload.get("code") == 200:
                return True, str(payload.get("message") or "回复成功")
        except Exception:  # noqa: BLE001 - 非 JSON 属正常情况
            pass
        return False, f"未识别的响应：{result[:120]}"
