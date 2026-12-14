const MAX_ASSET_BYTES = 209715200;
const MAX_DURATION_SECONDS = 240;

function setCors(res) {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type, Authorization");
}

function parseBody(req) {
  if (req.body && typeof req.body === "object") return req.body;
  if (typeof req.body === "string") {
    try {
      return JSON.parse(req.body);
    } catch {
      const error = new Error("Request body must contain valid JSON.");
      error.statusCode = 400;
      throw error;
    }
  }
  if (!req.body) return {};
  const error = new Error("Invalid request body.");
  error.statusCode = 400;
  throw error;
}

function requiredEnv(name) {
  const value = process.env[name];
  if (!value || !value.trim()) {
    const error = new Error(`Server configuration missing: ${name}`);
    error.statusCode = 500;
    throw error;
  }
  return value.trim();
}

async function authenticate(req) {
  const authHeader = req.headers.authorization || "";
  const idToken = authHeader.startsWith("Bearer ") ? authHeader.slice(7).trim() : "";
  if (!idToken) {
    const error = new Error("Firebase ID Token missing hai.");
    error.statusCode = 401;
    throw error;
  }

  const apiKey = requiredEnv("FIREBASE_WEB_API_KEY");
  const response = await fetch(
    `https://identitytoolkit.googleapis.com/v1/accounts:lookup?key=${encodeURIComponent(apiKey)}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ idToken }),
    }
  );
  const data = await response.json().catch(() => ({}));
  const uid = data?.users?.[0]?.localId;
  if (!response.ok || !uid) {
    const error = new Error("Invalid ya expired login token.");
    error.statusCode = 401;
    throw error;
  }
  return uid;
}

function getDatabaseConfig() {
  return {
    url: requiredEnv("FIREBASE_DB_URL").replace(/\/$/, ""),
    secret: requiredEnv("FIREBASE_DB_SECRET"),
  };
}

function databasePath(config, path) {
  const encodedPath = path.split("/").map(encodeURIComponent).join("/");
  return `${config.url}/${encodedPath}.json?auth=${encodeURIComponent(config.secret)}`;
}

async function dbGet(config, path) {
  const response = await fetch(databasePath(config, path));
  if (!response.ok) throw new Error(`Firebase read failed (${response.status}).`);
  return response.json();
}

async function dbPut(config, path, value) {
  const response = await fetch(databasePath(config, path), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(value),
  });
  if (!response.ok) throw new Error(`Firebase write failed (${response.status}).`);
}

async function dbDelete(config, path) {
  const response = await fetch(databasePath(config, path), { method: "DELETE" });
  if (!response.ok) throw new Error(`Firebase delete failed (${response.status}).`);
}

function sendError(res, error) {
  const status = Number(error.statusCode) || 500;
  return res.status(status).json({ error: error.message || "Internal server error" });
}

module.exports = {
  MAX_ASSET_BYTES,
  MAX_DURATION_SECONDS,
  setCors,
  parseBody,
  requiredEnv,
  authenticate,
  getDatabaseConfig,
  dbGet,
  dbPut,
  dbDelete,
  sendError,
};
