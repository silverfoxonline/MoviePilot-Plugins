"""Orpheus 活动礼物领取；详情页只读取缓存。"""
import datetime
import re
import threading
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


class OrpheusEventClaim(_PluginBase):
    plugin_name = "OPS活动领取"
    plugin_desc = "领取 Orpheus 活动礼物并展示领取记录"
    plugin_icon = "https://orpheus.network/favicon.ico"
    plugin_version = "1.0.10"
    plugin_author = "silverfoxonline"
    author_url = "https://github.com/silverfoxonline/MoviePilot-Plugins"
    plugin_config_prefix = "orpheuseventclaim_"
    plugin_order = 14
    auth_level = 1

    URL = "https://orpheus.network/gift.php"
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
            services.append({"id": "OrpheusEventClaimOnce", "name": "OPS活动奖励立即领取",
                             "trigger": DateTrigger(run_date=self._now() + datetime.timedelta(seconds=3), timezone=settings.TZ),
                             "func": self.claim_rewards, "func_kwargs": {"onlyonce": True},
                             "kwargs": {"misfire_grace_time": 300}})
        if self._enabled:
            try:
                trigger = CronTrigger.from_crontab(self._cron, timezone=settings.TZ)
                trigger.jitter = self._random_delay * 60
                services.append({"id": "OrpheusEventClaim", "name": self.plugin_name,
                                 "trigger": trigger, "func": self.claim_rewards, "kwargs": {}})
            except (ValueError, TypeError):
                logger.error("[OrpheusEventClaim] Cron 配置无效")
        return services

    def stop_service(self):
        self._stop_failure_retry()

    @staticmethod
    def _parse(page: str) -> dict:
        root = etree.HTML(page or "")
        if root is None or root.xpath("//input[@type='password']"):
            raise ValueError("无法读取活动页面，请检查 OPS Cookie")
        content = root.xpath("//*[@id='content']")
        if not content:
            raise ValueError("未识别到活动内容")
        headings = content[0].xpath(".//h1")
        title = " ".join(headings[0].itertext()).strip() if headings else ""
        if title == "The event has finished" and root.xpath("//a[contains(@href,'logout.php')]"):
            return {"status": "已结束", "claim": None}
        if not re.search(r"\bAdvent Calendar\b", title, re.I):
            raise ValueError("未识别到 Advent Calendar 活动，可能活动已结束或页面已变化")
        footer = " ".join(root.xpath("//div[@id='footer']//text()"))
        date_match = re.search(r"\bDate:\s*(\d{4}-\d{2}-\d{2})\b", footer)
        site_date = date_match.group(1) if date_match else ""
        try:
            datetime.date.fromisoformat(site_date)
        except ValueError:
            raise ValueError("活动页缺少有效站点日期，无法安全领取")
        history = []
        for row in root.xpath("//table[@id='gift-event-detail']//tr[td]"):
            cells = [" ".join(" ".join(c.itertext()).split()) for c in row.xpath("./td")]
            if len(cells) >= 2 and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?", cells[0]):
                history.append({"date": cells[0], "reward": cells[1]})
        boxes = root.xpath("//*[@id='gift-box']")
        claim = None
        if len(boxes) == 1:
            box = boxes[0]
            bodies = root.xpath("//body[@data-auth][@data-id]")
            data = {"d": box.get("data-d", ""), "i": box.get("data-i", ""), "s": box.get("data-s", "")}
            if len(bodies) == 1:
                data.update({"auth": bodies[0].get("data-auth", ""), "u": bodies[0].get("data-id", "")})
            if all(data.get(k) for k in ("d", "i", "s", "auth", "u")) and data["d"] == site_date:
                claim = data
            else:
                raise ValueError("礼物参数不完整或日期与站点日期不一致")
        elif len(boxes) > 1:
            raise ValueError("页面存在多个礼物，无法安全判断")
        today = [row for row in history if row["date"][:10] == site_date]
        if today and claim:
            raise ValueError("页面同时显示今日已领取和可领取，停止以避免重复提交")
        text = " ".join(content[0].itertext())
        if claim:
            status = "今日待领取"
        elif today or re.search(r"Come back (?:tomorrow|in)", text, re.I):
            status = "已领取" if today else "等待开放"
        else:
            raise ValueError("未识别礼物状态，请检查页面")
        return {"title": title, "site_date": site_date, "history": history, "status": status, "claim": claim}

    @classmethod
    def _get_page(cls, session):
        response = session.get(cls.URL, timeout=30, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError(f"活动页请求失败（HTTP {response.status_code}），请检查 Cookie")
        return cls._parse(response.text)

    def _run(self):
        site = SiteOper().get_by_domain("orpheus.network")
        cookie = self._cookie or (site.cookie if site else "")
        if not cookie:
            raise ValueError("未填写 Cookie，MoviePilot 中也未找到 OPS 站点 Cookie")
        with requests.Session() as session:
            session.headers.update({"User-Agent": (site.ua if site else "") or settings.USER_AGENT,
                                    "Referer": self.URL, "Origin": "https://orpheus.network"})
            for part in cookie.split(";"):
                name, sep, value = part.strip().partition("=")
                if sep and name:
                    session.cookies.set(name, value, domain="orpheus.network", path="/")
            if site and site.proxy:
                session.proxies.update(settings.PROXY or {})
            before = self._get_page(session)
            claim = before.pop("claim")
            if not claim:
                return {**before, "message": "当前没有可领取礼物", "reward": ""}
            response = session.post(self.URL + "?action=open", files={k: (None, v) for k, v in claim.items()},
                                    timeout=30, allow_redirects=False)
            if response.status_code != 200:
                raise ValueError(f"领取请求未确认（HTTP {response.status_code}）；下次运行先重新检查页面")
            try:
                result = response.json()
            except ValueError:
                raise ValueError("领取响应无法解析；下次运行先重新检查页面")
            if result.get("status") != "success":
                raise ValueError("站点未确认领取成功；请检查活动页面")
            after = self._get_page(session)
            after.pop("claim")
            if not any(row["date"][:10] == before["site_date"] for row in after["history"]):
                raise ValueError("站点返回成功，但领取记录未能核验原日期")
            reward = next(row["reward"] for row in after["history"] if row["date"][:10] == before["site_date"])
            return {**after, "status": "成功", "reward": reward, "message": "已通过活动记录核验领取"}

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
                result = self._run()
                if result["status"] == "已结束":
                    result = {**previous, "status": "已结束"}
                if result["status"] == "已结束":
                    result.update(stopped=True, reward="", message="活动已结束，已停止每日领取")
                self.save_data("snapshot", result)
            except Exception as err:
                message = str(err) if isinstance(err, ValueError) else f"请求或处理异常（{type(err).__name__}）"
                result = {"status": "失败", "message": message, "reward": ""}
            self._schedule_failure_retry(result.get("status") == "失败", failure_attempt)
            record = {"time": self._now().strftime("%Y-%m-%d %H:%M:%S"), **{k: result.get(k, "") for k in ("status", "message", "reward")}}
            self.save_data("logs", ((self.get_data("logs") or []) + [record])[-100:])
            logger.info(f"[OrpheusEventClaim] {record['status']}：{record['message']}")
            if record["status"] == "已结束":
                self._enabled = False
                self.update_config({**(self.get_config() or {}), "enabled": False, "onlyonce": False})
                try:
                    from app.scheduler import Scheduler
                    Scheduler().remove_plugin_job("OrpheusEventClaim")
                except Exception as err:
                    logger.warning(f"[OrpheusEventClaim] 移除定时任务失败：{type(err).__name__}")
                if stopped:
                    return
            if self._notify and (onlyonce or record["status"] in ("成功", "失败", "已结束")):
                self.post_message(mtype=MessageType.SiteMessage, title="【🎁 OPS活动奖励】",
                                  text=self._notification_text(record, result))
        finally:
            self._lock.release()

    @staticmethod
    def _reward_info(reward: str) -> dict:
        text = " ".join((reward or "").split())
        units = r"(KiB|MiB|GiB|TiB|KB|MB|GB|TB)"
        number = r"([\d,]+(?:\.\d+)?)"
        for pattern, label in ((rf"Add\s+{number}\s+{units}\s+to your upload stats", "上传量"),
                               (rf"Remove\s+{number}\s+{units}\s+from your download stats", "减少下载量")):
            match = re.fullmatch(pattern, text, re.I)
            if match:
                amount, unit = match.groups()
                power = {"kb": 1, "mb": 2, "gb": 3, "tb": 4, "kib": 1, "mib": 2, "gib": 3, "tib": 4}[unit.lower()]
                value = float(amount.replace(",", "")) * (1024 if "i" in unit.lower() else 1000) ** power
                return {"label": label, "kind": "bytes", "value": value, "display": f"{label} {amount} {unit}"}
        match = re.fullmatch(r"(?:Add\s+)?([\d,]+)\s+(?:freeleech|free\s*leech|FL)\s+tokens?(?:\s+to your account)?", text, re.I)
        if match:
            amount = int(match.group(1).replace(",", ""))
            return {"label": "Freeleech Token", "kind": "tokens", "value": amount, "display": f"Freeleech Token {amount:,} 个"}
        return {"label": text, "kind": "unknown", "value": 1, "display": text}

    @staticmethod
    def _notification_text(record: dict, snapshot: dict) -> str:
        if record.get("status") == "已结束":
            return f"🎉 {snapshot.get('title') or '活动奖励'}\n━━━━━━━━━━\n⛔ 状态：已结束\n🛑 每日自动领取已停止\n━━━━━━━━━━"
        has_data = "history" in snapshot
        active = snapshot.get("status") in ("今日待领取", "已领取", "等待开放", "成功") and has_data
        activity = "🟢 状态：进行中" if active else "❔ 状态：未知"
        lines = ["📋 获取到 1 个活动" if has_data else "📋 活动数据未获取", "━━━━━━━━━━",
                 f"🎉 {snapshot.get('title') or 'OPS Advent Calendar'}", activity,
                 f"✨ 本次执行：{record.get('status') or '未知'}", f"🎁 领取内容：{OrpheusEventClaim._reward_info(record.get('reward') or '')['display'] or '—'}"]
        lines.append(f"📊 已领{len(snapshot['history'])} / 过期— / 待开—" if has_data else "📊 暂无数据")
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
                    logger.info("[OrpheusEventClaim] 失败重试已跨日，取消执行")
                    return
                self.claim_rewards(failure_attempt=attempt + 1)

            timer = threading.Timer(120, retry)
            timer.daemon = True
            self._failure_timer = timer
            timer.start()
            logger.info(f"[OrpheusEventClaim] 失败后将在 2 分钟重试（第 {attempt + 1}/{self._failure_retries} 次）")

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
                    [{"component": "div", "props": {"class": "text-body-2 mt-2"}, "text": f"当前时区: {settings.TZ}；领取日期以 OPS 页面为准。"}]
                    if model == "cron" else [])} for component, model, label in fields]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": "VTextField", "props": {"model": "random_delay", "label": "随机延迟（分钟）", "type": "number", "min": 0, "max": 60,
                    "hint": "Cron 到点后随机延迟 0～N 分钟；0 表示关闭。"}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 9}, "content": [
                    {"component": "div", "props": {"class": "text-body-2 mt-2"}, "text": "OPS 活动详情页"},
                    {"component": "a", "props": {"href": self.URL, "target": "_blank", "rel": "noopener noreferrer"}, "text": self.URL}]}]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12}, "content": [
                {"component": "VTextField", "props": {"model": "cookie", "label": "OPS Cookie（可选）", "type": "password",
                    "placeholder": "留空则读取 MoviePilot 的 OPS 站点 Cookie", "hint": "填写后优先使用此 Cookie；不会写入插件日志或领取历史。"}}]}]},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": "VTextField", "props": {"model": "failure_retries", "label": "失败重试次数", "type": "number", "min": 0, "max": 10,
                    "hint": "默认 3 次；每次间隔 2 分钟，0 表示关闭。"}}]}]},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": "仅定时或立即运行时访问 OPS；打开详情页只读取本地缓存。已领取时读取活动页面一次；需要领取时提交后重新读取核验。活动结束后自动关闭，下一期重新启用即可。"}}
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
            {"component": "VAlert", "props": {"type": "error" if status == "失败" else "success" if status == "成功" else "info", "variant": "tonal", "class": "my-4", "title": "最近执行：" + status, "text": " · ".join(filter(None, [latest.get("time"), latest.get("message"), self._reward_info(latest.get("reward") or "")["display"]]))}},
            {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "sm": 6, "md": 2}, "content": [{"component": "VAlert", "props": {"type": color, "variant": "tonal", "title": title, "text": str(value)}}]} for title, value, color in counts]},
            {"component": "div", "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"}, "text": "奖励总计"},
            {"component": "div", "props": {"class": "text-body-2 mb-2"}, "text": "仅汇总缓存中包含具体内容的奖励；站点未提供的历史奖励不计入。"},
        ]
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
