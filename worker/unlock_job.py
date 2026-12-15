"""Remove a user's active-job lock regardless of worker outcome."""
import os
import sys

import requests

from error_utils import sanitize


def main():
    base = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
    secret = os.environ["FIREBASE_DB_SECRET"].strip()
    user_id = requests.utils.quote(os.environ["USER_ID"].strip(), safe="")
    response = requests.delete(
        f"{base}/users/{user_id}/active_job.json",
        params={"auth": secret},
        timeout=20,
    )
    response.raise_for_status()
    print("Active-job lock cleared.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Could not clear active-job lock:", sanitize(exc), file=sys.stderr)
        sys.exit(1)
