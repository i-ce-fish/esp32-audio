function number(s) {
  if (/^\d+$/.test(s)) return +s;
  const digit = (c) => (c === '两' ? 2 : '零一二三四五六七八九'.indexOf(c));
  if (!s.includes('十')) return digit(s);
  const [a, b] = s.split('十');
  return (a ? digit(a) : 1) * 10 + (b ? digit(b) : 0);
}
export function budget(text) {
  const m = text.match(/([零一二两三四五六七八九十\d]+)\s*分钟/);
  return 60000 * (m ? Math.min(30, Math.max(1, number(m[1]))) : /半小时|小时/.test(text) ? 30 : 15);
}
export function dueTime(text, now = Date.now()) {
  const relative = text.match(/([一二两三四五六七八九十\d]+)(分钟|小时)后/);
  if (relative) return now + number(relative[1]) * (relative[2] === '分钟' ? 60000 : 3600000);
  const m = text.match(/([零一二两三四五六七八九十\d]+)[点:：]([零一二两三四五六七八九十\d]+|半)?/);
  if (!m) {
    if (/定时|明天|今晚|稍后/.test(text)) throw Error('请指定时间');
    return now;
  }
  let h = number(m[1]),
    min = m[2] === '半' ? 30 : number(m[2] || '0');
  if (/下午|晚上|今晚/.test(text) && h < 12) h += 12;
  if (h > 23 || min > 59) throw Error('时间无效');
  const t = new Date(now + 8 * 3600000);
  t.setUTCHours(h, min, 0, 0);
  const due = t.getTime() - 8 * 3600000;
  return due + (/明天/.test(text) || due <= now ? 86400000 : 0);
}
export function storyteller(store, cloud) {
  const { run, one, all, device } = store;
  function start(s, text) {
    if (device(s.key).role !== 'client1') throw Error('仅陪伴设备支持');
    const resume = /续讲|继续|接着|上次/.test(text);
    if (!s.story) {
      const latest =
        resume && one('SELECT * FROM stories WHERE device=? ORDER BY id DESC LIMIT 1', s.key);
      const limit = budget(text);
      if (latest) {
        s.story = latest.id;
        run('UPDATE stories SET budget=? WHERE id=?', latest.elapsed + limit, s.story);
      } else
        s.story = run(
          'INSERT INTO stories(device,created,topic,elapsed,budget) VALUES(?,?,?,0,?)',
          s.key,
          Date.now(),
          text,
          limit,
        ).lastInsertRowid;
    }
    if (!resume) {
      run('UPDATE parts SET audio=NULL WHERE story=?', s.story);
      run('UPDATE stories SET topic=? WHERE id=?', text, s.story);
    }
    if (/慢一点|慢点|慢些/.test(text))
      run('UPDATE devices SET rate=max(0.6,rate-0.1) WHERE id=?', s.key);
    if (/快一点|快点|快些/.test(text))
      run('UPDATE devices SET rate=min(1.5,rate+0.1) WHERE id=?', s.key);
  }
  async function next(s, signal) {
    const story = one('SELECT * FROM stories WHERE id=? AND device=?', s.story, s.key);
    const left = story.budget - story.elapsed;
    if (left <= 0) return null;
    let part = one(
      'SELECT * FROM parts WHERE story=? AND audio IS NOT NULL ORDER BY id DESC LIMIT 1',
      s.story,
    );
    if (!part) {
      const history = all('SELECT text FROM parts WHERE story=? ORDER BY id DESC LIMIT 5', s.story)
        .reverse()
        .map((x) => x.text)
        .join('');
      const recent = all(
        'SELECT topic FROM stories WHERE device=? AND id<>? ORDER BY id DESC LIMIT 5',
        s.key,
        s.story,
      ).map((x) => x.topic);
      const d = device(s.key);
      const text = await cloud.chat(
        d,
        story.topic + '。近期主题供避免重复：' + recent,
        [],
        { remaining: left, context: history },
        signal,
      );
      signal.throwIfAborted();
      const audio = await cloud.speak(d, text, signal);
      signal.throwIfAborted();
      const id = run(
        'INSERT INTO parts(story,text,offset,audio) VALUES(?,?,0,?)',
        s.story,
        text,
        audio,
      ).lastInsertRowid;
      part = { id, audio, offset: 0 };
    }
    const data = Buffer.from(part.audio).subarray(part.offset, part.offset + left * 32);
    return {
      data,
      progress(bytes) {
        const pos = part.offset + bytes;
        run(
          'UPDATE parts SET offset=?,audio=CASE WHEN ?>=length(audio) THEN NULL ELSE audio END WHERE id=?',
          pos,
          pos,
          part.id,
        );
        run('UPDATE stories SET elapsed=? WHERE id=?', story.elapsed + bytes / 32, story.id);
      },
    };
  }
  return { start, next };
}
