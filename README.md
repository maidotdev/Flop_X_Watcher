# FLOP X watcher (free)

Checks the official **@flop_labs** X account and, when there is a new testnet or earnings post, sends it to a webhook (the bot that watches FLOP for you).

It's free to run: there's no paid X API and no paid server, and it never touches any wallet. It only calls the webhook when there is something new to report, so empty checks cost nothing on the bot side.

Where the posts come from: `api.fxtwitter.com` (free, public). If that fails, it tries X's public embed timeline. If you ever get an X API key, add it as the secret `X_BEARER_TOKEN` and the watcher will use it first.

## What you'll get from the bot

The bot will give you two values to paste into GitHub:

- `WEBHOOK_URL` — where the watcher sends new posts
- `WEBHOOK_SECRET` — sent as `Authorization: Bearer <WEBHOOK_SECRET>`, and used to sign the raw body (`X-Hub-Signature-256: sha256=<hex HMAC-SHA256>`, and `X-Signature` with the same hex)

Do not share these. They are not in this folder.

## Step 1 - Put the watcher on GitHub (recommended, free)

1. Sign in at github.com, click **New repository**, name it `flop-x-watcher`, choose **Private**, then click Create.
2. Click **uploading an existing file** and drag in everything from this folder, including the `.github` folder.
   (If the browser hides `.github`, create the file `.github/workflows/watch.yml` by hand with **Add file → Create new file** and paste its contents.)
3. Go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `WEBHOOK_URL` = the URL the bot gave you
   - `WEBHOOK_SECRET` = the webhook secret shown in the bot's "Flop Labs X post intake" routine panel
4. Go to **Settings → Actions → General → Workflow permissions** and choose **Read and write permissions**, then Save.
5. Open the **Actions** tab, enable workflows if GitHub asks, pick **FLOP X watcher**, then click **Run workflow**.
   The first run only remembers posts already on the timeline and sends nothing (so you are not flooded). After that it runs on its own every ~15 minutes and POSTs only when a new matching post appears.

How it works: each run checks the latest posts, and if any new ones match the testnet/earnings keywords, it sends them all in **one** webhook POST. It saves ids in `state.json` and commits that file back to the repo. Matching posts are saved only after the webhook returns a 2xx response, so a rejected delivery is retried instead of being dropped. Non-matching posts are saved without a delivery so they are not considered again.

To forward every @flop_labs post, not just matching ones: **Settings → Secrets and variables → Actions → Variables** and add `FORWARD_ALL` = `1`.
To change the keywords, edit the `KEYWORDS` list at the top of `watcher.py`.

Notes: private repos get 2,000 free Action minutes a month. Each run takes about 20-30 seconds, but GitHub rounds every run up to 1 minute, so a run every 15 minutes uses about 2,900 minutes a month, which is over the free limit.
Pick one:
- make the repo **Public** (unlimited free minutes; nothing secret is in the code, and your webhook values stay safe in Secrets), or
- change the cron line in `watch.yml` to `*/30 * * * *` (about 1,450 minutes a month).

GitHub turns off scheduled workflows after 60 days with no repo activity. The state commits usually count as activity, but if runs stop, press "Enable workflow" again.

The free post source (fxtwitter) is a public community API. It sometimes returns a brief 404 or 500; the script retries automatically. GitHub's runners can usually reach it, but a datacenter IP could be blocked later. If the webhook rejects a post, the run fails and GitHub emails you. If every free post source fails, the run logs the error and stays green. The X syndication fallback is often rate-limited, so it is only a backup.

## Option B - Your Windows laptop

1. Install Python from python.org and tick "Add to PATH" during setup.
2. In the folder, run: `pip install -r requirements.txt`
3. Test it: `python watcher.py --list 5`, then `python watcher.py --dry-run`
4. Keep it running in a window. In Command Prompt:

       set WEBHOOK_URL=...
       set WEBHOOK_SECRET=...
       python watcher.py --loop --interval 15

   Or use Task Scheduler to run `python watcher.py` every 15 minutes, with those two variables set as user environment variables.
   It only works while the laptop is on.

## Option C - PythonAnywhere (free)

Upload the files, open a Bash console, and run `pip install --user requests`. Free accounts only reach "allowlisted" sites, and `api.fxtwitter.com` may be blocked, so test with `python watcher.py --list 5` first. Free accounts also get only one daily scheduled task, so GitHub Actions is the better choice.

## Optional: also send to Telegram

If you also want a Telegram copy, create a bot with **@BotFather** (`/newbot`), start it, then open
`https://api.telegram.org/bot<TOKEN>/getUpdates` after sending it a message and copy `"chat":{"id":...`.
Add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as GitHub secrets (or env vars). This is optional; the webhook is enough.

## Commands

- `python watcher.py`: one check (POSTs to the webhook only if there are new matching posts)
- `--dry-run`: print the webhook JSON and auth header names (the secret is not printed) instead of sending. Does not update `state.json`
- `--loop --interval 15`: keep running, checking every 15 minutes
- `--first-run-send 3`: on the very first run, also send the latest 3 matching posts (still one POST)
- `--list 5`: show the latest 5 posts and whether they match
- `--get-chat-id`: show your Telegram chat id (only if you use Telegram)
- Env options: `WEBHOOK_URL`, `WEBHOOK_SECRET`, `FORWARD_ALL=1`, `INCLUDE_REPLIES=1`, `X_BEARER_TOKEN`, `STATE_FILE`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`

## Webhook payload

One POST per check that found new matching posts. Nothing is sent otherwise.

    Content-Type: application/json
    Authorization: Bearer <WEBHOOK_SECRET>
    X-Signature: <hmac-sha256 hex of the raw body>
    X-Hub-Signature-256: sha256=<same hex>

    {
      "source": "flop_labs_x_watcher",
      "posts": [
        {
          "id": "2127331139803381799",
          "url": "https://x.com/flop_labs/status/2127331139803381799",
          "created_at_utc": "2026-11-30T09:17:22Z",
          "text": "...full text...",
          "matched_keywords": ["testnet", "voucher", "airdrop"]
        }
      ]
    }

## Limits

- If the free post sources are down or rate-limited, a scheduled run logs the error and exits 0, without changing state, so GitHub does not mark the workflow as failed.
- Matching posts are only marked seen after the webhook POST succeeds, so a 401 or other delivery error can be retried on the next run.
- The intake webhook requires an `Authorization: Bearer <WEBHOOK_SECRET>` header (the sender key), not only a signature header.
- fxtwitter is a free community service. It could go down or change. If both free sources fail, a scheduled run logs the error and exits 0 so the workflow stays green; it tries again next time.
- Reposts are skipped. Replies are skipped unless `INCLUDE_REPLIES=1`.
- Long posts are fetched in full before they are sent.
