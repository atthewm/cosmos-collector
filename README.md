# Cosmos Board Collector

Download all images and videos from your [cosmos.so](https://cosmos.so) boards in under a minute.

## What it does

For each board on your profile, the collector:

- **Downloads** all full-resolution images and videos (parallel, 8 threads)
- **Creates a collage** — masonry layout of all images with filenames
- **Generates LLM-ready batches** — max 10 files per folder, images converted to JPEG (max 1600px), videos as MP4. Ready to drag into Claude, ChatGPT, Gemini, etc.
- **Writes a manifest** — filename, CDN URL, and file size for every asset
- **ZIPs everything** — one archive per board with assets, collage, manifest, and LLM batches

### Output structure

```
~/cosmos-boards/
├── my-board/
│   ├── assets/          # full-size originals
│   │   ├── asset-001.jpg
│   │   ├── asset-002.avif
│   │   └── video-001.mp4
│   ├── llm/             # LLM-ready batches (max 10 files each)
│   │   ├── batch-01/
│   │   │   ├── asset-001.jpg
│   │   │   └── ...
│   │   └── batch-02/
│   ├── collage.png
│   └── manifest.txt
├── my-board.zip
└── .session/            # saved login (gitignored)
```

## Setup

```bash
pip install playwright Pillow
python -m playwright install chromium
```

## Usage

### 1. Login (first time only)

Opens a browser window — log into cosmos.so manually, then the session is saved for future headless runs.

```bash
python3 cosmos_collector.py --login
```

### 2. Collect all boards

```bash
python3 cosmos_collector.py --user yourname
```

### 3. Collect specific boards

```bash
python3 cosmos_collector.py --user yourname board-slug-1 board-slug-2
```

### 4. Debug mode (visible browser)

```bash
python3 cosmos_collector.py --user yourname --visible
```

## How it works

Cosmos uses Next.js with Apollo Client. All board element data (image URLs, video URLs, dimensions) is embedded in the `__NEXT_DATA__` SSR payload on each board page. The collector loads each page headlessly, parses the payload, and downloads assets directly from the CDN — no scrolling or DOM scraping needed.

- **Images** are served from `cdn.cosmos.so/{uuid}`
- **Videos** use Mux for streaming, but the `mp4Url` field provides a direct download link
- **Session** is cookie-based; saved via Playwright's `storage_state`

## Requirements

- Python 3.8+
- [Playwright](https://playwright.dev/python/) with Chromium
- [Pillow](https://pillow.readthedocs.io/)
- A cosmos.so account (free)

## License

MIT
