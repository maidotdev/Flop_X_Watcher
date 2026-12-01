#!/usr/bin/env python3
"""FLOP X watcher: checks @flop_labs posts and POSTs matching ones to a webhook.

Sources: 1) api.fxtwitter.com (free)
         2) X syndication timeline (free, often rate-limited)
         3) official X API v2 if X_BEARER_TOKEN is set.

Primary notify: one HTTP POST to WEBHOOK_URL with all new matching posts.
The request carries Authorization: Bearer <WEBHOOK_SECRET> and an HMAC of the raw body.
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
import tempfile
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
    try:
        user = requests.get(
            f"https://api.x.com/2/users/by/username/{ACCOUNT}", headers=h, timeout=30
        )
        user.raise_for_status()
        uid = user.json()["data"]["id"]
        r = requests.get(
            f"https://api.x.com/2/users/{uid}/tweets",
            headers=h,
            timeout=30,
            params={"max_results": 10, "tweet.fields": "created_at,note_tweet,in_reply_to_user_id"},
        )
        r.raise_for_status()
        data = r.json().get("data", [])
    except requests.RequestException:
        raise RuntimeError("x-api request failed") from None
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("x-api response was not usable") from None
    out = []
    for t in data:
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
    raise FetchError("all sources failed: " + "; ".join(errs))


class FetchError(RuntimeError):
    """Timeline source failed; scheduled jobs should log and exit 0, leaving state unchanged."""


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


def authorization_value(secret):
    """Return `Bearer <token>`, or "" when the secret has no token.

    A secret that already starts with "Bearer " is not double-prefixed.
    The scheme is always `Bearer`, even if the stored secret used a different case.
    """
    s = secret.strip()
    if s.lower().startswith("bearer "):
        s = s.split(None, 1)[1].strip()
    if not s:
        return ""
    return "Bearer " + s


def webhook_headers(raw):
    headers = {"Content-Type": "application/json; charset=utf-8"}
    secret = os.environ.get("WEBHOOK_SECRET")
    if not secret:
        return headers
    auth = authorization_value(secret)
    if not auth:
        return headers
    headers["Authorization"] = auth
    # Sign with the raw secret so the previous HMAC verifier still matches.
    sig = sign_body(raw, secret)
    headers["X-Signature"] = sig
    headers["X-Hub-Signature-256"] = "sha256=" + sig
    return headers


def post_webhook(posts, dry):
    """POST the batch. Return True only after a real 2xx response.

    A dry run prints the payload and returns False so nothing is marked seen.
    """
    payload = payload_for(posts)
    raw = encode_body(payload)
    headers = webhook_headers(raw)
    if dry:
        print("----- [DRY RUN] webhook payload -----")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if "Authorization" in headers:
            print("Authorization: Bearer <redacted>")
            print("X-Signature:", headers["X-Signature"])
            print("X-Hub-Signature-256:", headers["X-Hub-Signature-256"])
        else:
            print("Authorization: (WEBHOOK_SECRET not set, would omit auth headers)")
        print("--------------------------------------")
        return False
    url = os.environ.get("WEBHOOK_URL")
    if not url:
        raise RuntimeError("WEBHOOK_URL must be set (or use --dry-run)")
    if "Authorization" not in headers:
        raise RuntimeError("WEBHOOK_SECRET must be set")
    try:
        r = requests.post(
            url, data=raw, headers=headers, timeout=30, allow_redirects=False
        )
    except requests.RequestException:
        raise RuntimeError("Webhook request failed") from None
    if not 200 <= r.status_code < 300:
        # Status only. Response bodies have echoed the bearer token.
        raise RuntimeError(f"Webhook error {r.status_code}")
    return True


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
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            timeout=30,
            data={"chat_id": chat, "text": msg[:4096], "disable_web_page_preview": "true"},
        )
    except requests.RequestException:
        raise RuntimeError("Telegram request failed") from None
    if not r.ok:
        raise RuntimeError(f"Telegram error {r.status_code}")


def notify(posts, dry):
    """Send one webhook POST for the whole batch. Optionally also Telegram.

    Returns True only after a real 2xx webhook response. Telegram is optional:
    a Telegram failure must not undo a webhook delivery.
    """
    if not posts:
        return True
    delivered = post_webhook(posts, dry)
    if not delivered:
        return False
    if telegram_configured():
        for p in posts:
            try:
                send_telegram(fmt_telegram(p), dry)
            except Exception as e:
                print("telegram failed:", e, file=sys.stderr)
    return True


def load_state():
    """Return parsed state, or None when the file does not exist yet.

    A missing file is the first run. A present but unreadable file must fail
    the run instead of being treated as a first run, which would mark the
    current timeline seen without delivering it.
    """
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("seen"), list):
        raise RuntimeError("state.json must be an object with a seen list")
    return data


def save_state(st):
    st["seen"] = list(st["seen"])[-300:]
    st["last_id"] = str(st.get("last_id") or "0")
    directory = os.path.dirname(os.path.abspath(STATE_FILE)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=1)
            f.write("\n")
        os.replace(tmp, STATE_FILE)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _advance_last_id(st, posts):
    """Move last_id forward only through posts that are already in seen.

    Posts are walked oldest-first. The first id above the watermark that is
    not in seen stops the walk, so a failed delivery cannot be skipped by a
    newer post that was fetched in the same batch.
    """
    seen = set(st["seen"])
    current = int(st.get("last_id") or "0")
    for p in sorted(posts, key=lambda item: int(item["id"])):
        pid = int(p["id"])
        if pid <= current:
            continue
        if p["id"] not in seen:
            break
        current = pid
    st["last_id"] = str(current)


def check(dry=False, first_n=0, verbose=False):
    src, posts = fetch()
    if verbose:
        print(f"Source: {src}, {len(posts)} posts")
    st = load_state()
    if st is None:
        # First run: remember everything already on the timeline, do not flood.
        to_send = [full_text(p) for p in reversed([p for p in posts if relevant(p)][:first_n])]
        st = {"seen": [p["id"] for p in posts], "last_id": posts[0]["id"] if posts else "0"}
        if dry:
            if to_send:
                notify(to_send, True)
            if verbose:
                print("Dry run: state not updated.")
            return
        if to_send:
            notify(to_send, False)
        elif verbose:
            print("First run: marked existing posts as seen, nothing sent.")
        save_state(st)
        return
    st["seen"] = [str(x) for x in st["seen"]]
    st["last_id"] = str(st.get("last_id") or "0")
    before_seen = list(st["seen"])
    before_last = st["last_id"]
    seen = set(st["seen"])
    watermark = int(before_last)
    new = [p for p in posts if p["id"] not in seen and int(p["id"]) > watermark]
    matching = []
    skipped_ids = []
    for p in reversed(new):  # oldest first
        if relevant(p):
            matching.append(full_text(p))
        else:
            skipped_ids.append(p["id"])
            if verbose:
                print("skip (no keyword):", p["id"])
    if dry:
        if matching:
            notify(matching, True)
        elif verbose:
            print("No new matching posts, nothing sent.")
        if verbose:
            print("Dry run: state not updated.")
            print(f"{len(new)} new post(s), {len(matching)} matching")
        return
    if matching:
        # Raises unless the webhook returned 2xx. State is still the old file.
        notify(matching, False)
    elif verbose:
        print("No new matching posts, nothing sent.")
    st["seen"] = list(st["seen"]) + skipped_ids + [p["id"] for p in matching]
    _advance_last_id(st, posts)
    if st["seen"] != before_seen or st["last_id"] != before_last:
        save_state(st)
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
        tok = os.environ.get("TELEGRAM_BOT_TOKEN")
        if not tok:
            sys.exit("TELEGRAM_BOT_TOKEN must be set")
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{tok}/getUpdates",
                timeout=30,
            ).json()
        except requests.RequestException:
            sys.exit("Telegram request failed")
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
        except FetchError as e:
            print("check failed (fetch):", e, file=sys.stderr)
            print("Leaving state unchanged.", file=sys.stderr)
            if not a.loop:
                sys.exit(0)
        except Exception as e:
            print("check failed:", e, file=sys.stderr)
            if not a.loop:
                sys.exit(1)
        if not a.loop:
            break
        time.sleep(a.interval * 60)


if __name__ == "__main__":
    main()
