const {
  MAX_ASSET_BYTES,
  MAX_DURATION_SECONDS,
  setCors,
  parseBody,
  authenticate,
  getDatabaseConfig,
  dbGet,
  dbPut,
  dbDelete,
  sendError,
} = require("../lib/api-shared");

const httpError = (statusCode, message) => Object.assign(new Error(message), { statusCode });
const toFiniteNumber = (value, field, { required = false, integer = false } = {}) => {
  if (value === undefined || value === null || value === "") {
    if (required) throw httpError(400, `${field} is required.`);
    return 0;
  }
  const number = Number(value);
  if (!Number.isFinite(number) || (integer && !Number.isSafeInteger(number))) {
    throw httpError(400, `${field} must be a valid ${integer ? "integer" : "number"}.`);
  }
  return number;
};

function validatePayload(body) {
  const taskType = String(body.task_type || "").toLowerCase().trim();
  const supported = ["apk", "video", "test", "video_compile", "motion_graphics_render", "apk_compile"];
  if (!taskType) throw httpError(400, "task_type is required.");

  const fileSizeMb = toFiniteNumber(body.file_size_mb, "file_size_mb");
  const durationValue = body.durationSec ?? body.duration_sec;
  const durationSec = toFiniteNumber(durationValue, "durationSec");
  const sourceUrl = typeof body.source_url === "string" ? body.source_url.trim() : "";
  const outputName = typeof (body.outputName ?? body.output_name) === "string"
    ? String(body.outputName ?? body.output_name).trim()
    : "";
  if (fileSizeMb < 0 || durationSec < 0) {
    throw httpError(400, "File size and duration cannot be negative.");
  }
  if (outputName && (outputName.length > 255 || /[\\/\u0000-\u001f]/.test(outputName))) {
    throw httpError(400, "outputName must be a filename of at most 255 characters.");
  }

  let totalSizeBytes = 0;
  if (taskType === "video_compile") {
    if (!Array.isArray(body.assets) || body.assets.length === 0 || body.assets.length > 50) {
      throw httpError(400, "video_compile requires between 1 and 50 assets.");
    }
    body.assets.forEach((asset, index) => {
      if (!asset || typeof asset !== "object" || typeof asset.fileId !== "string" || !asset.fileId.trim()) {
        throw httpError(400, `assets[${index}].fileId is required.`);
      }
      if (typeof asset.filename !== "string" || !asset.filename.trim() || typeof asset.type !== "string" || !asset.type.trim()) {
        throw httpError(400, `assets[${index}].filename and type are required for assets[${index}].`);
      }
      const order = toFiniteNumber(asset.order, `assets[${index}].order`, { required: true, integer: true });
      if (order < 0) throw httpError(400, `assets[${index}].order cannot be negative.`);
      const start = asset.trimStart === undefined ? 0 : toFiniteNumber(asset.trimStart, `assets[${index}].trimStart`);
      const end = asset.trimEnd === undefined ? undefined : toFiniteNumber(asset.trimEnd, `assets[${index}].trimEnd`);
      if (start < 0 || (end !== undefined && end < 0)) {
        throw httpError(400, `assets[${index}] trim values cannot be negative.`);
      }
      if (end !== undefined && end <= start) {
        throw httpError(400, `assets[${index}].trimEnd must be greater than trimStart.`);
      }
    });
    totalSizeBytes = toFiniteNumber(body.totalSizeBytes, "totalSizeBytes", { required: true, integer: true });
  } else if (taskType === "apk_compile") {
    if (typeof body.sourceZipFileId !== "string" || !body.sourceZipFileId.trim()) {
      throw httpError(400, "sourceZipFileId is required for apk_compile.");
    }
    if (!["debug", "release"].includes(String(body.buildType || "debug").toLowerCase())) {
      throw httpError(400, "buildType must be debug or release.");
    }
    totalSizeBytes = toFiniteNumber(body.totalSizeBytes, "totalSizeBytes", { required: true, integer: true });
  } else if (taskType === "motion_graphics_render") {
    const inlineCode = body.code ?? body.inlineCode ?? body.inline_code;
    const hasBundle = typeof body.bundleFileId === "string" && body.bundleFileId.trim();
    if (inlineCode !== undefined && typeof inlineCode !== "string") {
      throw httpError(400, "inline code must be a string when provided.");
    }
    const hasCode = typeof inlineCode === "string" && inlineCode.trim();
    if (!hasBundle && !hasCode) throw httpError(400, "bundleFileId or inline code is required.");
    if (body.audioFileId !== undefined && (typeof body.audioFileId !== "string" || !body.audioFileId.trim())) {
      throw httpError(400, "audioFileId must be a non-empty string when provided.");
    }
    if (body.fps !== undefined) {
      const fps = toFiniteNumber(body.fps, "fps", { integer: true });
      if (fps < 1 || fps > 60) throw httpError(400, "fps must be between 1 and 60.");
    }
    if (body.resolution !== undefined) {
      const match = typeof body.resolution === "string" ? body.resolution.match(/^(\d{2,5})x(\d{2,5})$/) : null;
      const width = match ? Number(match[1]) : 0;
      const height = match ? Number(match[2]) : 0;
      if (!match || width < 320 || height < 240 || width > 3840 || height > 2160) {
        throw httpError(400, "resolution must be between 320x240 and 3840x2160 in WIDTHxHEIGHT format.");
      }
    }
    if (hasCode && Buffer.byteLength(inlineCode, "utf8") > 1024 * 1024) {
      throw httpError(413, "Inline motion graphics code exceeds the 1 MB request limit.");
    }
    totalSizeBytes = toFiniteNumber(body.totalSizeBytes, "totalSizeBytes", { integer: true });
    if (totalSizeBytes < 0) throw httpError(400, "totalSizeBytes cannot be negative.");
  } else {
    if (fileSizeMb > MAX_ASSET_BYTES / (1024 * 1024)) {
      throw httpError(413, "Total assets exceed 200 MB SAIF AI Server limit; switching to on-device processing.");
    }
    if (taskType === "apk" || taskType === "video") {
      if (!sourceUrl) throw httpError(400, "source_url is required.");
      totalSizeBytes = Math.ceil(fileSizeMb * 1024 * 1024);
    }
  }

  if (!supported.includes(taskType)) {
    return { taskType, fileSizeMb, durationSec, sourceUrl, outputName, routeToDevice: true };
  }
  if (totalSizeBytes > MAX_ASSET_BYTES) {
    throw httpError(413, "Total assets exceed 200 MB SAIF AI Server limit; switching to on-device processing.");
  }
  if (durationSec > MAX_DURATION_SECONDS) {
    throw httpError(400, "Video duration exceeds the 4 minute SAIF AI Server limit (240 seconds).");
  }
  if (taskType === "video_compile" && toFiniteNumber(body.durationSec ?? body.duration_sec, "durationSec", { required: true }) <= 0) {
    throw httpError(400, "durationSec must be greater than 0 for video_compile.");
  }
  if (taskType === "motion_graphics_render" && toFiniteNumber(body.durationSec ?? body.duration_sec, "durationSec", { required: true }) <= 0) {
    throw httpError(400, "durationSec must be greater than 0 for motion_graphics_render.");
  }
  if (taskType === "apk_compile" && totalSizeBytes <= 0) {
    throw httpError(400, "totalSizeBytes must be greater than 0.");
  }
  if (taskType === "video_compile" && totalSizeBytes <= 0) {
    throw httpError(400, "totalSizeBytes must be greater than 0.");
  }
  if (taskType === "video" && durationSec > MAX_DURATION_SECONDS) {
    throw httpError(400, "Video duration exceeds the 4 minute SAIF AI Server limit (240 seconds).");
  }
  return { taskType, fileSizeMb, durationSec, sourceUrl, outputName, totalSizeBytes, routeToDevice: false };
}

module.exports = async (req, res) => {
  setCors(res);
  if (req.method === "OPTIONS") return res.status(200).end();
  if (req.method !== "POST") return res.status(405).json({ error: "Only POST requests are allowed." });

  try {
    const uid = await authenticate(req);
    const body = parseBody(req);
    const validated = validatePayload(body);
    const { taskType, fileSizeMb, outputName, sourceUrl } = validated;

    const adminUids = (process.env.ADMIN_UIDS || "")
      .split(",")
      .map((id) => id.trim())
      .filter(Boolean);
    const isAdmin = adminUids.includes(uid);
    const parsedLimit = Number(process.env.DAILY_LIMIT);
    const dailyLimit = Number.isInteger(parsedLimit) && parsedLimit > 0 ? parsedLimit : 18;

    // Keep the existing on-device routing policy for legacy, small video jobs.
    if (validated.routeToDevice) {
      return res.status(200).json({ route: "device", reason: "Lightweight task routed to SAIF AI On-Device Engine." });
    }
    if (taskType === "video" && fileSizeMb < 20) {
      return res.status(200).json({ route: "device", reason: "Videos under 20 MB render faster on SAIF AI On-Device Engine." });
    }
    if (taskType === "motion_graphics_render" && validated.totalSizeBytes > MAX_ASSET_BYTES) {
      throw httpError(413, "Total assets exceed 200 MB SAIF AI Server limit; switching to on-device processing.");
    }

    const db = getDatabaseConfig();
    const activeJob = await dbGet(db, `users/${uid}/active_job`);
    if (activeJob?.started_at && Date.now() - activeJob.started_at < 20 * 60 * 1000) {
      return res.status(429).json({
        route: "blocked",
        error: "A task is already running on SAIF AI Server. Please wait for it to finish.",
        active_job_id: activeJob.job_id,
      });
    }

    const istDate = new Date(Date.now() + 5.5 * 60 * 60 * 1000).toISOString().slice(0, 10);
    const usedToday = Number((await dbGet(db, `users/${uid}/daily/${istDate}`)) || 0);
    if (!isAdmin && usedToday >= dailyLimit) {
      return res.status(200).json({
        route: "device",
        reason: `Daily SAIF AI Server quota (${dailyLimit}) reached — continuing on SAIF AI On-Device Engine.`,
        used_today: usedToday,
        daily_limit: dailyLimit,
      });
    }

    const workers = [
      { owner: "juwadipro73-svg", repo: "SAIF_AI_WORKER_1", token: process.env.TOKEN_1?.trim() },
      { owner: "shaifgamer2-ux", repo: "SAIF_AI_WORKER_2", token: process.env.TOKEN_2?.trim() },
    ];
    if (!workers[0].token || !workers[1].token) throw new Error("SAIF AI Server dispatch tokens are not configured.");

    const currentCounter = Number((await dbGet(db, "balancer/counter")) || 0);
    const nextSlot = (currentCounter + 1) % 30;
    await dbPut(db, "balancer/counter", nextSlot);
    const primaryIdx = nextSlot % 2;
    const lane = Math.floor(nextSlot / 2) + 1;
    const jobId = `job_${Date.now()}_${Math.floor(Math.random() * 1000)}`;
    const defaultExtension = taskType === "apk" || taskType === "apk_compile"
      ? ".apk"
      : taskType === "video" || taskType === "video_compile" || taskType === "motion_graphics_render"
        ? ".mp4"
        : ".txt";
    const finalOutputName = outputName || `${jobId}${defaultExtension}`;
    const structuredPayload = { ...body, task_type: taskType, outputName: finalOutputName };
    if (structuredPayload.code === undefined && typeof (body.inlineCode ?? body.inline_code) === "string") {
      structuredPayload.code = body.inlineCode ?? body.inline_code;
    }

    await dbPut(db, `users/${uid}/active_job`, { job_id: jobId, started_at: Date.now() });
    await dbPut(db, `jobs/${uid}/${jobId}`, {
      status: "queued",
      task_type: taskType,
      lane,
      created_at: Math.floor(Date.now() / 1000),
      payload: structuredPayload,
    });

    const triggerWorker = async (worker) => {
      if (!worker.token) return false;
      try {
        const response = await fetch(
          `https://api.github.com/repos/${worker.owner}/${worker.repo}/actions/workflows/worker.yml/dispatches`,
          {
            method: "POST",
            headers: {
              Authorization: `Bearer ${worker.token}`,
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
        return response.ok;
      } catch {
        return false;
      }
    };

    let selectedWorker = workers[primaryIdx];
    let ok = await triggerWorker(selectedWorker);
    if (!ok) {
      selectedWorker = workers[1 - primaryIdx];
      ok = await triggerWorker(selectedWorker);
    }
    if (!ok) {
      await dbDelete(db, `users/${uid}/active_job`);
      await dbPut(db, `jobs/${uid}/${jobId}/status`, "failed");
      return res.status(502).json({ error: "SAIF AI Server is temporarily busy. Retrying or switching to on-device engine." });
    }

    const nextUsedToday = isAdmin ? usedToday : usedToday + 1;
    if (!isAdmin) {
      await dbPut(db, `users/${uid}/daily/${istDate}`, nextUsedToday);
    }

    return res.status(200).json({
      route: "server",
      status: "queued",
      job_id: jobId,
      worker: "SAIF AI Server",
      lane,
      used_today: nextUsedToday,
      remaining_today: isAdmin ? 9999 : Math.max(0, dailyLimit - nextUsedToday),
    });
  } catch (error) {
    return sendError(res, error);
  }
};
