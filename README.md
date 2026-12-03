# PlayStation.com stock tracker

Polls a playstation.com product page about every minute (by default the PS5 Pro 2 TB, nl-be)
and reads the buy-button state Sony embeds in the page. When it turns buyable, it pushes an
**urgent** notification to your phone with buttons to buy (BE + NL).

## Why it rotates between language versions

Sony's product pages are cached by Akamai for minutes at a time, while drops often last
under a minute. Checking one page every minute kept returning the same stale copy and
missed whole drops. The tracker therefore checks the nl-be, nl-nl, de-de and fr-be versions
of the same page in turn (they share stock, but each has its own cache). Pages older than
the one that set the current status are ignored, so a cached "sold out" can't cancel a
drop. Language versions without the product are skipped automatically.

## More caches, more chances

Even with four language versions, pages often arrived 5-10 minutes old. Each product page
has a sibling `.../buy-now/` page with the same button data and its own cache, so the
tracker rotates through both for every language (8 pages, same request rate). Note: mixing
upper/lower case in the product ID is NOT a cache bypass; Sony just redirects such links
to the buy-now page.

## Tracking something else

Set `PRODUCT_URL` in `.env` to any playstation.com product page whose link contains
`/product/<ID>/` (a controller, another console, ...). The alerts use the product name from
the page; set `PRODUCT_LABEL` for a shorter one. Check the first `Status:` line in the log:
it should say `button: UNAVAILABLE` or `button: ADD_TO_CART`. If it says `text fallback` or
`product not on page`, that page works differently and the tracker can't read it reliably.

Want to track two products at once? Use a second folder with its own `.env`, and change
`container_name` in its `docker-compose.yml` (e.g. `gta-controller-tracker`).

## 1. Set up phone notifications

**ntfy (easiest, ~1 minute)**
1. Install the **ntfy** app (Android / iOS).
2. Tap **+**, subscribe to a long random topic name, e.g. `ps5pro-d-x7k29qf3`.
   Anyone who knows the name can see the messages, so don't use something guessable.
3. Android tip: in the app, set this topic's priority-5 messages to bypass Do Not Disturb.

**Telegram (optional, can be used alongside ntfy)**
1. Message **@BotFather** → `/newbot` → copy the token.
2. Send your new bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the `chat.id` number.

## 2. Configure

```bash
cp .env.example .env
# edit .env: set NTFY_TOPIC and/or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
```

## 3. Run

```bash
docker compose up -d --build

# send yourself a test notification
docker compose run --rm ps5-tracker python tracker.py --test

# follow the log
docker compose logs -f
```

You'll get a low-priority "tracker started" ping when it boots.

## What you'll get

| Event | Priority |
|---|---|
| Tracker started / recovered | low |
| **In stock!** | urgent |
| Still in stock (every 2 min, max 5×) | high |
| Sold out again | low |
| Queue / waiting room detected | urgent |
| Unexpected page 2 checks in a row (max every 15 min) | high |
| 15 failed checks in a row (blocked / page changed) | normal |

## Notes

- Runs anywhere Docker runs: NAS, home server, Raspberry Pi, a small VPS.
- Without Docker: `python3 tracker.py` with the variables exported (Python 3.10+, no packages needed).
- Don't set `CHECK_INTERVAL` much below 30 s; hammering the site is the quickest way to get blocked.
- Copies of unexpected pages are saved in `./snapshots` - open one in a browser to see what Sony served.
- If Sony changes the button wording, set `SOLD_OUT_MARKERS` in `.env` (pipe-separated; replaces the default).
  Don't use "uitverkocht": it's in the static product description.
- When it fires, the actual purchase happens on direct.playstation.com, which often uses a
  queue. Being logged in there beforehand saves precious seconds.
