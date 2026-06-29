#!/usr/bin/env python3
"""
Manual login helper – use this when auto-login fails.

Opens a real browser window, lets you log in yourself, then saves
the session cookies to cookies.json so the main script can reuse them.

Usage:
    python export_cookies.py
    python manning_to_epub.py --cookies cookies.json --output book.epub
"""
import json
from playwright.sync_api import sync_playwright

BASE = "https://livebook.manning.com"

print("Opening browser – please log in manually.")
print("The script will wait until you reach a livebook page, then save cookies.\n")

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False)
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()

    page.goto(f"{BASE}/sign-in")

    # Wait until the user has navigated away from the login page
    print("Waiting for you to complete login …")
    page.wait_for_url(
        lambda url: "livebook.manning.com" in url
                    and "sign-in" not in url
                    and "login" not in url,
        timeout=300_000,   # 5 minutes
    )
    print(f"✅  Detected logged-in page: {page.url}")

    cookies = context.cookies()
    with open("cookies.json", "w") as f:
        json.dump(cookies, f, indent=2)

    print(f"💾  Saved {len(cookies)} cookies to cookies.json")
    browser.close()

print("\nNow run:")
print("  python manning_to_epub.py --cookies cookies.json --output book.epub")