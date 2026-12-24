import { DatabaseSync } from 'node:sqlite';
import { createHash, randomUUID } from 'node:crypto';
export const hash = (s) => createHash('sha256').update(s).digest('hex');
export function storage(path) {
  const db = new DatabaseSync(path);
  db.exec(`PRAGMA journal_mode=WAL;
 CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, credential TEXT UNIQUE, role TEXT,name TEXT,version TEXT,persona TEXT,model TEXT,voice TEXT,memory TEXT,volume INTEGER,wake INTEGER,rate REAL);
 CREATE TABLE IF NOT EXISTS pairs(id INTEGER PRIMARY KEY,a TEXT,b TEXT,created INTEGER,ended INTEGER);
 CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY,pair INTEGER,caller TEXT,callee TEXT,started INTEGER,ended INTEGER);
 CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,pair INTEGER,sender TEXT,recipient TEXT,due INTEGER,state TEXT,audio BLOB);
 CREATE TABLE IF NOT EXISTS stories(id INTEGER PRIMARY KEY,device TEXT,created INTEGER,topic TEXT,elapsed INTEGER,budget INTEGER);
 CREATE TABLE IF NOT EXISTS parts(id INTEGER PRIMARY KEY,story INTEGER,text TEXT,offset INTEGER,audio BLOB);
 CREATE TABLE IF NOT EXISTS turns(id INTEGER PRIMARY KEY,device TEXT,question TEXT,answer TEXT);
 CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY,device TEXT,at INTEGER,event TEXT);
 UPDATE messages SET state='unknown',audio=NULL WHERE state='playing';`);
  const run = (q, ...p) => db.prepare(q).run(...p),
    one = (q, ...p) => db.prepare(q).get(...p),
    all = (q, ...p) => db.prepare(q).all(...p);
  run('UPDATE calls SET ended=? WHERE ended IS NULL', Date.now());
  function register(role, token) {
    if (!['client1', 'client2'].includes(role) || !token || token.length < 24)
      throw Error('设备凭据至少24位');
    const id = randomUUID(),
      companion = role === 'client1';
    run(
      'INSERT OR IGNORE INTO devices VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
      id,
      hash(token),
      role,
      role + '-' + id.slice(0, 4),
      '',
      companion ? '你是温柔放松的陪伴助手' : '你是简洁可靠的个人助手',
      process.env.MODEL || 'qwen-plus',
      companion ? process.env.CLONE_VOICE || '' : process.env.DEFAULT_VOICE || 'longxiaochun_v2',
      '',
      45,
      1,
      1,
    );
    const row = one('SELECT id,role FROM devices WHERE credential=?', hash(token));
    if (row.role !== role) throw Error('重复凭据');
    return row.id;
  }
  const device = (id) =>
    one(
      'SELECT id,role,name,version,persona,model,voice,memory,volume,wake,rate FROM devices WHERE id=?',
      id,
    );
  const pair = (id) => one('SELECT * FROM pairs WHERE ended IS NULL AND (a=? OR b=?)', id, id);
  function peer(id) {
    const p = pair(id);
    if (!p) throw Error('请先绑定');
    return { pair: p.id, to: p.a === id ? p.b : p.a };
  }
  function bind(a, b) {
    if (!a || !b || a === b || !device(a)?.version || !device(b)?.version || pair(a) || pair(b))
      throw Error('请选择两台已注册且未绑定的设备');
    run('INSERT INTO pairs(a,b,created) VALUES(?,?,?)', a, b, Date.now());
  }
  function unbind(id) {
    const p = peer(id);
    db.exec('BEGIN');
    try {
      run('UPDATE pairs SET ended=? WHERE id=?', Date.now(), p.pair);
      run(
        "UPDATE messages SET state='revoked',audio=NULL WHERE pair=? AND state IN ('pending','playing')",
        p.pair,
      );
      db.exec('COMMIT');
    } catch (e) {
      db.exec('ROLLBACK');
      throw e;
    }
    return p.to;
  }
  function message(sender, audio, due = Date.now(), expected) {
    const p = peer(sender);
    if (
      expected !== p.pair ||
      !Buffer.isBuffer(audio) ||
      audio.length < 320 ||
      audio.length % 2 ||
      audio.length > 1920000 ||
      !Number.isSafeInteger(due) ||
      due < 0 ||
      due > 8640000000000000
    )
      throw Error('留言参数或绑定已变更');
    return run(
      "INSERT INTO messages(pair,sender,recipient,due,state,audio) VALUES(?,?,?,?,'pending',?)",
      p.pair,
      sender,
      p.to,
      due,
      audio,
    ).lastInsertRowid;
  }
  function cancel(sender, id) {
    if (
      !run(
        "UPDATE messages SET state='cancelled',audio=NULL WHERE id=? AND sender=? AND state='pending'",
        id,
        sender,
      ).changes
    )
      throw Error('无法取消');
  }
  function log(id, event) {
    run('INSERT INTO logs(device,at,event) VALUES(?,?,?)', id, Date.now(), event);
    run('DELETE FROM logs WHERE id <= (SELECT max(id)-2000 FROM logs)');
  }
  return { db, one, run, all, register, device, pair, peer, bind, unbind, message, cancel, log };
}
