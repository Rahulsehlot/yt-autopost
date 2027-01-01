import csv
import io
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

CSV_PATH = "schedule.csv"
MAX_PER_RUN = 6
FIELDS = ["file", "title", "description", "tags", "publish_at", "status", "video_id", "error", "channel"]
_clients = {}
STATE_PATH = Path("posted-drive.json")
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"


def youtube(channel):
    if channel not in _clients:
        _clients[channel] = build_client(channel)
    return _clients[channel]


def build_client(channel):
    creds = Credentials(
        None,
        refresh_token=(
            os.environ.get("YT_REFRESH_TOKEN") if channel == "1"
            else (os.environ.get("YT_REFRESH_TOKEN_2") or os.environ.get("YT_REFRESH_TOKEN_1")) if channel == "2"
            else os.environ.get(f"YT_REFRESH_TOKEN_{channel}")
       ), 
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    if not creds.refresh_token:
        raise ValueError(f"Missing YouTube refresh token for channel {channel}")
    return build("youtube", "v3", credentials=creds)


def upload(yt, row):
    body = {
        "snippet": {
            "title": row["title"][:100],
            "description": row["description"],
            "tags": [t.strip() for t in row.get("tags", "").split(",") if t.strip()],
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


def drive_client():
    creds = Credentials(
        None,
        refresh_token=os.environ["DRIVE_REFRESH_TOKEN"],
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
        scopes=[DRIVE_SCOPE],
    )
    return build("drive", "v3", credentials=creds)


def download_drive(drive, file_id, destination, *, export_csv=False):
    if export_csv:
        request = drive.files().export_media(fileId=file_id, mimeType="text/csv")
    else:
        request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    downloader = MediaIoBaseDownload(destination, request, chunksize=8 * 1024 * 1024)
    done = False
    while not done:
        _, done = downloader.next_chunk()


def save_state(state):
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(STATE_PATH)


def drive_main(csv_id):
    drive = drive_client()
    metadata = drive.files().get(
        fileId=csv_id, fields="mimeType", supportsAllDrives=True
    ).execute()
    mime_type = metadata["mimeType"]
    content = io.BytesIO()
    if mime_type == "application/vnd.google-apps.spreadsheet":
        download_drive(drive, csv_id, content, export_csv=True)
    elif mime_type.startswith("application/vnd.google-apps."):
        raise ValueError("Schedule must be a Google Sheet or an uploaded CSV file")
    else:
        download_drive(drive, csv_id, content)
    reader = csv.DictReader(io.StringIO(content.getvalue().decode("utf-8-sig")))
    required = {"id", "drive_file_id", "title", "description", "publish_at", "channel"}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError(f"Drive CSV requires columns: {', '.join(sorted(required))}")

    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
    if not isinstance(state, dict):
        raise ValueError("Invalid Drive posting record")
    now = datetime.now(timezone.utc)
    due = []
    seen = set()
    review = []
    for row in reader:
        entry_id = row["id"].strip()
        if not entry_id or entry_id in seen:
            raise ValueError("Every CSV row must have a unique, nonempty id")
        seen.add(entry_id)
        row["channel"] = row["channel"].strip()
        if row["channel"] not in {"1", "2"}:
            raise ValueError(f"{entry_id}: channel must be 1 or 2")
        if not row["drive_file_id"].strip() or not row["title"].strip():
            raise ValueError(f"{entry_id}: missing file ID or title")
        when = datetime.fromisoformat(row["publish_at"])
        if when.tzinfo is None:
            raise ValueError(f"{entry_id}: publish_at must include a time zone")
        previous = state.get(entry_id)
        if previous:
            if (previous["drive_file_id"] != row["drive_file_id"]
                    or previous["channel"] != row["channel"]):
                raise ValueError(f"{entry_id}: cannot reuse an ID for another file/channel")
            if previous["status"] == "posted":
                continue
            review.append(entry_id)
            continue
        if when <= now:
            due.append(row)

    if review:
        raise RuntimeError(f"Review uncertain uploads before continuing: {', '.join(review)}")
    if not due:
        print("Nothing due in Drive.")
        return
    due.sort(key=lambda r: datetime.fromisoformat(r["publish_at"]))
    for row in due[:MAX_PER_RUN]:
        entry_id = row["id"].strip()
        with TemporaryDirectory() as folder:
            row["file"] = str(Path(folder) / "video.mp4")
            with open(row["file"], "wb") as target:
                download_drive(drive, row["drive_file_id"], target)
            yt = youtube(row["channel"])
            state[entry_id] = {
                "status": "uploading",
                "drive_file_id": row["drive_file_id"],
                "channel": row["channel"],
            }
            save_state(state)
            try:
                video_id = upload(yt, row)
            except Exception:
                state[entry_id]["status"] = "needs_review"
                save_state(state)
                raise
            state[entry_id].update(status="posted", video_id=video_id)
            save_state(state)
            print(f"Posted {entry_id} -> https://youtu.be/{video_id}")


def main():
    csv_id = os.environ.get("DRIVE_SCHEDULE_FILE_ID", "").strip()
    if csv_id:
        drive_main(csv_id)
        return
    with open(CSV_PATH, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if "file" not in (reader.fieldnames or []):
            raise ValueError("Drive-format CSV requires DRIVE_SCHEDULE_FILE_ID and Drive authorization")
        rows = list(reader)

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

    for r in due[:MAX_PER_RUN]:
        try:
            channel = (r.get("channel") or "1").strip()
            r["channel"] = channel
            r["video_id"] = upload(youtube(channel), r)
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
