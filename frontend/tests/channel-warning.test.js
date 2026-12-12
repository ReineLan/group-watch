import test from 'node:test'
import assert from 'node:assert/strict'
import {channelWarning} from '../src/entities/monitor/model/workspace.js'

test('only a failed configured gateway shows its last OneBot event in the banner', () => {
  const down = {qq_port: 3001, connected: false, error: 'SnowLuma 连接断开', last_event: 1000}
  assert.match(channelWarning(down), /本次启动后尚未收到 OneBot 事件/)
  assert.match(channelWarning({...down, last_qq_event: 60}), /SnowLuma 连接断开.*08:01:00/)
  assert.equal(channelWarning({...down, connected: true, error: ''}), '')
  assert.equal(channelWarning({error: '尚未配置'}), '消息通道：尚未配置')
})
