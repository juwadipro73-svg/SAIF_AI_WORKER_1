"""Write the stable AI self-healing failure payload to Firebase RTDB."""
import json
import os
import sys
import time
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from error_utils import actionable_log, error_summary, sanitize


def main():
    base = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
    secret = os.environ["FIREBASE_DB_SECRET"].strip()
    user_id = os.environ["USER_ID"].strip()
    job_id = os.environ["JOB_ID"].strip()
    path = "/".join(quote(part, safe="") for part in ("jobs", user_id, job_id))
    error_log = actionable_log()
    payload = {
        "status": "failed",
        "error_summary": error_summary(error_log),
        "error_log": error_log,
        "updated_at": int(time.time()),
    }
    request = Request(
        f"{base}/{path}.json?{urlencode({'auth': secret})}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="PATCH",
    )
    with urlopen(request, timeout=20):
        pass
    print("Failure details recorded for job.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never print request URLs or server responses: they may contain secrets.
        print("Could not record failure details:", sanitize(exc), file=sys.stderr)
        sys.exit(1)
