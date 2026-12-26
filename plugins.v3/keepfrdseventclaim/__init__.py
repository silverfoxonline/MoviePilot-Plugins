"""KeepFrds 活动礼物领取；详情页只读取缓存。"""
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


URL = 'https://pt.keepfrds.com/christmas.php'

def parse_calendar(page: str, today: datetime.date) -> dict:
    root = etree.HTML(page or "")
    calendars = root.xpath("//*[@id='christmas-calendar']") if root is not None else []
    if len(calendars) != 1 or root.xpath("//input[@type='password']"):
        raise ValueError("未识别活动日历或站点登录已失效")
    calendar = calendars[0]
    title = calendar.xpath(".//*[@id='christmas-calendar-title']")
    cards = calendar.xpath(".//ol[contains(concat(' ',normalize-space(@class),' '),' christmas-doors ')]/li/*[contains(concat(' ',normalize-space(@class),' '),' christmas-door ')]")
    if len(title) != 1 or not cards:
        raise ValueError("活动标题或每日礼盒缺失")
    days, claims = [], []
    status_map = {"christmas-door-expired": "已过期未领", "christmas-door-today": "今日待领取", "christmas-door-locked": "待开放"}
    for card in cards:
        dates = card.xpath(".//time/@datetime")
        if len(dates) != 1:
            raise ValueError("礼盒日期缺失或重复")
        try:
            date = datetime.date.fromisoformat(dates[0])
        except ValueError:
            raise ValueError("礼盒日期无效")
        classes = set(card.get("class", "").split())
        opened = [" ".join(" ".join(node.itertext()).split()) for node in card.xpath(".//span[not(@class)]")]
        opened = [text for text in opened if re.fullmatch(r"已打开\s*·\s*\+[\d,]+\s*魔力", text)]
        status = "已领取" if len(opened) == 1 else next((value for key, value in status_map.items() if key in classes), "状态未知")
        reward_match = re.search(r"\+([\d,]+)\s*魔力", opened[0]) if opened else None
        rewards = [f"{reward_match.group(1)} 魔力"] if reward_match else []
        days.append({"date": date.isoformat(), "status": status, "rewards": rewards})
        if status == "今日待领取":
            if card.tag != "form" or card.get("method", "get").lower() != "post":
                raise ValueError("今日礼盒表单不符合预期")
            action = urlsplit(urljoin(URL, card.get("action", "")))
            if action.scheme != "https" or action.hostname != "pt.keepfrds.com" or action.port not in (None, 443) or action.username or action.password or action.path != "/christmas.php" or action.query or action.fragment:
                raise ValueError("礼盒表单地址不符合预期")
            fields = [(x.get("name"), x.get("value", "")) for x in card.xpath(".//input[@type='hidden'][@name]")]
            buttons = card.xpath(".//button[@type='submit'][@name='action'][@value='open']")
            names = [name for name, value in fields]
            if len(buttons) != 1 or sorted(names) != ["csrf_token", "day", "season_year"] or not dict(fields).get("csrf_token"):
                raise ValueError("礼盒表单字段不符合预期")
            if dict(fields)["day"] != str(date.day) or dict(fields)["season_year"] != str(date.year) or date != today:
                raise ValueError("礼盒日期与北京时间不一致")
            claims.append({"url": URL, "fields": fields + [("action", "open")], "date": date.isoformat()})
    if len({day["date"] for day in days}) != len(days) or len(claims) > 1:
        raise ValueError("礼盒日期或领取表单重复")
    prompt = ""
    notes = calendar.xpath(".//*[@id='christmas-note']")
    if len(notes) == 1:
        note_titles = notes[0].xpath(".//*[@id='christmas-note-title']")
        prompts = notes[0].xpath(".//*[contains(concat(' ',normalize-space(@class),' '),' christmas-prompt ')]")
        heading = " ".join(" ".join(note_titles[0].itertext()).split()) if len(note_titles) == 1 else ""
        match = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", heading)
        if match and (int(match.group(1)), int(match.group(2))) == (today.month, today.day) and len(prompts) == 1:
            prompt = " ".join(" ".join(prompts[0].itertext()).split())
    return {"title": " ".join(title[0].itertext()).strip(), "site_date": today.isoformat(), "days": days, "claim": claims[0] if claims else None, "prompt": prompt}


class KeepFrdsEventClaim(_PluginBase):
    plugin_name = "月月活动领取"
    plugin_desc = "领取 KeepFrds 活动礼物并展示领取记录"
    plugin_icon = "https://raw.githubusercontent.com/silverfoxonline/MoviePilot-Plugins/main/icons/event-claim/keepfrds.png"
    plugin_version = "1.0.5"
    plugin_author = "silverfoxonline"
    author_url = "https://github.com/silverfoxonline/MoviePilot-Plugins"
    plugin_config_prefix = "keepfrdseventclaim_"
    plugin_order = 14
    auth_level = 1

    URL = "https://pt.keepfrds.com/christmas.php"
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
            services.append({"id": "KeepFrdsEventClaimOnce", "name": "月月活动奖励立即领取",
                             "trigger": DateTrigger(run_date=self._now() + datetime.timedelta(seconds=3), timezone=settings.TZ),
                             "func": self.claim_rewards, "func_kwargs": {"onlyonce": True},
                             "kwargs": {"misfire_grace_time": 300}})
        if self._enabled:
            try:
                trigger = CronTrigger.from_crontab(self._cron, timezone=settings.TZ)
                trigger.jitter = self._random_delay * 60
                services.append({"id": "KeepFrdsEventClaim", "name": self.plugin_name,
                                 "trigger": trigger, "func": self.claim_rewards, "kwargs": {}})
            except (ValueError, TypeError):
                logger.error("[KeepFrdsEventClaim] Cron 配置无效")
        return services

    def stop_service(self):
        self._stop_failure_retry()

    @staticmethod
    def _parse(page: str) -> dict:
        today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()
        result = parse_calendar(page, today)
        days = result["days"]
        result["start"], result["end"] = min(d["date"] for d in days), max(d["date"] for d in days)
        result["history"] = [{"date": d["date"], "reward": " / ".join(d["rewards"])} for d in days if d["status"] == "已领取"]
        current = next((d for d in days if d["date"] == today.isoformat()), None)
        if result["claim"]:
            result["status"] = "今日待领取"
        elif current and current["status"] == "已领取":
            result["status"] = "已领取"
        elif today.isoformat() > result["end"]:
            result["status"] = "已结束"
        else:
            raise ValueError("无法确认今日礼盒状态")
        return result

    @classmethod
    def _get_page(cls, session, day=None):
        params = {"day": str(day)} if day is not None else None
        response = session.get(cls.URL, params=params, timeout=30, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError(f"活动页请求失败（HTTP {response.status_code}），请检查 Cookie")
        return cls._parse(response.text)

    def _run(self):
        site = SiteOper().get_by_domain("keepfrds.com")
        cookie = self._cookie or (site.cookie if site else "")
        if not cookie:
            raise ValueError("未填写 Cookie，MoviePilot 中也未找到月月站点 Cookie")
        with requests.Session() as session:
            session.headers.update({"User-Agent": (site.ua if site else "") or settings.USER_AGENT,
                                    "Referer": self.URL, "Origin": "https://pt.keepfrds.com"})
            for part in cookie.split(";"):
                name, sep, value = part.strip().partition("=")
                if sep and name:
                    session.cookies.set(name, value, domain="pt.keepfrds.com", path="/")
            if site and site.proxy:
                session.proxies.update(settings.PROXY or {})
            before = self._get_page(session)
            claim = before.pop("claim")
            if not claim:
                return {**before, "message": "今天已领取" if before["status"] == "已领取" else "活动已结束", "reward": ""}
            if datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date().isoformat() != claim["date"]:
                raise ValueError("北京时间已跨日，取消领取")
            response = session.post(claim["url"], data=claim["fields"], timeout=30, allow_redirects=False)
            if response.status_code not in (200, 302, 303):
                raise ValueError(f"领取请求未确认（HTTP {response.status_code}）")
            after = self._get_page(session, day=int(claim["date"][-2:]))
            after.pop("claim")
            day = next((d for d in after["days"] if d["date"] == claim["date"]), None)
            if not day or day["status"] != "已领取":
                raise ValueError("领取后未能核验原日期礼盒状态")
            return {**after, "status": "成功", "reward": " / ".join(day["rewards"]), "message": "已核验原日期礼盒状态"}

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
                today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()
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
            logger.info(f"[KeepFrdsEventClaim] {record['status']}：{record['message']}")
            if record["status"] == "已结束":
                self._enabled = False
                self.update_config({**(self.get_config() or {}), "enabled": False, "onlyonce": False})
                try:
                    from app.scheduler import Scheduler
                    Scheduler().remove_plugin_job("KeepFrdsEventClaim")
                except Exception as err:
                    logger.warning(f"[KeepFrdsEventClaim] 移除定时任务失败：{type(err).__name__}")
                if stopped:
                    return
            if self._notify and (onlyonce or record["status"] in ("成功", "失败", "已结束")):
                self.post_message(mtype=MessageType.SiteMessage, title="【🎁 月月活动奖励】",
                                  text=self._notification_text(record, result))
        finally:
            self._lock.release()

    @staticmethod
    def _reward_info(reward: str) -> dict:
        text = " ".join((reward or "").split())
        match = re.fullmatch(r"([\d,]+)\s*魔力", text)
        if match:
            amount = int(match.group(1).replace(",", ""))
            return {"label": "魔力", "kind": "magic", "value": amount, "display": f"魔力 {amount:,}"}
        return {"label": text, "kind": "unknown", "value": 1, "display": text}

    @staticmethod
    def _notification_text(record: dict, snapshot: dict) -> str:
        if record.get("status") == "已结束":
            return f"🎉 {snapshot.get('title') or '活动奖励'}\n━━━━━━━━━━\n⛔ 状态：已结束\n🛑 每日自动领取已停止\n━━━━━━━━━━"
        days = snapshot.get("days") or []
        try:
            now = datetime.date.fromisoformat(snapshot.get("site_date") or "")
            start = datetime.date.fromisoformat(snapshot.get("start") or "")
            end = datetime.date.fromisoformat(snapshot.get("end") or "")
            icon, status = ("⏳", "尚未开始") if now < start else ("⛔", "已截止") if now > end else ("🟢", "进行中")
        except (ValueError, TypeError):
            icon, status = "❔", "未知"
        lines = ["📋 获取到 1 个活动" if days else "📋 活动数据未获取", "━━━━━━━━━━",
                 f"🎉 {snapshot.get('title') or '月月活动'}", f"{icon} 状态：{status}",
                 f"✨ 本次执行：{record.get('status') or '未知'}", f"🎁 领取内容：{KeepFrdsEventClaim._reward_info(record.get('reward') or '')['display'] or '—'}"]
        if days:
            lines.append(f"📊 已领{sum(d['status'] == '已领取' for d in days)} / 过期{sum(d['status'] == '已过期未领' for d in days)} / 待开{sum(d['status'] == '待开放' for d in days)}")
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
                    logger.info("[KeepFrdsEventClaim] 失败重试已跨日，取消执行")
                    return
                self.claim_rewards(failure_attempt=attempt + 1)

            timer = threading.Timer(120, retry)
            timer.daemon = True
            self._failure_timer = timer
            timer.start()
            logger.info(f"[KeepFrdsEventClaim] 失败后将在 2 分钟重试（第 {attempt + 1}/{self._failure_retries} 次）")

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
                    [{"component": "div", "props": {"class": "text-body-2 mt-2"}, "text": f"当前时区: {settings.TZ}；活动按北京时间开放，每日状态以月月页面为准。"}]
                    if model == "cron" else [])} for component, model, label in fields]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": "VTextField", "props": {"model": "random_delay", "label": "随机延迟（分钟）", "type": "number", "min": 0, "max": 60,
                    "hint": "Cron 到点后随机延迟 0～N 分钟；0 表示关闭。"}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 9}, "content": [
                    {"component": "div", "props": {"class": "text-body-2 mt-2"}, "text": "月月 活动详情页"},
                    {"component": "a", "props": {"href": self.URL, "target": "_blank", "rel": "noopener noreferrer"}, "text": self.URL}]}]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12}, "content": [
                {"component": "VTextField", "props": {"model": "cookie", "label": "月月 Cookie（可选）", "type": "password",
                    "placeholder": "留空则读取 MoviePilot 的 月月 站点 Cookie", "hint": "填写后优先使用此 Cookie；不会写入插件日志或领取历史。"}}]}]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": "VTextField", "props": {"model": "failure_retries", "label": "失败重试次数", "type": "number", "min": 0, "max": 10,
                    "hint": "默认 3 次；每次间隔 2 分钟，0 表示关闭。"}}]}]},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "仅定时或立即运行时访问 月月；打开详情页只读取本地缓存。已领取时读取活动页面一次；需要领取时提交后重新读取核验。活动结束后自动关闭，下一期重新启用即可。"}}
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
                  ("已过期未领", sum(day.get("status") == "已过期未领" for day in days) if known_days else "—", "error"),
                  ("今日待领取", sum(day.get("status") == "今日待领取" for day in days) if known_days else "—", "warning"),
                  ("待开放", sum(day.get("status") == "待开放" for day in days) if known_days else "—", "info")]
        if known_days:
            counts.append(("状态未知", sum(day.get("status") == "状态未知" for day in days), "warning"))
        page = [
            {"component": "div", "props": {"class": "text-h5 font-weight-bold mt-2 mb-4"}, "text": "🎉 " + (snapshot.get("title") or self.plugin_name)},
            {"component": "a", "props": {"href": self.URL, "target": "_blank", "rel": "noopener noreferrer"}, "text": "查看站点活动页面"},
            {"component": "VAlert", "props": {"type": "error" if status == "失败" else "success" if status == "成功" else "info", "variant": "tonal", "class": "my-4", "title": "最近执行：" + status, "text": " · ".join(filter(None, [latest.get("time"), latest.get("message"), self._reward_info(latest.get("reward") or "")["display"]]))}},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "sm": 6, "md": 2}, "content": [{"component": "VAlert", "props": {"type": color, "variant": "tonal", "title": title, "text": str(value)}}]} for title, value, color in counts]},
            {"component": "div", "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"}, "text": "奖励总计"},
            {"component": "div", "props": {"class": "text-body-2 mb-2"}, "text": "仅汇总缓存中包含具体内容的奖励；站点未提供的历史奖励不计入。"},
        ]
        if snapshot.get("prompt"):
            page.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "title": "今日提示词", "text": snapshot["prompt"], "class": "my-4"}})
        totals = {}
        for item in history:
            reward = (item.get("reward") or "").strip()
            if not reward:
                continue
            info = self._reward_info(reward)
            key = (info["kind"], info["label"])
            totals[key] = totals.get(key, 0) + info["value"]
        if totals:
            cards = []
            for (kind, label), value in totals.items():
                if kind == "bytes":
                    unit = "B"
                    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
                        if value < 1024 or unit == "TiB":
                            break
                        value /= 1024
                    display = f"{value:g} {unit}"
                elif kind == "magic":
                    display = f"{value:,}"
                elif kind == "tokens":
                    display = f"{value:,} 个"
                else:
                    display = f"× {value}"
                cards.append({"component": "VCol", "props": {"cols": 12, "sm": 6, "md": 3}, "content": [{"component": "VAlert", "props": {"type": "success", "variant": "tonal", "title": label, "text": display}}]})
            page.append({"component": "VRow", "content": cards})
        else:
            page.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "暂无已知奖励内容。"}})
        rewards = {item.get("date", "")[:10]: self._reward_info(item.get("reward") or "")["display"] for item in history}
        icons = {"已领取": "✅", "已过期未领": "⛔", "今日待领取": "🎁", "待开放": "⏳", "状态未知": "❔"}
        rows = [(day.get("date"), (f"{icons.get(day.get('status'), '❔')} {rewards.get((day.get('date') or '')[:10], '')}", day.get("status") or "状态未知")) for day in days]
        if not days:
            rows = [(item.get("date"), ("✅ " + self._reward_info(item.get("reward") or "")["display"], "已领取")) for item in history]
        page.append({"component": "div", "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"}, "text": "每日状态" if days else "已领取记录（完整活动天数未知）"})
        if rows:
            page.append({"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [self._table(("日期", "状态 / 奖励"), group)]} for group in (rows[:10], rows[10:20], rows[20:]) if group]})
        else:
            page.append({"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "暂无每日状态缓存。"}})
        page.extend([{"component": "div", "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"}, "text": "本活动执行历史（最近 10 条）"}, self._table(("时间", "结果", "本次奖励", "说明"), [(r.get("time"), r.get("status"), self._reward_info(r.get("reward") or "")["display"], r.get("message")) for r in logs])])
        return page

    def get_command(self) -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return []
