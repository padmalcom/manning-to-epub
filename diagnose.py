#!/usr/bin/env python3
"""
Diagnose the Manning CAS login page structure.
Opens a visible browser, prints all form elements found, saves a screenshot.

Usage:
    python diagnose_login.py
"""
import json
from playwright.sync_api import sync_playwright

CAS_URL = (
    "https://login.manning.com/login"
    "?service=https%3A%2F%2Fwww.manning.com%2Flogin%2Fcas"
)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False)
    page = browser.new_page(viewport={"width": 1280, "height": 900})

    print(f"Opening {CAS_URL} ...")
    page.goto(CAS_URL, wait_until="networkidle")
    page.wait_for_timeout(3000)

    print(f"\n=== URL after load ===\n{page.url}")

    print("\n=== <input> elements ===")
    for el in page.query_selector_all("input"):
        print(json.dumps({
            "type":        el.get_attribute("type"),
            "name":        el.get_attribute("name"),
            "id":          el.get_attribute("id"),
            "placeholder": el.get_attribute("placeholder"),
            "autocomplete":el.get_attribute("autocomplete"),
            "class":       (el.get_attribute("class") or "")[:60],
        }, indent=2))

    print("\n=== <button> and <input type=submit> ===")
    for el in page.query_selector_all("button, input[type='submit']"):
        print(f"  text={el.inner_text()[:50]!r}  "
              f"type={el.get_attribute('type')!r}  "
              f"name={el.get_attribute('name')!r}")

    page.screenshot(path="login_page_debug.png", full_page=True)
    print("\nScreenshot → login_page_debug.png")
    print("(browser stays open 15s so you can inspect it)")
    page.wait_for_timeout(15_000)
    browser.close()