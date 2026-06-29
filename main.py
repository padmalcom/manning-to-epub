#!/usr/bin/env python3
"""
Manning Livebook → EPUB converter
──────────────────────────────────
Uses Playwright to log in (handling the JS-rendered SPA), then crawls every
chapter by clicking the "Next chapter" button until there are none left.
All chapter content is collected and packed into a single EPUB file.

Requirements:
    pip install playwright ebooklib beautifulsoup4
    playwright install chromium

Usage:
    python manning_to_epub.py \
        --email you@example.com \
        --password yourpassword \
        --output "build_a_llm_from_scratch.epub"

    # Watch the browser to debug login:
    python manning_to_epub.py --email ... --password ... --no-headless

    # If auto-login keeps failing, log in manually then pass cookies:
    python manning_to_epub.py --cookies cookies.json --output book.epub
    (export cookies.json with the companion export_cookies.py script)
"""

import argparse
import json
import re
import time

import hashlib
import mimetypes
import urllib.request

from bs4 import BeautifulSoup
from ebooklib import epub
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout


BASE = "https://livebook.manning.com"
START_URL = f"{BASE}/book/build-a-large-language-model-from-scratch/title"


# ── login ─────────────────────────────────────────────────────────────────────

def login(page, email: str, password: str) -> None:
    """
    Log in via Manning's CAS login page at login.manning.com,
    which then redirects back to livebook.manning.com.

    Flow:
      1. Go to the CAS login URL (same one the Manning site uses)
      2. Fill username + password and submit
      3. CAS redirects back to manning.com/login/cas, then to livebook
    """
    print("🔐  Navigating to Manning CAS login …")

    # This is the exact URL Manning uses – it includes the service redirect
    # back to www.manning.com which then sets the livebook session.
    CAS_URL = (
        "https://login.manning.com/login"
        "?service=https%3A%2F%2Fwww.manning.com%2Flogin%2Fcas"
    )

    page.goto(CAS_URL, wait_until="networkidle")
    page.wait_for_timeout(2_000)
    print(f"   Landed on: {page.url}")

    # --- username/email --------------------------------------------------
    # CAS forms typically use name="username" or name="email"
    email_sel = _find_selector(page, [
        "input[name='username']",
        "input[name='email']",
        "input[type='email']",
        "input[id='username']",
        "input[id='email']",
        "input[placeholder*='email' i]",
        "input[placeholder*='username' i]",
        "input[autocomplete='username']",
        "input[autocomplete='email']",
        "input[type='text']",   # last resort
    ])

    if not email_sel:
        _dump_page_debug(page, "login_debug")
        raise RuntimeError(
            "Could not find username/email input on the CAS login page.\n"
            "Debug files saved: login_debug_screenshot.png + login_debug_page.html\n"
            "Or use export_cookies.py to log in manually and bypass this."
        )

    print(f"   Found username field: {email_sel}")
    page.fill(email_sel, email)

    # --- password --------------------------------------------------------
    pwd_sel = _find_selector(page, [
        "input[type='password']",
        "input[name='password']",
        "input[id='password']",
        "input[placeholder*='password' i]",
        "input[autocomplete='current-password']",
    ])
    if not pwd_sel:
        _dump_page_debug(page, "login_debug")
        raise RuntimeError(
            "Found username field but not password field.\n"
            "Check login_debug_screenshot.png."
        )

    print(f"   Found password field: {pwd_sel}")
    page.fill(pwd_sel, password)

    # --- submit ----------------------------------------------------------
    submitted = False
    for btn_sel in [
        "input[type='submit']",
        "button[type='submit']",
        "button:has-text('Login')",
        "button:has-text('Log in')",
        "button:has-text('Sign in')",
        "button:has-text('Submit')",
    ]:
        btn = page.query_selector(btn_sel)
        if btn and btn.is_visible():
            btn.click()
            submitted = True
            print(f"   Clicked submit: {btn_sel}")
            break

    if not submitted:
        page.keyboard.press("Enter")
        print("   Submitted via Enter key.")

    # --- wait for CAS redirect chain to complete -------------------------
    # CAS → www.manning.com/login/cas → livebook.manning.com
    print("   Waiting for redirect back to livebook …")
    try:
        page.wait_for_url(
            re.compile(r"livebook\.manning\.com"),
            timeout=30_000,
        )
        print("✅  Logged in – now on livebook.manning.com")
    except PWTimeout:
        current = page.url
        _dump_page_debug(page, "login_failed")
        if "login.manning.com" in current:
            raise RuntimeError(
                "Still on CAS login page after submit.\n"
                "Likely cause: wrong email/password.\n"
                "Check login_failed_screenshot.png or run export_cookies.py."
            )
        # Landed somewhere else but not livebook – navigate there manually
        print(f"   Redirect landed on {current}, navigating to livebook …")
        page.goto(f"{BASE}/", wait_until="networkidle")
        page.wait_for_timeout(2_000)
        if "livebook.manning.com" not in page.url:
            raise RuntimeError(
                f"Could not reach livebook after login. Current URL: {page.url}"
            )


def login_with_cookies(page, cookies_path: str) -> None:
    """Restore a previously saved authenticated session from a JSON file."""
    print(f"🍪  Loading cookies from {cookies_path} …")
    with open(cookies_path) as f:
        cookies = json.load(f)
    page.context.add_cookies(cookies)
    print("✅  Cookies loaded.")


def _find_selector(page, selectors: list[str]) -> str | None:
    """Return the first selector that matches a visible element, or None."""
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return sel
        except Exception:
            continue
    return None


def _dump_page_debug(page, prefix: str) -> None:
    """Save a screenshot + HTML snippet to help with debugging."""
    try:
        page.screenshot(path=f"{prefix}_screenshot.png", full_page=True)
        with open(f"{prefix}_page.html", "w", encoding="utf-8") as f:
            f.write(page.content()[:50_000])
        print(f"   Debug files saved: {prefix}_screenshot.png, {prefix}_page.html")
    except Exception as e:
        print(f"   (Could not save debug files: {e})")


# ── content extraction ────────────────────────────────────────────────────────

def wait_for_content(page, timeout: int = 30_000) -> None:
    """Wait until the book markup container has rendered, then scroll to
    trigger lazy-loaded images."""
    page.wait_for_selector("#book-markup-container", timeout=timeout)
    page.wait_for_timeout(1_500)
    # Scroll through the page so lazy-loaded <img> tags get their src set
    page.evaluate("""() => {
        return new Promise(resolve => {
            let pos = 0;
            const step = () => {
                window.scrollTo(0, pos);
                pos += 600;
                if (pos < document.body.scrollHeight) {
                    setTimeout(step, 80);
                } else {
                    window.scrollTo(0, 0);
                    setTimeout(resolve, 800);
                }
            };
            step();
        });
    }""")
    page.wait_for_timeout(1_000)


def extract_chapter(page) -> dict:
    """Return {'title': str, 'html': str, 'images': dict} for the current page.
    'images' maps placeholder filename → (url, bytes) for every figure image."""
    html = page.content()
    soup = BeautifulSoup(html, "html.parser")

    # Title: "Chapter N · Book Name" → keep left part
    title_tag = soup.find("title")
    raw_title = title_tag.get_text(strip=True) if title_tag else "Chapter"
    chapter_title = raw_title.split("·")[0].strip()

    container = (
        soup.find(id="book-markup-container")
        or soup.find(id="book-main-content-container")
        or soup.body
    )

    # Strip noise
    for tag in container.find_all(["script", "style", "noscript", "iframe", "button", "svg"]):
        tag.decompose()
    for cls in ["book-element-head-commands", "placeholder",
                "placeholder-animated-background", "scrambled", "paywall",
                "chapter-nav", "header", "footer"]:
        for el in container.find_all(class_=cls):
            el.decompose()

    # ── Collect and rewrite image URLs ──────────────────────────────────────
    # Manning uses several patterns:
    #   <img src="https://livebook.manning.com/...">
    #   <img src="//images.manning.com/...">
    #   <img data-src="..." src="data:image/gif;base64,..."> (lazy)
    #   <img src=""> with data-original or data-lazy-src
    images = {}   # epub_filename → (remote_url, raw_bytes_or_None)

    for img in container.find_all("img"):
        # Resolve the real URL from whichever attribute holds it
        url = (
            img.get("data-src")
            or img.get("data-lazy-src")
            or img.get("data-original")
            or img.get("src", "")
        )
        # Skip blanks, data URIs (already embedded), and tracker pixels
        if not url or url.startswith("data:") or "facebook.com" in url or "google" in url:
            img.decompose()
            continue

        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = "https://livebook.manning.com" + url

        # Derive a stable short filename for the EPUB
        ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
        if ext not in ("png", "jpg", "jpeg", "gif", "svg", "webp"):
            ext = "png"
        fname = hashlib.md5(url.encode()).hexdigest()[:12] + "." + ext

        images[fname] = (url, None)   # bytes filled in during epub build
        img["src"] = f"../images/{fname}"
        # Remove lazy-load attributes so EPUB readers don't try to refetch
        for attr in ["data-src", "data-lazy-src", "data-original", "srcset"]:
            if img.has_attr(attr):
                del img[attr]

    return {"title": chapter_title, "html": str(container), "images": images}


def find_next_chapter_url(page) -> str | None:
    """Return the URL behind the 'Next chapter' button, or None."""
    # Strategy 1: look at every <a> in the live DOM
    for a in page.query_selector_all("a"):
        try:
            text = (a.inner_text() or "").strip().lower()
            href = a.get_attribute("href") or ""
            if "next chapter" in text and href:
                return href if href.startswith("http") else BASE + href
        except Exception:
            continue

    # Strategy 2: scan raw HTML
    html = page.content()
    for pattern in [
        r'href="(/book/[^"]+)"[^>]*>\s*[Nn]ext\s+[Cc]hapter',
        r'href="(/book/[^"]+)"[^>]*>[^<]*[Nn]ext',
        r'data-next-chapter-href="([^"]+)"',
        r'"nextChapterUrl"\s*:\s*"([^"]+)"',
        r'"next_chapter_url"\s*:\s*"([^"]+)"',
    ]:
        m = re.search(pattern, html)
        if m:
            href = m.group(1)
            return href if href.startswith("http") else BASE + href

    return None


# ── epub builder ──────────────────────────────────────────────────────────────

def _fetch_image(url: str) -> tuple[bytes, str]:
    """Download an image; return (raw_bytes, media_type)."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; epub-builder/1.0)"}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = resp.read()
        ct = resp.headers.get_content_type() or "image/png"
    # Normalise common aliases
    ct = ct.replace("image/jpg", "image/jpeg")
    return data, ct


def build_epub(chapters: list[dict], output_path: str,
               book_title: str = "Manning Livebook") -> None:
    print(f"\n📦  Building EPUB with {len(chapters)} chapter(s) …")

    book = epub.EpubBook()
    book.set_identifier("manning-livebook-export")
    book.set_title(book_title)
    book.set_language("en")
    book.add_author("Manning Publications")

    spine, toc, epub_chapters = ["nav"], [], []
    skipped = 0

    # ── Pass 1: collect every unique image URL across all chapters ──────────
    all_images: dict[str, tuple[str, bytes | None]] = {}
    for ch in chapters:
        all_images.update(ch.get("images", {}))

    # ── Pass 2: download images ──────────────────────────────────────────────
    print(f"   Downloading {len(all_images)} unique image(s) …")
    image_items: dict[str, epub.EpubImage] = {}
    for img_fname, (url, _) in all_images.items():
        try:
            data, media_type = _fetch_image(url)
            img_item = epub.EpubImage()
            img_item.file_name = f"images/{img_fname}"
            img_item.media_type = media_type
            img_item.content = data
            book.add_item(img_item)
            image_items[img_fname] = img_item
            print(f"   ✓  {img_fname}  ({len(data)//1024} KB)  {url[:70]}")
        except Exception as e:
            print(f"   ✗  {img_fname}  FAILED: {e}  {url[:70]}")

    # ── Pass 3: build chapter XHTML ─────────────────────────────────────────
    for i, ch in enumerate(chapters, start=1):
        title = ch["title"] or f"Chapter {i}"

        body_html = (ch.get("html") or "").strip()
        body_html = re.sub(r'<\?xml[^>]*\?>', '', body_html)
        body_html = body_html.replace('\x00', '')
        body_html = str(BeautifulSoup(body_html, "html.parser")).strip()

        if not body_html:
            print(f"   ⚠️  Chapter {i} ({title!r}) is empty – skipping.")
            skipped += 1
            continue

        ch_id = f"chapter_{i:03d}"
        fname = f"text/{ch_id}.xhtml"
        safe_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        xhtml = f"""<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN"
  "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" lang="en">
<head>
  <meta charset="utf-8"/>
  <title>{safe_title}</title>
  <style>
    body  {{ font-family: Georgia, serif; line-height: 1.6; margin: 1em 2em; }}
    h1, h2, h3 {{ font-family: Helvetica, Arial, sans-serif; }}
    pre, code {{ font-family: monospace; background: #f4f4f4; padding: 0.2em 0.4em; }}
    pre {{ padding: 1em; overflow-x: auto; white-space: pre-wrap; }}
    img {{ max-width: 100%; height: auto; }}
    .listing-container, .figure-container {{ margin: 1em 0; }}
  </style>
</head>
<body>
<h1>{safe_title}</h1>
{body_html}
</body>
</html>"""

        epub_ch = epub.EpubHtml(title=title, file_name=fname, lang="en")
        epub_ch.set_content(xhtml.encode("utf-8"))
        book.add_item(epub_ch)
        epub_chapters.append(epub_ch)
        spine.append(epub_ch)
        toc.append(epub.Link(fname, title, ch_id))

    if not epub_chapters:
        raise RuntimeError("All chapters were empty – cannot write EPUB.")
    if skipped:
        print(f"   ⚠️  Skipped {skipped} empty chapter(s).")

    book.toc   = toc
    book.spine = spine
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    epub.write_epub(output_path, book)
    print(f"✅  EPUB written to: {output_path}")



# ── crawler ───────────────────────────────────────────────────────────────────

def crawl(
    start_url: str,
    email: str | None,
    password: str | None,
    cookies_path: str | None,
    output: str,
    headless: bool = True,
    max_chapters: int = 0,
    delay: float = 2.0,
) -> None:
    chapters: list[dict] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        # ── authenticate ─────────────────────────────────────────────────
        if cookies_path:
            login_with_cookies(page, cookies_path)
        elif email and password:
            login(page, email, password)
        else:
            raise ValueError("Provide --email/--password or --cookies.")

        # ── first chapter ─────────────────────────────────────────────────
        print(f"\n📖  Opening: {start_url}")
        page.goto(start_url, wait_until="networkidle")
        wait_for_content(page)
        current_url = page.url

        # ── crawl loop ────────────────────────────────────────────────────
        chapter_num = 0
        while True:
            chapter_num += 1
            print(f"\n── Chapter {chapter_num}: {current_url}")

            ch = extract_chapter(page)
            print(f"   Title : {ch['title']}")
            chapters.append(ch)

            if max_chapters and chapter_num >= max_chapters:
                print(f"   Reached --max-chapters {max_chapters}. Stopping.")
                break

            next_url = find_next_chapter_url(page)
            if not next_url:
                print("   No 'Next chapter' link found – end of book.")
                break
            if next_url == current_url:
                print("   Next URL same as current – stopping.")
                break

            print(f"   → {next_url}")
            time.sleep(delay)
            page.goto(next_url, wait_until="networkidle")
            wait_for_content(page)
            current_url = page.url

        # ── save cookies for future runs ──────────────────────────────────
        try:
            saved_cookies = context.cookies()
            with open("session_cookies.json", "w") as f:
                json.dump(saved_cookies, f, indent=2)
            print("\n💾  Session cookies saved to session_cookies.json")
            print("    (reuse with --cookies session_cookies.json next time)")
        except Exception:
            pass

        browser.close()

    if not chapters:
        print("⚠️  No chapters collected.")
        return

    book_title = chapters[0]["title"].split("Chapter")[0].strip() or "Manning Livebook"
    build_epub(chapters, output, book_title=book_title)
    print(f"\n🎉  Done! {len(chapters)} chapter(s) → '{output}'")


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description="Download a Manning Livebook and save it as EPUB.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--email",    help="Manning account e-mail.")
    ap.add_argument("--password", help="Manning account password.")
    ap.add_argument("--cookies",  metavar="FILE",
                    help="JSON cookie file from a previous run (skips login).")
    ap.add_argument("--start-url", default=START_URL,
                    help="URL of the title page or first chapter.")
    ap.add_argument("--output", default="manning_book.epub",
                    help="Output EPUB filename.")
    ap.add_argument("--no-headless", action="store_true",
                    help="Show the browser window.")
    ap.add_argument("--max-chapters", type=int, default=0,
                    help="Stop after N chapters (0 = all).")
    ap.add_argument("--delay", type=float, default=2.0,
                    help="Seconds between page loads.")
    args = ap.parse_args()

    if not args.cookies and not (args.email and args.password):
        ap.error("Provide --email + --password, or --cookies <file>.")

    crawl(
        start_url=args.start_url,
        email=args.email,
        password=args.password,
        cookies_path=args.cookies,
        output=args.output,
        headless=not args.no_headless,
        max_chapters=args.max_chapters,
        delay=args.delay,
    )


if __name__ == "__main__":
    main()