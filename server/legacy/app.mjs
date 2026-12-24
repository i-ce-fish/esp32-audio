import http from 'node:http';
import { readFileSync, mkdirSync } from 'node:fs';
import { timingSafeEqual, randomBytes } from 'node:crypto';
import { WebSocketServer } from 'ws';
import { storage, hash } from './store.mjs';
import { hub } from './hub.mjs';

export function app(path, env, cloud) {
  const admin = env.ADMIN_TOKEN;
  if (!admin || admin.length < 24) throw Error('ADMIN_TOKEN 需要至少24位');
  const store = storage(path),
    h = hub(store, cloud);
  const { one, all, run, device, register } = store;
  for (const role of ['client1', 'client2']) {
    const token = env[role.toUpperCase() + '_TOKEN'];
    if (token) register(role, token);
  }
  if (env.CLONE_VOICE)
    run("UPDATE devices SET voice=? WHERE role='client1' AND voice=''", env.CLONE_VOICE);
  const ws = new WebSocketServer({ noServer: true, maxPayload: 8192, perMessageDeflate: false });
  const gateway = http.createServer((req, res) => res.writeHead(404).end());
  gateway.on('upgrade', (req, socket, head) => {
    const token = req.headers.authorization?.match(/^Bearer (\S+)$/)?.[1];
    const d = token && one('SELECT id,role FROM devices WHERE credential=?', hash(token));
    const version = req.headers['x-version'];
    if (
      req.url !== '/device' ||
      !d ||
      req.headers['x-role'] !== d.role ||
      !version ||
      version.length > 32 ||
      req.headers.origin
    )
      return socket.destroy();
    ws.handleUpgrade(req, socket, head, (conn) => h.attach(d.id, conn, version));
  });
  const timer = setInterval(h.tick, 250);
  const ui = http.createServer(async (req, res) => {
    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('X-Frame-Options', 'DENY');
    res.setHeader('X-Content-Type-Options', 'nosniff');
    const respond = (status, data) =>
      res.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(data));
    if (req.url === '/')
      return res
        .writeHead(200, { 'Content-Type': 'text/html;charset=utf-8' })
        .end(readFileSync(new URL('index.html', import.meta.url)));
    if (
      !timingSafeEqual(
        Buffer.from(hash(req.headers.authorization || '')),
        Buffer.from(hash('Bearer ' + admin)),
      )
    )
      return respond(401, { error: '管理员密钥错误' });
    try {
      if (req.url === '/state' && req.method === 'GET')
        return respond(200, {
          ai: !!env.DASHSCOPE_API_KEY,
          devices: all('SELECT id FROM devices').map(({ id }) => ({
            ...device(id),
            status: h.status(id),
            pair: store.pair(id),
          })),
          calls: all('SELECT * FROM calls ORDER BY id DESC LIMIT 100'),
          messages: all('SELECT id,sender,recipient,due,state FROM messages ORDER BY id DESC LIMIT 100'),
          stories: all(
            'SELECT *, (SELECT group_concat(text, char(10)) FROM parts WHERE story=stories.id) AS body FROM stories ORDER BY id DESC LIMIT 30',
          ),
          logs: all('SELECT * FROM logs ORDER BY id DESC LIMIT 100'),
        });
      if (req.method !== 'POST') return respond(404, {});
      const chunks = [];
      let size = 0;
      for await (const chunk of req) {
        size += chunk.length;
        if (size > 2600000) throw Error('留言最长60秒');
        chunks.push(chunk);
      }
      const p = JSON.parse(Buffer.concat(chunks));
      switch (req.url) {
        case '/register': {
          const token = randomBytes(24).toString('hex');
          return respond(201, { token, id: register(p.role, token) });
        }
        case '/bind':
          store.bind(p.a, p.b);
          break;
        case '/unbind':
          h.unbind(p.id);
          break;
        case '/config': {
          const { name, persona, model, voice, volume, wake, rate, memory, id } = p;
          if (
            !device(id) ||
            ![name, persona, model, voice, memory].every(
              (x) => typeof x === 'string' && x.length <= 3000,
            ) ||
            !name.trim() ||
            !model.trim() ||
            !Number.isInteger(volume) ||
            volume < 0 ||
            volume > 90 ||
            ![true, false, 0, 1, 2].includes(wake) ||
            typeof rate !== 'number' ||
            rate < 0.5 ||
            rate > 2
          )
            throw Error('配置无效');
          run(
            'UPDATE devices SET name=?,persona=?,model=?,voice=?,volume=?,wake=?,rate=?,memory=? WHERE id=?',
            name,
            persona,
            model,
            voice,
            volume,
            +wake,
            rate,
            memory,
            id,
          );
          h.config(id);
          store.log(id, '更新配置');
          break;
        }
        case '/message':
          store.message(p.id, Buffer.from(p.audio, 'base64'), p.due, p.pair);
          break;
        case '/cancel':
          store.cancel(p.sender, p.id);
          break;
        case '/ota':
          h.ota(p.id, p.url, p.sha, p.role);
          break;
        default:
          return respond(404, {});
      }
      respond(200, { ok: true });
    } catch (e) {
      respond(400, { error: e.code || e instanceof SyntaxError ? '请求无效' : e.message });
    }
  });
  return {
    gateway,
    ui,
    store,
    h,
    close() {
      clearInterval(timer);
      for (const c of ws.clients) c.terminate();
      ws.close(() => store.db.close());
      gateway.close();
      ui.close();
    },
  };
}
if (import.meta.main) {
  process.umask(0o077);
  mkdirSync('data', { recursive: true });
  const a = app('data/audio.db', process.env);
  a.ui.listen(8791, '127.0.0.1', () => console.log('Admin http://127.0.0.1:8791'));
  a.gateway.listen(8790, process.env.BIND || '127.0.0.1', () => console.log('Device gateway 8790'));
}
