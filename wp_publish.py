#!/usr/bin/env python3
"""Bulk-schedule posts from articles.csv to WordPress via the REST API.

Usage:
    WP_URL=https://client.com WP_USER=bot WP_APP_PASSWORD="xxxx xxxx ..." \
        python wp_publish.py articles.csv [--dry-run] [--report report]

What it does, per row:
  1. validate (required fields, slug, lengths, future date, category allow-list)
  2. skip if a post with that slug already exists (idempotent re-runs)
  3. POST /wp-json/wp/v2/posts as status "future" with the date, category id and Yoast meta
  4. record posted / skipped_exists / validation_failed / api_failed in report.json + report.csv

Needs Python 3.11+ (datetime.fromisoformat with "Z" and offsets). Dates without an
offset are read as UTC; the content team sends offsets.

Yoast note: `yoast_head` / `yoast_head_json` in the REST response are READ-ONLY.
To write the SEO title and description we send the post meta keys
`_yoast_wpseo_title` and `_yoast_wpseo_metadesc`. Those are protected meta
(leading underscore), so the site needs a tiny mu-plugin that exposes them:

    foreach (['_yoast_wpseo_title', '_yoast_wpseo_metadesc'] as $k) {
        register_post_meta('post', $k, [
            'show_in_rest' => true, 'single' => true, 'type' => 'string',
            'auth_callback' => fn() => current_user_can('edit_posts'),
        ]);
    }

Without it WordPress silently drops the meta, so we read it back after
posting and flag the row if the values did not stick.
"""
import argparse
import csv
import email.utils
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

ALLOWED_CATEGORIES = {"blog", "guides", "news"}
REQUIRED = ["title", "slug", "meta_title", "meta_description", "body_html",
            "primary_keyword", "publish_date", "category"]
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_TITLE, MAX_META_TITLE, MAX_META_DESC = 60, 60, 160

PACE_SECONDS = 1.0          # gap between write requests, so we never hammer the site
MAX_RETRIES = 4             # per request, for 429 / 5xx / timeouts
TIMEOUT = (5, 30)           # connect, read seconds
RETRY_STATUS = {429, 500, 502, 503, 504}
UNSAFE_HTML = re.compile(r"<\s*(script|iframe|object|embed)\b", re.I)

log = logging.getLogger("wp_publish")


# ---------- validation ----------

def parse_date(value):
    """ISO 8601 -> aware datetime (naive input is treated as UTC)."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def validate(row, now):
    """Return a list of reasons; empty list means the row is valid."""
    reasons = [f"missing {f}" for f in REQUIRED if not (row.get(f) or "").strip()]
    if reasons:
        return reasons  # the other checks would only add noise

    if not SLUG_RE.match(row["slug"]):
        reasons.append(f"invalid slug '{row['slug']}' (lowercase letters, digits, hyphens only)")
    if len(row["title"]) > MAX_TITLE:
        reasons.append(f"title is {len(row['title'])} chars (max {MAX_TITLE})")
    if len(row["meta_title"]) > MAX_META_TITLE:
        reasons.append(f"meta_title is {len(row['meta_title'])} chars (max {MAX_META_TITLE})")
    if len(row["meta_description"]) > MAX_META_DESC:
        reasons.append(f"meta_description is {len(row['meta_description'])} chars (max {MAX_META_DESC})")
    if UNSAFE_HTML.search(row["body_html"]):
        # Editors have unfiltered_html, so WordPress would NOT strip these for us.
        reasons.append("body_html contains script/iframe/embed")
    if row["category"] not in ALLOWED_CATEGORIES:
        reasons.append(f"category '{row['category']}' not in {sorted(ALLOWED_CATEGORIES)}")
    try:
        if parse_date(row["publish_date"]) <= now:
            reasons.append(f"publish_date {row['publish_date']} is in the past")
    except ValueError:
        reasons.append(f"publish_date '{row['publish_date']}' is not ISO 8601")
    return reasons


# ---------- HTTP ----------

def retry_wait(r, attempt):
    """Seconds to wait: Retry-After (seconds or HTTP date) if sent, else exponential backoff."""
    ra = r.headers.get("Retry-After", "") if r is not None else ""
    if ra.isdigit():
        return min(int(ra), 120)
    try:
        when = email.utils.parsedate_to_datetime(ra)
        return min(max(0, (when - datetime.now(timezone.utc)).total_seconds()), 120)
    except (TypeError, ValueError):
        return 2 ** attempt


class WordPress:
    def __init__(self, base_url, user, app_password):
        self.api = base_url.rstrip("/") + "/wp-json/wp/v2"
        self.s = requests.Session()
        self.s.auth = (user, app_password)  # Application Password = HTTP Basic over HTTPS
        self.s.headers["User-Agent"] = "wp-publish/1.0"

    def request(self, method, path, **kw):
        """One request with retry + exponential backoff on 429 / 5xx / network errors.
        Returns the final Response (which may still be an error); raises only if
        every attempt died on the network."""
        url = self.api + path
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = self.s.request(method, url, timeout=TIMEOUT, **kw)
            except (requests.Timeout, requests.ConnectionError) as e:
                if attempt == MAX_RETRIES:
                    raise
                wait = 2 ** attempt
                log.warning("%s %s: %s, retry %d in %ss", method, path, type(e).__name__, attempt, wait)
                time.sleep(wait)
                continue
            if r.status_code not in RETRY_STATUS or attempt == MAX_RETRIES:
                return r
            wait = retry_wait(r, attempt)
            log.warning("%s %s: HTTP %s, retry %d in %ss", method, path, r.status_code, attempt, wait)
            time.sleep(wait)

    def category_ids(self):
        ids, page = {}, 1
        while True:
            r = self.request("GET", "/categories", params={"per_page": 100, "page": page})
            r.raise_for_status()
            ids.update({c["slug"]: c["id"] for c in r.json()})
            if page >= int(r.headers.get("X-WP-TotalPages", 1)):
                return ids
            page += 1

    def find_by_slug(self, slug):
        # status=any needs edit rights; it also finds drafts/scheduled posts, so re-runs never duplicate.
        r = self.request("GET", "/posts", params={"slug": slug, "status": "any", "context": "edit"})
        r.raise_for_status()
        posts = r.json()
        return posts[0] if posts else None

    def create_post(self, payload):
        """Create a post. Returns (201, post) or (status, error message).
        A POST is not blindly retried: if an attempt timed out or got a 5xx, WordPress may
        still have saved it, so before each retry we look the slug up again."""
        r = None
        for attempt in range(1, MAX_RETRIES + 1):
            if attempt > 1:
                existing = self.find_by_slug(payload["slug"])
                if existing:
                    return 201, existing
            try:
                r = self.s.post(self.api + "/posts", json=payload, timeout=TIMEOUT)
            except (requests.Timeout, requests.ConnectionError) as e:
                if attempt == MAX_RETRIES:
                    raise
                log.warning("POST /posts: %s, retry %d", type(e).__name__, attempt)
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 201:
                return 201, r.json()
            if r.status_code not in RETRY_STATUS or attempt == MAX_RETRIES:
                return r.status_code, error_message(r)
            wait = retry_wait(r, attempt)
            log.warning("POST /posts: HTTP %s, retry %d in %ss", r.status_code, attempt, wait)
            time.sleep(wait)


def build_payload(row, category_id):
    return {
        "title": row["title"],
        "slug": row["slug"],
        "content": row["body_html"],  # already checked for script/iframe in validate()
        "status": "future",
        "date_gmt": parse_date(row["publish_date"]).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        "categories": [category_id],
        "meta": {
            "_yoast_wpseo_title": row["meta_title"],
            "_yoast_wpseo_metadesc": row["meta_description"],
        },
    }


def error_message(r):
    try:
        return r.json().get("message", r.text[:200])
    except ValueError:
        return r.text[:200]


# ---------- run ----------

def run(csv_path, wp, dry_run, results):
    """Process every row, appending one result dict per row to `results`."""
    now = datetime.now(timezone.utc)
    # utf-8-sig strips the BOM Excel/Sheets add; DictReader maps by header, not by column position.
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    categories = {} if dry_run else wp.category_ids()

    for line, row in enumerate(rows, start=2):  # line 1 is the header
        row = {k: (v or "").strip() for k, v in row.items() if k}
        row["category"] = row.get("category", "").lower()
        res = {"line": line, "slug": row.get("slug", ""), "title": row.get("title", "")}
        reasons = validate(row, now)
        if not reasons and not dry_run and row["category"] not in categories:
            reasons = [f"category '{row['category']}' does not exist on the site"]
        if reasons:
            res.update(status="validation_failed", reason="; ".join(reasons))
            log.info("line %d %s: validation_failed (%s)", line, res["slug"], res["reason"])
            results.append(res)
            continue

        if dry_run:
            res.update(status="would_post")
            results.append(res)
            continue

        try:
            existing = wp.find_by_slug(row["slug"])
            if existing:
                res.update(status="skipped_exists", post_id=existing["id"])
            else:
                status, body = wp.create_post(build_payload(row, categories[row["category"]]))
                if status == 201:
                    res.update(status="posted", post_id=body["id"], link=body.get("link"))
                    meta = body.get("meta", {})
                    warnings = []
                    if (meta.get("_yoast_wpseo_title") != row["meta_title"]
                            or meta.get("_yoast_wpseo_metadesc") != row["meta_description"]):
                        warnings.append("Yoast meta not saved (register_post_meta show_in_rest missing?)")
                    if body.get("slug") != row["slug"]:
                        warnings.append(f"WordPress changed the slug to {body.get('slug')} (a trashed post holds it?)")
                    if warnings:
                        res["warning"] = "; ".join(warnings)
                else:
                    res.update(status="api_failed", http_status=status, reason=body)
        except (requests.RequestException, ValueError) as e:
            # One bad row (network death, HTTP error, non-JSON body) never stops the batch.
            res.update(status="api_failed", http_status=None, reason=f"{type(e).__name__}: {e}")
        log.info("line %d %s: %s", line, res["slug"], res["status"])
        results.append(res)
        time.sleep(PACE_SECONDS)



def write_report(results, base):
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    fields = ["line", "slug", "title", "status", "post_id", "http_status", "reason", "warning", "link"]
    with open(base + ".csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(results)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("csv_path")
    p.add_argument("--dry-run", action="store_true", help="validate only, no HTTP calls")
    p.add_argument("--report", default="report", help="report path without extension")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # Secrets come from the environment (or a secrets manager), never from the code.
    wp = None
    if not args.dry_run:
        try:
            wp = WordPress(os.environ["WP_URL"], os.environ["WP_USER"], os.environ["WP_APP_PASSWORD"])
        except KeyError as e:
            sys.exit(f"missing env var {e}")

    results = []
    try:
        run(args.csv_path, wp, args.dry_run, results)
    except (requests.RequestException, ValueError) as e:
        # Bad credentials, wrong URL or a non-WordPress answer before the first row.
        sys.exit(f"setup failed, nothing posted: {type(e).__name__}: {e}")
    finally:
        write_report(results, args.report)  # even on a crash or Ctrl-C, keep what was done

    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    log.info("done: %s -> %s.json / %s.csv", counts, args.report, args.report)
    # Non-zero exit when anything failed, so cron/CI notices.
    sys.exit(1 if any(r["status"].endswith("failed") or "warning" in r for r in results) else 0)


if __name__ == "__main__":
    main()
