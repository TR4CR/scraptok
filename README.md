# ScrapTok

Fetch the profile and public videos of a TikTok account as JSON.

**No login required**: everything is scraped as a guest.

## Install

```
pip install -r requirements.txt
```

Fetching videos also needs Playwright and Chrome:

```
pip install playwright
```

## Usage

```
python main.py <user> [options]
```

| Option | Description |
|---|---|
| `user` | username (with or without @) or profile URL |
| `--max N` | max number of videos (default: all) |
| `--no-videos` | profile only (fast, no browser) |
| `--raw` | include the raw API object for each video |
| `--timeout S` | seconds without a new page before stopping (default 15) |
| `--attempts N` | max browser sessions if TikTok refuses (default 4) |
| `-o, --output FILE` | output file (default: stdout) |

Examples:

```
python main.py arnauv.fr --no-videos
python main.py arnauv.fr --max 20 -o out.json
```

## Avoid getting flagged

TikTok rate-limits by IP. When an IP is flagged, the API returns empty responses or missing data.

- Use IP rotation (rotating proxies or switching IP) when you get blocked.
- Keep requests spaced out: a check every 15-30 minutes is enough to monitor an account.
- Use `--no-videos` when you only need stats; it does not start a browser.
