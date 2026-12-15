"""Always remove the active-job lock and best-effort delete temporary input archives."""
import json
import os
import re
import sys
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen

from error_utils import register_secret, sanitize


def _request(method, path, *, data=None, headers=None, params=None, timeout=12):
    base = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
    secret = os.environ["FIREBASE_DB_SECRET"].strip()
    query = {"auth": secret}
    query.update(params or {})
    encoded = "/".join(quote(part, safe="") for part in path.split("/"))
    url = f"{base}/{encoded}.json?{urlencode(query)}"
    request_headers = dict(headers or {})
    body = data
    if isinstance(data, (dict, list)):
        body = json.dumps(data).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = Request(url, data=body, headers=request_headers, method=method)
    with urlopen(request, timeout=timeout) as response:
        return response.status, response.read()


def _valid_drive_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if re.fullmatch(r"[A-Za-z0-9_-]{10,}", value) else None


def _source_archive_id(job, payload, task_type):
    # These explicit fields denote disposable upload archives. Never consider
    # assets[*].fileId, audioFileId, or output IDs (they are retained source media).
    input_keys = (
        "input_file_id", "inputFileId", "sourceZipFileId", "source_zip_file_id",
        "uploadedArchiveId", "uploaded_archive_id", "archiveFileId", "archive_file_id",
    )
    for source in (payload, job):
        if isinstance(source, dict):
            for key in input_keys:
                identifier = _valid_drive_id(source.get(key))
                if identifier:
                    return identifier
    if str(task_type).lower() == "motion_graphics_render" and isinstance(payload, dict):
        bundle_id = _valid_drive_id(payload.get("bundleFileId") or payload.get("bundle_file_id"))
        if bundle_id:
            return bundle_id

    # Legacy apk tasks pass an uploaded archive as a Drive URL. Restrict URL
    # extraction to APK tasks so video inputs/assets are never removed.
    if str(task_type).lower() == "apk":
        source_url = str(payload.get("source_url") or job.get("source_url") or "")
        parsed = urlparse(source_url)
        hostname = (parsed.hostname or "").lower()
        if hostname.endswith("drive.google.com") or hostname == "www.googleapis.com":
            match = re.search(r"/file/d/([A-Za-z0-9_-]{10,})", parsed.path)
            if match:
                return match.group(1)
            query_id = parse_qs(parsed.query).get("id", [None])[0]
            return _valid_drive_id(query_id)
    return None


def _output_file_ids(job):
    ids = set()
    if not isinstance(job, dict):
        return ids
    for key in ("output_file_id", "outputFileId", "download_file_id", "downloadFileId"):
        identifier = _valid_drive_id(job.get(key))
        if identifier:
            ids.add(identifier)
    download_url = job.get("download_url") or job.get("downloadUrl")
    if isinstance(download_url, str):
        identifier = _valid_drive_id(parse_qs(urlparse(download_url).query).get("id", [None])[0])
        if identifier:
            ids.add(identifier)
    return ids


def _delete_temporary_source():
    try:
        user_id = os.environ["USER_ID"].strip()
        job_id = os.environ["JOB_ID"].strip()
        _, body = _request("GET", f"jobs/{user_id}/{job_id}")
        job = json.loads(body.decode("utf-8") or "null") or {}
        payload = job.get("payload") or {}
        task_type = job.get("task_type") or payload.get("task_type") or os.environ.get("TASK_TYPE", "")
        source_id = _source_archive_id(job, payload, task_type)
        if not source_id:
            print("No temporary source archive was identified; nothing to delete.")
            return
        if source_id in _output_file_ids(job):
            print("Input archive ID matches the job output; deletion skipped for safety.")
            return

        token_request = Request(
            "https://oauth2.googleapis.com/token",
            data=urlencode({
                "client_id": os.environ["GDRIVE_CLIENT_ID"].strip(),
                "client_secret": os.environ["GDRIVE_CLIENT_SECRET"].strip(),
                "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
                "grant_type": "refresh_token",
            }).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urlopen(token_request, timeout=12) as response:
            token_data = json.loads(response.read().decode("utf-8"))
        access_token = token_data["access_token"]
        register_secret(access_token)
        delete_request = Request(
            f"https://www.googleapis.com/drive/v3/files/{quote(source_id, safe='')}?supportsAllDrives=true",
            headers={"Authorization": f"Bearer {access_token}"},
            method="DELETE",
        )
        try:
            with urlopen(delete_request, timeout=12):
                pass
        except HTTPError as exc:
            if exc.code != 404:
                raise
            print("Temporary source archive was already absent; continuing cleanup.")
            return
        print("Temporary source archive deleted.")
    except Exception as exc:
        # Input deletion is deliberately non-fatal; active-job unlock still runs.
        print("Temporary source archive cleanup skipped:", sanitize(exc), file=sys.stderr)


def _unlock_user():
    user_id = os.environ["USER_ID"].strip()
    _request("DELETE", f"users/{user_id}/active_job")
    print("Active-job lock cleared.")


if __name__ == "__main__":
    _delete_temporary_source()
    try:
        _unlock_user()
    except Exception as exc:
        print("Could not clear active-job lock:", sanitize(exc), file=sys.stderr)
        sys.exit(1)
