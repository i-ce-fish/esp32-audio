const r = await fetch('http://127.0.0.1:8791/state', {
  headers: { authorization: 'Bearer ' + process.env.ADMIN_TOKEN },
});
if (!r.ok) throw Error(String(r.status));
const { devices, ai, logs } = await r.json();
console.table(
  devices.map(({ name, status, role, version, pair, voice }) => ({
    name,
    status,
    role,
    version,
    paired: !!pair,
    voice: !!voice,
    ai,
  })),
);
console.table(logs.slice(0, 6).map(({ at, event }) => ({ time: new Date(at).toLocaleString(), event })));
