import { randomInt } from 'node:crypto';
import { storyteller, dueTime } from './story.mjs';
import * as services from './cloud.mjs';
const [IDLE, LISTEN, CALL, RECORD, PLAY, THINK, RING, HOLD, NOTICE, UPDATE] = Array.from(
  { length: 10 },
  (_, i) => i,
);
const labels = ['待机', '聆听', '通话', '录留言', '播放', '思考', '来电', '通话重连', '提示', '升级'];
export function hub(store, cloud = services) {
  const { one, all, run, device, log, peer } = store;
  const users = new Map(),
    story = storyteller(store, cloud);
  let sequence = randomInt(1, 0xffffff);
  function state(s, mode, extra = {}) {
    s.controller?.abort();
    s.controller = new AbortController();
    if (s.play?.confirmed) s.play.progress?.(s.play.confirmed);
    if (s.play?.message)
      run(
        "UPDATE messages SET state='interrupted',audio=NULL WHERE id=? AND state='playing'",
        s.play.message,
      );
    s.play = null;
    s.chunks = [];
    s.bytes = 0;
    s.mode = mode;
    s.time = Date.now();
    sequence = (sequence % 0xffffff) + 1;
    s.id = sequence * 256 + mode;
    s.ws?.send(JSON.stringify({ id: s.id, ...extra }));
    return s.controller.signal;
  }
  function notice(s, reason) {
    if (s.call) return;
    log(s.key, reason);
    const signal = state(s, NOTICE, { reason });
    if (
      !['请先绑定', '对方离线，可长按录留言', '请指定时间', '留言已取消', '没有待发留言'].includes(
        reason,
      )
    )
      return;
    const d = device(s.key);
    if (d.voice)
      cloud
        .speak(d, reason, signal)
        .then((data) => {
          if (!signal.aborted) play(s, { data }, () => state(s, IDLE));
        })
        .catch(() => {});
  }
  function config(key) {
    const d = device(key);
    users.get(key)?.ws?.send(JSON.stringify({ volume: d.volume, wake: !!d.wake, word: d.wake }));
  }
  function end(c) {
    if (c.closed) return;
    c.closed = true;
    run('UPDATE calls SET ended=? WHERE id=?', Date.now(), c.id);
    for (const s of c.members) {
      s.call = null;
      if (s.ws && s.story) narrate(s);
      else {
        s.story = null;
        state(s, IDLE);
      }
    }
  }
  function ring(c) {
    c.deadline = Date.now() + 10000;
    for (const s of c.members) {
      s.ready = false;
      state(s, RING, { reason: '通话即将接通' });
    }
  }
  function dial(s) {
    const p = peer(s.key),
      other = users.get(p.to);
    if (!other?.ws) return notice(s, '对方离线，可长按录留言');
    if (other.call || other.mode === UPDATE) return notice(s, '暂不可用');
    const id = run(
      'INSERT INTO calls(pair,caller,callee,started) VALUES(?,?,?,?)',
      p.pair,
      s.key,
      p.to,
      Date.now(),
    ).lastInsertRowid;
    const c = { id, pair: p.pair, members: [s, other] };
    s.call = other.call = c;
    ring(c);
  }
  function unbind(key) {
    const to = store.unbind(key),
      c = users.get(key)?.call;
    if (c) end(c);
    for (const k of [key, to]) {
      const s = users.get(k);
      if (s && (s.play?.message || s.mode === RECORD)) state(s, IDLE);
    }
  }
  function media(s, data) {
    const b = Buffer.allocUnsafe(data.length + 4);
    b.writeUInt32LE(s.id);
    data.copy(b, 4);
    s.ws.send(b);
  }
  function pump(s) {
    const p = s.play;
    while (p.queue.length < 4 && p.sent < p.data.length) {
      const frame = p.data.subarray(p.sent, p.sent + 3200);
      p.sent += frame.length;
      p.queue.push(p.sent);
      media(s, frame);
    }
  }
  function play(s, track, done) {
    state(s, PLAY);
    s.play = { ...track, queue: [], sent: 0, done };
    pump(s);
  }
  async function narrate(s) {
    const signal = state(s, THINK);
    try {
      const track = await story.next(s, signal);
      signal.throwIfAborted();
      if (!track) {
        s.story = null;
        state(s, IDLE);
        return;
      }
      play(s, track, () => narrate(s));
    } catch (e) {
      if (!signal.aborted) notice(s, e.message);
    }
  }
  function record(s, due) {
    s.recordPair = peer(s.key).pair;
    s.due = due;
    state(s, RECORD);
  }
  async function finish(s) {
    const audio = Buffer.concat(s.chunks);
    if (audio.length < 3200) {
      s.story = null;
      return state(s, IDLE);
    }
    if (s.mode === RECORD) {
      store.message(s.key, audio, s.due, s.recordPair);
      state(s, IDLE);
      return;
    }
    const signal = state(s, THINK);
    try {
      const text = await cloud.recognize(audio, signal);
      signal.throwIfAborted();
      if (/^(请|帮我|我要|我想)?(打电话|拨打电话|呼叫)[。！!，\s]*$/.test(text)) return dial(s);
      if (/^(停止|停下|不讲了|晚安|再见|结束|别讲了)/.test(text)) {
        s.story = null;
        return state(s, IDLE);
      }
      if (/取消.*留言/.test(text)) {
        const pending = one(
          "SELECT id FROM messages WHERE sender=? AND state='pending' ORDER BY id DESC LIMIT 1",
          s.key,
        );
        if (!pending) return notice(s, '没有待发留言');
        store.cancel(s.key, pending.id);
        return notice(s, '留言已取消');
      }
      if (/(录|发|留|定时).*留言|^留言/.test(text)) return record(s, dueTime(text));
      if (/喜欢|不想|不要|别讲|记住|偏好|慢一点|快一点|换个|续讲/.test(text)) {
        run('UPDATE devices SET memory=substr(memory||char(10)||?, -3000) WHERE id=?', text, s.key);
      }
      const d = device(s.key);
      if (d.role === 'client1' && (s.story || /睡前|故事|哄我睡|续讲|接着讲|继续讲|陪我睡/.test(text))) {
        story.start(s, text);
        return narrate(s);
      }
      const history = all(
        'SELECT question,answer FROM turns WHERE device=? ORDER BY id DESC LIMIT 10',
        s.key,
      )
        .reverse()
        .flatMap((r) => [
          { role: 'user', content: r.question },
          { role: 'assistant', content: r.answer },
        ]);
      const answer = await cloud.chat(d, text, history, null, signal);
      signal.throwIfAborted();
      const data = await cloud.speak(d, answer, signal);
      signal.throwIfAborted();
      run('INSERT INTO turns(device,question,answer) VALUES(?,?,?)', s.key, text, answer);
      play(s, { data }, () => state(s, LISTEN));
    } catch (e) {
      if (!signal.aborted) notice(s, e.message);
    }
  }
  function input(s, buf, binary) {
    if (binary) {
      if (buf.length < 6 || buf.length > 3204 || buf.length % 2 || buf.readUInt32LE() !== s.id) return;
      if (s.mode === CALL) {
        const target = s.call.members.find((x) => x !== s);
        if (target.mode === CALL && target.ws?.bufferedAmount < 16000) media(target, buf.subarray(4));
      } else if (s.mode === LISTEN || s.mode === RECORD) {
        const limit = s.mode === RECORD ? 1920000 : 960000;
        s.bytes += buf.length - 4;
        if (s.bytes <= limit) s.chunks.push(buf.subarray(4));
        if (s.bytes >= limit) finish(s).catch((e) => notice(s, e.message));
      }
      return;
    }
    const { event, id, to } = JSON.parse(buf);
    if (id !== s.id || to !== undefined) return;
    if (s.call) {
      const c = s.call;
      if (event === 'hangup') return end(c);
      if (event === 'ready' && s.mode === RING) {
        s.ready = true;
        if (c.members.every((x) => x.ws && x.ready)) {
          if (peer(s.key).pair !== c.pair) return end(c);
          c.deadline = 0;
          for (const x of c.members) state(x, CALL);
        }
      }
      return;
    }
    if (s.mode === UPDATE) {
      if (event === 'failed') notice(s, '升级失败');
      return;
    }
    if (event === 'dial') dial(s);
    if (event === 'listen') state(s, LISTEN);
    if (event === 'record') record(s, Date.now());
    if (event === 'finish' && [RECORD, LISTEN].includes(s.mode))
      finish(s).catch((e) => notice(s, e.message));
    if (event === 'ack' && s.play) {
      s.time = Date.now();
      const p = s.play,
        pos = p.queue.shift();
      p.confirmed = pos;
      if (pos % 32000 === 0 || pos === p.data.length) p.progress?.(pos);
      if (pos === p.data.length) {
        if (p.message) run("UPDATE messages SET state='played',audio=NULL WHERE id=?", p.message);
        s.play = null;
        p.done();
      } else pump(s);
    }
  }
  function attach(key, ws, version) {
    const s = users.get(key) || { key };
    users.set(key, s);
    if (s.ws) {
      ws.close(1008);
      return;
    }
    s.ws = ws;
    s.pong = Date.now();
    run('UPDATE devices SET version=? WHERE id=?', version, key);
    log(key, '上线 ' + version);
    config(key);
    if (s.call) {
      if (s.call.deadline <= Date.now()) end(s.call);
      else if (s.call.members.every((x) => x.ws)) ring(s.call);
      else state(s, HOLD);
    } else state(s, IDLE);
    ws.on('pong', () => (s.pong = Date.now()));
    ws.on('error', () => ws.terminate());
    ws.on('message', (b, binary) => {
      try {
        input(s, b, binary);
      } catch (e) {
        if (!s.call) notice(s, e instanceof SyntaxError ? '协议错误' : e.message);
      }
    });
    ws.on('close', () => {
      s.ws = null;
      log(key, '离线');
      if (s.call) {
        if (!s.call.members.some((x) => x.mode === HOLD)) s.call.deadline = Date.now() + 10000;
        for (const x of s.call.members) state(x, HOLD);
      } else {
        state(s, IDLE);
        s.story = null;
      }
    });
  }
  function tick(now = Date.now()) {
    for (const s of users.values()) {
      if (s.call?.deadline && s.call.deadline <= now) end(s.call);
      if (!s.ws) continue;
      if (now - s.pong > 6500) {
        s.ws.terminate();
        continue;
      }
      if (!s.ping || now - s.ping > 2000) {
        s.ping = now;
        s.ws.ping();
      }
      if (s.call) continue;
      const age = now - s.time;
      if (s.mode === RECORD && age > 60000) {
        finish(s).catch((e) => notice(s, e.message));
        continue;
      }
      if (
        (s.mode === NOTICE && age > 3000) ||
        (s.mode === LISTEN && age > 20000) ||
        (s.mode === PLAY && age > 8000) ||
        (s.mode === THINK && age > 155000)
      ) {
        s.story = null;
        state(s, IDLE);
      }
      if (s.mode !== IDLE || age < 500) continue;
      const msg = one(
        `SELECT m.id,m.audio FROM messages m JOIN pairs p ON p.id=m.pair WHERE p.ended IS NULL AND recipient=? AND due<=? AND state='pending' ORDER BY due,m.id LIMIT 1`,
        s.key,
        now,
      );
      if (msg) {
        run("UPDATE messages SET state='playing' WHERE id=?", msg.id);
        play(s, { message: msg.id, data: Buffer.from(msg.audio) }, () => state(s, IDLE));
      }
    }
  }
  function ota(key, url, sha, role) {
    const s = users.get(key);
    if (
      !s?.ws ||
      s.mode !== IDLE ||
      role !== device(key).role ||
      typeof url !== 'string' ||
      !url.startsWith('https://') ||
      url.length > 500 ||
      !/^[a-f0-9]{64}$/.test(sha)
    )
      throw Error('升级参数无效或设备非空闲');
    log(key, '开始升级 ' + sha);
    state(s, UPDATE, { url, sha });
  }
  return {
    attach,
    tick,
    config,
    unbind,
    ota,
    status: (key) => {
      const s = users.get(key);
      return s?.ws ? labels[s.mode] : '离线';
    },
  };
}
