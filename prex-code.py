"""
BHA Third Eye Retrieval Engine
Tier 1: Direct RSS
Tier 2: ScrapingBee (Cloudflare / JS)
Tier 3: Newsletter (IMAP, optional)
"""

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import List
import xml.etree.ElementTree as ET
import urllib.request, urllib.parse
import hashlib
import gzip
import os
import logging
import imaplib
import email
from io import BytesIO
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

# ----------------- Config -----------------

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

SCRAPINGBEE_API_KEY = os.getenv("SCRAPINGBEE_API_KEY")
NEWSLETTER_EMAIL = os.getenv("NEWSLETTER_EMAIL")  # Optional
NEWSLETTER_PASSWORD = os.getenv("NEWSLETTER_PASSWORD")  # Optional

if not SCRAPINGBEE_API_KEY:
    raise RuntimeError("Missing SCRAPINGBEE_API_KEY")

# ----------------- App -----------------

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
app = FastAPI(title="BHA Third Eye Retrieval Engine v2.1")

# ----------------- Models -----------------

class RSSRequest(BaseModel):
    feeds: List[str]

class RSSItem:
    def __init__(self, id, title, url, content, published, source, tier):
        self.id = id
        self.title = title
        self.url = url
        self.content = content
        self.published = published
        self.source = source
        self.tier = tier

# ----------------- Helpers -----------------

def clean_text(el):
    return el.text.strip() if el is not None and el.text else ""

def hash_id(*parts):
    return hashlib.md5("".join(parts).encode("utf-8", "ignore")).hexdigest()

# ----------------- RSS Parsing -----------------

def parse_rss(xml: str, source: str, tier: str) -> list[RSSItem]:
    items = []
    try:
        root = ET.fromstring(xml)
    except Exception:
        logger.exception("XML parse failed")
        return items

    for el in root.iter():
        tag = el.tag.lower()
        if tag.endswith("item") or tag.endswith("entry"):
            title = link = content = published = ""

            for c in el:
                ct = c.tag.lower()
                if ct.endswith("title"):
                    title = clean_text(c)
                elif ct.endswith("link"):
                    link = c.attrib.get("href") or clean_text(c)
                elif ct.endswith(("description", "summary", "content")):
                    content = clean_text(c)
                elif ct.endswith(("pubdate", "published", "updated")):
                    published = clean_text(c)

            if title and link:
                items.append(
                    RSSItem(
                        id=hash_id(link, published),
                        title=title[:200],
                        url=link,
                        content=content[:4000],
                        published=published,
                        source=source,
                        tier=tier
                    )
                )

    return items[:25]

# ----------------- Tier 1: Direct Fetch -----------------

def fetch_direct(url: str) -> list[RSSItem]:
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/rss+xml, application/xml;q=0.9,*/*;q=0.8",
        "Accept-Encoding": "gzip"
    }

    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.GzipFile(fileobj=BytesIO(raw)).read()
            return parse_rss(raw.decode("utf-8", "ignore"), url, "direct")
    except Exception:
        return []

# ----------------- Tier 2: ScrapingBee -----------------

# ----------------- Tier 2: ScrapingBee -----------------

import requests
import time

def fetch_via_scrapingbee(url: str, retries: int = 3) -> list[RSSItem]:
    """
    Fetch a web page via ScrapingBee with JS rendering and premium proxy.
    Retries on failure. Returns a list of RSSItem objects.
    """
    if not SCRAPINGBEE_API_KEY:
        logger.error("ScrapingBee API key not set.")
        return []

    api_url = "https://api.scrapingbee.com/v1/"
    params = {
        "api_key": SCRAPINGBEE_API_KEY,
        "url": url,
        "render_js": "true",
        "premium_proxy": "true",
        "block_ads": "false",
    }

    for attempt in range(1, retries + 1):
        try:
            response = requests.get(api_url, params=params, timeout=30)
            response.raise_for_status()
            html = response.text

            # Basic check for Cloudflare challenge
            if "Attention Required!" in html or "cf-browser-verification" in html:
                logger.warning(f"Cloudflare challenge detected for {url} (attempt {attempt}). Retrying...")
                time.sleep(3)
                continue

            # Parse fetched HTML as RSS feed
            items = parse_rss(html, url, "third_eye")
            if items:
                return items
            else:
                logger.info(f"No items parsed from {url} on attempt {attempt}. Retrying...")
                time.sleep(2)
        except requests.RequestException as e:
            logger.warning(f"ScrapingBee request failed for {url} on attempt {attempt}: {e}")
            time.sleep(2)

    logger.error(f"All retries failed for {url}. Returning empty list.")
    return []

# ----------------- Smart Fetch -----------------

def smart_fetch(url: str) -> list[RSSItem]:
    items = fetch_direct(url)
    if items:
        return items
    return fetch_via_scrapingbee(url)

# ----------------- Tier 3: Newsletter (Optional) -----------------

def fetch_newsletters() -> list[RSSItem]:
    if not NEWSLETTER_EMAIL or not NEWSLETTER_PASSWORD:
        logger.info("Newsletter credentials not set. Skipping newsletter fetch.")
        return []

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(NEWSLETTER_EMAIL, NEWSLETTER_PASSWORD)
        mail.select("inbox")

        _, data = mail.search(None, "UNSEEN")
        results = []

        for num in data[0].split():
            _, msg_data = mail.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(msg_data[0][1])

            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/html":
                        body = part.get_payload(decode=True).decode("utf-8", "ignore")
            else:
                body = msg.get_payload(decode=True).decode("utf-8", "ignore")

            results.append(
                RSSItem(
                    id=hash_id(msg["subject"], msg["date"]),
                    title=msg["subject"],
                    url="email",
                    content=body[:4000],
                    published=msg["date"],
                    source="newsletter",
                    tier="newsletter"
                )
            )

        return results
    except Exception:
        logger.exception("Newsletter fetch failed")
        return []

# ----------------- API -----------------

@app.post("/third-eye/intel")
async def retrieve_intel(request: RSSRequest):
    if not request.feeds:
        raise HTTPException(400, "No feeds provided")

    results = []

    # Fetch RSS feeds concurrently
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(smart_fetch, f) for f in request.feeds]
        for f in futures:
            for item in f.result():
                results.append(item.__dict__)

    # Fetch newsletters only if credentials exist
    for n in fetch_newsletters():
        results.append(n.__dict__)

    return {
        "status": "success",
        "timestamp": datetime.utcnow().isoformat(),
        "total_items": len(results),
        "data": results
    }

@app.get("/health")
async def health():
    return {"status": "healthy", "engine": "BHA Third Eye v2.1"}

# ----------------- Run -----------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
