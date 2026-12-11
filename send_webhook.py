#!/usr/bin/env python3
"""POST a grokbot-signal JSON payload from stdin to the Grok Bot webhook."""
import hashlib
import hmac
import os
import sys
import time
import urllib.request

URL_PATH = os.path.expanduser("~/.config/claude-log-app/webhook.url")
SECRET_PATH = os.path.expanduser("~/.config/claude-log-app/webhook.secret")


def webhook_url() -> str:
    url = os.environ.get("GROKBOT_WEBHOOK_URL", "").strip()
    if url:
        return url
    try:
        with open(URL_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""

def main() -> int:
    body = sys.stdin.buffer.read().strip()
    url = webhook_url()
    if not body or not url:
        return 0
    try:
        with open(SECRET_PATH, "r", encoding="utf-8") as f:
            secret = f.read().strip()
    except OSError:
        return 0
    if not secret:
        return 0
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), (ts + ".").encode("utf-8") + body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Grokbot-Signature": f"t={ts},v1={sig}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return 0 if 200 <= resp.status < 300 else 1

if __name__ == "__main__":
    sys.exit(main())
