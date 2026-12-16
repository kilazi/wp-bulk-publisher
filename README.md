# wp-bulk-publisher

Bulk-schedules posts from a CSV to WordPress through the REST API. Built for the Search Atlas SEO Automation Engineer assessment (Section 2).

## What it does

For every row in `articles.csv`:

1. **Validates** the row: required fields, slug format (`^[a-z0-9]+(-[a-z0-9]+)*$`), title <= 60 chars, meta_title <= 60, meta_description <= 160, `publish_date` in the future, category in the allow-list `blog`, `guides`, `news`. It also rejects `<script>` / `<iframe>` in `body_html`.
2. **Skips** a row whose slug already exists on the site, so re-runs never create duplicates.
3. **Posts** it to `POST /wp-json/wp/v2/posts` as `status: future` with the scheduled date, the category id (resolved from the slug through `/wp/v2/categories`) and the Yoast SEO title and description.
4. **Reports** each row as `posted`, `skipped_exists`, `validation_failed` (with the reason) or `api_failed` (with the status code and message) in `report.json` and `report.csv`.

Requests are paced, and 429 / 5xx / timeouts are retried with exponential backoff that respects `Retry-After`. A failed row never stops the run. A retry after an ambiguous POST failure checks the slug first, so it can't double-post. A bad password stops the run before any row is sent.

## Yoast fields

`yoast_head` and `yoast_head_json` in the REST API are read-only. The script writes the meta keys `_yoast_wpseo_title` and `_yoast_wpseo_metadesc`. These are protected meta, so the site needs a small mu-plugin to expose them over REST (it's in the docstring of `wp_publish.py`). The script reads the values back after posting and flags the row if WordPress dropped them.

## Run it

```bash
pip install -r requirements.txt

# against a real site (use an Application Password for a dedicated Editor user)
export WP_URL=https://client.com WP_USER=bot WP_APP_PASSWORD="xxxx xxxx xxxx xxxx"
python wp_publish.py articles.csv --dry-run   # validate only, no writes
python wp_publish.py articles.csv

# against the bundled mock (no WordPress needed)
python mock_wp.py &          # fake WP REST API with categories, auth, injected 503s
WP_URL=http://127.0.0.1:18099 WP_USER=bot WP_APP_PASSWORD="abcd efgh ijkl mnop" \
  python wp_publish.py articles.csv
```

`articles.csv` has 8 sample rows: 2 valid ones and one row that breaks each validation rule. `sample_report.csv` is the report from a real run against the mock. Both valid rows were posted (one after two injected 503 retries), and the other 6 were rejected with their reasons.

## Files

- `wp_publish.py`: the script
- `mock_wp.py`: a fake WordPress REST API for local testing
- `articles.csv`: sample input
- `sample_report.csv`: output of a real run against the mock
