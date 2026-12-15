// Exercise the bundled Worker against Wrangler's own local D1 emulator.
const assert = require("node:assert/strict");
const { createHash, randomUUID } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { createRequire } = require("node:module");
const backend = createRequire(process.cwd() + "/package.json");
const { Miniflare, convertV4MiniflareOptions } = createRequire(backend.resolve("wrangler"))("miniflare");

async function check() {
  const mf = new Miniflare(convertV4MiniflareOptions({
    modules: true, scriptPath: "dist/index.js", d1Databases: ["DB"],
    bindings: { MAX_SECONDS: "720", OVERLAP: "4" },
  }));
  try {
    const db = await mf.getD1Database("DB");
    const sql = readFileSync("schema.sql", "utf8").replace(/^--.*$/gm, "");
    await db.batch(sql.split(";").filter(s => s.trim()).map(s => db.prepare(s)));
    const key = randomUUID();
    const digest = createHash("sha256").update(key).digest("hex");
    await db.prepare("INSERT INTO tokens(hash, name, created_at) VALUES (?, 'test', unixepoch())").bind(digest).run();
    const jobs = "http://localhost/v1/jobs";
    const headers = { authorization: "Bearer " + key, "content-type": "application/json" };
    assert.equal((await mf.dispatchFetch(jobs, { method: "POST" })).status, 401);
    const body = JSON.stringify({ duration_s: 42, hash: "a".repeat(64), overlap: 8 });
    const response = await mf.dispatchFetch(jobs, { method: "POST", headers, body });
    assert.equal(response.status, 201);
    const job = await response.json();
    assert.equal(job.status, "uploading");
    const resumed = await mf.dispatchFetch(jobs + "/" + job.id, { headers });
    assert.equal(resumed.status, 200);
    assert.equal((await resumed.json()).status, job.status);
    assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM jobs WHERE token_hash = ? AND song_hash = ?")
      .bind(digest, "a".repeat(64) + "-o8").first("n"), 1);
  } finally {
    await mf.dispose();
  }
}

check().catch(error => { console.error(error); process.exitCode = 1; });
