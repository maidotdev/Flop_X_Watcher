#!/usr/bin/env python3
"""FLOP X watcher: checks @flop_labs posts and POSTs matching ones to a webhook.

Sources: 1) api.fxtwitter.com (free)
         2) X syndication timeline (free, often rate-limited)
         3) official X API v2 if X_BEARER_TOKEN is set.

Primary notify: one HTTP POST to WEBHOOK_URL with all new matching posts.
Optional: also send Telegram if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set.
Sends nothing when there are no new matching posts.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests

# ---------------- CONFIG ----------------
ACCOUNT = os.environ.get("WATCH_ACCOUNT", "flop_labs")
FORWARD_ALL = os.environ.get("FORWARD_ALL", "0") == "1"
INCLUDE_REPLIES = os.environ.get("INCLUDE_REPLIES", "0") == "1"
KEYWORDS = [
    "testnet", "airdrop", "voucher", "point", "earn", "reward", "scoring", "score",
    "snapshot", "leaderboard", "faucet", "agent", "miner", "mining", "validator",
    "mainnet", "cli", "sdk", "gateway", "session", "compute", "block", "deadline",
    "rule", "season", "genesis", "stake", "token", "claim", "eligib", "update", "release",
]
MAX_CHARS = 3500
STATE_FILE = os.environ.get(
    "STATE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"),
)
LAGOS = timezone(timedelta(hours=1))
UA = {"User-Agent": "Mozilla/5.0 (flop-x-watcher)"}
# ----------------------------------------


def _post(id_, text, ts, reply=False, rt=False):
    return {"id": str(id_), "text": text or "", "ts": int(ts), "reply": reply, "repost": rt}


def http_get(url, retries=5, treat_empty_404=False):
    """GET with retries. fxtwitter often returns a brief 404/500; syndication often 429s."""
    last = None
    for i in range(retries):
        try:
            r = requests.get(url, headers=UA, timeout=30)
        except requests.RequestException as e:
            last = e
            time.sleep(1.5 * (i + 1))
            continue
        retryable = r.status_code in (404, 429, 500, 502, 503)
        if treat_empty_404 and r.status_code == 404:
            retryable = True
        if r.ok:
            return r
        last = r
        if retryable and i < retries - 1:
            time.sleep(1.5 * (i + 1))
            continue
        r.raise_for_status()
    if isinstance(last, requests.Response):
        last.raise_for_status()
    raise last


def fetch_fxtwitter():
    r = http_get(
        f"https://api.fxtwitter.com/2/profile/{ACCOUNT}/statuses",
        treat_empty_404=True,
    )
    if r.status_code == 404 or not r.json().get("results"):
        raise RuntimeError("fxtwitter: empty or 404 after retries")
    out = []
    for s in r.json().get("results", []):
        if s.get("type") != "status":
            continue
        if (s.get("author") or {}).get("screen_name", "").lower() != ACCOUNT.lower():
            continue
        out.append(
            _post(
                s["id"],
                s.get("text"),
                s.get("created_timestamp", 0),
                reply=bool(s.get("replying_to")),
                rt=bool(s.get("reposted_by")),
            )
        )
    return out


def fetch_syndication():
    r = http_get(
        f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{ACCOUNT}"
    )
    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        r.text,
        re.S,
    )
    if not m:
        raise RuntimeError("syndication: no __NEXT_DATA__")
    data = json.loads(m.group(1))
    out = []
    for e in data["props"]["pageProps"]["timeline"]["entries"]:
        t = (e.get("content") or {}).get("tweet")
        if not t:
            continue
        ts = datetime.strptime(t["created_at"], "%a %b %d %H:%M:%S %z %Y").timestamp()
        out.append(
            _post(
                t["id_str"],
                t.get("full_text") or t.get("text"),
                ts,
                reply=bool(t.get("in_reply_to_status_id_str")),
            )
        )
    return out


def fetch_xapi():
    tok = os.environ.get("X_BEARER_TOKEN")
    if not tok:
        raise RuntimeError("no X_BEARER_TOKEN")
    h = {"Authorization": f"Bearer {tok}"}
    u = requests.get(
        f"https://api.x.com/2/users/by/username/{ACCOUNT}", headers=h, timeout=30
    ).json()["data"]["id"]
    r = requests.get(
        f"https://api.x.com/2/users/{u}/tweets",
        headers=h,
        timeout=30,
        params={"max_results": 10, "tweet.fields": "created_at,note_tweet,in_reply_to_user_id"},
    )
    r.raise_for_status()
    out = []
    for t in r.json().get("data", []):
        text = (t.get("note_tweet") or {}).get("text") or t["text"]
        ts = datetime.fromisoformat(t["created_at"].replace("Z", "+00:00")).timestamp()
        out.append(_post(t["id"], text, ts, reply=bool(t.get("in_reply_to_user_id"))))
    return out


def full_text(p):
    """Fetch full text of a long post by id via fxtwitter (fallback sources may truncate)."""
    try:
        r = requests.get(
            f"https://api.fxtwitter.com/{ACCOUNT}/status/{p['id']}",
            headers=UA,
            timeout=30,
        )
        t = r.json().get("tweet", {}).get("text")
        if t and len(t) > len(p["text"]):
            p["text"] = t
    except Exception:
        pass
    return p


def fetch():
    sources = [("x-api", fetch_xapi)] if os.environ.get("X_BEARER_TOKEN") else []
    sources += [("fxtwitter", fetch_fxtwitter), ("syndication", fetch_syndication)]
    errs = []
    for name, fn in sources:
        try:
            posts = fn()
            if posts:
                posts = [
                    p
                    for p in posts
                    if not p["repost"] and (INCLUDE_REPLIES or not p["reply"])
                ]
                posts.sort(key=lambda p: int(p["id"]), reverse=True)
                return name, posts
            errs.append(f"{name}: empty")
        except Exception as e:
            errs.append(f"{name}: {e}")
    raise RuntimeError("all sources failed: " + "; ".join(errs))


def matched_keywords(p):
    t = p["text"].lower()
    return [k for k in KEYWORDS if re.search(r"\b" + re.escape(k), t)]


def relevant(p):
    if FORWARD_ALL:
        return True
    return bool(matched_keywords(p))


def payload_for(posts):
    items = []
    for p in posts:
        items.append(
            {
                "id": p["id"],
                "url": f"https://x.com/{ACCOUNT}/status/{p['id']}",
                "created_at_utc": datetime.fromtimestamp(p["ts"], timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "text": p["text"],
                "matched_keywords": matched_keywords(p),
            }
        )
    return {"source": "flop_labs_x_watcher", "posts": items}


def encode_body(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sign_body(raw, secret):
    return hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def post_webhook(posts, dry):
    payload = payload_for(posts)
    raw = encode_body(payload)
    if dry:
        print("----- [DRY RUN] webhook payload -----")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        secret = os.environ.get("WEBHOOK_SECRET")
        if secret:
            print("X-Hub-Signature-256: sha256=" + sign_body(raw, secret))
        else:
            print("X-Hub-Signature-256: (WEBHOOK_SECRET not set, would omit header)")
        print("--------------------------------------")
        return
    url = os.environ.get("WEBHOOK_URL")
    if not url:
        sys.exit("WEBHOOK_URL must be set (or use --dry-run)")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    secret = os.environ.get("WEBHOOK_SECRET")
    if secret:
        headers["X-Hub-Signature-256"] = "sha256=" + sign_body(raw, secret)
    r = requests.post(url, data=raw, headers=headers, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Webhook error {r.status_code}: {r.text[:200]}")


def fmt_telegram(p):
    when = datetime.fromtimestamp(p["ts"], LAGOS).strftime("%a %d %b %Y, %I:%M %p WAT")
    text = p["text"] if len(p["text"]) <= MAX_CHARS else p["text"][:MAX_CHARS].rsplit(" ", 1)[0] + " …"
    return f"New @{ACCOUNT} post ({when})\n\n{text}\n\nhttps://x.com/{ACCOUNT}/status/{p['id']}"


def telegram_configured():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send_telegram(msg, dry):
    if dry:
        print("----- [DRY RUN] Telegram message -----\n" + msg + "\n--------------------------------------")
        return
    tok, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(
        f"https://api.telegram.org/bot{tok}/sendMessage",
        timeout=30,
        data={"chat_id": chat, "text": msg[:4096], "disable_web_page_preview": "true"},
    )
    if not r.ok:
        raise RuntimeError(f"Telegram error {r.status_code}: {r.text[:200]}")


def notify(posts, dry):
    """Send one webhook POST for the whole batch. Optionally also Telegram."""
    if not posts:
        return
    post_webhook(posts, dry)
    if telegram_configured():
        for p in posts:
            send_telegram(fmt_telegram(p), dry)


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return None


def save_state(st):
    st["seen"] = st["seen"][-300:]
    json.dump(st, open(STATE_FILE, "w"), indent=1)


def check(dry=False, first_n=0, verbose=False):
    src, posts = fetch()
    if verbose:
        print(f"Source: {src}, {len(posts)} posts")
    st = load_state()
    if st is None:
        # First run: remember everything already on the timeline, do not flood.
        to_send = [full_text(p) for p in reversed([p for p in posts if relevant(p)][:first_n])]
        st = {"seen": [p["id"] for p in posts], "last_id": posts[0]["id"] if posts else "0"}
        save_state(st)
        if to_send:
            notify(to_send, dry)
        elif verbose:
            print("First run: marked existing posts as seen, nothing sent.")
        return
    seen = set(st["seen"])
    new = [p for p in posts if p["id"] not in seen and int(p["id"]) > int(st.get("last_id", "0"))]
    matching = []
    for p in reversed(new):  # oldest first
        if relevant(p):
            matching.append(full_text(p))
        elif verbose:
            print("skip (no keyword):", p["id"])
        st["seen"].append(p["id"])
    if posts:
        st["last_id"] = str(max(int(st.get("last_id", "0")), int(posts[0]["id"])))
    save_state(st)
    if matching:
        notify(matching, dry)
    elif verbose:
        print("No new matching posts, nothing sent.")
    if verbose:
        print(f"{len(new)} new post(s), {len(matching)} matching")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="print the webhook payload instead of sending")
    ap.add_argument("--loop", action="store_true", help="keep running")
    ap.add_argument("--interval", type=int, default=15, help="minutes between checks in loop mode")
    ap.add_argument(
        "--first-run-send",
        type=int,
        default=0,
        metavar="N",
        help="on first run also send the latest N matching posts (batched into one POST)",
    )
    ap.add_argument("--list", type=int, metavar="N", help="just print latest N posts and exit")
    ap.add_argument("--get-chat-id", action="store_true", help="show chat ids that messaged your Telegram bot")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    if a.get_chat_id:
        r = requests.get(
            f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/getUpdates",
            timeout=30,
        ).json()
        for u in r.get("result", []):
            c = (u.get("message") or {}).get("chat") or {}
            print("chat id:", c.get("id"), c.get("username") or c.get("title"))
        if not r.get("result"):
            print("No messages yet: send /start to your bot in Telegram, then run again.")
        return
    if a.list:
        src, posts = fetch()
        print("Source:", src)
        for p in posts[: a.list]:
            when = datetime.fromtimestamp(p["ts"], LAGOS).strftime("%Y-%m-%d %H:%M WAT")
            print(f"{p['id']}  {when}  match={relevant(p)}  kw={matched_keywords(p)}  {p['text'][:90]!r}")
        return
    while True:
        try:
            check(a.dry_run, a.first_run_send, a.verbose or a.loop)
        except Exception as e:
            print("check failed:", e, file=sys.stderr)
            if not a.loop:
                sys.exit(1)
        if not a.loop:
            break
        time.sleep(a.interval * 60)


if __name__ == "__main__":
    main()
