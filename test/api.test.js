const test = require("node:test");
const assert = require("node:assert/strict");
const dispatch = require("../api/dispatch");
const uploadUrl = require("../api/upload-url");

function makeResponse() {
  return {
    statusCode: 200,
    headers: {},
    setHeader(name, value) { this.headers[name] = value; },
    status(code) { this.statusCode = code; return this; },
    json(body) { this.body = body; return this; },
    end() { return this; },
  };
}

async function invoke(handler, body, authorization = "Bearer valid-token") {
  const response = makeResponse();
  await handler({ method: "POST", body, headers: { authorization } }, response);
  return response;
}

const previousFetch = global.fetch;
test.before(() => { process.env.FIREBASE_WEB_API_KEY = "test-api-key"; });
test.after(() => { global.fetch = previousFetch; });

test("dispatch rejects total asset size over 200 MiB", async () => {
  global.fetch = async (url) => {
    assert.match(String(url), /identitytoolkit/);
    return { ok: true, json: async () => ({ users: [{ localId: "user-1" }] }) };
  };
  const response = await invoke(dispatch, {
    task_type: "video_compile",
    assets: [{ fileId: "clip-1", filename: "clip.mp4", type: "video", order: 0 }],
    totalSizeBytes: 209715201,
    durationSec: 20,
  });
  assert.equal(response.statusCode, 413);
  assert.match(response.body.error, /200 MB/);
});

test("dispatch stores the structured job and dispatches only job metadata", async () => {
  process.env.FIREBASE_DB_URL = "https://example-default-rtdb.firebaseio.com";
  process.env.FIREBASE_DB_SECRET = "db-secret";
  process.env.TOKEN_1 = "worker-token-1";
  process.env.TOKEN_2 = "worker-token-2";
  const firebaseWrites = [];
  let githubDispatch;
  global.fetch = async (url, options = {}) => {
    const target = String(url);
    if (target.includes("identitytoolkit")) {
      return { ok: true, json: async () => ({ users: [{ localId: "user-1" }] }) };
    }
    if (target.includes("api.github.com")) {
      githubDispatch = JSON.parse(options.body);
      return { ok: true };
    }
    if (options.method === "PUT") {
      firebaseWrites.push({ url: target, value: JSON.parse(options.body) });
      return { ok: true };
    }
    if (options.method === "GET" || !options.method) {
      return { ok: true, json: async () => target.includes("balancer/counter") ? 0 : null };
    }
    return { ok: true };
  };
  const payload = {
    task_type: "video_compile",
    assets: [{ fileId: "drive-file", filename: "clip.mp4", type: "video", trimStart: 2, order: 0 }],
    totalSizeBytes: 1024,
    durationSec: 12,
    options: { audioFileId: "audio-file" },
    outputName: "final.mp4",
  };
  const response = await invoke(dispatch, payload);
  assert.equal(response.statusCode, 200);
  assert.equal(response.body.route, "server");
  assert.equal(githubDispatch.inputs.task_type, "video_compile");
  assert.equal(githubDispatch.inputs.job_id, response.body.job_id);
  assert.equal(JSON.stringify(githubDispatch.inputs).includes("drive-file"), false);
  const jobWrite = firebaseWrites.find((write) => write.url.includes(`/jobs/user-1/${response.body.job_id}.json`));
  assert.equal(jobWrite.value.payload.assets[0].fileId, "drive-file");
  assert.equal(jobWrite.value.payload.options.audioFileId, "audio-file");
});

test("dispatch rejects video duration beyond four minutes", async () => {
  global.fetch = async () => ({ ok: true, json: async () => ({ users: [{ localId: "user-1" }] }) });
  const response = await invoke(dispatch, { task_type: "motion_graphics_render", code: "", bundleFileId: "bundle", durationSec: 241 });
  assert.equal(response.statusCode, 400);
  assert.match(response.body.error, /4 minute/);
});

test("upload-url creates a Drive resumable session and returns its location", async () => {
  Object.assign(process.env, {
    FIREBASE_DB_URL: "https://example-default-rtdb.firebaseio.com",
    FIREBASE_DB_SECRET: "db-secret",
    GDRIVE_CLIENT_ID: "client-id",
    GDRIVE_CLIENT_SECRET: "client-secret",
    GDRIVE_REFRESH_TOKEN: "refresh-token",
    GDRIVE_FOLDER_ID: "folder-id",
  });
  const calls = [];
  global.fetch = async (url, options = {}) => {
    calls.push({ url: String(url), options });
    if (String(url).includes("identitytoolkit")) {
      return { ok: true, json: async () => ({ users: [{ localId: "user-1" }] }) };
    }
    if (String(url).includes("/users/user-1/daily/")) {
      return { ok: true, json: async () => 0 };
    }
    if (String(url).includes("oauth2.googleapis.com")) {
      return { ok: true, json: async () => ({ access_token: "fresh-token" }) };
    }
    return { ok: true, headers: { get: (name) => name.toLowerCase() === "location" ? "https://upload.example/session" : null } };
  };
  const response = await invoke(uploadUrl, { filename: "clip.mp4", mimeType: "video/mp4", sizeBytes: 1024 });
  assert.equal(response.statusCode, 200);
  assert.deepEqual(response.body, { uploadUrl: "https://upload.example/session", folderId: "folder-id" });
  const session = calls.at(-1);
  assert.match(session.url, /uploadType=resumable/);
  assert.equal(session.options.headers.Authorization, "Bearer fresh-token");
  assert.equal(session.options.headers["X-Upload-Content-Length"], "1024");
  assert.deepEqual(JSON.parse(session.options.body).parents, ["folder-id"]);
});

test("upload-url rejects oversized uploads before contacting Google", async () => {
  global.fetch = async (url) => {
    assert.match(String(url), /identitytoolkit/);
    return { ok: true, json: async () => ({ users: [{ localId: "user-1" }] }) };
  };
  const response = await invoke(uploadUrl, { filename: "large.mp4", mimeType: "video/mp4", sizeBytes: 209715201 });
  assert.equal(response.statusCode, 413);
  assert.equal(response.body.error, "File exceeds 200 MB SAIF AI Server limit; switching to on-device processing.");
});
