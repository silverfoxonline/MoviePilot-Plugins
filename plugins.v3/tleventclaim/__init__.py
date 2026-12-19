"""TL 活动奖励自动领取。"""

import datetime
import html
import json
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

import pytz
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.db.oper.site import SiteOper
from app.schemas.types import MessageType as NotificationType
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase


class TLEventClaim(_PluginBase):
    """使用 MoviePilot 中的 TL Cookie 领取当天活动奖励。"""

    plugin_name = "TL活动领取"
    plugin_desc = "通过 TL 网页接口自动领取每日节日礼物"
    plugin_icon = "https://raw.githubusercontent.com/silverfoxonline/MoviePilot-Plugins/main/icons/event-claim/torrentleech.ico"
    plugin_version = "1.0.1"
    plugin_author = "silverfoxonline"
    author_url = "https://github.com/silverfoxonline/MoviePilot-Plugins"
    plugin_config_prefix = "tleventclaim_"
    plugin_order = 19
    auth_level = 1

    DEFAULT_EVENT_URL = "https://www.torrentleech.org"
    DEFAULT_GIFT_URL = "https://www.torrentleech.org/profile/silverfoxonline/gifts"
    DEFAULT_CRON = "5 9 * * *"
    REQUEST_TIMEOUT = 30
    MAX_HISTORY = 10
    RETRY_INTERVAL_HOURS = 6
    MAX_RETRIES = 2

    _enabled = False
    _onlyonce = False
    _notify = True
    _use_proxy = False
    _cron = DEFAULT_CRON
    _random_delay = 0
    _retry_interval_hours = RETRY_INTERVAL_HOURS
    _max_retries = MAX_RETRIES
    _event_url = DEFAULT_EVENT_URL
    _gift_url = DEFAULT_GIFT_URL
    _cookie = ""
    _scheduler: Optional[BackgroundScheduler] = None
    _claim_lock = threading.Lock()

    _failure_retry_lock = threading.RLock()
    _failure_retries = 3
    _failure_stopping = False

    def init_plugin(self, config: dict = None):
        """读取配置，并按需安排一次性领取。"""
        self.stop_service()
        config = config or {}
        self._gift_url = (config.get("gift_url") or "").strip() or self.DEFAULT_GIFT_URL
        try:
            self._failure_retries = min(max(int(config.get("failure_retries", 3)), 0), 10)
        except (TypeError, ValueError):
            self._failure_retries = 3
        self._failure_stopping = False
        if config:
            self._enabled = config.get("enabled", False)
            self._onlyonce = config.get("onlyonce", False)
            self._use_proxy = config.get("use_proxy", False)
            self._notify = config.get("notify", True)
            self._cron = config.get("cron") or self.DEFAULT_CRON
            try:
                self._random_delay = min(max(int(config.get("random_delay") or 0), 0), 60)
            except (TypeError, ValueError):
                self._random_delay = 0
            try:
                self._retry_interval_hours = min(max(int(config.get("retry_interval_hours", self.RETRY_INTERVAL_HOURS)), 1), 24)
            except (TypeError, ValueError):
                self._retry_interval_hours = self.RETRY_INTERVAL_HOURS
            try:
                self._max_retries = min(max(int(config.get("max_retries", self.MAX_RETRIES)), 0), 3)
            except (TypeError, ValueError):
                self._max_retries = self.MAX_RETRIES
            self._cookie = (config.get("cookie") or "").strip()

        if self._onlyonce:
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)
            self._scheduler.add_job(
                func=self._claim_reward,
                trigger="date",
                run_date=datetime.datetime.now(tz=pytz.timezone(settings.TZ))
                + datetime.timedelta(seconds=3),
                kwargs={"onlyonce": True},
                name="TL活动奖励立即领取",
            )
            self._scheduler.start()
            self._onlyonce = False
            self._save_config()

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    def get_service(self) -> List[Dict[str, Any]]:
        """注册每日领取任务。"""
        if not self._enabled or not self._cron or self._event_finished():
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
            trigger.jitter = self._random_delay * 60
            return [{
                "id": "TLEventClaim",
                "name": "TL活动奖励自动领取",
                "trigger": trigger,
                "func": self._claim_reward,
                "kwargs": {},
            }]
        except Exception as err:
            logger.error(f"[TLEventClaim] 定时配置错误: {err}")
            return []

    def stop_service(self):
        """停止插件自行创建的一次性调度器。"""
        self._stop_failure_retry()
        if self._scheduler:
            self._scheduler.remove_all_jobs()
            if self._scheduler.running:
                self._scheduler.shutdown()
            self._scheduler = None

    def _save_config(self):
        """保存当前配置，并复位一次性运行开关。"""
        self.update_config({
            "enabled": self._enabled,
            "onlyonce": False,
            "use_proxy": self._use_proxy,
            "notify": self._notify,
            "cron": self._cron,
            "random_delay": self._random_delay,
            "retry_interval_hours": self._retry_interval_hours,
            "max_retries": self._max_retries,
            "failure_retries": self._failure_retries,
            "gift_url": self._gift_url,
            "cookie": self._cookie,
        })

    def _claim_reward(self, retry_count: int = 0, expected_date: str = "", onlyonce: bool = False, failure_attempt: int = 0):
        """串行执行一次领取，并保存可审计的结果。"""
        if self._event_finished() and not onlyonce:
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        if expected_date and now.date().isoformat() != expected_date:
            logger.info("[TLEventClaim] 重试已跨日，跳过过期任务")
            return
        if not self._claim_lock.acquire(blocking=bool(failure_attempt)):
            logger.warning("[TLEventClaim] 已有领取任务运行，本次跳过")
            return
        try:
            if failure_attempt and self._failure_stopping:
                return
            result = self._do_claim()
        except Exception as err:
            result = {"status": "失败", "message": f"领取异常：{type(err).__name__}"}
        finally:
            self._claim_lock.release()

        self._schedule_failure_retry(result.get("status") == "失败", failure_attempt)

        if result["status"] == "待开放":
            run_date = now + datetime.timedelta(hours=self._retry_interval_hours)
            if retry_count < self._max_retries and run_date.date() == now.date():
                try:
                    if not self._scheduler:
                        self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                    self._scheduler.add_job(
                        func=self._claim_reward,
                        trigger="date",
                        run_date=run_date,
                        kwargs={"retry_count": retry_count + 1, "expected_date": now.date().isoformat()},
                        id=f"TLEventClaimRetry-{now.date().isoformat()}",
                        replace_existing=True,
                        name="TL活动奖励稍后重试",
                    )
                    if not self._scheduler.running:
                        self._scheduler.start()
                    local_run = run_date.astimezone(pytz.timezone(settings.TZ))
                    result["message"] += f"；已安排 {local_run.strftime('%m-%d %H:%M')} 重试"
                except Exception as err:
                    result["status"] = "失败"
                    result["message"] += f"；安排重试失败：{err}"
            else:
                result["status"] = "失败"
                result["message"] += "；今日重试次数已用尽或已临近跨日"

        record = {
            "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event_url": result.get("event_url", self._event_url),
            "status": result["status"],
            "reward": result.get("reward", ""),
            "message": result.get("message", ""),
            "total_days": result.get("total_days"),
            "claimed_days": result.get("claimed_days"),
        }
        snapshot = {}
        if result.get("days") is not None:
            snapshots = self.get_data("event_snapshots") or {}
            progress = self._summarize_days(result["days"])
            record["total_days"] = progress["total_days"]
            record["claimed_days"] = progress["claimed_days"]
            snapshot = snapshots[record["event_url"]] = {
                "event_url": record["event_url"],
                "event_title": result.get("event_title", "TL Holiday Gifts"),
                "updated_at": record["time"],
                **progress,
            }
            self.save_data("event_snapshots", snapshots)
            if record["status"] != "已结束" and self._event_finished():
                self.save_data("ended_event", {})

        if record["status"] == "已结束":
            self.save_data("ended_event", {"time": record["time"]})
            self._remove_finished_schedule()


        history = self.get_data("claim_logs") or []
        self.save_data("claim_logs", (history + [record])[-self.MAX_HISTORY:])

        log_message = f"[TLEventClaim] {record['status']}: {record['message']}"
        if record["status"] == "失败":
            logger.error(log_message)
        else:
            logger.info(log_message)

        if self._notify and (onlyonce or record["status"] in ("成功", "失败", "已结束") or
                             (failure_attempt > 0 and record["status"] == "已领取")):
            self.post_message(
                mtype=NotificationType.SiteMessage,
                title="【🎁 TL活动奖励】",
                text=self._notification_text(record, snapshot),
            )

    @classmethod
    def _notification_text(cls, record: Dict[str, Any], snapshot: Dict[str, Any]) -> str:
        days = snapshot.get("days") or []
        lines = ["📋 获取到 1 个活动" if days else "📋 活动数据未获取",
                 "━━━━━━━━━━━━━━",
                 f"🎉 {snapshot.get('event_title') or 'TL Holiday Gifts'}"]
        status = "已结束" if record.get("status") == "已结束" else cls._notification_activity_status(snapshot)
        lines.append(f"{'🟢' if status == '进行中' else '⛔' if status in ('已截止', '已结束') else '❔'} 状态：{status}")
        if status == "已结束":
            lines.append("🛑 每日自动领取已停止")
        elif status != "已截止":
            lines.append(f"✨ 本次执行：{record.get('status') or '未知'}")
            lines.append(f"🎁 领取内容：{record.get('reward') or '—'}")
            if days:
                lines.append(f"📊 已领取 {snapshot['claimed_days']}/过期 {snapshot['expired_days']}/待开放 {snapshot['future_days']}")
            else:
                lines.append("📊 已领取/过期/待开放：暂无数据")
        if record.get("status") == "失败":
            lines.append(f"⚠️ 失败原因：{record.get('message') or '未知错误'}")
        lines.append("━━━━━━━━━━━━━━")
        return "\n".join(lines)

    @staticmethod
    def _notification_activity_status(snapshot, today=None):
        days = snapshot.get("days") or []
        if not days:
            return "未获取"
        date = (today or datetime.datetime.now(datetime.timezone.utc).date()).isoformat()
        return "尚未开始" if date < days[0]["date"] else "已截止" if date > days[-1]["date"] else "进行中"

    def _event_finished(self):
        return bool(self.get_data("ended_event"))

    @staticmethod
    def _calendar(source):
        days = []
        for tag, body in re.findall(r'(<div\b[^>]*\bgiftDay\b[^>]*>)\s*(.*?)</div>', source, re.S):
            date = re.search(r'\bid=["\'](\d{4}-\d{2}-\d{2})["\']', tag)
            if not date:
                continue
            text = html.unescape(re.sub(r"<[^>]*>", "", body)).strip()
            if "missed the gift" in text.lower():
                status = "已过期未领"
            elif "disabled" in tag and text:
                status = "已领取"
            elif "activeBtn" in tag and "disabled" not in tag:
                status = "今日待领取"
            elif "disabled" in tag and "gift-icon" in body:
                status = "待开放"
            else:
                status = "状态未知"
            days.append({"date": date[1], "status": status, "rewards": [text] if status == "已领取" else []})
        return sorted(days, key=lambda day: day["date"])

    def _do_claim(self, today=None):
        date = (today or datetime.datetime.now(datetime.timezone.utc).date()).isoformat()
        cached = (self.get_data("event_snapshots") or {}).get(self.DEFAULT_EVENT_URL) or {}
        if cached.get("days") and date > cached["days"][-1]["date"] and not self._event_finished():
            return {**cached, "status": "已结束", "message": "已超过礼物日历最后一天（GMT）"}

        site = SiteOper().get_by_domain("torrentleech.org")
        cookie = self._cookie or (site.cookie if site else "")
        if not cookie:
            return {"status": "失败", "message": "请填写 TL Cookie 或在 MoviePilot 配置 TL 站点"}
        proxies = settings.PROXY if self._use_proxy or (site and site.proxy) else None
        if self._use_proxy and not proxies:
            return {"status": "失败", "message": "已开启使用代理，请先配置 MoviePilot 代理"}
        ua = (site.ua if site else "") or settings.USER_AGENT
        origin = self.DEFAULT_EVENT_URL
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update({"User-Agent": ua, "Cookie": cookie, "Referer": origin + "/"})
            if proxies:
                session.proxies.update(proxies)
            return self._claim_gift(session, date)

    def _claim_gift(self, session, date):
        origin = self.DEFAULT_EVENT_URL
        url = self._gift_url
        if not re.fullmatch(r"https://www\.torrentleech\.org/profile/[^/?#\\\s]+/gifts/?", url):
            return {"status": "失败", "message": "请填写有效的 TL 礼物页地址（https://www.torrentleech.org/profile/用户名/gifts）"}
        page = session.get(url, timeout=self.REQUEST_TIMEOUT, allow_redirects=False)
        error = self._response_error(page, "读取礼物日历")
        if error:
            return error
        days = self._calendar(page.text)
        if not days:
            return {"status": "失败", "message": "未识别礼物日历，请检查登录状态或页面变化"}
        result = {"days": days, "event_title": "TL Holiday Gifts"}
        if date > days[-1]["date"]:
            return {**result, "status": "已结束", "message": "活动已结束"}
        day = next((d for d in days if d["date"] == date), None)
        if not day or day["status"] == "待开放":
            return {**result, "status": "待开放", "message": "今天的礼物尚未开放（GMT）"}
        if day["status"] == "已领取":
            return {**result, "status": "已领取", "reward": day["rewards"][0], "message": "今日已领取"}
        user = re.search(r'\bgiftUserID\s*=\s*(\d+)\s*;', page.text)
        if not user or day["status"] != "今日待领取":
            return {**result, "status": "失败", "message": "未确认用户编号或今日礼盒状态，未提交"}
        response = session.post(
            url=origin + "/user/account/claim.gift", data={"date": date, "userID": user[1]},
            headers={"Origin": origin, "Referer": url, "X-Requested-With": "XMLHttpRequest",
                     "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json, */*"},
            timeout=self.REQUEST_TIMEOUT, allow_redirects=False,
        )
        error = self._response_error(response, "领取礼物")
        if error:
            return {**result, **error}
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return {**result, "status": "失败", "message": "领取返回内容无法识别"}
        reward = data.get("perk")
        if "error" in data or "info" in data or not isinstance(reward, str) or not reward.strip():
            return {**result, "status": "失败", "message": str(data.get("error") or data.get("info") or "未返回奖品")[:160]}
        day.update(status="已领取", rewards=[reward.strip()])
        return {**result, "status": "成功", "reward": reward.strip(), "message": "成功领取今日礼物"}

    @staticmethod
    def _reward_totals(days):
        totals = {}
        for day in days:
            for reward in day["rewards"]:
                number = re.search(r"[\d,]+", reward)
                if re.search(r"TL\s*Points?", reward, re.I):
                    label = "TL Points"
                elif "VIP" in reward.upper():
                    label = "VIP（天）"
                elif "GB" in reward.upper():
                    label = "上传量（GB）"
                else:
                    label, number = reward, None
                totals[label] = totals.get(label, 0) + (int(number[0].replace(",", "")) if number else 1)
        return [{"label": label, "display": str(value)} for label, value in totals.items()]

    @staticmethod
    def _remove_finished_schedule():
        """尽快移除已注册的每日任务；失败时结束标记仍阻止后续访问。"""
        try:
            from app.scheduler import Scheduler
            Scheduler().remove_plugin_job("TLEventClaim")
        except Exception as err:
            logger.warning(f"[TLEventClaim] 移除已结束活动任务失败：{type(err).__name__}")

    @classmethod
    def _summarize_days(cls, days: List[Dict[str, Any]]) -> Dict[str, Any]:
        """汇总当前活动已缓存的所有日期。"""
        status_counts = {
            status: sum(day["status"] == status for day in days)
            for status in ("已领取", "已过期未领", "待开放", "今日待领取")
        }
        return {
            "total_days": len(days),
            "claimed_days": status_counts["已领取"],
            "expired_days": status_counts["已过期未领"],
            "future_days": status_counts["待开放"],
            "claimable_days": status_counts["今日待领取"],
            "reward_totals": cls._reward_totals(days),
            "days": days,
        }

    @staticmethod
    def _response_error(response: Optional[requests.Response], action: str) -> Optional[Dict[str, str]]:
        """将空响应和非成功 HTTP 状态转成统一结果。"""
        if response is None:
            return {"status": "失败", "message": f"{action}无响应"}
        if 300 <= response.status_code < 400:
            return {"status": "失败", "message": f"{action}发生跳转，请检查 TL Cookie"}
        if response.status_code >= 400:
            return {"status": "失败", "message": f"{action}失败（HTTP {response.status_code}）"}
        return None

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
            utc_date = datetime.datetime.now(datetime.timezone.utc).date()

            def retry():
                with self._failure_retry_lock:
                    if self._failure_stopping or self._failure_timer is not timer:
                        return
                    self._failure_timer = None
                if datetime.datetime.now(datetime.timezone.utc).date() != utc_date:
                    logger.info("[TLEventClaim] 失败重试已跨日，取消执行")
                    return
                self._claim_reward(failure_attempt=attempt + 1)

            timer = threading.Timer(120, retry)
            timer.daemon = True
            self._failure_timer = timer
            timer.start()
            logger.info(f"[TLEventClaim] 失败后将在 2 分钟重试（第 {attempt + 1}/{self._failure_retries} 次）")

    def _stop_failure_retry(self):
        with self._failure_retry_lock:
            self._failure_stopping = True
            timer = getattr(self, "_failure_timer", None)
            self._failure_timer = None
            if timer:
                timer.cancel()

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回插件配置表单。"""
        zone = pytz.timezone(settings.TZ)
        utc_offset_minutes = int(datetime.datetime.now(zone).utcoffset().total_seconds() // 60)
        timezone_prefix = json.dumps(
            f"当前时区: {html.escape(str(settings.TZ))}<br>", ensure_ascii=False,
        )
        timezone_display = (
            "{{ (() => {"
            "const p = String(cron || '').trim().split(/\\s+/);"
            f"const prefix = {timezone_prefix};"
            "if (p.length !== 5 || !/^\\d+$/.test(p[0]) || !/^\\d+$/.test(p[1]) "
            "|| Number(p[0]) > 59 || Number(p[1]) > 23) "
            "return prefix + 'TL时区: UTC（请选择固定时间）';"
            f"const utcMinutes = Number(p[1]) * 60 + Number(p[0]) - {utc_offset_minutes};"
            "const minuteOfDay = ((utcMinutes % 1440) + 1440) % 1440;"
            "const time = String(Math.floor(minuteOfDay / 60)).padStart(2, '0') + ':' "
            "+ String(minuteOfDay % 60).padStart(2, '0');"
            "const day = utcMinutes < 0 ? '前一天' : utcMinutes >= 1440 ? '次日' : '当天';"
            "const dayLabel = day === '前一天' ? '<span class=\"text-error font-weight-bold\">前一天</span>' : day;"
            "return prefix + 'TL时区: UTC ' + time + ', 为' + dayLabel;"
            "})() }}"
        )
        return [{
            "component": "VForm",
            "content": [{
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VSwitch", "props": {
                        "model": "enabled", "label": "启用插件",
                    }}],
                }, {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VSwitch", "props": {
                        "model": "onlyonce", "label": "立即运行一次",
                    }}],
                }, {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VSwitch", "props": {
                        "model": "notify", "label": "成功或失败时通知（立即运行也通知）",
                    }}],
                }, {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VSwitch", "props": {
                        "model": "use_proxy", "label": "使用代理",
                        "hint": "开启后使用 MoviePilot 代理，关闭时沿用 TL 站点设置。",
                        "persistent-hint": True,
                    }}],
                }],
            }, {
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VCronField", "props": {
                        "model": "cron", "label": "执行周期", "placeholder": self.DEFAULT_CRON,
                    }}, {
                        "component": "div",
                        "props": {"class": "text-body-2 mt-2", "innerHTML": timezone_display},
                    }],
                }, {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VTextField", "props": {
                        "model": "random_delay",
                        "label": "随机延迟（分钟）",
                        "type": "number",
                        "min": 0,
                        "max": 60,
                        "hint": "Cron 到点后随机延迟 0～N 分钟；0 表示关闭。",
                    }}],
                }, {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6},
                    "content": [{"component": "VTextField", "props": {
                        "model": "gift_url", "label": "TL 礼物页地址",
                        "placeholder": self.DEFAULT_GIFT_URL,
                        "hint": "直接访问此地址。请确认用户名与 Cookie 一致，每天北京时间 08:00 更新。",
                    }}],
                }],
            }, {
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VTextField", "props": {
                        "model": "retry_interval_hours",
                        "label": "未开放补查间隔（小时）",
                        "type": "number",
                        "min": 1,
                        "max": 24,
                        "hint": "默认 6 小时；仅网页显示未开放时补查，跨日自动跳过。",
                    }}],
                }, {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 3},
                    "content": [{"component": "VTextField", "props": {
                        "model": "max_retries",
                        "label": "当日最多补查次数",
                        "type": "number",
                        "min": 0,
                        "max": 3,
                        "hint": "默认 2 次；0 表示不补查，不计首次执行。",
                    }}],
                }],
            }, {
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12},
                    "content": [{"component": "VTextField", "props": {
                        "model": "cookie",
                        "label": "TL Cookie（可选）",
                        "type": "password",
                        "placeholder": "留空则读取 MoviePilot 的 TL 站点 Cookie",
                        "hint": "填写后优先使用此 Cookie；不会写入插件日志或领取历史。",
                    }}],
                }],
            }, {"component": "VRow", "content": [{"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                {"component": "VTextField", "props": {"model": "failure_retries", "label": "失败重试次数", "type": "number", "min": 0, "max": 10,
                    "hint": "默认 3 次；每次间隔 2 分钟，0 表示关闭。"}}]}]}, {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "仅定时、立即运行或按配置补查时访问 TL；打开详情页只读取本地缓存。活动结束后停止定时领取，新活动请立即运行一次后重新保存配置。随机延迟只影响 Cron 定时任务。",
                },
            }],
        }], {
            "enabled": False,
            "onlyonce": False,
            "use_proxy": False,
            "notify": True,
            "cron": self.DEFAULT_CRON,
            "random_delay": 0,
            "failure_retries": 3,
            "retry_interval_hours": self.RETRY_INTERVAL_HOURS,
            "max_retries": self.MAX_RETRIES,
            "gift_url": self.DEFAULT_GIFT_URL,
            "cookie": "",
        }

    def get_page(self) -> List[dict]:
        """只读取本地缓存，展示当前活动统计、逐日状态和执行历史。"""
        event_url = self.DEFAULT_EVENT_URL
        snapshot = (self.get_data("event_snapshots") or {}).get(event_url)
        all_records = list(reversed(self.get_data("claim_logs") or []))
        records = [
            item for item in all_records
            if item.get("event_url") == event_url
            or (not item.get("event_url") and event_url == self.DEFAULT_EVENT_URL)
        ][:10]
        latest_record = records[0] if records else None
        if latest_record:
            latest_status = latest_record.get("status") or "状态未知"
            latest_detail = " · ".join(filter(None, [
                latest_record.get("time"),
                latest_record.get("message"),
                f"奖励：{latest_record.get('reward')}" if latest_record.get("reward") else "",
            ]))
            latest_alert = {
                "component": "VAlert",
                "props": {
                    "type": "error" if latest_status == "失败" else "warning" if latest_status == "待开放" else "success",
                    "variant": "tonal",
                    "title": f"最近执行：{latest_status}",
                    "text": latest_detail,
                    "class": "mb-4",
                },
            }
        else:
            latest_alert = {
                "component": "VAlert",
                "props": {
                    "type": "warning",
                    "variant": "tonal",
                    "title": "尚未执行",
                    "text": "勾选“立即运行一次”并保存配置后，任务会在约 3 秒后执行。",
                    "class": "mb-4",
                },
            }

        history_components = [{
            "component": "div",
            "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"},
            "text": "执行历史",
        }, {
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": [self._display_table(
                    ("时间", "结果", "本次奖励", "说明"),
                    ("time", "status", "reward", "message"),
                    records,
                )],
            }],
        }]
        if not snapshot:
            return [latest_alert, {
                "component": "VAlert",
                "props": {
                    "type": "warning",
                    "variant": "tonal",
                    "title": "暂无每日状态缓存",
                    "text": "最近一次读取尚未产生有效的活动页面；具体结果请查看上方提示和下方执行历史。",
                    "class": "mb-4",
                },
            }, *history_components]

        summary = [
            ("活动总天数", snapshot.get("total_days", 0), "info"),
            ("已领取", snapshot.get("claimed_days", 0), "success"),
            ("已过期未领", snapshot.get("expired_days", 0), "error"),
            ("今日待领取", snapshot.get("claimable_days", 0), "warning"),
            ("待开放", snapshot.get("future_days", 0), "info"),
        ]
        reward_totals = snapshot.get("reward_totals") or []
        status_icons = {
            "已领取": "✅",
            "已过期未领": "⛔",
            "今日待领取": "🎁",
            "待开放": "⏳",
            "状态未知": "❔",
        }
        day_items = []
        for day in snapshot.get("days") or []:
            status = day.get("status", "状态未知")
            status_text = status_icons.get(status, status)
            if status == "已领取":
                reward = " / ".join(day.get("rewards") or [])
                if reward:
                    status_text += f" {reward}"
            day_items.append({"date": day.get("date", "未知日期"), "status": status_text, "status_title": status})
        day_columns = [day_items[:10], day_items[10:20], day_items[20:]]
        event_heading = (
            f"{snapshot.get('event_title') or 'TL Holiday Gifts'} "
            f"(Start: {snapshot['days'][0]['date']})"
        )

        page = [{
            "component": "div",
            "props": {"class": "text-h5 font-weight-bold mt-2 mb-4"},
            "text": f"🎉 {event_heading}",
        }, latest_alert, {
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12, "sm": 6, "md": 2},
                "content": [{
                    "component": "VAlert",
                    "props": {
                        "type": color,
                        "variant": "tonal",
                        "title": title,
                        "text": str(value),
                    },
                }],
            } for title, value, color in summary],
        }, {
            "component": "div",
            "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"},
            "text": "奖励总计",
        }]

        if reward_totals:
            page.append({
                "component": "VRow",
                "content": [{
                    "component": "VCol",
                    "props": {"cols": 12, "sm": 6, "md": 3},
                    "content": [{
                        "component": "VAlert",
                        "props": {
                            "type": "success",
                            "variant": "tonal",
                            "title": item.get("label") or "其他奖励",
                            "text": item.get("display") or "—",
                        },
                    }],
                } for item in reward_totals],
            })
        else:
            page.append({
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "当前活动尚无已领取奖励。",
                },
            })

        page.extend([{
            "component": "div",
            "props": {"class": "text-h6 font-weight-bold mt-4 mb-2"},
            "text": "每日状态",
        }, {
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12, "md": 4},
                "content": [self._display_table(
                    ("日期", "状态 / 奖励"),
                    ("date", "status"),
                    items,
                )],
            } for items in day_columns if items],
        }])
        page.extend(history_components)
        return page

    @staticmethod
    def _display_table(headers: tuple, keys: tuple, items: List[dict]) -> dict:
        """使用 MP2 插件页面已支持的 VTable 渲染缓存记录。"""
        return {
            "component": "VTable",
            "props": {"density": "compact", "hover": True},
            "content": [{
                "component": "thead",
                "content": [{
                    "component": "tr",
                    "content": [{"component": "th", "text": title} for title in headers],
                }],
            }, {
                "component": "tbody",
                "content": [{
                    "component": "tr",
                    "content": [{
                        "component": "td",
                        "props": {"title": item.get("status_title", "")} if key == "status" else {},
                        "text": str(item.get(key) or "—"),
                    } for key in keys],
                } for item in items],
            }],
        }

    def get_command(self) -> List[Dict[str, Any]]:
        """本插件不注册远程命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """本插件不暴露 MoviePilot API。"""
        return []
