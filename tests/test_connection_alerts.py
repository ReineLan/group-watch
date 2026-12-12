import asyncio
import json

import httpx

from group_watch.monitoring.connection import ConnectionAlerts
from group_watch.settings import PushRecipient, Settings


def settings():
    return Settings(ws_url='ws://127.0.0.1:3001', pushplus_recipients=[
        PushRecipient(token='first'), PushRecipient(token='second')])


def test_outage_grace_reminders_partial_retry_and_recovery():
    async def run():
        cfg = settings()
        alerts = ConnectionAlerts()
        sent = []

        def handler(request):
            item = json.loads(request.content)
            assert request.url.host == 'www.pushplus.plus'
            sent.append((item['token'], item['title']))
            if len(sent) == 2:
                return httpx.Response(200, json={'code': 500})
            if len(sent) == 6:
                raise httpx.ReadTimeout('private', request=request)
            return httpx.Response(200, json={'code': 200})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for t in (0, 179):
                await alerts.check(cfg, client, False, t)
            assert not sent
            await alerts.check(cfg, client, False, 180)
            assert len(sent) == 2 and alerts.error
            await alerts.check(cfg, client, False, 239)
            assert len(sent) == 2
            await alerts.check(cfg, client, False, 240)
            assert len(sent) == 3 and sent[-1] == sent[1] and not alerts.error
            await alerts.check(cfg, client, False, 180 + 21600)
            assert len(sent) == 4 and sent[-1] == sent[0]
            await alerts.check(cfg, client, True, 22000)
            assert len(sent) == 6 and alerts.error and 'private' not in alerts.error
            await alerts.check(cfg, client, True, 22060)
            await alerts.check(cfg, client, True, 22120)
            assert len(sent) == 7 and sent[-1] == sent[5] and not alerts.error
            assert all('恢复' in title for _, title in sent[4:])
    asyncio.run(run())


def test_heartbeat_offline_quiet_groups_disabled_push_and_removed_recipients():
    async def run():
        cfg = settings()
        alerts = ConnectionAlerts()
        sent = []

        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={'code': 200})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await alerts.check(cfg, client, False, 0)
            await alerts.check(cfg, client, True, 60)
            await alerts.check(cfg, client, True, 3600)
            assert not sent
            heartbeat = dict(post_type='meta_event', meta_event_type='heartbeat')
            alerts.observe(dict(heartbeat, status={'online': False}))
            assert alerts.problem and alerts.last_event
            cfg.pushplus_enabled = False
            await alerts.check(cfg, client, True, 3601)
            await alerts.check(cfg, client, True, 3800)
            assert not sent
            cfg.pushplus_enabled = True
            await alerts.check(cfg, client, True, 3810)
            assert len(sent) == 2 and '心跳' in sent[0]['content']
            cfg.pushplus_recipients.pop()
            alerts.observe(dict(heartbeat, status={'online': True}))
            await alerts.check(cfg, client, True, 3820)
            assert len(sent) == 3 and sent[-1]['token'] == 'first' and '恢复' in sent[-1]['title']
            cfg.ws_url = ''
            await alerts.check(cfg, client, False, 4000)
            await alerts.check(cfg, client, False, 5000)
            assert len(sent) == 3
    asyncio.run(run())


def test_heartbeat_deadline_is_independent_of_group_activity(monkeypatch):
    clock = 100
    monkeypatch.setattr('group_watch.monitoring.connection.time.monotonic', lambda: clock)
    alerts = ConnectionAlerts()
    alerts.observe(dict(post_type='meta_event', meta_event_type='lifecycle'))
    clock += 600
    assert not alerts.problem
    heartbeat = dict(post_type='meta_event', meta_event_type='heartbeat', interval=20000, status={'online':True})
    alerts.observe(heartbeat)
    clock += 59
    assert not alerts.problem
    clock += 1
    assert '心跳超时' in alerts.problem
    alerts.observe(heartbeat)
    assert not alerts.problem
    clock += 50
    alerts.observe(dict(post_type='message'))
    clock += 11
    assert not alerts.problem
    clock += 50
    assert '心跳超时' in alerts.problem


def test_only_gateway_events_drive_qq_health(tmp_path, monkeypatch):
    from group_watch.monitoring.service import Monitor

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def __aiter__(self):
            yield json.dumps(dict(post_type='meta_event', meta_event_type='heartbeat', status={'online':False}))
            raise asyncio.CancelledError

    async def run():
        cfg = settings()
        cfg.db_path = str(tmp_path / 'monitor.db')
        monitor = Monitor(cfg)
        monkeypatch.setattr('group_watch.monitoring.service.websockets.connect', lambda *a, **kw: Socket())
        try:
            await monitor.receive()
        except asyncio.CancelledError:
            pass
        assert not monitor.connected and monitor.connection.problem
        stamp = monitor.connection.last_event
        assert stamp
        monitor.ingest(dict(post_type='message', live=True), now=stamp+60)
        assert monitor.connection.last_event == stamp and monitor.connection.problem
        await monitor.stop()
    asyncio.run(run())


def test_quiet_reconnect_resets_only_heartbeat_state(tmp_path, monkeypatch):
    from group_watch.monitoring.service import Monitor

    class QuietSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Future()

    async def run():
        cfg = settings()
        cfg.db_path = str(tmp_path/'monitor.db')
        monitor = Monitor(cfg)
        alerts = monitor.connection
        sent = []

        def handler(request):
            sent.append(json.loads(request.content)['title'])
            return httpx.Response(200, json={'code': 200})

        monkeypatch.setattr('group_watch.monitoring.service.websockets.connect', lambda *a, **kw: QuietSocket())
        alerts.observe(dict(post_type='meta_event', meta_event_type='heartbeat',
                            interval=10000, status={'online': False}))
        stamp = alerts.last_event
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await alerts.check(cfg, client, True, 0)
            await alerts.check(cfg, client, True, 180)
            task = asyncio.create_task(monitor.receive())
            try:
                await asyncio.sleep(0)
                assert monitor.connected and not alerts.problem
                assert alerts.last_signal is alerts.heartbeat_timeout is None
                assert alerts.last_event == stamp and len(alerts.sent) == 2
                await alerts.check(cfg, client, True, 200)
                await alerts.check(cfg, client, True, 30000)
                assert len(sent) == 4 and all('恢复' in title for title in sent[2:])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await monitor.stop()
    asyncio.run(run())


def test_clean_gateway_close_still_warns_in_banner(tmp_path, monkeypatch):
    from group_watch.monitoring.service import Monitor

    class Socket:
        close_code = 1000

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def __aiter__(self):
            yield json.dumps(dict(post_type='meta_event', meta_event_type='lifecycle'))

    async def run():
        cfg = settings()
        cfg.db_path = str(tmp_path/'monitor.db')
        monitor = Monitor(cfg)
        monkeypatch.setattr('group_watch.monitoring.service.websockets.connect', lambda *a, **kw: Socket())
        task = asyncio.create_task(monitor.receive())
        try:
            await asyncio.sleep(0)
            assert monitor.connection.last_event and not monitor.connected
            assert 'SnowLuma' in monitor.error and '3001' in monitor.error
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await monitor.stop()
    asyncio.run(run())
