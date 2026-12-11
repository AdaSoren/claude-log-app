#!/usr/bin/env python3
"""POST a grokbot-signal JSON payload from stdin to the Grok Bot webhook that owns it.

Routing (config in ~/.config/claude-log-app/config.json, or webhooks.json next
to it if that file exists; secrets stay in separate secret files):

    "webhooks": {
      "bot-a": {"url": "https://...", "secretFile": "~/.config/claude-log-app/webhook.secret"},
      "bot-b": {"url": "https://...", "secretFile": "~/.config/claude-log-app/webhook.secret"}
    },
    "webhookFolderRoutes": [
      {"contains": "project-a", "bot": "bot-a"},
      {"contains": "project-b", "bot": "bot-b"}
    ],
    "defaultWebhookBot": "bot-a"

1. payload "bot" (case-insensitive) picks that bot's webhook.
2. Otherwise the first folder route whose "contains" is a substring of the
   payload "cwd" (case-insensitive) picks the bot.
3. Otherwise "defaultWebhookBot".

If the chosen bot has no URL configured, nothing is sent (exit 0). If no
webhooks are configured at all, the single-webhook behaviour is used: the URL
from $GROKBOT_WEBHOOK_URL or ~/.config/claude-log-app/webhook.url, signed with
~/.config/claude-log-app/webhook.secret. If the URL, the secret or the input is
missing, it exits quietly without sending.
Add --dry-run to print the chosen bot instead of posting (reads stdin).
"""
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.request

CONFIG_DIR = os.path.expanduser(os.environ.get("CLAUDE_LOG_APP_CONFIG_DIR") or "~/.config/claude-log-app")
LEGACY_URL_PATH = os.path.join(CONFIG_DIR, "webhook.url")
LEGACY_SECRET = os.path.join(CONFIG_DIR, "webhook.secret")


def legacy_url() -> str:
    url = os.environ.get("GROKBOT_WEBHOOK_URL", "").strip()
    if url:
        return url
    try:
        with open(LEGACY_URL_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_routes() -> dict:
    routes = _load_json(os.path.join(CONFIG_DIR, "webhooks.json"))
    if not routes:
        routes = _load_json(os.path.join(CONFIG_DIR, "config.json"))
    return routes


def choose_bot(payload: dict, routes: dict):
    """(bot name or "", reason)."""
    bot = str(payload.get("bot") or "").strip().lower()
    if bot:
        return bot, "bot field"
    cwd = str(payload.get("cwd") or "").lower()
    for rule in routes.get("webhookFolderRoutes") or []:
        if not isinstance(rule, dict):
            continue
        needle = str(rule.get("contains") or "").lower()
        if needle and cwd and needle in cwd:
            return str(rule.get("bot") or "").strip().lower(), f"folder contains {rule.get('contains')}"
    default = str(routes.get("defaultWebhookBot") or "").strip().lower()
    return default, "default" if default else "none"


def target_for(bot: str, routes: dict):
    """(url, secret path) or (None, None) if this bot has no webhook."""
    hooks = routes.get("webhooks")
    if isinstance(hooks, dict) and hooks:
        for name, spec in hooks.items():
            if str(name).strip().lower() != bot:
                continue
            if isinstance(spec, str):
                spec = {"url": spec}
            if not isinstance(spec, dict):
                return None, None
            url = str(spec.get("url") or "").strip()
            secret = os.path.expanduser(str(spec.get("secretFile") or LEGACY_SECRET))
            return (url, secret) if url else (None, None)
        return None, None
    # No per-bot webhooks configured: single webhook.
    return legacy_url(), LEGACY_SECRET


def post(url: str, secret_path: str, body: bytes) -> int:
    try:
        with open(secret_path, "r", encoding="utf-8") as f:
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


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    body = sys.stdin.buffer.read().strip()
    if not body:
        return 0
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}
    routes = load_routes()
    hooks = routes.get("webhooks")
    if isinstance(hooks, dict) and hooks:
        bot, why = choose_bot(payload, routes)
        url, secret_path = target_for(bot, routes)
    else:
        bot, why = "(single)", "no per-bot webhooks configured"
        url, secret_path = target_for("", routes)
    if "--dry-run" in argv:
        print(json.dumps({"bot": bot, "reason": why, "would_send": bool(url)}))
        return 0
    if not url:
        return 0                      # no webhook for this bot: drop quietly
    return post(url, secret_path, body)


if __name__ == "__main__":
    sys.exit(main())
