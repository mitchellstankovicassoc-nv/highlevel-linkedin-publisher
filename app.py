"""Self-hosted HighLevel to LinkedIn Company Page publisher."""
import base64
import contextlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from wsgiref.simple_server import WSGIServer, make_server

GHL = "https://services.leadconnectorhq.com"
LINKEDIN = "https://api.linkedin.com/rest"
POST_ID = re.compile(r"[a-fA-F0-9]{24}")
PROFILE = re.compile(r"https://(?:www\.)?linkedin\.com/in/([A-Za-z0-9_%\-]+)/?")
PERSON = re.compile(r"urn:li:person:[A-Za-z0-9_\-]+")
POST_URN = re.compile(r"urn:li:(?:share|ugcPost):\d+")
LITTLE = re.compile(r"([\\|{}@\[\]()<>#*_~])")
HASHTAG = re.compile(r"(?<!\w)(#[\w]+)")
MAX_IMAGE = 10 * 1024 * 1024
log = logging.getLogger(__name__)


class Problem(Exception):
    pass


class RemoteError(Problem):
    def __init__(self, service, status=None):
        self.status = status
        super().__init__(
            f"{service} returned HTTP {status}." if status
            else f"{service} did not return a usable response."
        )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(service, url, *, headers=None, data=None, method=None, limit=2_000_000):
    try:
        with build_opener(NoRedirect).open(
            Request(url, headers=headers or {}, data=data, method=method), timeout=15
        ) as response:
            body = response.read(limit + 1)
            if len(body) > limit:
                raise Problem(f"{service} response exceeds the size limit.")
            return response.status, response.headers, body
    except HTTPError as error:
        raise RemoteError(service, error.code) from None
    except (URLError, OSError, ValueError):
        raise RemoteError(service) from None


def json_request(service, url, headers, payload=None):
    headers = dict(headers)
    if payload is not None:
        headers["Content-Type"] = "application/json"
    status, received, raw = request(
        service, url, headers=headers,
        data=None if payload is None else json.dumps(payload).encode(),
    )
    try:
        return status, received, json.loads(raw) if raw else {}
    except ValueError:
        raise RemoteError(service) from None


def canonical_profile(url):
    match = PROFILE.fullmatch(url.strip())
    if not match or len(match[1]) > 200:
        raise Problem("Use a LinkedIn profile URL in the form https://www.linkedin.com/in/profile-name/.")
    return f"https://www.linkedin.com/in/{match[1]}"


def format_plain(text):
    # Preserve ordinary hashtags while escaping LinkedIn's little-text metacharacters.
    parts = HASHTAG.split(text)
    return "".join(part if index % 2 else LITTLE.sub(r"\\\1", part)
                   for index, part in enumerate(parts))


def make_commentary(caption, profiles, resolve):
    if not profiles:
        raise Problem("Add at least one profile in the dashboard before submitting a post.")
    options = sorted(profiles, key=len, reverse=True)
    names = re.compile(r"(?<![\w/])@?(" + "|".join(map(re.escape, options)) + r")(?![\w/])")
    result, mentioned = [], {}
    offset = 0
    for match in names.finditer(caption):
        name = match[1]
        if name not in mentioned:
            mentioned[name] = resolve(profiles[name])
        result.extend((format_plain(caption[offset:match.start()]),
                       f"@[{name}]({mentioned[name]})"))
        offset = match.end()
    if not mentioned:
        raise Problem("The caption must contain at least one registered display name, with exact spelling and case.")
    result.append(format_plain(caption[offset:]))
    return "".join(result), list(mentioned)


class Publisher:
    def __init__(self, cfg, database):
        self.cfg = cfg
        self.database = str(database)
        self.ghl_headers = {
            "Authorization": "Bearer " + cfg["GHL_TOKEN"], "Version": "2023-02-21",
        }
        self.linkedin_headers = {
            "Authorization": "Bearer " + cfg["LINKEDIN_ACCESS_TOKEN"],
            "Linkedin-Version": cfg["LINKEDIN_VERSION"],
            "X-Restli-Protocol-Version": "2.0.0",
        }
        self.author = cfg["LINKEDIN_ORGANIZATION_URN"]
        self.live = cfg.get("PUBLISH_MODE") == "live"
        self.media_hosts = set(cfg.get("GHL_MEDIA_HOSTS", "").lower().split())
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS profiles(
                    name TEXT PRIMARY KEY, url TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs(
                    id TEXT PRIMARY KEY, status TEXT NOT NULL, due REAL,
                    updated REAL NOT NULL, details TEXT NOT NULL, urn TEXT);
            """)

    @contextlib.contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def register(self, name, url):
        name = name.strip()
        if (not 2 <= len(name) <= 128
                or not any(char.isalpha() for char in name)
                or any(char in "@[](){}<>|\\\r\n" or ord(char) < 32 for char in name)):
            raise Problem("Enter the exact, visible LinkedIn display name.")
        url = canonical_profile(url)
        with self.db() as db:
            db.execute("INSERT INTO profiles VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET url=excluded.url",
                       (name, url))

    def source(self, post_id):
        location = quote(self.cfg["GHL_LOCATION_ID"], safe="")
        _, _, data = json_request("HighLevel", f"{GHL}/social-media-posting/{location}/posts/{post_id}",
                                  self.ghl_headers)
        post = (data.get("results") or {}).get("post") or {}
        if post.get("_id") != post_id or post.get("locationId") != self.cfg["GHL_LOCATION_ID"]:
            raise Problem("HighLevel did not return the expected post and location.")
        if (post.get("postApprovalDetails") or {}).get("approvalStatus") != "approved":
            raise Problem("HighLevel has not approved this post.")
        if post.get("status") not in {"scheduled", "published"}:
            raise Problem("The HighLevel post is no longer scheduled or published.")
        accounts = set(post.get("accountIds") or [])
        accounts.update([post.get("accountId")])
        if self.cfg["GHL_ANCHOR_ACCOUNT_ID"] not in accounts:
            raise Problem("The post does not include the configured HighLevel source account.")
        excluded = set(self.cfg.get("GHL_LINKEDIN_ACCOUNT_IDS", "").split())
        if post.get("platform") == "linkedin" or accounts & excluded:
            raise Problem("Remove LinkedIn from this HighLevel post to avoid duplicate publishing.")
        if self.cfg["GHL_ROUTING_TAG_ID"] not in (post.get("tags") or []):
            raise Problem("The post does not have the designated internal routing tag.")
        if post.get("type") != "post":
            raise Problem("This release handles standard posts.")
        return post

    def due_time(self, post):
        try:
            date = datetime.fromisoformat(post["displayDate"])
            if date.tzinfo is None:
                raise ValueError()
            return date.timestamp()
        except (ValueError, TypeError, KeyError):
            raise Problem("HighLevel did not return a display date with a timezone.") from None

    def resolve(self, url):
        query = urlencode({"q": "vanityUrlAsOrganization", "vanityUrl": url, "organization": self.author})
        try:
            _, _, data = json_request("LinkedIn mention lookup", f"{LINKEDIN}/vanityUrl?{query}",
                                      self.linkedin_headers)
        except RemoteError as error:
            if error.status == 403:
                raise Problem("LinkedIn denied mention lookup. Check Page permissions and r_organization_followers access.") from None
            raise
        matches = data.get("elements") or []
        urn = matches[0].get("member") if len(matches) == 1 else ""
        if not isinstance(urn, str) or not PERSON.fullmatch(urn):
            raise Problem(f"LinkedIn couldn't resolve {url}. Confirm the profile URL and that the person follows the Page.")
        return urn

    def prepare(self, post):
        caption = post.get("summary")
        if (not isinstance(caption, str) or not caption.strip()
                or len(caption.encode("utf-16-le")) // 2 > 3000):
            raise Problem("Provide a caption within LinkedIn's 3,000 character limit.")
        media = post.get("media") or []
        if len(media) > 20:
            raise Problem("LinkedIn supports up to 20 images.")
        for item in media:
            if item.get("type") not in {"image/jpeg", "image/jpg", "image/png"}:
                raise Problem("This release supports text and JPEG/PNG images. Publish other formats directly in LinkedIn.")
            url = urlsplit(item.get("url") or "")
            if (url.scheme != "https" or url.hostname not in self.media_hosts
                    or url.username or url.password or url.port not in (None, 443)):
                raise Problem("Approve the HighLevel media hostname in GHL_MEDIA_HOSTS before rerunning.")
        with self.db() as db:
            profiles = {row["name"]: row["url"] for row in db.execute("SELECT * FROM profiles")}
        commentary, names = make_commentary(caption, profiles, self.resolve)
        return commentary, names, media

    def update(self, post_id, status, details, due=None, urn=None):
        with self.db() as db:
            db.execute("""
                UPDATE jobs SET status=?, details=?, updated=?, due=COALESCE(?, due), urn=?
                WHERE id=?
            """, (status, details, time.time(), due, urn, post_id))

    def accept(self, post_id):
        with self.db() as db:
            result = db.execute("""
                INSERT INTO jobs (id, status, updated, details) VALUES (?, 'checking', ?, '')
                ON CONFLICT(id) DO UPDATE SET status='checking', updated=excluded.updated, details=''
                WHERE jobs.status='blocked' OR
                    (jobs.status='checking' AND jobs.updated < excluded.updated-1800)
            """, (post_id, time.time()))
            if result.rowcount == 0:
                return db.execute("SELECT status FROM jobs WHERE id=?", (post_id,)).fetchone()["status"]
        try:
            post = self.source(post_id)
            due = self.due_time(post)
            if due <= time.time():
                raise Problem("The HighLevel scheduled time has passed. Schedule a new approved post.")
            _, names, _ = self.prepare(post)
        except Problem as error:
            self.update(post_id, "blocked", str(error))
            raise
        except Exception:
            self.update(post_id, "blocked", "Unexpected error during preparation. Check the server log.")
            raise
        status = "scheduled" if self.live else "preview"
        self.update(post_id, status, "Resolved: " + ", ".join(names), due)
        return status

    def upload_image(self, item):
        _, headers, image = request("HighLevel media", item["url"], limit=MAX_IMAGE)
        kind = headers.get_content_type()
        if kind not in {"image/jpeg", "image/png"}:
            raise Problem("The HighLevel media URL must serve a JPEG or PNG.")
        _, _, initialized = json_request("LinkedIn Images", LINKEDIN + "/images?action=initializeUpload",
                                         self.linkedin_headers, {"initializeUploadRequest": {"owner": self.author}})
        value = initialized.get("value") or {}
        upload_url = urlsplit(value.get("uploadUrl") or "")
        host = upload_url.hostname or ""
        if (upload_url.scheme != "https" or not (host in {"linkedin.com", "licdn.com"}
                or host.endswith((".linkedin.com", ".licdn.com"))) or upload_url.username
                or upload_url.password or upload_url.port not in (None, 443)):
            raise Problem("LinkedIn did not return a valid image upload URL.")
        urn = value.get("image")
        if not isinstance(urn, str) or not re.fullmatch(r"urn:li:image:[A-Za-z0-9_-]+", urn):
            raise Problem("LinkedIn did not return an image ID.")
        request("LinkedIn image upload", value["uploadUrl"],
                headers={"Authorization": self.linkedin_headers["Authorization"], "Content-Type": kind},
                data=image, method="PUT")
        for _ in range(10):
            _, _, result = json_request("LinkedIn image status", f"{LINKEDIN}/images/{quote(urn, safe='')}",
                                        self.linkedin_headers)
            if result.get("status") == "AVAILABLE":
                image_ref = {"id": urn}
                if item.get("altText"):
                    image_ref["altText"] = item["altText"][:4086]
                return image_ref
            if result.get("status") == "PROCESSING_FAILED":
                break
            time.sleep(2)
        raise Problem("LinkedIn did not finish processing the image. Check the file and rerun.")

    def publish_due(self):
        if not self.live:
            return
        with self.db() as db:
            row = db.execute("""
                UPDATE jobs SET status='preparing', updated=?
                WHERE id=(SELECT id FROM jobs WHERE status='scheduled' AND due<=? ORDER BY due LIMIT 1)
                RETURNING id, due
            """, (time.time(), time.time())).fetchone()
        if row is None:
            return
        post_id = row["id"]
        try:
            post = self.source(post_id)
            due = self.due_time(post)
            if due > time.time():
                self.update(post_id, "scheduled", "HighLevel schedule moved.", due)
                return
            if time.time() - due > 900:
                raise Problem("The schedule is over 15 minutes old. Reschedule in HighLevel before publishing.")
            commentary, names, media = self.prepare(post)
            images = [self.upload_image(item) for item in media]
            payload = {
                "author": self.author, "commentary": commentary, "visibility": "PUBLIC",
                "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                                 "thirdPartyDistributionChannels": []},
                "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False,
            }
            if images:
                payload["content"] = {"media": images[0]} if len(images) == 1 else {
                    "multiImage": {"images": images}
                }
        except Problem as error:
            self.update(post_id, "blocked", str(error))
            return
        except Exception:
            self.update(post_id, "blocked", "Unexpected error before submitting to LinkedIn.")
            raise

        # Persist the attempt before making the non-idempotent request.
        self.update(post_id, "submitting", "Check LinkedIn before replaying an interrupted submission.")
        try:
            status, response_headers, _ = json_request(
                "LinkedIn Posts", LINKEDIN + "/posts", self.linkedin_headers, payload
            )
        except RemoteError as error:
            if error.status in {400, 401, 403, 404, 422, 429}:
                self.update(post_id, "blocked", str(error))
            else:
                self.update(post_id, "verify", f"{error} Check the LinkedIn Page for a published copy.")
            return
        urn = response_headers.get("x-restli-id", "")
        if status == 201 and POST_URN.fullmatch(urn):
            self.update(post_id, "published", "Submitted with mentions: " + ", ".join(names), urn=urn)
        else:
            self.update(post_id, "verify", "LinkedIn returned an unexpected result. Check the Page before retrying.")

    def recover(self):
        with self.db() as db:
            db.execute("""
                UPDATE jobs SET status='blocked', details='Interrupted before submission. Reschedule in HighLevel.'
                WHERE status='preparing' AND updated < ?
            """, (time.time() - 1800,))
            db.execute("""
                UPDATE jobs SET status='verify', details='Interrupted during submission. Check the LinkedIn Page.'
                WHERE status='submitting' AND updated < ?
            """, (time.time() - 1800,))


class Dashboard:
    def __init__(self, publisher):
        self.publisher = publisher
        cfg = publisher.cfg
        credentials = f'{cfg["DASHBOARD_USER"]}:{cfg["DASHBOARD_PASSWORD"]}'
        self.basic = "Basic " + base64.b64encode(credentials.encode()).decode()
        self.bearer = "Bearer " + cfg["WEBHOOK_SECRET"]
        self.csrf = hmac.digest(cfg["DASHBOARD_PASSWORD"].encode(), b"profiles-form", "sha256").hex()
        self.css = Path(__file__).with_name("style.css").read_bytes()

    def __call__(self, env, start):
        def send(status, body, content_type="application/json", extra=()):
            start(status, [("Content-Type", content_type), ("Cache-Control", "no-store"),
                           ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
                           ("Content-Security-Policy",
                            "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'"),
                           *extra])
            return [body if isinstance(body, bytes) else body.encode()]

        def reply(http_status, **data):
            return send(http_status, json.dumps(data))

        def authorized(expected):
            actual = env.get("HTTP_AUTHORIZATION", "")
            return hmac.compare_digest(expected.encode(), actual.encode())

        def body():
            try:
                length = int(env.get("CONTENT_LENGTH") or 0)
                if not 0 < length <= 4096:
                    raise ValueError()
                return env["wsgi.input"].read(length).decode()
            except (ValueError, OSError):
                raise Problem("Send a request body of up to 4 KB.") from None

        path, method = env["PATH_INFO"], env["REQUEST_METHOD"]
        if (path, method) == ("/health", "GET"):
            return reply("200 OK", status="ok")
        if (path, method) == ("/webhook/highlevel", "POST"):
            if not authorized(self.bearer):
                return reply("401 Unauthorized", error="Invalid webhook credentials.")
            try:
                incoming = json.loads(body())
                post_id = incoming.get("postId") if isinstance(incoming, dict) else None
                if not isinstance(post_id, str) or not POST_ID.fullmatch(post_id):
                    raise Problem("Supply the HighLevel Social Planner Post ID.")
                state = self.publisher.accept(post_id.lower())
                return reply("202 Accepted", postId=post_id, status=state)
            except ValueError:
                return reply("400 Bad Request", error="Expected a JSON object.")
            except RemoteError as error:
                return reply("502 Bad Gateway", error=str(error))
            except Problem as error:
                return reply("422 Unprocessable Entity", error=str(error))

        if not authorized(self.basic):
            return send("401 Unauthorized", "Sign in to view the publisher.", "text/plain",
                        [("WWW-Authenticate", 'Basic realm="LinkedIn Publisher", charset="UTF-8"')])
        if (path, method) == ("/style.css", "GET"):
            return send("200 OK", self.css, "text/css")
        if (path, method) == ("/profiles", "POST"):
            try:
                form = parse_qs(body(), max_num_fields=3)
                if not hmac.compare_digest(form.get("csrf", [""])[0].encode(), self.csrf.encode()):
                    return reply("403 Forbidden", error="Refresh the dashboard and try again.")
                self.publisher.register(form.get("name", [""])[0], form.get("url", [""])[0])
            except (Problem, ValueError) as error:
                return send("422 Unprocessable Entity", self.render(str(error)), "text/html; charset=utf-8")
            return send("303 See Other", b"", extra=[("Location", "/")])
        if (path, method) == ("/", "GET"):
            return send("200 OK", self.render(), "text/html; charset=utf-8")
        return reply("404 Not Found", error="Page not found.")

    def render(self, error=""):
        with self.publisher.db() as db:
            jobs = db.execute("SELECT * FROM jobs ORDER BY updated DESC LIMIT 50").fetchall()
            profiles = db.execute("SELECT * FROM profiles ORDER BY name").fetchall()
        job_rows = []
        for job in jobs:
            due = datetime.fromtimestamp(job["due"], timezone.utc).strftime("%b %d, %H:%M UTC") if job["due"] else "—"
            link = (f'<a href="https://www.linkedin.com/feed/update/{escape(job["urn"])}/">View post</a>'
                    if job["urn"] else "")
            job_rows.append(
                f'<tr><td><code>{escape(job["id"])}</code></td>'
                f'<td><span class="status {escape(job["status"])}">{escape(job["status"])}</span></td>'
                f'<td>{due}</td><td>{escape(job["details"])} {link}</td></tr>'
            )
        rows = "".join(job_rows) or '<tr><td colspan="4" class="empty">No workflow submissions yet.</td></tr>'
        profile_rows = "".join(
            f'<li><a href="{escape(profile["url"])}">{escape(profile["name"])}</a></li>'
            for profile in profiles
        ) or '<li class="empty">No profiles registered yet.</li>'
        mode = "Live publishing" if self.publisher.live else "Preview mode"
        banner = f'<p role="alert" class="alert">{escape(error)}</p>' if error else ""
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LinkedIn Publisher</title><link rel="stylesheet" href="/style.css"></head>
<body><main>
<header><div><h1>LinkedIn Publisher</h1>
<p>Publish approved HighLevel posts with personal LinkedIn mentions.</p></div><span class="mode">{mode}</span></header>
{banner}
<div class="columns">
<section aria-labelledby="activity"><h2 id="activity">Publishing activity</h2>
<div class="table"><table><thead><tr><th>HighLevel post</th><th>Status</th><th>Scheduled</th><th>Details</th></tr></thead>
<tbody>{rows}</tbody></table></div></section>
<section aria-labelledby="profiles"><h2 id="profiles">Mention profiles</h2>
<p>Use the display name exactly as it appears on LinkedIn and in the approved caption.</p>
<form action="/profiles" method="post"><input type="hidden" name="csrf" value="{self.csrf}">
<label>Display name <input name="name" required maxlength="128" placeholder="Jane Smith"></label>
<label>LinkedIn profile URL <input name="url" type="url" required maxlength="260" placeholder="https://www.linkedin.com/in/jane-smith/"></label>
<button>Save profile</button></form><ul>{profile_rows}</ul></section>
</div></main></body></html>"""


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def run():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = os.environ
    required = ("GHL_LOCATION_ID", "GHL_TOKEN", "GHL_ANCHOR_ACCOUNT_ID", "GHL_ROUTING_TAG_ID",
                "LINKEDIN_ACCESS_TOKEN", "LINKEDIN_ORGANIZATION_URN", "LINKEDIN_VERSION",
                "DASHBOARD_USER", "DASHBOARD_PASSWORD", "WEBHOOK_SECRET")
    missing = [key for key in required if not cfg.get(key)]
    if missing:
        raise SystemExit("Missing environment variables: " + ", ".join(missing))
    if min(len(cfg["DASHBOARD_PASSWORD"]), len(cfg["WEBHOOK_SECRET"])) < 24:
        raise SystemExit("DASHBOARD_PASSWORD and WEBHOOK_SECRET must each be at least 24 characters.")
    if cfg["DASHBOARD_PASSWORD"] == cfg["WEBHOOK_SECRET"]:
        raise SystemExit("Use distinct dashboard and webhook secrets.")
    if not re.fullmatch(r"urn:li:organization:\d+", cfg["LINKEDIN_ORGANIZATION_URN"]):
        raise SystemExit("Invalid LINKEDIN_ORGANIZATION_URN.")
    if not re.fullmatch(r"\d{4}(0[1-9]|1[0-2])", cfg["LINKEDIN_VERSION"]):
        raise SystemExit("Set LINKEDIN_VERSION to a supported YYYYMM marketing API version.")
    if cfg.get("PUBLISH_MODE", "preview") not in {"preview", "live"}:
        raise SystemExit("PUBLISH_MODE must be preview or live.")
    database = Path(cfg.get("DATABASE_PATH", "data/publisher.sqlite3"))
    database.parent.mkdir(parents=True, exist_ok=True)
    publisher = Publisher(cfg, database)
    stop = threading.Event()

    def work():
        while not stop.is_set():
            try:
                publisher.recover()
                publisher.publish_due()
            except Exception:
                log.exception("Publisher worker encountered an unexpected error.")
            stop.wait(3)

    with make_server(cfg.get("BIND", "127.0.0.1"), int(cfg.get("PORT", "8000")),
                     Dashboard(publisher), server_class=ThreadedServer) as server:
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        try:
            log.info("Publisher listening on %s:%d", *server.server_address[:2])
            server.serve_forever()
        finally:
            stop.set()


if __name__ == "__main__":
    run()
