const {
  MAX_ASSET_BYTES,
  setCors,
  parseBody,
  requiredEnv,
  authenticate,
  sendError,
} = require("../lib/api-shared");

module.exports = async (req, res) => {
  setCors(res);
  if (req.method === "OPTIONS") return res.status(200).end();
  if (req.method !== "POST") {
    return res.status(405).json({ error: "Sirf POST request allowed hai." });
  }

  try {
    await authenticate(req);
    const body = parseBody(req);
    const filename = typeof body.filename === "string" ? body.filename.trim() : "";
    const mimeType = typeof body.mimeType === "string" ? body.mimeType.trim() : "";
    const sizeBytes = Number(body.sizeBytes);

    if (!filename || filename.length > 255 || /[\\/\u0000-\u001f]/.test(filename)) {
      return res.status(400).json({ error: "A valid filename (up to 255 characters) is required." });
    }
    if (!mimeType || mimeType.length > 255 || !Number.isSafeInteger(sizeBytes) || sizeBytes <= 0) {
      return res.status(400).json({ error: "Valid mimeType and positive integer sizeBytes are required." });
    }
    if (sizeBytes > MAX_ASSET_BYTES) {
      return res.status(413).json({ error: "File exceeds 200 MB cloud limit; use local processing" });
    }

    const clientId = requiredEnv("GDRIVE_CLIENT_ID");
    const clientSecret = requiredEnv("GDRIVE_CLIENT_SECRET");
    const refreshToken = requiredEnv("GDRIVE_REFRESH_TOKEN");
    const folderId = requiredEnv("GDRIVE_FOLDER_ID");

    const tokenResponse = await fetch("https://oauth2.googleapis.com/token", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        client_id: clientId,
        client_secret: clientSecret,
        refresh_token: refreshToken,
        grant_type: "refresh_token",
      }),
    });
    const tokenData = await tokenResponse.json().catch(() => ({}));
    if (!tokenResponse.ok || !tokenData.access_token) {
      const error = new Error("Google Drive authentication failed.");
      error.statusCode = 502;
      throw error;
    }

    const sessionResponse = await fetch(
      "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true&fields=id",
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${tokenData.access_token}`,
          "Content-Type": "application/json; charset=UTF-8",
          "X-Upload-Content-Type": mimeType,
          "X-Upload-Content-Length": String(sizeBytes),
        },
        body: JSON.stringify({ name: filename, parents: [folderId] }),
      }
    );
    if (!sessionResponse.ok) {
      const error = new Error("Google Drive upload session could not be created.");
      error.statusCode = 502;
      throw error;
    }

    const uploadUrl = sessionResponse.headers.get("location");
    if (!uploadUrl) {
      const error = new Error("Google Drive did not return an upload session URL.");
      error.statusCode = 502;
      throw error;
    }
    return res.status(200).json({ uploadUrl, folderId });
  } catch (error) {
    return sendError(res, error);
  }
};
