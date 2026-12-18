"""
GRAP Alert - Fetcher Lambda
Runs every hour (EventBridge schedule). Reads the CAQM orders web page,
finds PDF links that look like GRAP orders, and copies any NEW one into
S3 under orders/. Putting a PDF there triggers the Extractor Lambda.

Environment variables:
  BUCKET           your S3 bucket name
  ORDERS_PAGE_URL  the CAQM page that lists GRAP orders
  KEYWORD          only keep links whose URL or text contains this (default "grap"; empty = keep all)
  SEED             "true" on the very first run: remember existing PDFs without alerting anyone
"""
import hashlib
import os
import re
import urllib.request
from urllib.parse import urljoin

import boto3
from botocore.exceptions import ClientError

s3 = boto3.client("s3")

BUCKET = os.environ["BUCKET"]
PAGE_URL = os.environ["ORDERS_PAGE_URL"]
KEYWORD = os.environ.get("KEYWORD", "grap").lower()
SEED = os.environ.get("SEED", "false").lower() == "true"

# Finds <a ... href="something.pdf" ...>link text</a> and captures (href, link text)
LINK_RE = re.compile(r'<a\s[^>]*href=["\']([^"\']+?\.pdf)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")  # strips HTML tags out of link text
HEADERS = {"User-Agent": "Mozilla/5.0 (GRAP Alert hackathon project)"}


def download(url):
    """Download a URL and return its raw bytes."""
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read()


def already_seen(key):
    """True if we've stored this object in S3 before."""
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except ClientError:
        return False


def ascii_only(text):
    """S3 metadata must be plain ASCII, so drop anything else (e.g. Hindi text)."""
    return text.encode("ascii", "ignore").decode()


def lambda_handler(event, context):
    html = download(PAGE_URL).decode("utf-8", errors="ignore")
    found, new = 0, 0

    for href, raw_text in LINK_RE.findall(html):
        link_text = TAG_RE.sub("", raw_text).strip()
        pdf_url = urljoin(PAGE_URL, href)  # turns "/docs/a.pdf" into a full URL

        # Skip PDFs that aren't about GRAP
        if KEYWORD and KEYWORD not in f"{pdf_url} {link_text}".lower():
            continue
        found += 1

        # A short fingerprint of the URL gives each order a stable ID
        order_id = hashlib.sha256(pdf_url.encode()).hexdigest()[:16]
        marker = f"seen/{order_id}"
        if already_seen(marker):
            continue

        if not SEED:
            pdf = download(pdf_url)
            s3.put_object(
                Bucket=BUCKET,
                Key=f"orders/{order_id}.pdf",
                Body=pdf,
                ContentType="application/pdf",
                Metadata={"source-url": ascii_only(pdf_url)[:1000], "title": ascii_only(link_text)[:200]},
            )
        # Write the marker AFTER the PDF, so a crash never makes us skip an order
        s3.put_object(Bucket=BUCKET, Key=marker, Body=pdf_url.encode())
        new += 1

    print(f"GRAP PDFs on page: {found}, new: {new}, seed mode: {SEED}")
    return {"found": found, "new": new}
