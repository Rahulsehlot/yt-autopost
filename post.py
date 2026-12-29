import csv
import os
import sys
from datetime import datetime, timezone

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

CSV_PATH = "schedule.csv"
MAX_PER_RUN = 2
FIELDS = ["file", "title", "description", "tags", "publish_at", "status", "video_id", "error"]


def youtube():
    creds = Credentials(
        None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    return build("youtube", "v3", credentials=creds)


def upload(yt, row):
    body = {
        "snippet": {
            "title": row["title"][:100],
            "description": row["description"],
            "tags": [t.strip() for t in row["tags"].split(",") if t.strip()],
            "categoryId": "22",
        },
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(row["file"], chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"]


def main():
    with open(CSV_PATH, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    now = datetime.now(timezone.utc)
    due = []
    for r in rows:
        if r.get("status"):
            continue
        when = datetime.fromisoformat(r["publish_at"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when <= now:
            due.append(r)

    if not due:
        print("Nothing due.")
        return

    yt = youtube()
    for r in due[:MAX_PER_RUN]:
        try:
            r["video_id"] = upload(yt, r)
            r["status"] = "posted"
            r["error"] = ""
            print(f"Posted {r['file']} -> https://youtu.be/{r['video_id']}")
        except Exception as e:
            r["error"] = str(e)[:200].replace("\n", " ")
            print(f"FAILED {r['file']}: {e}", file=sys.stderr)

    with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows({k: r.get(k, "") for k in FIELDS} for r in rows)


if __name__ == "__main__":
    main()
