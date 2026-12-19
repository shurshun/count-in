// Exercise the bundled Worker against Wrangler's own local D1 emulator.
const assert = require("node:assert/strict");
const { createHash, createHmac, randomUUID } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { createRequire } = require("node:module");
const backend = createRequire(process.cwd() + "/package.json");
const { Miniflare, convertV4MiniflareOptions } = createRequire(backend.resolve("wrangler"))("miniflare");

async function check() {
  const signing = randomUUID();
  const mf = new Miniflare(convertV4MiniflareOptions({
    modules: true, scriptPath: "dist/index.js", d1Databases: ["DB"],
    queueProducers: { RUNPOD_QUEUE: "test-jobs" },
    r2Buckets: ["AUDIO"], bindings: { SIGNING_KEY: signing, MAX_SECONDS: "720", OVERLAP: "4" },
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
    const wrong = JSON.stringify({...JSON.parse(body), model_revision:"other"});
    assert.equal((await mf.dispatchFetch(jobs, {method:"POST", headers, body:wrong})).status, 400);
    assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM jobs").first("n"), 0);
    const response = await mf.dispatchFetch(jobs, { method: "POST", headers, body });
    assert.equal(response.status, 201);
    const job = await response.json();
    assert.equal(job.status, "uploading");
    const resumed = await mf.dispatchFetch(jobs + "/" + job.id, { headers });
    assert.equal(resumed.status, 200);
    assert.equal((await resumed.json()).status, job.status);
    assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM jobs WHERE token_hash = ? AND song_hash = ?")
      .bind(digest, "a".repeat(64) + "-o8").first("n"), 1);
    const hash = x => createHash("sha256").update(x).digest("hex");
    const mac = (k, x) => createHmac("sha256", k).update(x).digest("hex");
    const bucket = await mf.getR2Bucket("AUDIO");
    const other = randomUUID(), verifier = hash(randomUUID());
    await db.prepare("INSERT INTO tokens(hash,name,monthly_limit,created_at) VALUES (?, 'listener',0,unixepoch())")
      .bind(hash(other)).run();
    const names = ["guitar", "vocals", "bass", "drums", "piano"];
    const id = "1".repeat(32), higher = "2".repeat(32);
    const entry = {verifier, sr: 44100, frames: 400, channels: 2, input: hash("source"),
      parts: Object.fromEntries(names.map(n => [n, hash(n)])), higher: {"8": higher}};
    for (const n of names) await bucket.put("shared/v1/objects/" + hash(n), n);
    await bucket.put("shared/v1/catalog.json", JSON.stringify({[id]:entry}));
    const now = Math.floor(Date.now()/1000);
    function get(part="", quality=0, signer=other, time=now, proofKey=verifier, sourceId=id, model_revision) {
      const proof = mac(proofKey, [hash(signer), sourceId, quality, time, part || "lookup"].join("/"));
      const body = JSON.stringify({id:sourceId, quality, time, proof, model_revision});
      return mf.dispatchFetch("http://localhost/v1/shared" + (part ? "/" + part : ""),
        { method:"POST", body, headers:{...headers, authorization:"Bearer "+other, "content-length": String(body.length)} });
    }
    assert.equal((await mf.dispatchFetch("http://localhost/v1/shared", {method:"POST"})).status, 401);
    assert.equal((await (await get("",0,other,now,verifier,id,"24e7d35ee9c64415-b558996f1e25eb48")).json()).hit, true);
    for (const res of [await get("",0,other,now,verifier,id,"other"), await get("",0,key), await get("",0,other,now-600), await get("",0,other,now,id),
                       await get("",8), await get("input",2), await get("bass",2,key)])
      assert.deepEqual(await res.json(), {hit:false});
    assert.equal((await (await get()).json()).quality, 2);
    for (const n of names) assert.equal(await (await get(n,2)).text(), n);
    assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM jobs").first("n"), 1);
    // An unverified upload must never populate the higher quality cache.
    for (const input of ["different", "source"]) {
      const path = "/w/" + job.id + "/complete", exp = now + 60;
      const sig = mac(signing, ["POST", path, exp].join("\n"));
      await db.prepare("UPDATE jobs SET runpod_id='gpu', status='running', song_hash=? WHERE id=?")
        .bind(higher+"-o8", job.id).run();
      await bucket.put("jobs/"+job.id+"/input.flac", input);
      for (const n of names) await bucket.put("stems/"+digest+"/"+higher+"-o8/"+n+".flac", n+"8");
      const done = await mf.dispatchFetch("http://localhost"+path+"?exp="+exp+"&sig="+sig,
        {method:"POST", headers, body:JSON.stringify({id:"gpu", status:"COMPLETED"})});
      assert.equal(done.status, 200);
      assert.equal((await (await get()).json()).quality, input==="source" ? 8 : 2);
    }
    assert.equal(await (await get("bass",8)).text(), "bass8");
    assert.equal(await (await get("bass",2)).text(), "bass");
    // Complete a previously unknown song through the authenticated upload and GPU callback.
    const newId = "3".repeat(32), source = "new audio";
    const audioKey = hash("count-in:audio:v2/" + newId + "/" + hash(source));
    const audioId = hash(audioKey);
    function listen(quality=0, part="", proofKey=audioKey) {
      return get(part,quality,other,now,proofKey,audioId);
    }
    assert.deepEqual(await (await listen()).json(), {hit:false});
    async function complete(quality, incomplete=false) {
      const payload = JSON.stringify({duration_s:20, hash:newId, overlap:quality});
      const made = await mf.dispatchFetch(jobs, {method:"POST",headers,body:payload});
      assert.equal(made.status, 201);
      const item = await made.json();
      const uploaded = await mf.dispatchFetch("http://localhost"+item.upload, {method:"PUT",body:source,
        headers:{...headers,"X-Countin-Source":newId,"content-length":String(source.length)}});
      assert.equal(uploaded.status, 200);
      const h = newId+"-o"+quality;
      for (const n of incomplete ? names.slice(0,4) : names)
        await bucket.put("stems/"+digest+"/"+h+"/"+n+".flac", n+quality);
      await db.prepare("UPDATE jobs SET status='running',runpod_id='new' WHERE id=?").bind(item.id).run();
      const path="/w/"+item.id+"/complete", exp=now+120;
      const sig=mac(signing, ["POST",path,exp].join("\n"));
      const res=await mf.dispatchFetch("http://localhost"+path+"?exp="+exp+"&sig="+sig,
        {method:"POST",headers,body:JSON.stringify({id:"new",status:"COMPLETED"})});
      assert.equal(res.status, 200);
    }
    await complete(2);
    assert.equal((await (await listen()).json()).quality, 2);
    assert.deepEqual(await (await listen(8)).json(), {hit:false});
    assert.deepEqual(await (await listen(2,"guitar",audioId)).json(), {hit:false});
    const forged = hash("count-in:audio:v2/" + newId + "/" + hash("other audio"));
    assert.deepEqual(await (await get("",0,other,now,forged,hash(forged))).json(), {hit:false});
    await complete(4, true);
    assert.deepEqual(await (await listen(4)).json(), {hit:false});
    await complete(8);
    assert.equal((await (await listen()).json()).quality, 8);
    for (const n of names) {
      assert.equal(await (await listen(8,n)).text(), n+"8");
      assert.equal(await (await listen(2,n)).text(), n+"2");
    }
    assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM jobs WHERE token_hash=?")
      .bind(hash(other)).first("n"), 0);
    // Two independent uploads of identical bytes must share one quota reservation.
    const simultaneous = "4".repeat(32), content = "same input";
    const secret = hash("count-in:audio:v2/" + simultaneous + "/" + hash(content));
    const lookupId = hash(secret);
    async function startTogether(token) {
      const auth = {...headers,authorization:"Bearer "+token};
      const make = await mf.dispatchFetch(jobs, {method:"POST",headers:auth,
        body:JSON.stringify({duration_s:42,hash:simultaneous,overlap:4})});
      assert.equal(make.status, 201);
      const item = await make.json();
      const upload = await mf.dispatchFetch("http://localhost"+item.upload, {method:"PUT",body:content,
        headers:{...auth,"X-Countin-Source":simultaneous,"X-Countin-SHA256":hash(content),
          "content-length":String(content.length)}});
      assert.equal(upload.status, 200);
      const start = async () => (await mf.dispatchFetch(jobs+"/"+item.id+"/start",
        {method:"POST",headers:auth,body:JSON.stringify({shared_id:lookupId})})).json();
      return {start, id:item.id, status:(await start()).status};
    }
    await db.prepare("UPDATE tokens SET monthly_limit=1 WHERE hash=?").bind(hash(other)).run();
    const two = await Promise.all([startTogether(key),startTogether(other)]);
    assert.deepEqual(two.map(x=>x.status).sort(), ["queued","shared_wait"]);
    const queued = two.find(x=>x.status==="queued"), waiting = two.find(x=>x.status==="shared_wait");
    const pending = proofKey => get("",4,other,now,proofKey,lookupId).then(r=>r.json());
    assert.deepEqual(await pending(secret),{hit:false,pending:true});
    assert.deepEqual(await pending(lookupId),{hit:false});
    assert.equal((await waiting.start()).status,"shared_wait");
    assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM jobs WHERE song_hash=? AND started_at IS NOT NULL")
      .bind(simultaneous+"-o4").first("n"),1);
    await db.prepare("UPDATE jobs SET status='failed' WHERE id=?").bind(queued.id).run();
    assert.deepEqual(await pending(secret),{hit:false});
    assert.equal((await waiting.start()).status,"queued");
    // A successful retry makes the manifest readable even to a client out of quota.
    const owner = await db.prepare("SELECT token_hash FROM jobs WHERE id=?").bind(waiting.id).first("token_hash");
    for (const n of names)
      await bucket.put("stems/"+owner+"/"+simultaneous+"-o4/"+n+".flac", n+"4");
    await db.prepare("UPDATE jobs SET status='running',runpod_id='retry' WHERE id=?").bind(waiting.id).run();
    const callback="/w/"+waiting.id+"/complete", expires=now+120;
    const auth=mac(signing, ["POST",callback,expires].join("\n"));
    const completed=await mf.dispatchFetch("http://localhost"+callback+"?exp="+expires+"&sig="+auth,
      {method:"POST",headers,body:JSON.stringify({id:"retry",status:"COMPLETED"})});
    assert.equal(completed.status,200);
    await db.prepare("UPDATE tokens SET monthly_limit=0 WHERE hash=?").bind(hash(other)).run();
    assert.equal((await pending(secret)).quality,4);
    assert.equal(await (await get("drums",4,other,now,secret,lookupId)).text(),"drums4");
    assert.equal(await db.prepare("SELECT COUNT(*) AS n FROM jobs WHERE song_hash=? AND started_at IS NOT NULL AND status!='failed'")
      .bind(simultaneous+"-o4").first("n"),1);
    await db.prepare("UPDATE tokens SET revoked_at=unixepoch() WHERE hash=?").bind(hash(other)).run();
    assert.equal((await get()).status, 401);
  } finally {
    await mf.dispose();
  }
}

check().catch(error => { console.error(error); process.exitCode = 1; });
