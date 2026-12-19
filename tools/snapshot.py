#!/usr/bin/env python3
"""Publish a notecrumbs personal site as static files.

notecrumbs is a server, and GitHub Pages only serves files. In personal mode
notecrumbs never fetches on request: every page comes from what relay sync
has stored. So this starts notecrumbs, waits for the sync, saves every page
reachable from the index and the sitemap, and stops it again.

notecrumbs runs with `--owner-only`: the pages are the owner's own posts,
their top-level notes and articles. Other people's notes and profiles, and
the owner's replies, have no page. What a post quotes or mentions shows in
it, but is not a link. The flag is in https://github.com/glima/notecrumbs,
not in damus-io/notecrumbs.

The saved tree answers at the same URLs notecrumbs does, with four
differences a static host forces:

- A page `/a/b` is saved as `a/b.html`, which GitHub Pages serves at `/a/b`.
- Index paging uses `/?before=<time>`. A static host ignores the query, so
  those pages are saved as `/page/<time>/` and links to them are rewritten.
- A redirect (a note's bech32 URL to its permalink, say) becomes a page
  that refreshes to its target.
- A file name can be at most 255 bytes long, and some URLs are longer (a
  `nevent` that carries relay hints, say). Those are saved under the start
  of their name plus a hash of the whole URL, and links to them are
  rewritten.

Links are rewritten in pages only. The sitemap and the feeds are saved as
notecrumbs serves them.

One thing is added. notecrumbs gives its pages no icon, so each page gets
the owner's picture, which is already in its top bar, as its icon. The
picture is cut round, as notecrumbs shows it, and saved as `/favicon.png`.

Uses only the standard library, and ImageMagick to cut the icon round.
Without ImageMagick the icon is the owner's picture as it is.
"""

import argparse
import hashlib
import html
import http.client
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections import Counter, deque
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin

# Pages every personal site has, whether or not anything links to them.
SEEDS = ["/", "/sitemap.xml", "/robots.txt", "/feed.xml", "/feed.json"]

# notecrumbs logs this once the first history backfill round has finished,
# whether each relay synced or gave up (index_sync.rs).
SETTLED_LOG = "history backfill settled"

# Where a page's links are. A `content` attribute holds a link in the
# `og:image` and `twitter:image` tags, and arbitrary text in the others.
LINK = re.compile(r'(href|src|content)="([^"]+)"')
SITEMAP_LOC = re.compile(r"<loc>([^<]+)</loc>")
REDIRECTS = (301, 302, 307, 308)
MAX_REDIRECTS = 5

# The longest name a URL's last segment is saved under, in bytes: what a file
# system allows, less the `.html` a page's file gets.
MAX_NAME_BYTES = 255 - len(".html")
# What a longer name keeps: this many characters from its start, and its
# extension if it has one (`.png`, `.json`).
KEPT_NAME_CHARS = 40
EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,5}$")

# The owner's picture in the top bar of every page notecrumbs renders in
# personal mode: their profile picture, or notecrumbs' default one.
OWNER_AVATAR = re.compile(r'<img class="nc-brand-avatar" src="([^"]+)"')
# Where that picture is saved once it is cut round, and its width and height
# in pixels.
ICON_PATH = "/favicon.png"
ICON_SIZE = 128
# The most that is downloaded of a picture hosted elsewhere, in bytes.
MAX_PICTURE_BYTES = 20_000_000


def log(message):
    print(f"snapshot: {message}", file=sys.stderr, flush=True)


def round_png(picture):
    """`picture`, the bytes of an image file, as a round PNG `ICON_SIZE` wide.

    Raises OSError if ImageMagick is missing, ValueError if it can't read
    the picture, and subprocess.TimeoutExpired if it takes too long.
    """
    magick = shutil.which("magick") or shutil.which("convert")
    if magick is None:
        raise OSError("ImageMagick is not installed")
    size = f"{ICON_SIZE}x{ICON_SIZE}"
    middle = (ICON_SIZE - 1) / 2
    command = [
        magick,
        # The first frame, if the picture is animated.
        "-[0]", "-auto-orient",
        # Fill a square, cutting off what sticks out of it.
        "-resize", f"{size}^", "-gravity", "center", "-extent", size, "+gravity", "+repage",
        # A white disc on black, which becomes the square's opacity.
        "(", "-size", size, "xc:black", "-fill", "white",
        "-draw", f"circle {middle},{middle} {middle},0", ")",
        "-alpha", "off", "-compose", "CopyOpacity", "-composite",
        "-strip", "png:-",
    ]
    result = subprocess.run(command, input=picture, capture_output=True, timeout=60)
    if result.returncode != 0 or not result.stdout:
        error = result.stderr.decode(errors="replace").strip()
        raise ValueError(f"ImageMagick could not read the picture: {error[:300]}")
    return result.stdout


class Notecrumbs:
    """A notecrumbs process in personal mode, serving only the owner's posts,
    listening on localhost."""

    def __init__(self, binary, npub, base_url, db_dir, port):
        self.port = port
        self.db_file = Path(db_dir) / "data.mdb"
        self.settled = threading.Event()
        self.process = subprocess.Popen(
            [
                binary,
                "--mode", "personal",
                "--owner-only",
                "--npub", npub,
                "--base-url", base_url,
                "--db-dir", str(db_dir),
                "--bind", f"127.0.0.1:{port}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        threading.Thread(target=self._relay_log, daemon=True).start()
        self.connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)

    def _relay_log(self):
        """Pass notecrumbs' log through, noting when the backfill settles."""
        for line in self.process.stdout:
            sys.stderr.write(line)
            if SETTLED_LOG in line:
                self.settled.set()

    def check_running(self):
        code = self.process.poll()
        if code is not None:
            sys.exit(f"snapshot: notecrumbs exited with status {code}")

    def get(self, target):
        """GET `target`: (status, content type, body, Location header)."""
        for attempt in (1, 2):
            try:
                self.connection.request("GET", target)
                response = self.connection.getresponse()
                body = response.read()
                return (
                    response.status,
                    response.getheader("Content-Type", ""),
                    body,
                    response.getheader("Location"),
                )
            except (http.client.HTTPException, OSError):
                # A dropped keep-alive connection: reconnect once.
                self.connection.close()
                if attempt == 2:
                    raise

    def wait_until_listening(self, timeout=30):
        deadline = time.monotonic() + timeout
        while True:
            self.check_running()
            try:
                self.get("/robots.txt")
                return
            except (http.client.HTTPException, OSError):
                if time.monotonic() > deadline:
                    sys.exit(f"snapshot: notecrumbs is not answering on port {self.port}")
                time.sleep(0.5)

    def wait_for_sync(self, timeout, quiet):
        """Wait until relay sync has caught up, for at most `timeout` seconds.

        Two things have to happen. The first history backfill round settles:
        that brings in the owner's own notes. Then the database goes `quiet`
        seconds without a write: the context backfill (parents, quotes,
        profiles) and any backfill from the owner's own relay list run after
        that round and log nothing when they finish.

        Running out of time is not an error. Whatever is stored gets
        published, and the next run picks up the rest.
        """
        deadline = time.monotonic() + timeout
        while not self.settled.wait(1):
            self.check_running()
            if time.monotonic() > deadline:
                log(f"history backfill has not settled after {timeout}s, going on without it")
                return

        last_write = None
        quiet_since = time.monotonic()
        while time.monotonic() < deadline:
            self.check_running()
            stat = self.db_file.stat()
            write = (stat.st_mtime_ns, stat.st_size)
            if write != last_write:
                last_write = write
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= quiet:
                return
            time.sleep(1)
        log(f"nostrdb is still being written after {timeout}s, going on anyway")

    def stop(self):
        self.connection.close()
        self.process.terminate()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Snapshot:
    """Crawls a notecrumbs server into `out`.

    A *target* is what gets requested from notecrumbs: a site-relative path,
    plus `?before=<time>` on the index (the only query notecrumbs reads).
    """

    def __init__(self, server, base_url, out):
        self.server = server
        self.base_url = base_url
        self.out = out
        self.queue = deque()
        self.seen = set()
        self.saved = Counter()
        self.bytes = 0
        self.skipped = {}
        self.posts = 0
        # The icon pages get, by the owner's picture they show: see `icon_of`.
        self.icons = {}

    def target_of(self, url):
        """The target `url` names on this site, or None if it points elsewhere."""
        url = url.split("#", 1)[0]
        if url == self.base_url:
            url = "/"
        elif url.startswith((self.base_url + "/", self.base_url + "?")):
            url = url[len(self.base_url):]
        if not url.startswith("/") or url.startswith("//"):
            return None
        path, _, query = url.partition("?")
        before = parse_qs(query).get("before", [""])[0]
        if path == "/" and before.isdigit():
            return f"/?before={before}"
        # Anything else in a query is a cache-buster (`/damus.css?v=23`).
        return quote(path, safe="/%-._~!$&'()*+,;=:@")

    @staticmethod
    def published_path(target):
        """Where `target` lives on the static site."""
        if target.startswith("/?before="):
            return f"/page/{target.removeprefix('/?before=')}/"
        directory, _, name = target.rpartition("/")
        name = unquote(name)
        if len(name.encode()) > MAX_NAME_BYTES:
            extension = EXTENSION.search(name)
            short = (
                f"{name[:KEPT_NAME_CHARS]}-{hashlib.sha256(target.encode()).hexdigest()[:16]}"
                f"{extension.group() if extension else ''}"
            )
            return f"{directory}/{quote(short, safe='')}"
        return target

    def file_of(self, target, is_page):
        path = unquote(self.published_path(target))
        if path.endswith("/"):
            path += "index.html"
        elif is_page:
            path += ".html"
        file = (self.out / path.lstrip("/")).resolve()
        if not file.is_relative_to(self.out):
            raise ValueError(f"{target} would be saved outside the output directory")
        return file

    def write(self, kind, target, is_page, data):
        try:
            file = self.file_of(target, is_page)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        except (OSError, ValueError) as err:
            self.skipped[target] = f"not saved: {err}"
            return
        self.saved[kind] += 1
        self.bytes += len(data)

    def enqueue(self, url):
        """Queue the target `url` names, if it is on this site. Returns the target."""
        target = self.target_of(url)
        if target is not None and target not in self.seen:
            self.seen.add(target)
            self.queue.append(target)
        return target

    def follow(self, link):
        """Queue what a link in a page points to (`link` is a `LINK` match).

        Returns the text to put in its place: the link as it is, unless its
        target is published somewhere else, and then a link to there.
        """
        attribute, value = link.groups()
        url = html.unescape(value)
        if attribute == "content" and not url.startswith(self.base_url + "/"):
            return link.group()
        target = self.enqueue(url)
        if target is None:
            return link.group()
        published = self.published_path(target)
        if published == target:
            return link.group()
        origin = self.base_url if url.startswith(self.base_url) else ""
        _, hash_sign, fragment = url.partition("#")
        moved = html.escape(origin + published + hash_sign + fragment, quote=True)
        return f'{attribute}="{moved}"'

    def picture(self, url):
        """The bytes of the image at `url`, on this site or elsewhere."""
        target = self.target_of(url)
        if target is not None:
            status, _, body, _ = self.server.get(target)
            if status != 200:
                raise OSError(f"notecrumbs answered HTTP {status} for {target}")
            return body
        if not url.startswith(("https://", "http://")):
            raise ValueError(f"{url[:80]} is not a web address")
        request = urllib.request.Request(url, headers={"User-Agent": "notecrumbs-snapshot"})
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read(MAX_PICTURE_BYTES)

    def icon_of(self, avatar):
        """The link pages showing the owner's picture `avatar` use as their icon.

        Both are attribute values, as they are written in a page. The first
        call cuts the picture round and saves it as `ICON_PATH`. If that can't
        be done, the icon is the picture itself.
        """
        if avatar not in self.icons:
            try:
                png = round_png(self.picture(html.unescape(avatar)))
                self.write("files", ICON_PATH, False, png)
                self.icons[avatar] = ICON_PATH
            except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as err:
                log(f"the icon is the owner's picture as it is, not cut round: {err}")
                self.icons[avatar] = avatar
        return self.icons[avatar]

    def with_icon(self, page):
        """`page` with the owner's picture as its icon, unless it has an icon."""
        avatar = OWNER_AVATAR.search(page)
        if avatar is None or 'rel="icon"' in page:
            return page
        icon = f'<link rel="icon" href="{self.icon_of(avatar.group(1))}" />'
        return page.replace("</head>", f"  {icon}\n  </head>", 1)

    def redirect_page(self, target):
        url = html.escape(self.base_url + self.published_path(target), quote=True)
        return (
            '<!DOCTYPE html>\n<meta charset="utf-8">\n<title>Redirecting…</title>\n'
            f'<link rel="canonical" href="{url}">\n'
            f'<meta http-equiv="refresh" content="0; url={url}">\n'
            f'<a href="{url}">{url}</a>\n'
        ).encode()

    def save(self, target):
        """Fetch `target`, save what it answers, and queue what it links to."""
        final = target
        for _ in range(MAX_REDIRECTS + 1):
            status, content_type, body, location = self.server.get(final)
            if status not in REDIRECTS or not location:
                break
            final = self.target_of(urljoin(final, location))
            if final is None:
                self.skipped[target] = f"redirects off-site to {location}"
                return
        if status != 200:
            self.skipped[target] = f"HTTP {status}"
            return

        if not content_type.startswith("text/html"):
            self.write("files", target, False, body)
            if target == "/sitemap.xml":
                locs = SITEMAP_LOC.findall(body.decode())
                # The first entry is the index itself; the rest are posts.
                self.posts = max(len(locs) - 1, 0)
                for loc in locs:
                    self.enqueue(html.unescape(loc))
        elif final != target:
            self.write("redirects", target, True, self.redirect_page(final))
            self.enqueue(final)
        else:
            # The icon goes in last: it is a file made here, not a link to
            # follow to notecrumbs.
            page = self.with_icon(LINK.sub(self.follow, body.decode()))
            self.write("pages", target, True, page.encode())

    def run(self):
        for seed in SEEDS:
            self.enqueue(seed)
        while self.queue:
            self.server.check_running()
            self.save(self.queue.popleft())
            done = len(self.seen) - len(self.queue)
            if done % 500 == 0:
                log(f"{done} URLs done, {len(self.queue)} queued")

    def report(self):
        log(
            f"saved {self.saved['pages']} pages, {self.saved['files']} files and "
            f"{self.saved['redirects']} redirects ({self.bytes / 1e6:.1f} MB) "
            f"for {self.posts} posts"
        )
        if self.skipped:
            reasons = Counter(self.skipped.values())
            summary = ", ".join(f"{n} × {reason}" for reason, n in reasons.most_common())
            log(f"left out {len(self.skipped)} linked URLs: {summary}")
            for target, reason in sorted(self.skipped.items()):
                log(f"  {reason}: {target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--npub", required=True, help="whose notes to publish (npub or hex)")
    parser.add_argument("--base-url", required=True, help="the origin the site is published at")
    parser.add_argument("--out", required=True, type=Path, help="directory to write the site to")
    parser.add_argument("--db-dir", default="nostrdb", help="nostrdb directory, kept between runs")
    parser.add_argument("--notecrumbs", default="notecrumbs", help="notecrumbs binary")
    parser.add_argument("--port", type=int, default=3000, help="local port notecrumbs listens on")
    parser.add_argument(
        "--sync-timeout", type=int, default=600, help="longest to wait for relay sync, in seconds"
    )
    parser.add_argument(
        "--sync-quiet", type=int, default=30, help="seconds without a database write that end the wait"
    )
    args = parser.parse_args()

    out = args.out.resolve()
    if out.exists() and any(out.iterdir()):
        sys.exit(f"snapshot: {out} is not empty")
    out.mkdir(parents=True, exist_ok=True)
    Path(args.db_dir).mkdir(parents=True, exist_ok=True)

    server = Notecrumbs(args.notecrumbs, args.npub, args.base_url, args.db_dir, args.port)
    snapshot = Snapshot(server, args.base_url.rstrip("/"), out)
    try:
        server.wait_until_listening()
        server.wait_for_sync(args.sync_timeout, args.sync_quiet)
        snapshot.run()
    finally:
        server.stop()
    snapshot.report()

    if not (out / "index.html").is_file():
        sys.exit("snapshot: the index page was not saved")
    if snapshot.posts == 0:
        # A sync that brought nothing in would replace a good site with an
        # empty one. Fail, and leave the last deployment up.
        sys.exit("snapshot: the sitemap lists no posts, refusing to publish an empty site")


if __name__ == "__main__":
    main()
