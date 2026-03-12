#!/usr/bin/env python3
"""Cosmos Board Asset Collector — headless Playwright version.

Collects all images and videos from your cosmos.so boards, creates
collages, manifests, LLM-ready batches (max 10 files each), and ZIPs.

Usage:
    python3 cosmos_collector.py --login              # first run: login and save session
    python3 cosmos_collector.py --user yourname       # collect all boards
    python3 cosmos_collector.py --user yourname b1 b2 # specific boards only
    python3 cosmos_collector.py --visible             # run browser visibly (debug)

First run: use --login to open a browser, log into cosmos.so manually,
and save the session. Subsequent runs are fully headless and fast.

Requires: pip install playwright Pillow
          python -m playwright install chromium
"""

import re, os, sys, json, time, zipfile, shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.request import urlopen, Request
from PIL import Image, ImageDraw, ImageFont

DATE_STR = datetime.now().strftime("%Y-%m-%d")
BASE_DIR = os.path.expanduser("~/cosmos-boards")
SESSION_DIR = os.path.join(BASE_DIR, ".session")


def get_browser_and_context(headless=True):
    """Launch Playwright browser with saved session if available."""
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=headless)
    if os.path.exists(os.path.join(SESSION_DIR, "state.json")):
        context = browser.new_context(storage_state=os.path.join(SESSION_DIR, "state.json"))
        print("  Loaded saved session")
    else:
        context = browser.new_context()
        print("  No saved session — will need to login")
    return pw, browser, context


def do_login():
    """Interactive login flow — opens visible browser for user to log in."""
    from playwright.sync_api import sync_playwright
    os.makedirs(SESSION_DIR, exist_ok=True)
    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()
    page.goto("https://www.cosmos.so/login")
    print("\n  Browser opened to cosmos.so/login")
    print("  Please log in manually. Waiting...")

    try:
        page.wait_for_url(lambda url: "/login" not in url, timeout=300000)
        time.sleep(3)
        context.storage_state(path=os.path.join(SESSION_DIR, "state.json"))
        print("  Session saved!")
    except Exception as e:
        print(f"  Login timed out or failed: {e}")
        browser.close()
        pw.stop()
        return False

    browser.close()
    pw.stop()
    return True


def check_session(context, username):
    """Verify the saved session is still valid."""
    page = context.new_page()
    page.goto(f"https://www.cosmos.so/{username}", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3000)
    if "/login" in page.url:
        page.close()
        return False
    page.close()
    return True


def discover_boards(context, username):
    """Discover all board slugs and URLs from the profile page."""
    page = context.new_page()
    page.goto(f"https://www.cosmos.so/{username}", wait_until="domcontentloaded", timeout=60000)
    time.sleep(2)

    page.click("button:has-text('Clusters')")
    time.sleep(2)

    safe_username = username.replace("\\", "\\\\").replace("'", "\\'")
    boards = page.evaluate("""
        (username) => {
            const links = document.querySelectorAll('a[href]');
            const boards = [];
            const seen = {};
            const re = new RegExp('cosmos\\\\.so\\\\/' + username + '\\\\/([a-zA-Z0-9_-]+)$');
            for (const a of links) {
                const h = a.href || '';
                const m = h.match(re);
                if (m && !seen[m[1]]) {
                    seen[m[1]] = true;
                    boards.push({slug: m[1], url: h});
                }
            }
            return boards;
        }
    """, safe_username)
    page.close()
    return boards


def extract_assets_from_page(context, url):
    """Load a board page and extract all asset URLs from __NEXT_DATA__.

    All element data (images + videos) is embedded in the SSR payload,
    so no scrolling is needed. Videos use Mux — the mp4Url field on
    image elements gives the downloadable mp4.
    """
    page = context.new_page()
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    time.sleep(2)

    assets = page.evaluate("""
        () => {
            const nd = document.getElementById('__NEXT_DATA__');
            if (!nd) return {images: [], videos: []};
            const data = JSON.parse(nd.textContent);
            const state = data.props.pageProps.initialApolloState;
            const images = [];
            const videos = [];
            const seenUrls = new Set();

            for (const key of Object.keys(state)) {
                if (!key.startsWith('ElementInterface:')) continue;
                const el = state[key];

                // Static image
                if (el.image && el.image.url && !el.image.mp4Url) {
                    const imgUrl = el.image.url;
                    if (!seenUrls.has(imgUrl)) {
                        seenUrls.add(imgUrl);
                        images.push({
                            url: imgUrl,
                            width: el.image.width,
                            height: el.image.height
                        });
                    }
                }

                // Animated content (has mp4Url on image object)
                if (el.image && el.image.mp4Url) {
                    const vidUrl = el.image.mp4Url;
                    if (!seenUrls.has(vidUrl)) {
                        seenUrls.add(vidUrl);
                        videos.push({ url: vidUrl });
                    }
                }

                // Dedicated video element
                if (el.video) {
                    const candidates = [
                        el.video.mp4Url, el.video.url,
                        el.video.hlsUrl, el.video.dashUrl
                    ].filter(Boolean);
                    for (const vidUrl of candidates) {
                        if (!seenUrls.has(vidUrl)) {
                            seenUrls.add(vidUrl);
                            videos.push({ url: vidUrl });
                            break;
                        }
                    }
                }
            }
            return {images, videos};
        }
    """)
    page.close()
    return assets


def detect_ext_from_content_type(ct):
    ct = (ct or "").lower().split(";")[0].strip()
    mapping = {
        "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
        "image/gif": ".gif", "image/svg+xml": ".svg", "image/avif": ".avif",
        "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov",
    }
    return mapping.get(ct, "")


def detect_ext_from_bytes(data):
    if data[:8] == b'\x89PNG\r\n\x1a\n': return ".png"
    if data[:2] == b'\xff\xd8': return ".jpg"
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP': return ".webp"
    if data[:4] == b'GIF8': return ".gif"
    if b'ftyp' in data[:12]:
        if b'avif' in data[:32]: return ".avif"
        return ".mp4"
    if data[:3] == b'\x1a\x45\xdf': return ".webm"
    return ""


def download_file(args):
    fname, url, out_dir, timeout = args
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        resp = urlopen(req, timeout=timeout)
        data = resp.read()
        ct = resp.headers.get("Content-Type", "")
        ext = detect_ext_from_content_type(ct) or detect_ext_from_bytes(data) or ".bin"
        base = fname.rsplit(".", 1)[0] if "." in fname else fname
        fname = base + ext
        with open(os.path.join(out_dir, fname), "wb") as f:
            f.write(data)
        return (fname, url, len(data), None)
    except Exception as e:
        return (fname, url, 0, str(e))


def make_collage(board_name, assets_dir, out_path):
    """Create a masonry collage of all images in the board."""
    THUMB_W, COLS, PAD, BG, HEADER_H = 300, 5, 10, (30, 30, 30), 60
    image_files = []
    for f in sorted(os.listdir(assets_dir)):
        if f.startswith("asset-"):
            fpath = os.path.join(assets_dir, f)
            try:
                img = Image.open(fpath); img.load()
                image_files.append((f, img))
            except Exception:
                continue

    if not image_files:
        print("    No images for collage"); return

    thumbs = []
    for fname, img in image_files:
        w, h = img.size
        th = int(h * (THUMB_W / w))
        thumbs.append((fname, img, THUMB_W, th))

    col_heights = [HEADER_H + PAD] * COLS
    placements = []
    for fname, img, tw, th in thumbs:
        min_col = col_heights.index(min(col_heights))
        x = PAD + min_col * (THUMB_W + PAD)
        y = col_heights[min_col]
        placements.append((fname, img, x, y, tw, th))
        col_heights[min_col] += th + 20 + PAD

    total_w = PAD + COLS * (THUMB_W + PAD)
    total_h = max(col_heights) + PAD
    canvas = Image.new("RGB", (total_w, total_h), BG)
    draw = ImageDraw.Draw(canvas)

    try: title_font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 28)
    except Exception:
        try: title_font = ImageFont.truetype("arial.ttf", 28)
        except Exception: title_font = ImageFont.load_default()
    try: label_font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 12)
    except Exception:
        try: label_font = ImageFont.truetype("arial.ttf", 12)
        except Exception: label_font = ImageFont.load_default()

    draw.text((PAD, PAD), f"{board_name}  —  {DATE_STR}", fill="white", font=title_font)
    for fname, img, x, y, tw, th in placements:
        thumb = img.resize((tw, th), Image.LANCZOS)
        if thumb.mode != "RGB": thumb = thumb.convert("RGB")
        canvas.paste(thumb, (x, y))
        draw.text((x, y + th + 2), fname, fill=(160, 160, 160), font=label_font)
    canvas.save(out_path)
    print(f"    Collage: {out_path} ({total_w}x{total_h})")


def make_llm_bundles(board_name, assets_dir, board_dir, max_per_bundle=10):
    """Create LLM-ready bundles: max 10 files each, images converted to JPEG
    (max 1600px), videos kept as MP4. Ready to drag into any LLM chat."""
    LLM_MAX_PX = 1600
    bundles_dir = os.path.join(board_dir, "llm")

    all_files = sorted(os.listdir(assets_dir))
    items = []

    for f in all_files:
        fpath = os.path.join(assets_dir, f)
        if f.startswith("asset-"):
            try:
                img = Image.open(fpath)
                img.load()
                w, h = img.size
                if max(w, h) > LLM_MAX_PX:
                    ratio = LLM_MAX_PX / max(w, h)
                    img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
                if img.mode in ("RGBA", "P", "LA"):
                    bg = Image.new("RGB", img.size, (255, 255, 255))
                    if img.mode == "P":
                        img = img.convert("RGBA")
                    bg.paste(img, mask=img.split()[-1] if "A" in img.mode else None)
                    img = bg
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                base = f.rsplit(".", 1)[0]
                items.append((img, base + ".jpg", "image"))
            except Exception:
                continue
        elif f.startswith("video-") and f.endswith(".mp4"):
            items.append((fpath, f, "video"))

    if not items:
        return 0

    bundles = [items[i:i + max_per_bundle] for i in range(0, len(items), max_per_bundle)]
    for bi, bundle in enumerate(bundles, 1):
        bundle_dir = os.path.join(bundles_dir, f"batch-{bi:02d}")
        os.makedirs(bundle_dir, exist_ok=True)
        for item, out_name, kind in bundle:
            out_path = os.path.join(bundle_dir, out_name)
            if kind == "image":
                item.save(out_path, "JPEG", quality=85)
            else:
                shutil.copy2(item, out_path)

    print(f"    LLM bundles: {len(bundles)} batch(es) in {bundles_dir}")
    return len(bundles)


def process_board(context, slug, url):
    """Full pipeline for one board."""
    print(f"\n{'='*60}")
    print(f"Board: {slug}")
    print(f"{'='*60}")

    board_dir = os.path.join(BASE_DIR, slug)
    assets_dir = os.path.join(board_dir, "assets")
    os.makedirs(assets_dir, exist_ok=True)

    # Extract assets from page data (no scrolling needed)
    print("  Extracting assets from page data...")
    assets = extract_assets_from_page(context, url)
    img_urls = [a["url"] for a in assets["images"]]
    vid_urls = [v["url"] for v in assets["videos"]]
    print(f"  Found {len(img_urls)} images, {len(vid_urls)} videos")

    if not img_urls and not vid_urls:
        print("  No assets, skipping."); return None

    # Download in parallel
    print("  Downloading...")
    tasks = []
    for i, url_ in enumerate(img_urls, 1):
        tasks.append((f"asset-{i:03d}", url_, assets_dir, 30))
    for i, url_ in enumerate(vid_urls, 1):
        tasks.append((f"video-{i:03d}", url_, assets_dir, 120))

    results = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(download_file, t): t for t in tasks}
        for fut in as_completed(futures):
            r = fut.result()
            results.append(r)
            if r[3]: print(f"    FAIL: {r[0]} — {r[3]}")
    results.sort(key=lambda x: x[0])
    success = [r for r in results if not r[3]]
    total_size = sum(r[2] for r in success)
    print(f"  Downloaded {len(success)} files ({total_size:,} bytes)")

    # Collage
    collage_path = os.path.join(board_dir, "collage.png")
    make_collage(slug, assets_dir, collage_path)

    # LLM bundles (max 10 files each, JPEG images, MP4 videos)
    print("  Creating LLM bundles...")
    make_llm_bundles(slug, assets_dir, board_dir)

    # Manifest
    manifest_path = os.path.join(board_dir, "manifest.txt")
    with open(manifest_path, "w") as f:
        f.write(f"Cosmos Board: {slug}\nURL: {url}\nDate: {DATE_STR}\nTotal assets: {len(success)}\n\n")
        for fname, cdn_url, size, err in results:
            if not err: f.write(f"{fname}\t{cdn_url}\t{size} bytes\n")

    # ZIP
    zip_path = os.path.join(BASE_DIR, f"{slug}.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname, _, _, err in results:
            if not err: zf.write(os.path.join(assets_dir, fname), f"{slug}/assets/{fname}")
        if os.path.exists(collage_path): zf.write(collage_path, f"{slug}/collage.png")
        zf.write(manifest_path, f"{slug}/manifest.txt")
        llm_dir = os.path.join(board_dir, "llm")
        if os.path.exists(llm_dir):
            for batch in sorted(os.listdir(llm_dir)):
                batch_dir = os.path.join(llm_dir, batch)
                if os.path.isdir(batch_dir):
                    for f in sorted(os.listdir(batch_dir)):
                        zf.write(os.path.join(batch_dir, f), f"{slug}/llm/{batch}/{f}")
    zip_size = os.path.getsize(zip_path)
    print(f"  ZIP: {zip_path} ({zip_size:,} bytes)")

    return {"board": slug, "images": len(img_urls), "videos": len(vid_urls),
            "downloaded": len(success), "total_size": total_size,
            "zip_path": zip_path, "zip_size": zip_size}


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Collect all assets from your cosmos.so boards")
    parser.add_argument("--login", action="store_true",
                        help="Login and save session only")
    parser.add_argument("--user", required=False,
                        help="Cosmos username (required for collection)")
    parser.add_argument("--visible", action="store_true",
                        help="Run browser visibly (not headless)")
    parser.add_argument("boards", nargs="*",
                        help="Specific board slugs to collect (default: all)")
    args = parser.parse_args()

    os.makedirs(BASE_DIR, exist_ok=True)

    if args.login:
        print("Starting login flow...")
        do_login()
        return

    if not args.user:
        parser.error("--user is required (e.g. --user yourname)")

    username = args.user
    headless = not args.visible
    print(f"Cosmos Board Collector (headless) — {DATE_STR}")
    print(f"  User: {username}")

    pw, browser, context = get_browser_and_context(headless=headless)

    if not check_session(context, username):
        print("  Session expired or missing. Running login flow...")
        browser.close()
        pw.stop()
        if not do_login():
            print("  Login failed. Exiting.")
            return
        pw, browser, context = get_browser_and_context(headless=headless)

    print("  Discovering boards...")
    boards = discover_boards(context, username)
    print(f"  Found {len(boards)} boards")

    if args.boards:
        boards = [b for b in boards if b["slug"] in args.boards]
        print(f"  Filtered to {len(boards)}: {[b['slug'] for b in boards]}")

    all_results = []
    for b in boards:
        result = process_board(context, b["slug"], b["url"])
        if result:
            all_results.append(result)

    print(f"\n{'='*60}")
    print("SUMMARY")
    print(f"{'='*60}")
    grand_size = grand_count = 0
    for r in all_results:
        print(f"  {r['board']}: {r['downloaded']} assets "
              f"({r['images']} img + {r['videos']} vid), "
              f"{r['total_size']:,} bytes")
        grand_size += r["total_size"]
        grand_count += r["downloaded"]
    print(f"\n  Total: {grand_count} assets across {len(all_results)} boards, {grand_size:,} bytes")

    browser.close()
    pw.stop()
    print("Done!")


if __name__ == "__main__":
    main()
