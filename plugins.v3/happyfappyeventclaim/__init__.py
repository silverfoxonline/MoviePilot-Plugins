"""HappyFappy 活动礼物领取；详情页只读取缓存。"""
import datetime
import re
import threading
from urllib.parse import urljoin, urlsplit
from typing import Any, Dict, List, Tuple

import pytz
import requests
from lxml import etree
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from app.db.oper.site import SiteOper
from app.schemas.types import MessageType
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase


def parse_calendar(page: str, today: datetime.date) -> dict:
    root = etree.HTML(page or "")
    if root is None:
        raise ValueError("活动页面为空")
    calendars = root.xpath("//*[@id='gift-event-calendar']")
    if len(calendars) != 1:
        raise ValueError("未识别到唯一活动日历")
    calendar = calendars[0]
    headings = calendar.xpath(".//*[@id='gift-event-title']")
    headers = calendar.xpath("./header")
    if len(headings) != 1 or len(headers) != 1:
        raise ValueError("活动标题或日期缺失")
    header = " ".join(" ".join(headers[0].itertext()).split())
    match = re.search(r"(\d{1,2} [A-Za-z]{3} \d{4})\s*[–-]\s*(\d{1,2} [A-Za-z]{3} \d{4})", header)
    if not match:
        raise ValueError("未识别到活动起止日期")
    start, end = (datetime.datetime.strptime(value, "%d %b %Y").date() for value in match.groups())
    if end < start or (end - start).days > 366:
        raise ValueError("活动日期范围无效")
    dates = {day.strftime("%d %b").lstrip("0"): day for day in
             (start + datetime.timedelta(days=i) for i in range((end - start).days + 1))}
    cards = calendar.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' gift-event-day ')]")
    days = []
    for card in cards:
        labels = card.xpath("./span")
        if len(labels) < 2:
            raise ValueError("日历日期或状态缺失")
        label = " ".join(labels[0].itertext()).strip()
        state = " ".join(labels[1].itertext()).strip().lower()
        date = dates.get(label)
        if date is None:
            raise ValueError("日历日期不在活动范围内")
        status = {"opened": "已领取", "locked": "待开放" if date > today else "状态未知"}.get(state, "状态未知")
        days.append({"date": date.isoformat(), "status": status})
    if len(days) != len(dates) or len({day["date"] for day in days}) != len(days):
        raise ValueError("日历日期不完整或重复")
    gift = calendar.xpath(".//*[@id='gift-open']")
    reward = []
    if len(gift) == 1 and "is-open" in gift[0].get("class", "").split():
        reward = [" ".join(" ".join(node.itertext()).split()) for node in gift[0].xpath(".//*[@data-event-reward]")]
    return {"title": " ".join(headings[0].itertext()).strip(), "start": start.isoformat(), "end": end.isoformat(),
            "days": days, "reward": reward[0] if reward else ""}


class HappyFappyEventClaim(_PluginBase):
    plugin_name = "HP活动领取"
    plugin_desc = "领取 HappyFappy 活动礼物并展示领取记录"
    plugin_icon = "https://raw.githubusercontent.com/silverfoxonline/MoviePilot-Plugins/main/icons/event-claim/happyfappy.ico"
    plugin_version = "1.0.10"
    plugin_author = "silverfoxonline"
    author_url = "https://github.com/silverfoxonline/MoviePilot-Plugins"
    plugin_config_prefix = "happyfappyeventclaim_"
    plugin_order = 14
    auth_level = 1

    URL = "https://www.happyfappy.net/events.php?id=5"
    DEFAULT_CRON = "5 9 * * *"
    _enabled = False
    _onlyonce = False
    _notify = True
    _cookie = ""
    _cron = DEFAULT_CRON
    _random_delay = 0
    _lock = threading.Lock()

    _failure_retry_lock = threading.RLock()
    _failure_retries = 3
    _failure_stopping = False

    def init_plugin(self, config: dict = None):
        config = config or {}
        self._stop_failure_retry()
        try:
            self._failure_retries = min(max(int(config.get("failure_retries", 3)), 0), 10)
        except (TypeError, ValueError):
            self._failure_retries = 3
        self._failure_stopping = False
        self._enabled = bool(config.get("enabled", False))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._notify = bool(config.get("notify", True))
        self._cookie = (config.get("cookie") or "").strip()
        self._cron = config.get("cron") or self.DEFAULT_CRON
        try:
            self._random_delay = min(60, max(0, int(config.get("random_delay", 0))))
        except (TypeError, ValueError):
            self._random_delay = 0

    @staticmethod
    def _now():
        return datetime.datetime.now(pytz.timezone(settings.TZ))

    def get_state(self) -> bool:
        return self._enabled or self._onlyonce or bool((self.get_config() or {}).get("onlyonce"))

    def get_service(self) -> List[Dict[str, Any]]:
        services = []
        if (self.get_config() or {}).get("onlyonce", self._onlyonce):
            services.append({"id": "HappyFappyEventClaimOnce", "name": "HP活动奖励立即领取",
                             "trigger": DateTrigger(run_date=self._now() + datetime.timedelta(seconds=3), timezone=settings.TZ),
                             "func": self.claim_rewards, "func_kwargs": {"onlyonce": True},
                             "kwargs": {"misfire_grace_time": 300}})
        if self._enabled:
            try:
                trigger = CronTrigger.from_crontab(self._cron, timezone=settings.TZ)
                trigger.jitter = self._random_delay * 60
                services.append({"id": "HappyFappyEventClaim", "name": self.plugin_name,
                                 "trigger": trigger, "func": self.claim_rewards, "kwargs": {}})
            except (ValueError, TypeError):
                logger.error("[HappyFappyEventClaim] Cron 配置无效")
        return services

    def stop_service(self):
        self._stop_failure_retry()

    @classmethod
    def _parse(cls, page: str) -> dict:
        today = datetime.datetime.now(datetime.timezone.utc).date()
        data = parse_calendar(page, today)
        root = etree.HTML(page or "")
        calendar = root.xpath("//*[@id='gift-event-calendar']")[0]
        today_cards = [d for d in data["days"] if d["date"] == today.isoformat()]
        data["site_date"] = today.isoformat()
        data["history"] = [{"date": d["date"], "reward": data["reward"] if d["date"] == today.isoformat() else ""}
                           for d in data["days"] if d["status"] == "已领取"]
        data["claim"] = None
        if data["site_date"] > data["end"]:
            data["status"] = "已结束"
            return data
        forms = calendar.xpath(".//form[@data-event-claim]")
        if len(forms) > 1:
            raise ValueError("存在多个领奖表单，无法安全判断")
        if forms:
            form = forms[0]
            action = urlsplit(urljoin(cls.URL, form.get("action") or cls.URL))
            if (form.get("method", "get").lower() != "post" or action.scheme != "https"
                    or action.hostname != "www.happyfappy.net" or action.port not in (None, 443)
                    or action.username or action.password or action.fragment or action.path != "/events.php"):
                raise ValueError("领奖表单地址或方法不符合安全限制")
            fields = [(node.get("name"), node.get("value", "")) for node in form.xpath(".//input[@type='hidden'][@name]")]
            if not fields or not any("token" in key.lower() or "csrf" in key.lower() for key, value in fields if value):
                raise ValueError("领奖表单缺少认证字段")
            if len(today_cards) != 1 or today_cards[0]["status"] == "已领取":
                raise ValueError("当天礼物状态不允许提交")
            today_node = calendar.xpath(".//*[contains(concat(' ',normalize-space(@class),' '),' gift-event-day ') and contains(concat(' ',normalize-space(@class),' '),' is-today ')]")
            if len(today_node) != 1:
                raise ValueError("页面未明确标识今日礼物")
            labels = today_node[0].xpath("./span")
            if not labels or " ".join(labels[0].itertext()).strip() != today.strftime("%d %b").lstrip("0"):
                raise ValueError("页面标识的今日礼物日期不一致")
            if form.xpath(".//select | .//textarea | .//input[not(@type='hidden') and not(@type='submit')]"):
                raise ValueError("领奖表单包含尚未验证的输入控件")
            data["claim"] = {"url": action.geturl(), "fields": fields}
            data["status"] = "今日待领取"
        elif today_cards and today_cards[0]["status"] == "已领取":
            data["status"] = "已领取"
        else:
            raise ValueError("没有可验证的领奖表单或今日已领取状态")
        return data

    @classmethod
    def _get_page(cls, session):
        response = session.get(cls.URL, timeout=30, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError(f"活动页请求失败（HTTP {response.status_code}），请检查 Cookie")
        return cls._parse(response.text)

    def _run(self):
        site = SiteOper().get_by_domain("happyfappy.net")
        cookie = self._cookie or (site.cookie if site else "")
        if not cookie:
            raise ValueError("未填写 Cookie，MoviePilot 中也未找到 HP 站点 Cookie")
        with requests.Session() as session:
            session.headers.update({"User-Agent": (site.ua if site else "") or settings.USER_AGENT,
                                    "Referer": self.URL, "Origin": "https://www.happyfappy.net"})
            for part in cookie.split(";"):
                name, sep, value = part.strip().partition("=")
                if sep and name:
                    session.cookies.set(name, value, domain="www.happyfappy.net", path="/")
            if site and site.proxy:
                session.proxies.update(settings.PROXY or {})
            before = self._get_page(session)
            claim = before.pop("claim")
            if not claim:
                return {**before, "message": "今天已领取", "reward": ""}
            if datetime.datetime.now(datetime.timezone.utc).date().isoformat() != before["site_date"]:
                raise ValueError("站点日期变化，取消提交")
            response = session.post(claim["url"], data=claim["fields"], timeout=30, allow_redirects=False)
            if response.status_code not in (200, 302, 303):
                raise ValueError(f"领取请求未确认（HTTP {response.status_code}）")
            after = self._get_page(session)
            after.pop("claim")
            if after["site_date"] != before["site_date"] or not any(d["date"] == before["site_date"] and d["status"] == "已领取" for d in after["days"]):
                raise ValueError("领取后未能核验原日期的状态")
            return {**after, "status": "成功", "message": "已核验原日期的领取状态"}

    def claim_rewards(self, onlyonce: bool = False, failure_attempt: int = 0):
        if not self._lock.acquire(blocking=bool(failure_attempt)):
            return
        try:
            if failure_attempt and self._failure_stopping:
                return
            previous = self.get_data("snapshot") or {}
            stopped = previous.get("stopped", False)
            if stopped and not self._enabled and not onlyonce:
                return
            if onlyonce:
                config = self.get_config() or {}
                if not config.get("onlyonce", self._onlyonce):
                    return
                self._onlyonce = False
                self.update_config({**config, "onlyonce": False})
            try:
                today = datetime.datetime.now(datetime.timezone.utc).date()
                # 旧版手动关闭时没有停领标记，下一季需重新读取日历。
                start = datetime.date.fromisoformat(previous["start"]) if previous.get("start") else None
                new_season = start and today.year > start.year and today.month >= start.month
                if (not onlyonce and not stopped and not new_season and previous.get("end") and
                        today > datetime.date.fromisoformat(previous["end"])):
                    result = {**previous, "site_date": today.isoformat(), "status": "已结束"}
                else:
                    result = self._run()
                if result["status"] == "已结束":
                    result.update(stopped=True, reward="", message="活动已结束，已停止每日领取")
                self.save_data("snapshot", result)
            except Exception as err:
                message = str(err) if isinstance(err, ValueError) else f"请求或处理异常（{type(err).__name__}）"
                result = {"status": "失败", "message": message, "reward": ""}
            self._schedule_failure_retry(result.get("status") == "失败", failure_attempt)
            record = {"time": self._now().strftime("%Y-%m-%d %H:%M:%S"), **{k: result.get(k, "") for k in ("status", "message", "reward")}}
            self.save_data("logs", ((self.get_data("logs") or []) + [record])[-100:])
            logger.info(f"[HappyFappyEventClaim] {record['status']}：{record['message']}")
            if record["status"] == "已结束":
                self._enabled = False
                self.update_config({**(self.get_config() or {}), "enabled": False, "onlyonce": False})
                try:
                    from app.scheduler import Scheduler
                    Scheduler().remove_plugin_job("HappyFappyEventClaim")
                except Exception as err:
                    logger.warning(f"[HappyFappyEventClaim] 移除定时任务失败：{type(err).__name__}")
                if stopped:
                    return
            if self._notify and (onlyonce or record["status"] in ("成功", "失败", "已结束")):
                self.post_message(mtype=MessageType.SiteMessage, title="【🎁 HP活动奖励】",
                                  text=self._notification_text(record, result))
        finally:
            self._lock.release()

    @staticmethod
    def _reward_display(reward: str) -> str:
        text = " ".join((reward or "").split())
        if re.fullmatch(r"You got a piece of coal!\s*Coal collected:\s*[\d,]+", text, re.I):
            return text
        match = re.fullmatch(r"([\d,]+)\s+credits?", text, re.I)
        if match:
            return f"Credits {int(match.group(1).replace(',', '')):,}"
        match = re.fullmatch(r"([\d,]+)\s+(?:freeleech|free\s*leech|FL)\s+tokens?", text, re.I)
        if match:
            return f"FL Token {int(match.group(1).replace(',', '')):,}"
        match = re.fullmatch(r"([\d,.]+)\s+(KiB|MiB|GiB|TiB|KB|MB|GB|TB)\s+upload credit", text, re.I)
        return f"上传量 {match.group(1)} {match.group(2)}" if match else text

    @staticmethod
    def _notification_text(record: dict, snapshot: dict) -> str:
        if record.get("status") == "已结束":
            return f"🎉 {snapshot.get('title') or '活动奖励'}\n━━━━━━━━━━\n⛔ 状态：已结束\n🛑 每日自动领取已停止\n━━━━━━━━━━"
        days = snapshot.get("days") or []
        has_data = bool(days)
        try:
            today = datetime.date.fromisoformat(snapshot.get("site_date") or "")
            start = datetime.date.fromisoformat(snapshot.get("start") or "")
            end = datetime.date.fromisoformat(snapshot.get("end") or "")
            if end < start:
                raise ValueError("活动日期范围无效")
            icon, activity = ("⏳", "尚未开始") if today < start else ("⛔", "已截止") if today > end else ("🟢", "进行中")
        except (TypeError, ValueError):
            icon, activity = "❔", "未知"
        lines = ["📋 获取到 1 个活动" if has_data else "📋 活动数据未获取", "━━━━━━━━━━",
                 f"🎉 {snapshot.get('title') or 'HP Advent Calendar'}", f"{icon} 状态：{activity}",
                 f"✨ 本次执行：{record.get('status') or '未知'}", f"🎁 领取内容：{HappyFappyEventClaim._reward_display(record.get('reward') or '') or '—'}"]
        if has_data:
            lines.append(f"📊 已领{sum(d.get('status') == '已领取' for d in days)} / 待开{sum(d.get('status') == '待开放' for d in days)}")
            lines.append(f"📅 共{len(days)}天 / 未知{sum(d.get('status') == '状态未知' for d in days)}")
        else:
            lines.append("📊 暂无数据")
        if record.get("status") == "失败":
            lines.append(f"⚠️ 失败原因：{record.get('message') or '未知错误'}")
        lines.append("━━━━━━━━━━")
        return "\n".join(lines)

    def _schedule_failure_retry(self, failed: bool, attempt: int = 0):
        """失败后两分钟重新检查；重试前必须重新读取页面。"""
        with self._failure_retry_lock:
            timer = getattr(self, "_failure_timer", None)
            if not failed:
                if timer:
                    timer.cancel()
                    self._failure_timer = None
                return
            if timer or self._failure_stopping or attempt >= self._failure_retries:
                return
            local_date = datetime.datetime.now(pytz.timezone(settings.TZ)).date()
            utc_date = datetime.datetime.now(datetime.timezone.utc).date()

            def retry():
                with self._failure_retry_lock:
                    if self._failure_stopping or self._failure_timer is not timer:
                        return
                    self._failure_timer = None
                if (datetime.datetime.now(pytz.timezone(settings.TZ)).date() != local_date or
                        datetime.datetime.now(datetime.timezone.utc).date() != utc_date):
                    logger.info("[HappyFappyEventClaim] 失败重试已跨日，取消执行")
                    return
                self.claim_rewards(failure_attempt=attempt + 1)

            timer = threading.Timer(120, retry)
            timer.daemon = True
            self._failure_timer = timer
            timer.start()
            logger.info(f"[HappyFappyEventClaim] 失败后将在 2 分钟重试（第 {attempt + 1}/{self._failure_retries} 次）")

    def _stop_failure_retry(self):
        with self._failure_retry_lock:
            self._failure_stopping = True
            timer = getattr(self, "_failure_timer", None)
            self._failure_timer = None
            if timer:
                timer.cancel()

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        fields = [("VSwitch", "enabled", "启用插件"), ("VSwitch", "onlyonce", "立即运行一次"),
                  ("VSwitch", "notify", "成功或失败时通知（立即运行也通知）"), ("VCronField", "cron", "执行周期")]
        return [{"component": "VForm", "content": [
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": component, "props": {"model": model, "label": label, **({"placeholder": self.DEFAULT_CRON} if model == "cron" else {})}}] + (
                    [{"component": "div", "props": {"class": "text-body-2 mt-2"}, "text": f"当前时区: {settings.TZ}；领取日期以 HP 页面为准。"}]
                    if model == "cron" else [])} for component, model, label in fields]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": "VTextField", "props": {"model": "random_delay", "label": "随机延迟（分钟）", "type": "number", "min": 0, "max": 60,
                    "hint": "Cron 到点后随机延迟 0～N 分钟；0 表示关闭。"}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 9}, "content": [
                    {"component": "div", "props": {"class": "text-body-2 mt-2"}, "text": "HP 活动详情页"},
                    {"component": "a", "props": {"href": self.URL, "target": "_blank", "rel": "noopener noreferrer"}, "text": self.URL}]}]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12}, "content": [
                {"component": "VTextField", "props": {"model": "cookie", "label": "HP Cookie（可选）", "type": "password",
                    "placeholder": "留空则读取 MoviePilot 的 HP 站点 Cookie", "hint": "填写后优先使用此 Cookie；不会写入插件日志或领取历史。"}}]}]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": "VTextField", "props": {"model": "failure_retries", "label": "失败重试次数", "type": "number", "min": 0, "max": 10,
                    "hint": "默认 3 次；每次间隔 2 分钟，0 表示关闭。"}}]}]},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "仅定时或立即运行时访问 HP；打开详情页只读取本地缓存。已领取时读取活动页面一次；需要领取时提交后重新读取核验。活动结束后自动关闭，下一期重新启用即可。"}}
        ]}], {"enabled": False, "onlyonce": False, "notify": True, "cron": self.DEFAULT_CRON, "random_delay": 0, "cookie": "", "failure_retries": 3}

    @staticmethod
    def _table(headers, rows):
        return {"component": "VTable", "props": {"density": "compact"}, "content": [
            {"component": "thead", "content": [{"component": "tr", "content": [{"component": "th", "text": h} for h in headers]}]},
            {"component": "tbody", "content": [{"component": "tr", "content": [{"component": "td", "props": {"title": v[1]} if isinstance(v, tuple) else {}, "text": str((v[0] if isinstance(v, tuple) else v) or "—")} for v in row]} for row in rows]}]}

    def get_page(self) -> List[dict]:
        snapshot = self.get_data("snapshot") or {}
        logs = list(reversed(self.get_data("logs") or []))[:10]
        history = snapshot.get("history") or []
        days = snapshot.get("days") or []
        latest = logs[0] if logs else {}
        status = latest.get("status") or "尚未执行"
        known_days = bool(days)
        received = sum(day.get("status") == "已领取" for day in days) if known_days else len(history)
        counts = [("活动总天数", len(days) if known_days else "—", "info"),
                  ("已领取", received if known_days or "history" in snapshot else "—", "success"),
                  ("已过期未领", "—", "error"),
                  ("今日待领取", sum(day.get("status") == "今日待领取" for day in days) if known_days else "—", "warning"),
                  ("待开放", sum(day.get("status") == "待开放" for day in days) if known_days else "—", "info")]
        if known_days:
            counts.append(("状态未知", sum(day.get("status") == "状态未知" for day in days), "warning"))
        page = [
            {"component": "div", "props": {"class": "text-h5 font-weight-bold mt-2 mb-4"}, "text": "🎉 " + (snapshot.get("title") or self.plugin_name)},
            {"component": "a", "props": {"href": self.URL, "target": "_blank", "rel": "noopener noreferrer"}, "text": "查看站点活动页面"},
            {"component": "VAlert", "props": {"type": "error" if status == "失败" else "success" if status == "成功" else "info", "variant": "tonal", "class": "my-4", "title": "最近执行：" + status, "text": " · ".join(filter(None, [latest.get("time"), latest.get("message"), self._reward_display(latest.get("reward") or "")]))}},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "sm": 6, "md": 2}, "content": [{"component": "VAlert", "props": {"type": color, "variant": "tonal", "title": title, "text": str(value)}}]} for title, value, color in counts]},
            {"component": "div", "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"}, "text": "奖励总计"},
            {"component": "div", "props": {"class": "text-body-2 mb-2"}, "text": "仅汇总缓存中包含具体内容的奖励；站点未提供的历史奖励不计入。"},
        ]
        totals = {}
        for item in history:
            reward = (item.get("reward") or "").strip()
            if not reward:
                continue
            credits = re.fullmatch(r"([\d,]+)\s+credits?", reward, re.I)
            coal = re.fullmatch(r"You got a piece of coal!\s*Coal collected:\s*[\d,]+", reward, re.I)
            tokens = re.fullmatch(r"([\d,]+)\s+(?:freeleech|free\s*leech|FL)\s+tokens?", reward, re.I)
            upload = re.fullmatch(r"(?:Add\s+)?([\d,.]+)\s+(KiB|MiB|GiB|TiB|KB|MB|GB|TB)(?:\s+to your upload stats|\s+upload credit)", reward, re.I)
            if credits:
                totals["Credits"] = totals.get("Credits", 0) + int(credits.group(1).replace(",", ""))
            elif coal:
                totals["Coal"] = totals.get("Coal", 0) + 1
            elif tokens:
                totals["FL Token"] = totals.get("FL Token", 0) + int(tokens.group(1).replace(",", ""))
            elif upload:
                unit = upload.group(2).lower()
                power = {"kb": 1, "mb": 2, "gb": 3, "tb": 4, "kib": 1, "mib": 2, "gib": 3, "tib": 4}[unit]
                totals["上传量（字节）"] = totals.get("上传量（字节）", 0) + float(upload.group(1).replace(",", "")) * (1024 if "i" in unit else 1000) ** power
            else:
                totals[reward] = totals.get(reward, 0) + 1
        if totals:
            cards = []
            for label, value in totals.items():
                if label == "上传量（字节）":
                    unit = "B"
                    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
                        if value < 1024 or unit == "TiB":
                            break
                        value /= 1024
                    label, display = "上传量", f"{value:g} {unit}"
                elif label in ("Credits", "FL Token"):
                    display = f"{value:,}"
                else:
                    display = f"× {value}"
                cards.append({"component": "VCol", "props": {"cols": 12, "sm": 6, "md": 3}, "content": [{"component": "VAlert", "props": {"type": "success", "variant": "tonal", "title": label, "text": display}}]})
            page.append({"component": "VRow", "content": cards})
        else:
            page.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "暂无已知奖励内容。"}})
        rewards = {item.get("date", "")[:10]: self._reward_display(item.get("reward") or "") for item in history}
        icons = {"已领取": "✅", "已过期未领": "⛔", "今日待领取": "🎁", "待开放": "⏳", "状态未知": "❔"}
        rows = [(day.get("date"), (f"{icons.get(day.get('status'), '❔')} {rewards.get((day.get('date') or '')[:10], '')}", day.get("status") or "状态未知")) for day in days]
        if not days:
            rows = [(item.get("date"), ("✅ " + self._reward_display(item.get("reward") or ""), "已领取")) for item in history]
        page.append({"component": "div", "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"}, "text": "每日状态" if days else "已领取记录（完整活动天数未知）"})
        if rows:
            page.append({"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [self._table(("日期", "状态 / 奖励"), group)]} for group in (rows[:10], rows[10:20], rows[20:]) if group]})
        else:
            page.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "暂无每日状态缓存。"}})
        page.extend([{"component": "div", "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"}, "text": "本活动执行历史（最近 10 条）"}, self._table(("时间", "结果", "本次奖励", "说明"), [(r.get("time"), r.get("status"), self._reward_display(r.get("reward") or ""), r.get("message")) for r in logs])])
        return page

    def get_command(self) -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return []
