#!/usr/bin/env python3
"""Tiny fake WordPress REST API for testing wp_publish.py locally.

- Basic auth must be bot / "abcd efgh ijkl mnop" (Application Password format)
- GET  /wp-json/wp/v2/categories          -> blog, guides, news
- GET  /wp-json/wp/v2/posts?slug=x        -> existing posts with that slug
- POST /wp-json/wp/v2/posts               -> 201, stores the post and its meta
- The first two POSTs for slug "ergonomic-chair-checklist" return 503, to exercise retry.
"""
import base64, json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

AUTH = "Basic " + base64.b64encode(b"bot:abcd efgh ijkl mnop").decode()
CATEGORIES = [{"id": 3, "slug": "blog"}, {"id": 4, "slug": "guides"}, {"id": 5, "slug": "news"}]
POSTS = []
FLAKY = {"ergonomic-chair-checklist": 2}


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, headers=None):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        if self.headers.get("Authorization") != AUTH:
            self.send(401, {"code": "rest_not_logged_in", "message": "Sorry, you are not allowed to do that."})
            return False
        return True

    def do_GET(self):
        if not self.authed():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/wp-json/wp/v2/categories":
            return self.send(200, CATEGORIES, {"X-WP-Total": str(len(CATEGORIES)), "X-WP-TotalPages": "1"})
        if u.path == "/wp-json/wp/v2/posts":
            slug = q.get("slug", [None])[0]
            return self.send(200, [p for p in POSTS if p["slug"] == slug])
        self.send(404, {"code": "rest_no_route", "message": "No route was found."})

    def do_POST(self):
        if not self.authed():
            return
        if urlparse(self.path).path != "/wp-json/wp/v2/posts":
            return self.send(404, {"code": "rest_no_route", "message": "No route was found."})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if FLAKY.get(body.get("slug"), 0) > 0:
            FLAKY[body["slug"]] -= 1
            return self.send(503, {"code": "service_unavailable", "message": "Upstream busy"}, {"Retry-After": "1"})
        post = {
            "id": 100 + len(POSTS), "slug": body["slug"], "status": body["status"],
            "date_gmt": body["date_gmt"], "categories": body["categories"],
            "title": {"raw": body["title"]}, "meta": body.get("meta", {}),
            "link": f"https://client.example/?p={100 + len(POSTS)}",
        }
        POSTS.append(post)
        self.send(201, post)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18099
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
