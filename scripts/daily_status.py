"""Ghi trạng thái một lượt chạy daily crawl lên Firebase Realtime Database.

run_daily.sh gọi file này sau mỗi lượt. Nó ghi 2 node:

    anime/_daily/last              lượt gần nhất
    anime/_daily/<YYYY-MM-DD>      lượt của ngày đó

mỗi node: {ts, ok, ids_ok, ids_failed, reason, log_url}

Nhờ vậy lỗi xảy ra trên máy người dùng vẫn đọc lại được từ xa (REST:
https://r3fire.firebaseio.com/anime/_daily/last.json), không chết cùng cái log
trên máy. Key và token KHÔNG bao giờ nằm trong node, chỉ đi trong header.

    uv run python daily_status.py --ok --ids-ok 6 --ids-failed 0
    uv run python daily_status.py --failed --ids-ok 5 --ids-failed 1 \\
        --reason "exit 1" --log-file logs/2026-12-17.log

Ghi được thì không in gì. Ghi hỏng thì in một dòng ra stderr và thoát 3 — im lặng
mới là cái nguy hiểm.
"""

import argparse
import base64
import datetime as dt
import json
import os
import sys
import time

DB_URL = "https://r3fire.firebaseio.com"
BUCKET = "r3fire.appspot.com"
KEYFILE = "r3fire.json"


def _token(keyfile=KEYFILE):
    """Access token từ service account, scope đủ cho RTDB + Storage."""
    import requests
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    if not os.path.exists(keyfile):
        raise RuntimeError(f"thiếu {keyfile} trong {os.getcwd()}")

    sa = json.load(open(keyfile))
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": sa["client_email"],
        "scope": ("https://www.googleapis.com/auth/firebase.database "
                  "https://www.googleapis.com/auth/devstorage.read_write"),
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }

    def b64(d):
        raw = json.dumps(d, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    signing_input = f"{b64(header)}.{b64(claims)}".encode()
    key = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    jwt = signing_input.decode() + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()

    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
              "assertion": jwt},
        timeout=20,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def upload_log(path, name, tok, bucket=BUCKET):
    """Đẩy log lên Storage, trả URL tải được (token trong metadata)."""
    import urllib.parse
    import uuid
    import requests

    obj = name.lstrip("/")
    with open(path, "rb") as f:
        r = requests.post(
            f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
            params={"uploadType": "media", "name": obj},
            headers={"Authorization": f"Bearer {tok}",
                     "Content-Type": "text/plain; charset=utf-8"},
            data=f, timeout=60,
        )
    r.raise_for_status()
    dl = str(uuid.uuid4())
    r = requests.patch(
        "https://storage.googleapis.com/storage/v1/b/" + bucket + "/o/"
        + urllib.parse.quote(obj, safe=""),
        headers={"Authorization": f"Bearer {tok}"},
        json={"metadata": {"firebaseStorageDownloadTokens": dl}},
        timeout=20,
    )
    r.raise_for_status()
    return (f"https://firebasestorage.googleapis.com/v0/b/{bucket}/o/"
            + urllib.parse.quote(obj, safe="") + f"?alt=media&token={dl}")


def put(node, record, tok):
    import requests

    r = requests.put(f"{DB_URL}/{node}.json",
                     headers={"Authorization": f"Bearer {tok}"},
                     json=record, timeout=20)
    r.raise_for_status()


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--ok", action="store_true", help="lượt chạy không lỗi")
    g.add_argument("--failed", action="store_true", help="lượt chạy có lỗi")
    ap.add_argument("--ids-ok", type=int, default=0)
    ap.add_argument("--ids-failed", type=int, default=0)
    ap.add_argument("--reason", default="")
    ap.add_argument("--log-file", default="")
    ap.add_argument("--date", default=dt.date.today().isoformat())
    ap.add_argument("--keyfile", default=KEYFILE)
    a = ap.parse_args()

    ok = bool(a.ok)
    try:
        tok = _token(a.keyfile)
        log_url = ""
        if not ok and a.log_file and os.path.exists(a.log_file):
            try:
                log_url = upload_log(a.log_file, f"logs/{a.date}.log", tok)
            except Exception as e:
                print(f"[daily_status] không đẩy được log: {e}", file=sys.stderr)
        rec = {
            "ts": int(time.time()),
            "ok": ok,
            "ids_ok": a.ids_ok,
            "ids_failed": a.ids_failed,
            "reason": (a.reason or "")[:500],
            "log_url": log_url,
        }
        put("anime/_daily/last", rec, tok)
        put(f"anime/_daily/{a.date}", rec, tok)
    except Exception as e:
        print(f"[daily_status] KHÔNG ghi được trạng thái: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
