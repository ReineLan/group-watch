"""OneBot health and per-recipient outage notices. No chat content or disk state."""
import asyncio
import hashlib
import time

import httpx
from loguru import logger

from group_watch.settings import push_recipients


class ConnectionAlerts:
    GRACE = 180
    REMINDER = 6 * 3600
    RETRY = 60

    def __init__(self):
        self.last_event = None
        self.reset_heartbeat()
        self.since = None
        self.duration = 0
        self.warned = False
        self.sent = set()
        self.due = {}
        self.failed = set()

    def reset_heartbeat(self):
        # A new socket may never advertise heartbeats. The previous outage
        # still needs recovery notifications, and a handshake is not an event.
        self.reported_offline = False
        self.heartbeat_timeout = None
        self.last_signal = None

    def observe(self, event):
        # Only called by the QQ WebSocket reader, never by Bilibili ingestion.
        self.last_event = time.time()
        if event.get('post_type') == 'meta_event' and event.get('meta_event_type') == 'heartbeat':
            self.last_signal = time.monotonic()
            status = event.get('status')
            if isinstance(status, dict) and isinstance(status.get('online'), bool):
                self.reported_offline = not status['online']
            interval = event.get('interval')
            if type(interval) is int and 0 < interval <= 3600000:
                # OneBot reports milliseconds. Only expect periodic heartbeats
                # if this gateway actually advertised them.
                self.heartbeat_timeout = max(30, 3 * interval / 1000)
        elif event.get('post_type') == 'message':
            self.reported_offline = False
            self.last_signal = time.monotonic()

    @property
    def problem(self):
        if self.reported_offline:
            return 'QQ 心跳报告离线'
        if self.heartbeat_timeout is not None and time.monotonic() - self.last_signal >= self.heartbeat_timeout:
            return 'OneBot 心跳超时'
        return ''

    @property
    def error(self):
        return '掉线或恢复通知发送失败，将重试' if self.failed else ''

    async def check(self, cfg, client, connected, now):
        if not cfg.ws_url:
            return
        reason = self.problem if connected else 'OneBot 连接中断'
        down = bool(reason)
        if down and self.since is None:
            self.since = now
            self.due.clear()
            self.failed.clear()
        if down:
            self.duration = int(now - self.since)
            if self.duration < self.GRACE:
                return
            if not self.warned:
                logger.warning('QQ 采集异常，{}，已持续 {} 秒', reason, self.duration)
                self.warned = True
            title = '群聊监控 · QQ 采集中断'
            content = f'{reason}，已持续 {self.duration // 60} 分钟。请检查 SnowLuma 和 QQ 登录状态。'
        else:
            if self.since is not None:
                self.duration = int(now - self.since)
                self.since = None
                self.due.clear()
                self.failed.clear()
                if self.warned:
                    logger.info('OneBot 连接恢复，中断 {} 秒', self.duration)
                    self.warned = False
            if not self.sent:
                return
            title = '群聊监控 · OneBot 连接恢复'
            content = f'连接已恢复，中断约 {self.duration // 60} 分钟。期间的消息可能缺失。'

        tokens = {}
        if cfg.pushplus_enabled:
            for recipient in push_recipients(cfg):
                token = recipient.token.get_secret_value().strip()
                if token:
                    tokens[hashlib.sha256(token.encode()).digest()] = token
        self.sent.intersection_update(tokens)
        self.failed.intersection_update(tokens)
        self.due = {key: value for key, value in self.due.items() if key in tokens}

        async def deliver(key, token):
            if now < self.due.get(key, 0) or (not down and key not in self.sent):
                return
            try:
                response = await client.post('https://www.pushplus.plus/send', timeout=15,
                    json=dict(token=token, title=title, template='txt', content=content))
                response.raise_for_status()
                if response.json().get('code') != 200:
                    raise ValueError('PushPlus 未确认接收')
            except (httpx.HTTPError, ValueError, AttributeError):
                if key not in self.failed:
                    logger.warning('QQ 连接状态通知发送失败，将重试')
                self.failed.add(key)
                self.due[key] = now + self.RETRY
                return
            self.failed.discard(key)
            if down:
                self.sent.add(key)
                self.due[key] = now + self.REMINDER
            else:
                self.sent.discard(key)
                self.due.pop(key, None)

        await asyncio.gather(*(deliver(key, token) for key, token in tokens.items()))

    async def run(self, monitor):
        while True:
            await self.check(monitor.cfg, monitor.client, monitor.connected, time.monotonic())
            await asyncio.sleep(5)
