"""Browser qualification against a seeded, isolated Enrooted Context demo."""

import base64
import hashlib
import json
import os
import re
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from playwright.async_api import async_playwright, expect


@pytest.mark.manual
@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "theme", "width"), [("en", "light", 1280), ("sv", "dark", 390)])
async def test_context_source_panel(language, theme, width, tmp_path):
    directory = os.getenv("CUGA_CITATION_DEMO_STATE")
    if not directory:
        pytest.skip("Set CUGA_CITATION_DEMO_STATE to the isolated demo's .demo directory")
    state = Path(directory)
    settings = json.loads((state / "settings.json").read_text())
    password = json.loads((state / "credentials.json").read_text())["ALICE_PASSWORD"]
    origin = f"https://{settings['host']}:{settings['chat_port']}"
    cert = x509.load_pem_x509_certificate((state / "localhost.pem").read_bytes())
    spki = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=[f"--ignore-certificate-errors-spki-list={pin}"])
        page = await browser.new_page(viewport={"width": width, "height": 900}, locale=language)
        await page.add_init_script(
            f"localStorage.setItem('enrooted-cuga-language', '{language}');"
            f"localStorage.setItem('cuga-chat-theme', '{theme}')"
        )
        try:
            await page.goto(origin + "/chat")
            await page.locator("#username").fill("alice")
            await page.locator("#password").fill(password)
            await page.locator("#kc-login").click()
            editor = page.locator("textarea:visible, [contenteditable=true]:visible").last
            await editor.fill(
                "According to the handbook, what are the notice periods during probation and afterwards?"
            )
            async with page.expect_response(lambda r: r.url == origin + "/stream", timeout=90000) as stream:
                await editor.press("Enter")
            response = await stream.value
            events = await response.text()
            assert "event: Answer" in events
            marker = re.search(r"^event: Answer\r?\ndata: (.+)$", events, re.M)
            answer = json.loads(marker[1])
            source = next(s for s in answer["sources"] if s["scope"] == "enrooted")
            assert "ev1." not in answer["data"]
            chip = page.get_by_role("button", name=re.compile(rf"^(?:Source|Källa) {source['n']}$")).last
            await chip.focus()
            await chip.press("Enter")
            sheet = page.get_by_role("dialog").last
            await expect(sheet.locator("mark").first).to_be_visible(timeout=30000)
            link = sheet.get_by_role("link", name=re.compile("Enrooted Context"))
            href = await link.first.get_attribute("href")
            assert "/documents/" in href and "version=" in href and "chunk=" in href
            await sheet.screenshot(path=tmp_path / f"citation-{language}-{theme}.png")
            await page.keyboard.press("Escape")
            await expect(sheet).not_to_be_visible()
        finally:
            await browser.close()
