import type { Env } from "./index";
import { inputKey } from "./input";

// v1 is the original operator-seeded catalog. v2 is populated by the GPU worker.
const ROOT = "shared/v1/";
const NAMES = ["guitar", "vocals", "bass", "drums", "piano"];
type Parts = Record<string, string>;
type Entry = {
  verifier: string; input: string; parts: Parts; higher: Record<string, string>;
  sr: number; frames: number; channels: number;
};
const encoder = new TextEncoder();
const miss = () => Response.json({ hit: false }, { headers: { "cache-control": "no-store" } });
const hex = (x: ArrayBuffer) => Array.from(new Uint8Array(x), v => v.toString(16).padStart(2, "0")).join("");

async function catalog(env: Env) {
  const obj = await env.AUDIO.get(ROOT + "catalog.json");
  return obj ? await obj.json<Record<string, Entry>>() : {};
}

async function partsFor(env: Env, entry: Entry, quality: number) {
  if (quality === 2) return entry.parts;
  const key = entry.higher[quality];
  if (!key) return null;
  const obj = await env.AUDIO.get(ROOT + "ready/" + key + "-o" + quality);
  return obj ? await obj.json<Parts>() : null;
}

// Per-quality manifests are the commit point. Neither a supplied file id nor a
// job record can populate the cache without the audio actually processed.
const AUTO = "shared/v2/";
async function identity(source: string, input: string) {
  const verifier = hex(await crypto.subtle.digest("SHA-256",
    encoder.encode("count-in:audio:v2/" + source + "/" + input)));
  const id = hex(await crypto.subtle.digest("SHA-256", encoder.encode(verifier)));
  return { id, verifier };
}

async function automatic(env: Env, id: string, quality: number) {
  for (const q of quality ? [quality] : [8, 4, 2]) {
    const obj = await env.AUDIO.get(AUTO + id + "/o" + q);
    if (obj) return {quality: q, ...await obj.json<{verifier: string; parts: Parts}>()};
  }
  return null;
}

export async function shared(env: Env, tokenHash: string, req: Request, name?: string) {
  if (Number(req.headers.get("content-length") ?? Infinity) > 1024) return miss();
  const body = await req.json<any>().catch(() => null);
  if (!body || typeof body.id !== "string" || !/^[0-9a-f]{32}(?:[0-9a-f]{32})?$/.test(body.id)
      || ![0, 2, 4, 8].includes(body.quality) || !Number.isSafeInteger(body.time)
      || Math.abs(Date.now()/1000 - body.time) > 300
      || typeof body.proof !== "string" || !/^[0-9a-f]{64}$/.test(body.proof)
      || (name && (!NAMES.includes(name) || !body.quality))) return miss();
  const auto = body.id.length === 64 ? await automatic(env, body.id, body.quality) : null;
  const seeded = body.id.length === 32 ? (await catalog(env))[body.id] : null;
  const entry = auto || seeded;
  if (!entry) return miss();
  const key = await crypto.subtle.importKey("raw", encoder.encode(entry.verifier),
    {name: "HMAC", hash: "SHA-256"}, false, ["verify"]);
  const msg = [tokenHash, body.id, body.quality, body.time, name || "lookup"].join("/");
  const signature = Uint8Array.from(body.proof.match(/../g), (b: string) => parseInt(b, 16));
  if (!await crypto.subtle.verify("HMAC", key, signature, encoder.encode(msg))) return miss();
  const choices = auto ? [auto.quality] : body.quality ? [body.quality] : [8, 4, 2];
  for (const quality of choices) {
    const parts = auto ? auto.parts : await partsFor(env, seeded!, quality);
    if (!parts || !NAMES.every(n => /^[0-9a-f]{64}$/.test(parts[n]))) continue;
    if (!name) return Response.json({hit: true, quality, parts, sr: seeded?.sr, channels: seeded?.channels,
      frames: seeded?.frames}, {headers: {"cache-control": "private, no-store"}});
    const file = await env.AUDIO.get(ROOT + "objects/" + parts[name]);
    if (!file) return miss();
    return new Response(file.body, { headers: { "content-type": "audio/flac", "content-length": String(file.size),
      "cache-control": "private, no-store" } });
  }
  return miss();
}

async function sha(body: ReadableStream) {
  const digest = new crypto.DigestStream("SHA-256");
  await body.pipeTo(digest);
  return hex(await digest.digest);
}

export async function promote(env: Env, job: {id: string; token_hash: string; song_hash: string}) {
  const match = /^([0-9a-f]{32})-o([248])$/.exec(job.song_hash);
  if (!match) return;
  const input = await env.AUDIO.get(inputKey(job.id));
  if (!input) return;
  const source = input.customMetadata?.sourceId;
  const entry = Object.values(await catalog(env)).find(item => item.higher[match[2]] === match[1]);
  if (!entry && !source) return;
  const digest = await sha(input.body);
  const seeded = entry && digest === entry.input && !await partsFor(env, entry, Number(match[2]));
  const auto = source ? await identity(source, digest) : null;
  if (!seeded && (!auto || await automatic(env, auto.id, Number(match[2])))) return;
  const parts: Parts = {};
  for (const name of NAMES) {
    const source = "stems/" + job.token_hash + "/" + job.song_hash + "/" + name + ".flac";
    const part = await env.AUDIO.get(source);
    if (!part || !part.size) return;
    const hash = await sha(part.body);
    const copy = await env.AUDIO.get(source, {onlyIf: {etagMatches: part.etag}});
    if (!copy?.body) return;
    await env.AUDIO.put(ROOT + "objects/" + hash, copy.body, {sha256: hash});
    parts[name] = hash;
  }
  if (seeded) await env.AUDIO.put(ROOT + "ready/" + job.song_hash, JSON.stringify(parts));
  if (auto) await env.AUDIO.put(AUTO + auto.id + "/o" + match[2],
    JSON.stringify({verifier: auto.verifier, parts}), {onlyIf: {etagDoesNotMatch: "*"}});
}
