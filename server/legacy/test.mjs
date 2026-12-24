import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter, once } from 'node:events';
import WebSocket from 'ws';
import { storage } from './store.mjs';
import { hub } from './hub.mjs';
import { app } from './app.mjs';
import { budget, dueTime } from './story.mjs';
class Fake extends EventEmitter {
  bufferedAmount = 0;
  received = [];
  send(data) {
    if (Buffer.isBuffer(data)) this.received.push(data);
    else Object.assign(this, JSON.parse(data));
  }
  ping() {
    this.emit('pong');
  }
  terminate() {
    this.emit('close');
  }
  cmd(event, extra = {}) {
    this.emit('message', JSON.stringify({ id: this.id, event, ...extra }), false);
  }
  data(id = this.id) {
    const b = Buffer.alloc(1028);
    b.writeUInt32LE(id);
    this.emit('message', b, true);
  }
  get mode() {
    return this.id & 255;
  }
}
const flush = () => new Promise((resolve) => setImmediate(resolve));
function setup(t) {
  const db = storage(':memory:');
  t.after(() => db.db.close());
  const cloud = {
    text: '讲睡前故事',
    runs: 0,
    async recognize() {
      return this.text;
    },
    async chat() {
      this.runs++;
      return '测试段落';
    },
    async speak() {
      return Buffer.alloc(64000);
    },
  };
  const h = hub(db, cloud);
  const connect = (key) => {
    const f = new Fake();
    h.attach(key, f, '1.0');
    return f;
  };
  const keys = [1, 2, 3, 4].map((i) => db.register(i % 2 ? 'client1' : 'client2', String(i).repeat(32)));
  return { db, h, cloud, keys, connect, clients: keys.map(connect) };
}
function call(a, b) {
  a.cmd('dial');
  b.cmd('dial');
  a.cmd('ready');
  b.cmd('ready');
  assert.equal(a.mode, 2);
  assert.equal(b.mode, 2);
}
async function say(a) {
  a.cmd('listen');
  for (let i = 0; i < 5; i++) a.data();
  a.cmd('finish');
  await flush();
}
test('four endpoints: exclusive pairs, no target selection, call frames never become AI input', (t) => {
  const {
    db,
    h,
    keys: [a, b, c, d],
    clients: [A, B, C, D],
    cloud,
  } = setup(t);
  A.cmd('dial');
  assert.equal(A.mode, 8);
  assert.throws(() => db.bind(a, a));
  db.bind(a, b);
  assert.throws(() => db.bind(a, c));
  db.bind(c, d);
  A.cmd('dial', { to: d });
  assert.equal(D.mode, 0);
  call(A, B);
  call(C, D);
  A.data();
  B.data();
  C.data();
  assert.deepEqual(
    [A, B, C, D].map((x) => x.received.length),
    [1, 1, 0, 1],
  );
  const stale = A.id;
  A.cmd('listen');
  A.cmd('finish');
  assert.equal(A.mode, 2);
  assert.equal(cloud.runs, 0);
  h.unbind(a);
  assert.equal(B.mode, 0);
  A.data(stale);
  assert.equal(B.received.length, 1);
  assert.equal(C.mode, 2);
  C.cmd('hangup');
  assert.equal(D.mode, 0);
  assert.equal(db.all('SELECT * FROM calls').length, 2);
});
test('call reconnect within grace, then expire', (t) => {
  const {
    db,
    h,
    keys: [a, b],
    clients: [A, B],
    connect,
  } = setup(t);
  db.bind(a, b);
  call(A, B);
  B.terminate();
  assert.equal(A.mode, 7);
  const next = connect(b);
  A.cmd('ready');
  next.cmd('ready');
  assert.equal(A.mode, 2);
  next.terminate();
  let now = Date.now();
  t.mock.method(Date, 'now', () => now);
  for (let i = 0; i < 9; i++) {
    now += 1000;
    h.tick();
  }
  assert.equal(h.status(a), '通话重连');
  now += 1001;
  h.tick();
  assert.equal(h.status(a), '待机');
});
test('scheduled, cancelled, offline, busy and revoked voice notes; no replay', (t) => {
  const {
    db,
    h,
    keys: [a, b, c],
    clients: [A, B],
    connect,
  } = setup(t);
  const data = Buffer.alloc(6400),
    now = Date.now();
  assert.throws(() => db.message(a, data));
  db.bind(a, b);
  const pair = db.peer(a).pair;
  const id = db.message(a, data, now, pair);
  assert.throws(() => db.cancel(b, id));
  db.cancel(a, id);
  B.terminate();
  db.message(a, data, now + 2000, pair);
  h.tick(now + 2500);
  const next = connect(b);
  h.tick(now + 1000);
  assert.equal(next.mode, 0);
  next.cmd('listen');
  h.tick(now + 2500);
  assert.equal(next.mode, 1);
  next.cmd('finish');
  h.tick(now + 3000);
  assert.equal(next.mode, 4);
  next.cmd('ack');
  next.cmd('ack');
  h.tick(now + 3500);
  assert.equal(next.received.length, 2);
  A.cmd('record');
  for (let i = 0; i < 6; i++) A.data();
  A.cmd('finish');
  h.unbind(b);
  db.bind(a, c);
  assert.throws(() => db.message(a, data, now, pair));
  assert.deepEqual(
    db.all('SELECT state FROM messages').map((m) => m.state),
    ['cancelled', 'played', 'revoked'],
  );
});
test('story progress counts confirmed playback only; call resumes, feedback isolated, budget persists', async (t) => {
  const {
    db,
    keys: [a, b],
    clients: [A, B],
    cloud,
  } = setup(t);
  db.bind(a, b);
  await say(A);
  assert.equal(A.mode, 4);
  for (let i = 0; i < 10; i++) A.cmd('ack');
  call(B, A);
  B.cmd('hangup');
  await flush();
  assert.equal(A.mode, 4);
  assert.equal(cloud.runs, 1);
  assert.equal(db.one('SELECT elapsed FROM stories').elapsed, 1000);
  cloud.text = '喜欢海边，别讲太多原理，换个故事';
  await say(A);
  assert.match(db.device(a).memory, /海边/);
  assert.equal(db.device(b).memory, '');
  assert.equal(db.one('SELECT budget FROM stories').budget, 900000);
  cloud.text = '停止';
  await say(A);
  assert.equal(A.mode, 0);
  cloud.text = '继续讲';
  await say(A);
  assert.equal(cloud.runs, 2);
});
test('Chinese timers and China wall clock', () => {
  assert.equal(budget('讲三十五分钟'), 1800000);
  assert.equal(budget('十分钟'), 600000);
  assert.equal(budget('睡前'), 900000);
  assert.equal(
    dueTime('明天晚上八点半留言', Date.parse('2026-12-24T08:00Z')),
    Date.parse('2026-12-25T12:30Z'),
  );
});
test('real HTTP and websocket authentication; device token cannot modify admin settings', async (t) => {
  const env = { ADMIN_TOKEN: 'a'.repeat(32), CLIENT1_TOKEN: 'b'.repeat(32) };
  const x = app(':memory:', env);
  t.after(() => x.close());
  for (const s of [x.gateway, x.ui]) {
    s.listen(0, '127.0.0.1');
    await once(s, 'listening');
  }
  const base = 'http://127.0.0.1:' + x.ui.address().port;
  assert.equal(
    (await fetch(base + '/state', { headers: { authorization: 'Bearer ' + env.CLIENT1_TOKEN } })).status,
    401,
  );
  const w = new WebSocket('ws://127.0.0.1:' + x.gateway.address().port + '/device', {
    headers: { Authorization: 'Bearer ' + env.CLIENT1_TOKEN, 'X-Role': 'client1', 'X-Version': '1' },
  });
  await once(w, 'message');
  const data = await (
    await fetch(base + '/state', { headers: { authorization: 'Bearer ' + env.ADMIN_TOKEN } })
  ).json();
  assert.equal(data.devices[0].status, '待机');
  assert.ok(!JSON.stringify(data).includes('credential'));
  w.close();
  await once(w, 'close');
});
test('incoming call invalidates pending recognition and stale audio', async (t) => {
  const {
    db,
    keys: [a, b],
    clients: [A, B],
    cloud,
  } = setup(t);
  db.bind(a, b);
  let resolve;
  cloud.recognize = () => new Promise((r) => (resolve = r));
  await say(A);
  assert.equal(A.mode, 5);
  call(B, A);
  resolve('睡前故事');
  await flush();
  assert.equal(A.mode, 2);
  assert.equal(cloud.runs, 0);
  assert.equal(db.one('SELECT count(*) n FROM stories').n, 0);
});
test('partial segment progress and automatic stop at playback budget', async (t) => {
  const {
    db,
    clients: [A],
    cloud,
  } = setup(t);
  cloud.text = '讲一分钟故事';
  await say(A);
  for (let i = 0; i < 3; i++) A.cmd('ack');
  A.cmd('listen');
  assert.equal(db.one('SELECT elapsed FROM stories').elapsed, 300);
  db.run('UPDATE stories SET budget=600');
  cloud.text = '继续讲';
  await say(A);
  for (let i = 0; i < 3; i++) A.cmd('ack');
  await flush();
  assert.equal(A.mode, 0);
  assert.equal(db.one('SELECT elapsed FROM stories').elapsed, 600);
});
test('OTA only accepts correct role, idle state, HTTPS and pinned digest', (t) => {
  const {
    h,
    keys: [a],
    clients: [A],
  } = setup(t);
  const url = 'https://test.invalid/image',
    sha = 'f'.repeat(64);
  assert.throws(() => h.ota(a, url, sha, 'client2'));
  assert.throws(() => h.ota(a, 'http://test.invalid', sha, 'client1'));
  assert.throws(() => h.ota(a, url, '123', 'client1'));
  A.cmd('listen');
  assert.throws(() => h.ota(a, url, sha, 'client1'));
  A.cmd('finish');
  h.ota(a, url, sha, 'client1');
  assert.equal(A.mode, 9);
  A.cmd('failed');
  assert.equal(A.mode, 8);
});
test('admin configuration is per device, including model, wake word and voice', async (t) => {
  const env = {
    ADMIN_TOKEN: 'x'.repeat(32),
    CLIENT1_TOKEN: 'y'.repeat(32),
    CLIENT2_TOKEN: 'z'.repeat(32),
  };
  const x = app(':memory:', env);
  t.after(() => x.close());
  x.ui.listen(0, '127.0.0.1');
  await once(x.ui, 'listening');
  const base = 'http://127.0.0.1:' + x.ui.address().port;
  const headers = { authorization: 'Bearer ' + env.ADMIN_TOKEN };
  const get = async () => (await (await fetch(base + '/state', { headers })).json()).devices;
  const [a, b] = await get();
  const change = { ...a, voice: 'personal-test', model: 'test-model', wake: 2, memory: '海边' };
  const r = await fetch(base + '/config', { method: 'POST', headers, body: JSON.stringify(change) });
  assert.equal(r.status, 200);
  const [now, other] = await get();
  assert.deepEqual(other, b);
  assert.deepEqual(now, change);
});
test('persistent message survives gateway restart; uncertain delivery not replayed', async (t) => {
  const { mkdtempSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const file = mkdtempSync(tmpdir() + '/esp-audio-test-') + '/state.db';
  let db = storage(file);
  const a = db.register('client1', 'p'.repeat(32)),
    b = db.register('client2', 'q'.repeat(32));
  db.run("UPDATE devices SET version='v1'");
  db.bind(a, b);
  for (let i = 0; i < 2; i++) db.message(a, Buffer.alloc(320), Date.now(), db.peer(a).pair);
  db.run("UPDATE messages SET state='playing' WHERE id=2");
  db.db.close();
  db = storage(file);
  t.after(() => db.db.close());
  assert.equal(db.peer(a).to, b);
  assert.deepEqual(
    db.all('SELECT state FROM messages ORDER BY id').map((x) => x.state),
    ['pending', 'unknown'],
  );
});
