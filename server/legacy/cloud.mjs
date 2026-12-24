import WebSocket from 'ws';
import { randomUUID } from 'node:crypto';
const env = process.env;
const key = () => {
  if (!env.DASHSCOPE_API_KEY) throw Error('AI 未配置');
  return `Bearer ${env.DASHSCOPE_API_KEY}`;
};
function wav(pcm) {
  const h = Buffer.alloc(44);
  h.write('RIFF');
  h.writeUInt32LE(36 + pcm.length, 4);
  h.write('WAVEfmt ', 8);
  h.writeUInt32LE(16, 16);
  h.writeUInt16LE(1, 20);
  h.writeUInt16LE(1, 22);
  h.writeUInt32LE(16000, 24);
  h.writeUInt32LE(32000, 28);
  h.writeUInt16LE(2, 32);
  h.writeUInt16LE(16, 34);
  h.write('data', 36);
  h.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([h, pcm]);
}
async function completion(model, messages, signal, extra = {}) {
  const r = await fetch('https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions', {
    method: 'POST',
    headers: { authorization: key(), 'content-type': 'application/json' },
    body: JSON.stringify({ model, messages, ...extra }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(45000)]),
  });
  if (!r.ok) throw Error(`模型请求失败 ${r.status}`);
  const text = (await r.json()).choices[0].message.content.trim();
  if (!text) throw Error('无内容');
  return text;
}
export function recognize(audio, signal) {
  return completion(
    'qwen3-asr-flash',
    [
      {
        role: 'user',
        content: [
          {
            type: 'input_audio',
            input_audio: { data: 'data:audio/wav;base64,' + wav(audio).toString('base64') },
          },
        ],
      },
    ],
    signal,
  );
}
export function chat(d, input, history, story, signal) {
  const task = story
    ? `直接续写睡前陪伴，首次自主选题，生活、自然、旅行、浅显科普或虚构故事均可。明确指令与近期反馈优先。舒缓易懂，不提问、不设选择、不重复开头。只讲一小段约100字，${story.remaining < 40000 ? '本段收尾' : '后面还会续讲'}。此前正文：${story.context}`
    : '自然简短回答，适合朗读，不超过150字。';
  return completion(
    d.model,
    [
      {
        role: 'system',
        content: `${d.persona}。${task} 只输出朗读文字。没有设备配置权限。个人记忆：${d.memory}`,
      },
      ...history,
      { role: 'user', content: input || '继续讲。' },
    ],
    signal,
    { enable_thinking: false, max_tokens: 500 },
  );
}
export function speak(d, text, signal) {
  if (!d.voice) throw Error('未配置复刻音色');
  signal.throwIfAborted();
  const task_id = randomUUID().replaceAll('-', '');
  const socket = new WebSocket('wss://dashscope.aliyuncs.com/api-ws/v1/inference/', {
    headers: { Authorization: key() },
  });
  return new Promise((resolve, reject) => {
    const chunks = [];
    let length = 0;
    function finish(error) {
      clearTimeout(timer);
      signal.removeEventListener('abort', cancel);
      socket.terminate();
      if (error || !length) reject(error || Error('合成为空'));
      else resolve(Buffer.concat(chunks));
    }
    const cancel = () => finish(Error('合成中止'));
    const timer = setTimeout(cancel, 60000);
    signal.addEventListener('abort', cancel);
    function send(action, payload) {
      socket.send(JSON.stringify({ header: { action, task_id, streaming: 'duplex' }, payload }));
    }
    socket.on('open', () =>
      send('run-task', {
        task_group: 'audio',
        task: 'tts',
        function: 'SpeechSynthesizer',
        model: env.TTS_MODEL || 'cosyvoice-v2',
        parameters: {
          text_type: 'PlainText',
          voice: d.voice,
          format: 'pcm',
          sample_rate: 16000,
          rate: d.rate,
        },
        input: {},
      }),
    );
    socket.on('message', (buf, binary) => {
      if (binary) {
        length += buf.length;
        if (length > 6400000) return cancel();
        chunks.push(buf);
        return;
      }
      try {
        const { event } = JSON.parse(buf).header;
        if (event === 'task-started') {
          send('continue-task', { input: { text } });
          send('finish-task', { input: {} });
        }
        if (event === 'task-finished') finish();
        if (event === 'task-failed') finish(Error('合成失败，请检查音色与模型'));
      } catch {
        cancel();
      }
    });
    socket.on('error', cancel);
    socket.once('close', () => reject(Error('合成连接关闭')));
  });
}
