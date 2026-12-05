"""V2EX 每日签到，独立安装的 MoviePilot V3 插件。"""
import datetime
import html
import re
import threading
import uuid
from urllib.parse import urljoin, urlparse

import pytz
import requests
from lxml import etree
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.schemas.types import MessageType


class V2EXSign(_PluginBase):
    plugin_name = "V2EX论坛签到"
    plugin_desc = "自动领取 V2EX 每日签到奖励"
    plugin_icon = "https://www.v2ex.com/static/img/icon_rayps_64.png"
    plugin_version = "1.0.1"
    plugin_author = "silverfoxonline"
    author_url = "https://github.com/silverfoxonline/MoviePilot-Plugins"
    plugin_config_prefix = "v2exsign_"
    plugin_order = 15
    auth_level = 1
    BASE = "https://www.v2ex.com"
    SITE = "V2EX"
    _enabled = False
    _onlyonce = False
    _notify = True
    _cookie = ""
    _cron = "10 9 * * *"
    _use_proxy = False
    _random_delay = 0
    _lock = threading.Lock()

    def init_plugin(self, config=None):
        config = config or {}
        self._enabled = bool(config.get("enabled", False))
        self._onlyonce = bool(config.get("onlyonce", False))
        self._notify = bool(config.get("notify", True))
        self._cookie = (config.get("cookie") or "").strip()
        self._cron = config.get("cron") or "10 9 * * *"
        self._use_proxy = bool(config.get("use_proxy", False))
        try:
            self._random_delay = max(0, min(60, int(config.get("random_delay", 0))))
        except (TypeError, ValueError):
            self._random_delay = 0

    def get_state(self):
        return self._enabled or self._onlyonce or bool((self.get_config() or {}).get("onlyonce"))

    def get_service(self):
        jobs = []
        if (self.get_config() or {}).get("onlyonce", self._onlyonce):
            jobs.append({"id": "V2EXSignOnce", "name": self.plugin_name + "立即签到",
                         "trigger": DateTrigger(run_date=datetime.datetime.now(pytz.timezone(settings.TZ)) + datetime.timedelta(seconds=3), timezone=settings.TZ),
                         "func": self.sign, "func_kwargs": {"onlyonce": True}, "kwargs": {"misfire_grace_time": 300}})
        if self._enabled:
            try:
                trigger = CronTrigger.from_crontab(self._cron, timezone=settings.TZ)
                trigger.jitter = self._random_delay * 60
                jobs.append({"id": "V2EXSign", "name": self.plugin_name, "trigger": trigger, "func": self.sign, "kwargs": {}})
            except (ValueError, TypeError):
                logger.error("[V2EXSign] Cron 配置无效")
        return jobs

    @staticmethod
    def _response(response):
        if response.status_code != 200:
            raise ValueError("站点请求失败（HTTP %s），请检查 Cookie 和网络" % response.status_code)
        return response

    @classmethod
    def _v2ex_page(cls, page):
        root = etree.HTML(page or "")
        if root is None or root.xpath("//input[@type='password']"):
            raise ValueError("无法读取奖励页，请检查 Cookie")
        text = " ".join(" ".join(root.itertext()).split())
        if "每日登录奖励已领取" in text or "已成功领取每日登录奖励" in text:
            return "已签到", None
        paths = re.findall(r"/mission/daily/redeem\?once=\d+", html.unescape(page))
        if len(set(paths)) == 1:
            return "待签到", paths[0]
        raise ValueError("无法确认 V2EX 今日奖励状态，请检查活动页面")

    def _run(self):
        if not self._cookie:
            raise ValueError("未配置 Cookie")
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update({"User-Agent": settings.USER_AGENT, "Cookie": self._cookie,
                                    "Referer": self.BASE + "/", "Origin": self.BASE})
            if self._use_proxy:
                if not settings.PROXY:
                    raise ValueError("已开启代理，但 MoviePilot 未配置代理")
                session.proxies.update(settings.PROXY)
            if self.SITE == "V2EX":
                url = self.BASE + "/mission/daily"
                before = self._response(session.get(url, timeout=30, allow_redirects=False))
                status, path = self._v2ex_page(before.text)
                if status == "已签到":
                    return {"status": "已签到", "message": "今日奖励已领取", "reward": ""}
                target = urljoin(self.BASE, path)
                parsed = urlparse(target)
                if parsed.scheme != "https" or parsed.netloc != urlparse(self.BASE).netloc or parsed.path != "/mission/daily/redeem":
                    raise ValueError("奖励链接不安全")
                response = session.get(target, timeout=30, allow_redirects=False, headers={"Referer": url})
                if response.status_code not in (200, 302, 303):
                    raise ValueError("领取请求未确认（HTTP %s）" % response.status_code)
                after = self._response(session.get(url, timeout=30, allow_redirects=False))
                if self._v2ex_page(after.text)[0] != "已签到":
                    raise ValueError("领取后未能确认今日奖励；下次运行先检查状态")
                reward = re.search(r"已成功领取每日登录奖励\s*(\d+)\s*铜币", after.text)
                return {"status": "签到成功", "message": "已核验今日奖励", "reward": reward.group(1) + " 铜币" if reward else ""}
            url = self.BASE + "/api/v1/checkin"
            before = self._response(session.get(url, timeout=30, allow_redirects=False)).json()
            if not isinstance(before, dict) or type(before.get("checked_in_today")) is not bool:
                raise ValueError("无法确认 NodeLoc 今日签到状态")
            if before["checked_in_today"]:
                return {"status": "已签到", "message": "今日已签到", "reward": ""}
            response = self._response(session.post(url, headers={"Idempotency-Key": str(uuid.uuid4())}, timeout=30, allow_redirects=False))
            result = response.json()
            if not isinstance(result, dict) or not isinstance(result.get("points"), (int, float)) or isinstance(result.get("points"), bool):
                raise ValueError("签到响应无法确认奖励；下次运行先检查状态")
            after = self._response(session.get(url, timeout=30, allow_redirects=False)).json()
            if not isinstance(after, dict) or after.get("checked_in_today") is not True:
                raise ValueError("签到后未能确认今日状态；下次运行先检查状态")
            return {"status": "签到成功", "message": "已核验今日签到", "reward": "%s 能量" % result["points"]}

    def sign(self, onlyonce=False):
        if not self._lock.acquire(blocking=False):
            return
        try:
            if onlyonce:
                config = self.get_config() or {}
                if not config.get("onlyonce", self._onlyonce):
                    return
                self._onlyonce = False
                self.update_config({**config, "onlyonce": False})
            try:
                record = self._run()
            except Exception as err:
                record = {"status": "签到失败", "message": str(err) if isinstance(err, ValueError) else "请求或处理异常（%s）" % type(err).__name__, "reward": ""}
            record["date"] = datetime.datetime.now(pytz.timezone(settings.TZ)).strftime("%Y-%m-%d %H:%M:%S")
            self.save_data("sign_history", ((self.get_data("sign_history") or []) + [record])[-100:])
            logger.info("[%s] %s：%s" % (self.SITE, record["status"], record["message"]))
            if self._notify:
                title, text = self._notification(record)
                self.post_message(mtype=MessageType.SiteMessage, title=title, text=text)
        finally:
            self._lock.release()

    def _notification(self, record):
        status = record.get("status") or "未知"
        icon, label = {"签到成功": ("✅", "签到成功"), "已签到": ("ℹ️", "今日已签到"),
                       "签到失败": ("❌", "签到失败")}.get(status, ("ℹ️", status))
        title = "【%s %s论坛%s】" % (icon, self.SITE, label)
        lines = ["📢 执行结果", "━━━━━━━━━━", "🕐 时间：%s" % (record.get("date") or "—"),
                 "✨ 状态：%s" % status]
        if record.get("reward"):
            lines.append("🎁 获得：%s" % record["reward"])
        if record.get("message"):
            lines.append("📝 说明：%s" % record["message"])
        lines.append("━━━━━━━━━━")
        return title, "\n".join(lines)

    def get_form(self):
        switches = [("enabled", "启用插件"), ("notify", "开启通知"), ("onlyonce", "立即运行一次"), ("use_proxy", "使用代理")]
        return [{"component": "VForm", "content": [
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [{"component": "VSwitch", "props": {"model": key, "label": label}}]} for key, label in switches]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VTextField", "props": {"model": "cookie", "label": "站点 Cookie", "type": "password", "placeholder": "请输入 " + self.SITE + " 的 Cookie"}}]}]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{"component": "VCronField", "props": {"model": "cron", "label": "签到周期", "placeholder": "10 9 * * *"}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{"component": "VTextField", "props": {"model": "random_delay", "label": "随机延迟（分钟）", "type": "number", "min": 0, "max": 60, "hint": "定时签到时随机延迟，立即运行不受影响。"}}]}]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "【使用说明】\n1. 登录站点并复制 Cookie，填写后保存。\n2. 设置签到周期并启用插件，也可选择立即运行一次。\n3. 使用代理会读取 MoviePilot 的代理设置。\n\n定时任务按 MoviePilot 时区运行；详情页只读取本地签到记录。"}}]}]}
        ]}], {"enabled": False, "notify": True, "onlyonce": False, "use_proxy": False, "cron": "10 9 * * *", "random_delay": 0, "cookie": ""}

    def get_page(self):
        history = list(reversed(self.get_data("sign_history") or []))[:30]
        rows = []
        for row in history:
            status = row.get("status") or "未知"
            color = "success" if status == "签到成功" else "info" if status == "已签到" else "error" if status == "签到失败" else "grey"
            reward = row.get("reward") or "—"
            rows.append({"component": "tr", "content": [
                {"component": "td", "props": {"class": "text-caption"}, "text": row.get("date") or "—"},
                {"component": "td", "content": [{"component": "VChip", "props": {"color": color, "size": "small", "variant": "outlined"}, "text": status}]},
                {"component": "td", "content": [{"component": "VChip", "props": {"color": "amber-darken-2" if reward != "—" else "grey", "size": "small", "variant": "outlined"}, "text": reward}]},
                {"component": "td", "text": row.get("message") or "—"}]})
        return [{"component": "VCard", "props": {"variant": "outlined", "class": "mb-4"}, "content": [
            {"component": "VCardTitle", "props": {"class": "text-h6"}, "text": "📊 " + self.plugin_name + "历史"},
            {"component": "VCardText", "content": [{"component": "VTable", "props": {"hover": True, "density": "compact"}, "content": [
                {"component": "thead", "content": [{"component": "tr", "content": [{"component": "th", "text": title} for title in ("时间", "状态", "奖励", "消息")]}]},
                {"component": "tbody", "content": rows}]}]}]}]

    def stop_service(self):
        pass

    def get_command(self):
        return []

    def get_api(self):
        return []
