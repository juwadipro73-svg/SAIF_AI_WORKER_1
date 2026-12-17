"""Best-effort cleanup for worker-owned staging uploads, never arbitrary user files."""
import json
import os
import pathlib
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import requests
from error_utils import register_secret, sanitize
from unlock_job import _request, _output_file_ids, _valid_drive_id

JOURNAL = pathlib.Path("work/drive-staging.json")


def remember(file_id):
    JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    JOURNAL.write_text(json.dumps([file_id]), encoding="utf-8")


def forget():
    JOURNAL.unlink(missing_ok=True)


def _referenced_ids(value):
    """Conservatively retain IDs and Drive URLs found anywhere in job records."""
    ids = set()
    if isinstance(value, dict):
        for item in value.values():
            ids.update(_referenced_ids(item))
    elif isinstance(value, list):
        for item in value:
            ids.update(_referenced_ids(item))
    elif isinstance(value, str):
        candidate = _valid_drive_id(value)
        if candidate:
            ids.add(candidate)
        parsed = urlparse(value)
        if parsed.hostname in ("drive.google.com", "www.googleapis.com"):
            for candidate in parse_qs(parsed.query).get("id", []):
                if _valid_drive_id(candidate):
                    ids.add(candidate)
            match = re.search(r"/(?:file/d|files)/([A-Za-z0-9_-]{10,})", parsed.path)
            if match:
                ids.add(match.group(1))
    return ids


def _protected_jobs(jobs):
    """Protect results and media references; terminal disposable archives may expire."""
    if jobs is None:
        return set()
    if not isinstance(jobs, dict):
        raise ValueError("Invalid Firebase jobs data; refusing Drive sweep.")
    archive_keys = {"input_file_id", "inputFileId", "sourceZipFileId", "source_zip_file_id",
                    "uploadedArchiveId", "uploaded_archive_id", "archiveFileId", "archive_file_id",
                    "bundleFileId", "bundle_file_id"}
    protected = set()
    for user_jobs in jobs.values():
        if not isinstance(user_jobs, dict):
            raise ValueError("Invalid Firebase jobs data; refusing Drive sweep.")
        for job in user_jobs.values():
            if not isinstance(job, dict):
                raise ValueError("Invalid Firebase job record; refusing Drive sweep.")
            if str(job.get("status", "")).lower() not in ("completed", "failed", "cancelled", "canceled"):
                protected.update(_referenced_ids(job))
                continue
            filtered = {key: value for key, value in job.items() if key not in archive_keys}
            payload = filtered.get("payload")
            if isinstance(payload, dict):
                filtered["payload"] = {key: value for key, value in payload.items() if key not in archive_keys}
            protected.update(_referenced_ids(filtered))
            protected.update(_output_file_ids(job))
    return protected


def _legacy_intermediate(name):
    """Recognize legacy worker names; never infer ownership from extension alone."""
    name = str(name or "").lower()
    if name in ("audio_mixed.wav", "concat.txt", "joined.mp4", "bundle.zip", "input.zip"):
        return True
    stem, ext = os.path.splitext(name)
    if ext not in (".wav", ".html", ".mp4", ".zip"):
        return False
    return bool(re.search(r"(?:^|[-_.])(temp(?:orary)?|tmp|intermediate|trim|clip|scene|beat|motion|input|bundle)(?:$|[-_.0-9])", stem))


def cleanup():
    try:
        token_response = requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": os.environ["GDRIVE_CLIENT_ID"].strip(),
            "client_secret": os.environ["GDRIVE_CLIENT_SECRET"].strip(),
            "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
            "grant_type": "refresh_token",
        }, timeout=20)
        token_response.raise_for_status()
        token = token_response.json()["access_token"]
        register_secret(token)
        headers = {"Authorization": f"Bearer {token}"}
        ids = set()
        journal_ids = set(json.loads(JOURNAL.read_text(encoding="utf-8"))) if JOURNAL.exists() else set()
        # A timed-out Firebase write may actually have completed. Never remove a
        # published result, and leave the journal intact if its status is unknown.
        journal_checked = not journal_ids
        if journal_ids:
            try:
                _, body = _request("GET", f"jobs/{os.environ['USER_ID'].strip()}/{os.environ['JOB_ID'].strip()}")
                job = json.loads(body.decode("utf-8") or "null") or {}
                published = _output_file_ids(job) if job.get("status") == "completed" else set()
                ids.update(journal_ids - published)
                journal_checked = True
            except Exception as exc:
                print("Could not verify output publication; retaining staging journal:", sanitize(exc), file=sys.stderr)
        folder = os.environ.get("GDRIVE_FOLDER_ID", "").strip()
        try:
            if folder:
                # Fail closed if job records cannot be read: finals and sources
                # from other jobs must never be mistaken for orphaned files.
                _, body = _request("GET", "jobs")
                protected = _protected_jobs(json.loads(body.decode("utf-8") or "null"))
                cutoff = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
                safe_folder = folder.replace("\\", "\\\\").replace("'", "\\'")
                query = (f"'{safe_folder}' in parents and trashed = false "
                         f"and createdTime < '{cutoff}' and modifiedTime < '{cutoff}'")
                page = None
                while True:
                    params = {"q": query, "fields": "nextPageToken,files(id,name,appProperties,mimeType)",
                              "pageSize": 100, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
                    if page:
                        params["pageToken"] = page
                    response = requests.get("https://www.googleapis.com/drive/v3/files", headers=headers,
                                            params=params, timeout=20)
                    response.raise_for_status()
                    data = response.json()
                    for item in data.get("files", []):
                        file_id = item["id"]
                        tagged = (item.get("appProperties") or {}).get("saif_worker_staging") == "true"
                        if (file_id not in protected and (journal_checked or file_id not in journal_ids)
                                and item.get("mimeType") != "application/vnd.google-apps.folder"
                                and (tagged or _legacy_intermediate(item.get("name")))):
                            ids.add(file_id)
                    page = data.get("nextPageToken")
                    if not page:
                        break
        except Exception as exc:
            print("Staging sweep skipped:", sanitize(exc), file=sys.stderr)
        failed = []
        for file_id in ids:
            response = requests.delete("https://www.googleapis.com/drive/v3/files/" + requests.utils.quote(file_id, safe=""),
                                       headers=headers, params={"supportsAllDrives": "true"}, timeout=20)
            if not response.ok and response.status_code != 404:
                failed.append(file_id)
        if failed:
            print("Some worker staging files could not be deleted.", file=sys.stderr)
        elif journal_checked and JOURNAL.exists():
            forget()
    except Exception as exc:
        print("Worker staging cleanup skipped:", sanitize(exc), file=sys.stderr)


if __name__ == "__main__":
    cleanup()
