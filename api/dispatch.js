module.exports = async (req, res) => {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type, Authorization");

  if (req.method === "OPTIONS") return res.status(200).end();
  if (req.method !== "POST") {
    return res.status(405).json({ error: "Sirf POST request allowed hai." });
  }

  try {
    const dbUrl = process.env.FIREBASE_DB_URL.trim().replace(/\/$/, "");
    const dbSecret = process.env.FIREBASE_DB_SECRET.trim();
    const apiKey = process.env.FIREBASE_WEB_API_KEY.trim();

    // 1. User ka Firebase Auth ID Token verify karo (Privacy Guarantee)
    const authHeader = req.headers.authorization || "";
    const idToken = authHeader.startsWith("Bearer ") ? authHeader.slice(7).trim() : "";
    if (!idToken) {
      return res.status(401).json({ error: "Firebase ID Token missing hai." });
    }

    const authRes = await fetch(
      `https://identitytoolkit.googleapis.com/v1/accounts:lookup?key=${apiKey}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ idToken }),
      }
    );
    const authData = await authRes.json();
    const uid = authData?.users?.[0]?.localId;
    if (!authRes.ok || !uid) {
      return res.status(401).json({ error: "Invalid ya expired login token." });
    }

    // 2. Request data padho
    const body = typeof req.body === "string" ? JSON.parse(req.body) : (req.body || {});
    const taskType = String(body.task_type || "").toLowerCase().trim();
    const fileSizeMb = Number(body.file_size_mb || 0);
    const durationSec = Number(body.duration_sec || 0);
    const sourceUrl = String(body.source_url || "").trim();
    const outputName = String(body.output_name || "").trim();

    // 3. Server vs Phone Routing Rules
    if (fileSizeMb > 200) {
      return res.status(200).json({
        route: "device",
        reason: "File 200 MB se badi hai. User ke phone par process hogi.",
      });
    }

    if (taskType === "video") {
      if (fileSizeMb < 20) {
        return res.status(200).json({
          route: "device",
          reason: "20 MB se chhota video phone par hi render hoga.",
        });
      }
      if (durationSec > 240) {
        return res.status(200).json({
          route: "device",
          reason: "Video 4 minute se lamba hai. Phone par render hoga.",
        });
      }
    } else if (taskType !== "apk" && taskType !== "test") {
      return res.status(200).json({
        route: "device",
        reason: "Chhote HTML/JS tasks user ke phone par chalenge.",
      });
    }

    if ((taskType === "apk" || taskType === "video") && !sourceUrl) {
      return res.status(400).json({ error: "source_url zaroori hai." });
    }

    const fbGet = async (path) => {
      const r = await fetch(`${dbUrl}/${path}.json?auth=${dbSecret}`);
      return r.json();
    };
    const fbPut = async (path, data) => {
      await fetch(`${dbUrl}/${path}.json?auth=${dbSecret}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
      });
    };
    const fbDelete = async (path) => {
      await fetch(`${dbUrl}/${path}.json?auth=${dbSecret}`, { method: "DELETE" });
    };

    // 4. Anti-Spam: 1 Active Job Check (20 min safety auto-expiry)
    const activeJob = await fbGet(`users/${uid}/active_job`);
    if (activeJob && activeJob.started_at && Date.now() - activeJob.started_at < 20 * 60 * 1000) {
      return res.status(429).json({
        route: "blocked",
        error: "Aapka ek task pehle se server par chal raha hai. Uske complete hone ka wait karo.",
        active_job_id: activeJob.job_id,
      });
    }

    // 5. Daily Quota Check: Max 18 Requests / Day (IST Midnight Reset)
    const istDate = new Date(Date.now() + 5.5 * 60 * 60 * 1000).toISOString().slice(0, 10);
    const usedToday = Number((await fbGet(`users/${uid}/daily/${istDate}`)) || 0);
    if (usedToday >= 18) {
      return res.status(200).json({
        route: "device",
        reason: "Aaj ki 18 server requests poori ho gayi hain. Baaki kaam phone par hoga.",
        used_today: usedToday,
        daily_limit: 18,
      });
    }

    // 6. Load Balancer: 2 Workers x 15 Lanes = 30 Slots (Round-Robin)
    const workers = [
      { owner: "juwadipro73-svg", repo: "SAIF_AI_WORKER_1", token: process.env.TOKEN_1.trim() },
      { owner: "shaifgamer2-ux", repo: "SAIF_AI_WORKER_2", token: process.env.TOKEN_2.trim() },
    ];

    const currentCounter = Number((await fbGet("balancer/counter")) || 0);
    const nextSlot = (currentCounter + 1) % 30;
    await fbPut("balancer/counter", nextSlot);

    const primaryIdx = nextSlot % 2;
    const lane = Math.floor(nextSlot / 2) + 1; // 1 se 15 tak
    const jobId = `job_${Date.now()}_${Math.floor(Math.random() * 1000)}`;
    const finalOutputName =
      outputName || (taskType === "apk" ? `${jobId}.apk` : taskType === "video" ? `${jobId}.mp4` : `${jobId}.txt`);

    // 7. User lock lagao aur initial job entry banao
    await fbPut(`users/${uid}/active_job`, {
      job_id: jobId,
      started_at: Date.now(),
    });
    await fbPut(`jobs/${uid}/${jobId}`, {
      status: "queued",
      task_type: taskType,
      lane,
      created_at: Math.floor(Date.now() / 1000),
    });

    // 8. GitHub Worker Trigger (Failover ke saath: 1 fail ho to doosra chalega)
    const triggerWorker = async (w) => {
      const ghRes = await fetch(
        `https://api.github.com/repos/${w.owner}/${w.repo}/actions/workflows/worker.yml/dispatches`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${w.token}`,
            Accept: "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            ref: "main",
            inputs: {
              user_id: uid,
              job_id: jobId,
              task_type: taskType,
              source_url: sourceUrl,
              output_name: finalOutputName,
              lane: String(lane),
            },
          }),
        }
      );
      return ghRes.ok;
    };

    let selectedWorker = workers[primaryIdx];
    let ok = await triggerWorker(selectedWorker);
    if (!ok) {
      selectedWorker = workers[1 - primaryIdx];
      ok = await triggerWorker(selectedWorker);
    }

    if (!ok) {
      await fbDelete(`users/${uid}/active_job`);
      await fbPut(`jobs/${uid}/${jobId}/status`, "failed");
      return res.status(502).json({ error: "Dono workers busy ya unreachable hain. Thodi der baad try karo." });
    }

    // 9. Daily counter badhao aur app ko response bhejo
    await fbPut(`users/${uid}/daily/${istDate}`, usedToday + 1);

    return res.status(200).json({
      route: "server",
      status: "queued",
      job_id: jobId,
      worker: selectedWorker.repo,
      lane,
      used_today: usedToday + 1,
      remaining_today: 18 - (usedToday + 1),
    });
  } catch (err) {
    return res.status(500).json({ error: err.message || "Internal server error" });
  }
};
    
