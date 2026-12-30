#!/usr/bin/env python3
"""YT: a YouTube client that runs inside a-Shell (0.2).

    python3 yt.py            start
    python3 yt.py update     update yt-dlp

A local server on 127.0.0.1 serves the page, yt-dlp finds the videos, iOS plays
the HLS stream. There is no server of ours: what you keep stays in
~/Documents/.yt on the phone. Signing in is Google's own page; only its youtube.com cookies are kept.

The page is shown in our own full screen WKWebView over a-Shell's window. That
trick is from BariStore (MIT, github.com/barismd/BariStore, baristore/bridge.py),
rewritten small.
"""

import ctypes
import hashlib
import json
import os
import queue
import re
import secrets
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse
from xml.etree import ElementTree

VERSION = "0.4"
PORT = 8765                     # fixed, so the page's history (localStorage) survives a restart
ASHELL = os.environ.get("TERM_PROGRAM") == "a-Shell"
DOCS = os.path.expanduser("~/Documents" if ASHELL else os.environ.get("YT_HOME", "~/yt-test"))
DATA = os.path.join(DOCS, ".yt")
DOWNLOADS = os.path.join(DOCS, "Downloads")
LOG = os.path.join(DOCS, "yt-log.txt")
yt_dlp = None                   # loaded by main()


def log(text):
    try:
        with open(LOG, "a") as f:
            f.write(text + "\n")
    except OSError:
        pass


class Problem(Exception):
    """An error whose text is meant for the page."""


# ---------------------------------------------------------------- yt-dlp

def load_ytdlp():
    # An old yt-dlp no longer reads YouTube: looked at before the import, so the new one is the one loaded.
    from importlib import invalidate_caches, metadata
    try:
        old = metadata.version("yt-dlp") < "2026.10"
    except metadata.PackageNotFoundError:
        old = True
    if old and ASHELL:
        print("Installing the current yt-dlp (first run only)...")
        os.system("pip install -U yt-dlp")
        # The packages' folder may have been made just now: this Python did not have it on its path at start.
        import site
        for folder in (site.getusersitepackages(),
                       os.path.expanduser("~/Library/lib/python%d.%d/site-packages" % sys.version_info[:2])):
            if os.path.isdir(folder):
                site.addsitedir(folder)
        invalidate_caches()
    try:
        import yt_dlp
        import yt_dlp.networking
        import yt_dlp.networking.exceptions
    except ImportError:
        sys.exit("yt-dlp is installed, run it once more: python3 yt.py")
    return yt_dlp


class Quiet:
    def debug(self, m):
        pass

    def warning(self, m):
        pass

    def error(self, m):
        log(m)


def options(**extra):
    opts = {"quiet": True, "no_warnings": True, "logger": Quiet(), "socket_timeout": 20,
            "cachedir": os.path.join(DATA, "cache")}
    opts.update(extra)
    return opts


def extract(url, **extra):
    with yt_dlp.YoutubeDL(options(ignore_no_formats_error=True, **extra)) as y:
        return y.extract_info(url, download=False)


# ---------------------------------------------------------------- small things

def fetch(url, data=None, headers=None, method=None, form=False):
    """(status, body) of a request, through yt-dlp's networking (it has the certificates)."""
    headers = dict(headers or {})
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        data = (urlencode(data) if form else json.dumps(data)).encode()
    request = yt_dlp.networking.Request(url, data=data, headers=headers, method=method)
    with yt_dlp.YoutubeDL(options()) as y:
        try:
            response = y.urlopen(request)
            return response.status, response.read()
        except yt_dlp.networking.exceptions.HTTPError as e:
            return e.status, e.response.read()


def get_json(url, **kw):
    status, body = fetch(url, **kw)
    if status >= 400:
        raise Problem("The server answered %d" % status)
    return json.loads(body or b"{}")


def stored(name, default):
    try:
        with open(os.path.join(DATA, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def store(name, value):
    os.makedirs(DATA, exist_ok=True)
    path = os.path.join(DATA, name)
    with open(path + ".new", "w") as f:
        json.dump(value, f)
    os.chmod(path + ".new", 0o600)
    os.replace(path + ".new", path)


class Cache:
    def __init__(self, seconds, size=200):
        self.seconds, self.size, self.d, self.lock = seconds, size, {}, threading.Lock()

    def get(self, key, make):
        with self.lock:
            hit = self.d.get(key)
        if hit and time.time() - hit[0] < self.seconds:
            return hit[1]
        value = make()
        with self.lock:
            self.d[key] = (time.time(), value)
            while len(self.d) > self.size:
                self.d.pop(next(iter(self.d)))
        return value

    def clear(self):
        with self.lock:
            self.d.clear()


infos = Cache(3600, 12)         # a video's yt-dlp answer (the stream addresses last some hours)
feeds = Cache(900)
lists = Cache(300)


def seconds(text):
    """"1:02:03" -> 3723; None for anything else (LIVE, Upcoming)."""
    if not re.fullmatch(r"\d+(:\d\d){1,2}", text or ""):
        return None
    total = 0
    for part in text.split(":"):
        total = total * 60 + int(part)
    return total


# ---------------------------------------------------------------- videos

def video_id(text):
    m = re.search(r"(?:youtu\.be/|[?&]v=|/shorts/|/live/)([\w-]{11})", text)
    return m.group(1) if m else None


def entry(e):
    return {"id": e["id"], "title": e.get("title") or "", "channel": e.get("channel") or e.get("uploader") or "",
            "channelId": e.get("channel_id") or "", "length": e.get("duration"),
            "short": "/shorts/" in (e.get("url") or "")}


def shorts(text):
    def make():
        data = get_json("https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
                        data={"context": INNERTUBE, "query": text})
        out = []
        for item in walk(data, "shortsLockupViewModel"):
            vid = next((e.get("videoId") for e in walk(item, "reelWatchEndpoint")), "")
            words = item.get("overlayMetadata") or {}
            title = (words.get("primaryText") or {}).get("content")
            if len(vid) == 11 and title:
                out.append({"id": vid, "title": title, "channel": (words.get("secondaryText") or {}).get("content", "")})
        return out
    return {"items": lists.get("shorts " + text, make)}


def search(text):
    vid = video_id(text)
    if vid:
        return {"go": vid}
    info = extract("ytsearch30:" + text, extract_flat=True)
    return {"items": [entry(e) for e in info.get("entries") or [] if len(e.get("id") or "") == 11]}


def info_of(vid):
    return infos.get(vid, lambda: extract("https://www.youtube.com/watch?v=" + vid))


def master_url(info):
    return next((f["manifest_url"] for f in info.get("formats") or []
                 if f.get("manifest_url") and str(f.get("protocol")).startswith("m3u8")), None)


def video(vid):
    info = info_of(vid)
    formats = info.get("formats") or []
    url = master_url(info)
    if not url:     # an old or odd video: one file with picture and sound
        url = next((f["url"] for f in reversed(formats)
                    if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")), None)
    if not url:
        infos.clear()
        raise Problem("YouTube gave no playable stream (%s)" % (info.get("availability") or "?"))
    heights = sorted({min(f["height"], f.get("width") or f["height"]) for f in formats
                      if f.get("height") and f.get("manifest_url")}, reverse=True)
    # Captions: the uploaded ones, the automatic one in the video's language, and its Czech and English translation.
    captions = [{"lang": k, "auto": False, "name": v[0].get("name") or k}
                for k, v in (info.get("subtitles") or {}).items() if k != "live_chat" and v]
    auto = info.get("automatic_captions") or {}
    original = next((k for k in auto if k.endswith("-orig")), None)
    for k in (original, "cs", "en"):
        if k and auto.get(k):
            captions.append({"lang": k, "auto": True, "name": auto[k][0].get("name") or k})
    captions.sort(key=lambda c: (c["auto"], c["lang"][:2] not in ("cs", "en"), c["lang"]))
    return {"id": vid, "title": info.get("title") or "", "channel": info.get("channel") or "",
            "channelId": info.get("channel_id") or "", "length": info.get("duration"),
            "description": info.get("description") or "", "url": url, "heights": heights,
            "views": info.get("view_count"), "date": info.get("upload_date"), "live": bool(info.get("is_live")),
            "time": info.get("timestamp"), "handle": info.get("uploader_id") or "", "tag": (info.get("tags") or [""])[0],
            "comments": info.get("comment_count"),
            "chapters": [[c["start_time"], c["title"]] for c in info.get("chapters") or []],
            "captions": captions}


def captions(vid, lang, auto):
    info = info_of(vid)
    tracks = (info.get("automatic_captions" if auto else "subtitles") or {}).get(lang) or []
    url = next((t["url"] for t in tracks if t.get("ext") == "json3"), None)
    if not url:
        raise Problem("These captions are not there")
    status, body = fetch(url)
    if status >= 400:
        raise Problem("YouTube refused the auto translation, try other captions" if status == 429
                      else "YouTube gave no captions (%d)" % status)
    cues = []
    for event in json.loads(body).get("events") or []:
        text = "".join(s.get("utf8", "") for s in event.get("segs") or []).strip()
        if text:
            start = event.get("tStartMs", 0) / 1000
            cues.append([start, start + event.get("dDurationMs", 3000) / 1000, text])
    for one, two in zip(cues, cues[1:]):        # automatic ones overlap: a line ends as the next begins
        if auto and two[0] < one[1]:
            one[1] = two[0]
    return {"cues": cues}


def quality(vid, height):
    """The master playlist with only the variants of one height (the sound's groups stay)."""
    url = master_url(info_of(vid))
    if not url:
        raise Problem("No HLS stream")
    status, body = fetch(url)
    if status >= 400:
        raise Problem("The stream expired")
    lines = body.decode().splitlines()
    head = [l for l in lines if l.startswith("#") and not l.startswith("#EXT-X-STREAM-INF")]
    variants = []
    for info, address in zip(lines, lines[1:]):
        if info.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"RESOLUTION=(\d+)x(\d+)", info)
            if m and min(int(m.group(1)), int(m.group(2))) == height:
                variants.append((info, address))
    avc = [v for v in variants if "avc1" in v[0]]       # H.264 is the one every iPhone decodes in hardware
    chosen = avc or variants
    if not chosen:
        raise Problem("No such quality")
    return "\n".join(head + [line for v in chosen for line in v]) + "\n"


INNERTUBE = {"client": {"clientName": "WEB", "clientVersion": "2.20261201.00.00", "hl": "en"}}


def walk(node, key):
    """Every value under `key`, anywhere in a JSON tree."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            else:
                yield from walk(v, key)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v, key)


def lockups(data):
    """(videos, playlists) in any of YouTube's answers, in their order."""
    videos, playlists, seen = [], [], set()

    def add(vid, title, channel="", channel_id="", length=None, avatar="", meta=()):
        if len(vid or "") == 11 and title and vid not in seen:
            seen.add(vid)
            videos.append({"id": vid, "title": title, "channel": channel, "channelId": channel_id,
                           "length": length, "short": False, "avatar": avatar, "meta": list(meta)})

    def words(node):
        node = node or {}
        return node.get("simpleText") or "".join(r.get("text", "") for r in node.get("runs") or [])

    def visit(node):
        if isinstance(node, list):
            for n in node:
                visit(n)
        if not isinstance(node, dict):
            return
        for key, item in node.items():
            if key == "lockupViewModel":
                try:
                    meta = item["metadata"]["lockupMetadataViewModel"]
                    title = meta["title"]["content"]
                except (KeyError, TypeError):
                    continue
                if str(item.get("contentType")).endswith(("PLAYLIST", "ALBUM")):
                    playlists.append({"id": item.get("contentId"), "name": title})
                    continue
                texts = [p["text"]["content"] for parts in walk(meta, "metadataParts")
                         for p in parts if p.get("text")]
                channel = texts[0] if texts else ""
                avatar = next((x[-1]["url"] for x in walk(meta.get("image"), "sources") if x), "")
                length = next((seconds(b.get("text")) for b in walk(item.get("contentImage"), "thumbnailBadgeViewModel")
                               if seconds(b.get("text"))), None)
                add(item.get("contentId"), title, channel,
                    next((b for b in walk(meta, "browseId") if str(b).startswith("UC")), ""), length, avatar, texts[1:3])
            elif key in ("videoRenderer", "gridVideoRenderer", "playlistVideoRenderer", "compactVideoRenderer"):
                by = item.get("shortBylineText") or item.get("ownerText") or {}
                add(item.get("videoId"), words(item.get("title")), words(by),
                    next((b for b in walk(by, "browseId") if str(b).startswith("UC")), ""),
                    seconds(words(item.get("lengthText"))),
                    next((x[0]["url"] for x in walk(item.get("channelThumbnailSupportedRenderers"), "thumbnails") if x), ""),
                    [t for t in (words(item.get("shortViewCountText")), words(item.get("publishedTimeText"))) if t])
            else:
                visit(item)

    visit(data)
    return videos, playlists


def related(vid):
    """What YouTube shows around a video: the next ones, the channel's picture, where the comments are."""
    def make():
        data = get_json("https://www.youtube.com/youtubei/v1/next?prettyPrint=false",
                        data={"context": INNERTUBE, "videoId": vid})
        out = {"items": [v for v in lockups(data)[0] if v["id"] != vid], "avatar": "", "subscribers": "",
               "comments": ""}
        for owner in walk(data, "videoOwnerRenderer"):
            out["avatar"] = next((x[-1]["url"] for x in walk(owner, "thumbnails") if x), "")
            out["subscribers"] = (owner.get("subscriberCountText") or {}).get("simpleText", "")
        for section in walk(data, "itemSectionRenderer"):
            if section.get("sectionIdentifier") == "comment-item-section":
                out["comments"] = next((c.get("token") for c in walk(section, "continuationCommand")), "")
        return out
    return lists.get("related " + vid, make)


def comments(token):
    data = get_json("https://www.youtube.com/youtubei/v1/next?prettyPrint=false",
                    data={"context": INNERTUBE, "continuation": token})
    out = []
    for c in walk(data, "commentEntityPayload"):
        prop, author = c.get("properties") or {}, c.get("author") or {}
        out.append({"author": author.get("displayName", ""), "avatar": author.get("avatarThumbnailUrl", ""),
                    "text": (prop.get("content") or {}).get("content", ""), "when": prop.get("publishedTime", ""),
                    "likes": (c.get("toolbar") or {}).get("likeCountNotliked", "").strip()})
    # the page after this one: the last continuation that is not a comment's replies
    more = [i for i in walk(data, "continuationItems") if isinstance(i, list) and i]
    token = next((c.get("token") for c in walk(more[-1][-1], "continuationCommand")), "") if more else ""
    return {"items": out, "next": token if len(out) >= 20 else ""}


ATOM = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}


def feed(channel_id):
    """A channel's newest uploads without its Shorts: the public feed of its "UULF" playlist."""
    def make():
        status, body = fetch("https://www.youtube.com/feeds/videos.xml?playlist_id=UULF" + channel_id[2:])
        if status >= 400:
            return []
        out = []
        for e in ElementTree.fromstring(body).findall("a:entry", ATOM):
            out.append({"id": e.findtext("yt:videoId", "", ATOM), "title": e.findtext("a:title", "", ATOM),
                        "channel": e.findtext("a:author/a:name", "", ATOM), "channelId": channel_id,
                        "date": e.findtext("a:published", "", ATOM), "length": None, "short": False})
        return out
    return feeds.get(channel_id, make)


def channel(channel_id):
    try:
        info = extract("https://www.youtube.com/playlist?list=UULF" + channel_id[2:], extract_flat=True,
                       playlistend=60)
        items = [entry(e) for e in info.get("entries") or []]
    except Exception:
        log(traceback.format_exc())
        items = feed(channel_id)
    return {"items": items, "name": next((i["channel"] for i in items if i["channel"]), "")}


def newest(channel_ids):
    def one(c):
        try:
            return feed(c)
        except Exception:
            log(traceback.format_exc())
            return []
    with ThreadPoolExecutor(6) as pool:
        items = [v for part in pool.map(one, channel_ids) for v in part]
    items.sort(key=lambda v: v.get("date") or "", reverse=True)
    return items[:100]


def extras(vid):
    """Dislikes (Return YouTube Dislike) and the parts to skip (SponsorBlock), each its own service."""
    out = {"likes": None, "dislikes": None, "segments": []}
    try:
        votes = get_json("https://returnyoutubedislikeapi.com/votes?videoId=" + vid)
        out["likes"], out["dislikes"] = votes.get("likes"), votes.get("dislikes")
    except Exception as e:
        log("dislikes: %s" % e)
    try:
        # SponsorBlock is asked about a hash's first four letters, so it does not learn which video.
        prefix = hashlib.sha256(vid.encode()).hexdigest()[:4]
        wanted = quote(json.dumps(["sponsor", "selfpromo", "interaction", "intro", "outro", "music_offtopic"]))
        status, body = fetch("https://sponsor.ajay.app/api/skipSegments/%s?categories=%s" % (prefix, wanted))
        if status == 200:
            out["segments"] = [{"from": s["segment"][0], "to": s["segment"][1], "kind": s["category"]}
                               for v in json.loads(body) if v["videoID"] == vid for s in v["segments"]
                               if s.get("actionType", "skip") == "skip"]
    except Exception as e:
        log("sponsorblock: %s" % e)
    return out


# ---------------------------------------------------------------- the account

ORIGIN = "https://www.youtube.com"
SIGN_IN = ("https://accounts.google.com/ServiceLogin?service=youtube&continue=" +
           quote(ORIGIN + "/signin?action_handle_signin=true&app=desktop&next=" + quote(ORIGIN + "/", safe=""), safe=""))


class Account:
    """Signed in with Google's own page in a web view of its own. What is kept is youtube.com's cookies, in
    ~/Documents/.yt/cookies.json; they go to youtube.com only. yt-dlp never gets them, so playing and downloading
    stay anonymous."""

    def __init__(self):
        self.data = stored("account.json", {})

    def state(self):
        return {"in": bool(self.data.get("cookies")), "name": self.data.get("name", ""), "can": ASHELL}

    def signed(self, cookies):
        """Cookies of the sign-in's web view: kept once they make a whole session."""
        mine = {c["name"]: c["value"] for c in cookies if c["domain"].endswith("youtube.com")}
        if "LOGIN_INFO" not in mine or not (mine.get("SAPISID") or mine.get("__Secure-3PAPISID")):
            return False
        self.data = {"cookies": mine}
        store("account.json", self.data)
        lists.clear()
        try:
            menu = self.call("account/account_menu", {})
            self.data["name"] = next(walk(menu, "accountName"))["simpleText"]
            store("account.json", self.data)
        except Exception as e:
            log("account name: %s" % e)
        return True

    def logout(self):
        self.data = {}
        store("account.json", self.data)
        lists.clear()
        return self.state()

    def call(self, endpoint, body):
        cookies = self.data.get("cookies")
        if not cookies:
            raise Problem("You are not signed in")
        now = str(int(time.time()))
        key = cookies.get("SAPISID") or cookies["__Secure-3PAPISID"]
        stamp = hashlib.sha1(("%s %s %s" % (now, key, ORIGIN)).encode()).hexdigest()
        status, raw = fetch(ORIGIN + "/youtubei/v1/%s?prettyPrint=false" % endpoint,
                            data=dict(context=INNERTUBE, **body),
                            headers={"Cookie": "; ".join("%s=%s" % c for c in cookies.items()),
                                     "Authorization": "SAPISIDHASH %s_%s" % (now, stamp),
                                     "Origin": ORIGIN, "X-Origin": ORIGIN, "X-Goog-AuthUser": "0"})
        if status in (401, 403):
            raise Problem("The sign-in expired, sign in again in Settings")
        if status >= 400:
            raise Problem("YouTube answered %d" % status)
        answer = json.loads(raw or b"{}")
        if any(p.get("key") == "logged_in" and p.get("value") == "0" for params in walk(answer, "params")
               if isinstance(params, list) for p in params):
            raise Problem("The sign-in expired, sign in again in Settings")
        return answer

    def browse(self, browse_id, more=2):
        """A page of the account's and up to `more` of its continuations."""
        answers = [self.call("browse", {"browseId": browse_id})]
        for _ in range(more):
            token = next((c.get("token") for c in walk(answers[-1], "continuationCommand")), None)
            if not token:
                break
            answers.append(self.call("browse", {"continuation": token}))
        return answers

    def videos(self, browse_id, more=2):
        return lists.get("v " + browse_id, lambda: lockups(self.browse(browse_id, more))[0])

    def playlists(self):
        return lists.get("playlists", lambda: [p for p in lockups(self.browse("FEplaylist_aggregation"))[1]
                                               if p["id"] not in ("LL", "WL")])

    def subscriptions(self):
        def make():
            return [{"id": c["channelId"], "name": c["title"]["simpleText"]}
                    for c in walk(self.browse("FEchannels", 10), "channelRenderer")]
        return lists.get("subs", make)

    def subscribe(self, channel_id, on):
        self.call("subscription/subscribe" if on else "subscription/unsubscribe", {"channelIds": [channel_id]})
        lists.clear()

    def rate(self, vid, rating):
        endpoint = {"like": "like/like", "dislike": "like/dislike", "none": "like/removelike"}[rating]
        self.call(endpoint, {"target": {"videoId": vid}})
        lists.clear()


# ---------------------------------------------------------------- downloads

class Downloads:
    """One at a time, on a thread of their own; a-Shell's ffmpeg joins picture and sound on the command's thread."""

    def __init__(self, app):
        self.app, self.items, self.todo = app, [], queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def add(self, vid, title, kind):
        item = {"id": vid, "title": title[:150], "kind": kind, "state": "waiting", "done": 0}
        self.items.insert(0, item)
        self.todo.put(item)
        return item

    def run(self):
        while True:
            item = self.todo.get()
            try:
                self.one(item)
                item.update(state="done", done=100)
            except Exception as e:
                log(traceback.format_exc())
                item["state"] = "error: " + str(e)[:200]

    def one(self, item):
        os.makedirs(DOWNLOADS, exist_ok=True)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", item["title"]).strip()[:80] or item["id"]
        base = os.path.join(DOWNLOADS, "%s [%s]" % (name, item["id"]))

        def get(selector, path, share, start):
            def hook(d):
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if d.get("fragment_count"):
                    part = d.get("fragment_index", 0) / d["fragment_count"]
                else:
                    part = d.get("downloaded_bytes", 0) / total if total else 0
                item["done"] = int(start + share * min(part, 1))

            with yt_dlp.YoutubeDL(options(format=selector, outtmpl={"default": path.replace("%", "%%")},
                                          progress_hooks=[hook], fixup="never", overwrites=True,
                                          noprogress=True)) as y:
                y.download(["https://www.youtube.com/watch?v=" + item["id"]])

        item["state"] = "downloading"
        sound = base + ".m4a"
        if item["kind"] == "audio":
            get("bestaudio[ext=m4a]/bestaudio", sound, 100, 0)
            return
        picture, sound_part = base + ".video.part.mp4", base + ".audio.part.m4a"
        get("bestvideo[vcodec^=avc1][height<=1080]/bestvideo[height<=1080]", picture, 80, 0)
        get("bestaudio[ext=m4a]/bestaudio", sound_part, 15, 80)
        item["state"] = "joining"
        out = base + ".mp4"

        def join():
            code = os.system('ffmpeg -y -loglevel error -i "%s" -i "%s" -map 0:v:0 -map 1:a:0 -c copy '
                             '-movflags +faststart "%s"' % (picture.replace('"', ""), sound_part.replace('"', ""),
                                                            out.replace('"', "")))
            return {"code": code}

        if '"' in base or "$" in base or "`" in base:
            raise Problem("The file name has characters the command cannot take")
        answer = self.app.ask(join, 900)
        if answer.get("code") != 0 or not os.path.exists(out):
            raise Problem("ffmpeg did not join video and audio (the parts stay in Downloads)")
        os.remove(picture)
        os.remove(sound_part)


# ---------------------------------------------------------------- page

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<title>YT</title><style>
:root{color-scheme:light dark;--bg:#fff;--fg:#0f0f0f;--dim:#606060;--box:#f1f1f1;--line:#e5e5e5}
@media(prefers-color-scheme:dark){:root{--bg:#0f0f0f;--fg:#f1f1f1;--dim:#aaa;--box:#272727;--line:#272727}}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent;-webkit-user-select:none;-webkit-touch-callout:none}
input,pre{-webkit-user-select:text}
html,body{height:100%;overflow:hidden}
body{font:15px/1.35 -apple-system,sans-serif;background:var(--bg);color:var(--fg);display:flex;flex-direction:column;
padding:env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left)}
input,button,select{font:inherit;font-size:16px;border:0;border-radius:20px;background:var(--box);color:var(--fg);padding:9px 14px}
button:active{opacity:.6}
header{display:flex;gap:8px;padding:8px 12px}header form{flex:1;display:flex}input{width:100%;-webkit-appearance:none}
main{flex:1;overflow:auto;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding-bottom:12px}
nav{display:flex;border-top:1px solid var(--line);padding-bottom:env(safe-area-inset-bottom)}
nav button{flex:1;background:none;border-radius:0;font-size:11px;padding:6px 0;color:var(--dim);display:flex;flex-direction:column;align-items:center;gap:2px}
nav button.on{color:var(--fg);font-weight:600}
svg{width:24px;height:24px;fill:currentColor;display:block}
svg.line{fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
img.av{width:36px;height:36px;border-radius:50%;flex:none;background:var(--box)}
.item{display:flex;gap:10px;padding:8px 12px}.item:active{background:var(--box)}
.thumb{position:relative;width:150px;flex:none;align-self:flex-start}.thumb img{width:100%;aspect-ratio:16/9;object-fit:cover;border-radius:8px;display:block;background:var(--box)}
.thumb span{position:absolute;right:6px;bottom:6px;background:#000c;color:#fff;font-size:12px;font-weight:600;border-radius:4px;padding:1px 4px}
.item b,.card b{font-weight:500;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.card{padding-bottom:14px}.card:active{opacity:.7}.card .thumb{width:100%}.card .thumb img{border-radius:0}
.card>div:last-child{display:flex;gap:12px;padding:10px 12px 0}.card b{font-size:15px}
body.locked .rec .thumb img{filter:grayscale(1) contrast(.9)}
.shelf{display:flex;gap:10px;overflow-x:auto;padding:0 12px 14px}.short{width:130px;flex:none}.short img{width:100%;aspect-ratio:9/16;object-fit:cover;border-radius:10px;display:block;background:var(--box)}
.short b{font-weight:500;font-size:13px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.dim{color:var(--dim);font-size:13px}.note{padding:24px;text-align:center;color:var(--dim)}
h2{font-size:17px;padding:14px 12px 6px}
body.watch header,body.watch nav{display:none}
body.watch main{padding-bottom:env(safe-area-inset-bottom)}
.info{padding:14px 12px 4px}.info h1{font-size:19px;line-height:1.25}
.meta{color:var(--dim);font-size:13px;margin-top:6px;display:flex;gap:8px;white-space:nowrap;overflow:hidden}.meta b{color:var(--fg);font-weight:600}
.row{display:flex;gap:8px;overflow-x:auto;padding:12px 0 2px;align-items:center}
.row button,.pill{white-space:nowrap;display:flex;gap:7px;align-items:center;font-size:14px;font-weight:600;padding:8px 14px;height:36px;flex:none}
.row svg{width:19px;height:19px}
.pill{background:var(--box);border-radius:20px;padding:0}.pill button{background:none;border-radius:0}.pill button+button{border-left:1px solid #8884}
button.on-state{background:var(--fg);color:var(--bg)}
.pill button.on{color:#3ea6ff}
.channel{display:flex;align-items:center;justify-content:space-between;gap:10px}.channel b{font-weight:600}
.comments{margin:10px 12px 14px;background:var(--box);border-radius:12px;padding:12px}
.comments .first{display:flex;gap:10px;margin-top:10px;font-size:13px}.comments .first img{width:24px;height:24px}
.comments .first span{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.comment{display:flex;gap:12px;padding:10px 16px}.comment p{white-space:pre-wrap;word-break:break-word;font-size:14px}
#sheet .text{white-space:pre-wrap;word-break:break-word;font-size:14px;padding:4px 16px 16px;-webkit-user-select:text}
.set{padding:8px 12px;display:flex;flex-direction:column;gap:10px}.set label{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:6px 0}
.set input[type=checkbox]{width:24px;height:24px;-webkit-appearance:checkbox;flex:none}
.code{font-size:34px;font-weight:700;letter-spacing:3px;text-align:center;-webkit-user-select:text}

#player{display:none;position:relative;width:100%;aspect-ratio:16/9;background:#000;flex:none;color:#fff;touch-action:none;z-index:5}
#player.open{display:block}
#player.tall{aspect-ratio:auto;height:62vh}
#player.fs{position:fixed;inset:0;width:100%;height:100%;aspect-ratio:auto;z-index:50}
#player.fs.turned{inset:auto;top:0;left:100vw;width:100vh;height:100vw;transform-origin:0 0;transform:rotate(90deg)}
video{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
#cc{position:absolute;left:6%;right:6%;bottom:8%;text-align:center;pointer-events:none;font-size:14px;white-space:pre-line}
#player.show #cc{bottom:52px}
#player.fs #cc{font-size:19px}
#cc span{background:#000b;padding:2px 6px;border-radius:3px;-webkit-box-decoration-break:clone}
#ui{position:absolute;inset:0;background:#0007;opacity:0;transition:opacity .2s}
#player.show #ui{opacity:1}#player:not(.show) #ui *{pointer-events:none}
#ui button{background:none;color:#fff;border-radius:22px;padding:9px;display:flex;align-items:center;justify-content:center}
#top{position:absolute;top:2px;left:4px;right:4px;display:flex;gap:6px;align-items:center}#top .gap{flex:1}
#auto{width:36px;height:16px;border-radius:8px;background:#fff5;position:relative;display:block}
#auto i{position:absolute;top:-2px;left:0;width:20px;height:20px;border-radius:50%;background:#ddd;color:#222;transition:left .2s}
#auto.on i{left:17px;background:#fff}#auto i svg{width:12px;height:12px;margin:4px}
#mid{position:absolute;top:50%;left:0;right:0;transform:translateY(-50%);display:flex;justify-content:center;gap:42px;align-items:center}
#ui #mid button{background:#2a2a2a99;width:54px;height:54px;border-radius:50%}
#ui #mid #pp{width:68px;height:68px}#pp svg{width:36px;height:36px}#mid button:disabled{opacity:.4}
#bottom{position:absolute;left:10px;right:6px;bottom:9px;display:flex;gap:8px;align-items:center}
#ui #bottom button{background:#2a2a2a99;font-size:12px;font-weight:600;padding:5px 11px;border-radius:16px}
#chapter{max-width:45%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block!important}#chapter:empty{display:none!important}
#ui #bottom #bfs{margin-left:auto;padding:8px}#bfs svg{width:20px;height:20px}
#bar{position:absolute;left:0;right:0;bottom:-10px;height:20px;touch-action:none;z-index:2}
#track{position:absolute;left:0;right:0;top:8px;height:3px;background:#fff4}
#track i{position:absolute;top:0;bottom:0;left:0}#buf{background:#fff6}#played{background:#f03}
#marks i{background:#00d400}#marks i.intro,#marks i.outro{background:#00c8ff}#marks i.selfpromo{background:#ffe600}#marks i.interaction{background:#c0f}#marks i.music_offtopic{background:#ff9900}
#knob{position:absolute;top:3px;width:13px;height:13px;margin-left:-6px;border-radius:50%;background:#f03;display:none}
#player.show #knob{display:block}
#player.fs #bar{left:max(24px,env(safe-area-inset-bottom));right:max(24px,env(safe-area-inset-top));bottom:22px}
#player.fs:not(.show) #bar{display:none}
#player.fs #bottom{left:max(24px,env(safe-area-inset-bottom));right:max(24px,env(safe-area-inset-top));bottom:44px}
#player.fs #top{left:max(24px,env(safe-area-inset-bottom));right:max(24px,env(safe-area-inset-top));top:8px}
#flash{position:absolute;top:22%;left:0;right:0;text-align:center;font-weight:600;pointer-events:none;text-shadow:0 1px 4px #000;opacity:0;transition:opacity .2s}
#spin{position:absolute;top:50%;left:50%;width:42px;height:42px;margin:-21px;border:3px solid #fff4;border-top-color:#fff;border-radius:50%;animation:s .8s linear infinite;display:none;pointer-events:none}
@keyframes s{to{transform:rotate(360deg)}}
#player.wait #spin{display:block}
#sheet{position:fixed;inset:0;background:#0008;z-index:60;display:none;align-items:flex-end;justify-content:center}
#sheet.open{display:flex}
#sheet>div{background:var(--bg);color:var(--fg);width:100%;max-width:500px;max-height:75%;overflow:auto;border-radius:16px 16px 0 0;padding:8px 0 calc(8px + env(safe-area-inset-bottom))}
#sheet button{display:block;width:100%;text-align:left;background:none;border-radius:0;padding:13px 20px}
#sheet button.on{font-weight:700;color:#f03}
</style></head><body>
<header><form id="f"><input id="q" type="search" placeholder="Search or paste a link" autocomplete="off"></form><button id="lock">Locked in</button></header>

<div id="player">
 <video id="v" playsinline webkit-playsinline autoplay></video>
 <div id="cc"></div>
 <div id="ui">
  <div id="top"><button id="bclose" aria-label="Close"></button><span class="gap"></span>
   <button id="bauto" aria-label="Autoplay"><span id="auto"><i></i></span></button><button id="bair" aria-label="AirPlay"></button><button id="bcc" aria-label="Captions"></button><button id="bset" aria-label="Player settings"></button></div>
  <div id="mid"><button id="prev" aria-label="Previous"></button><button id="pp" aria-label="Play"></button><button id="next" aria-label="Next"></button></div>
  <div id="bottom"><button id="time">0:00</button><button id="chapter"></button><button id="bfs" aria-label="Full screen"></button></div>
 </div>
 <div id="bar"><div id="track"><i id="buf"></i><i id="played"></i><span id="marks"></span></div><i id="knob"></i></div>
 <div id="flash"></div><div id="spin"></div>
</div>

<main id="main"></main>
<nav>
 <button data-tab="home"><svg viewBox="0 0 24 24"><path d="M12 3 3 10.5V21h6v-6h6v6h6V10.5z"/></svg>Home</button>
 <button data-tab="subs"><svg viewBox="0 0 24 24"><path d="M4 8h16v12H4zm2-3h12v2H6zm2-3h8v2H8zm2 9v6l5-3z" fill-rule="evenodd"/></svg>Subscriptions</button>
 <button data-tab="lib"><svg viewBox="0 0 24 24"><path d="M4 4h4v16H4zm6 0h4v16h-4zm6 1 3.8-1 4 15-3.8 1z"/></svg>Library</button>
 <button data-tab="set"><svg viewBox="0 0 24 24"><path d="M3 6h10v2H3zm14-2h2v2h2v2h-2v2h-2zM3 16h4v2H3zm8-2h2v2h8v2h-8v2h-2z"/></svg>Settings</button>
</nav>
<div id="sheet"><div></div></div>

<script>
const $=id=>document.getElementById(id),base=location.pathname;
const api=async(p,body)=>{const r=await fetch(base+'api/'+p,body?{method:'POST',body:JSON.stringify(body)}:undefined);const j=await r.json();if(j.error)throw new Error(j.error);return j};
const el=(tag,cls,text)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e};
const btn=(text,fn,cls)=>{const b=el('button',cls,text);b.onclick=fn;return b};
const main=$('main'),note=t=>el('div','note',t);
const load=(k,d)=>{try{return JSON.parse(localStorage[k])??d}catch{return d}},save=(k,v)=>{localStorage[k]=JSON.stringify(v)};
const settings=Object.assign({locked:false,sb:true,dislikes:true,speed:1,height:0,cc:''},load('settings',{}));
const keep=()=>save('settings',settings);
const clock=s=>{if(s==null||!isFinite(s))return'';s=Math.floor(s);const h=s/3600|0,m=s/60%60|0;return(h?h+':'+String(m).padStart(2,'0'):m)+':'+String(s%60).padStart(2,'0')};
const big=n=>n==null?'':new Intl.NumberFormat('en',{notation:'compact',maximumFractionDigits:1}).format(n);
let google={in:false},seq=0,page=null;

// ---------- lists
const isShort=v=>v.short||(v.length!=null&&v.length<=61)||/#shorts?\b/i.test(v.title);
const calm=t=>{const l=t.replace(/[^A-Za-zÀ-ž]/g,'');return l.length>8&&l.replace(/[^A-ZÀ-Þ]/g,'').length>l.length*.6?t.charAt(0)+t.slice(1).toLowerCase():t};
const avatar=url=>{const i=el('img','av');i.src=url;return i};
function rows(items,rec,small){
 const shown=settings.locked?items.filter(v=>!isShort(v)):items;
 return shown.map(v=>{
  const row=el('div',(small?'item':'card')+(rec?' rec':'')),th=el('div','thumb'),img=el('img'),text=el('div');
  img.src='https://i.ytimg.com/vi/'+v.id+(small?'/mqdefault.jpg':'/hq720.jpg');img.onerror=()=>{img.onerror=null;img.src='https://i.ytimg.com/vi/'+v.id+'/mqdefault.jpg'};th.append(img);
  if(v.length)th.append(el('span','',clock(v.length)));
  const sub=[v.channel,...(v.meta||[]),v.date&&ago(Date.parse(v.date)/1000)].filter(Boolean).join(' · ');
  text.append(el('b','',settings.locked?calm(v.title):v.title),el('div','dim',sub));
  if(small)row.append(th,text);
  else{const under=el('div');if(v.avatar)under.append(avatar(v.avatar));under.append(text);row.append(th,under)}
  row.onclick=()=>play(v.id);return row})}
function ago(t){if(!t)return'';const s=Date.now()/1000-t;for(const[n,u]of[[31536000,'y'],[2592000,'mo'],[604800,'w'],[86400,'d'],[3600,'h'],[60,'min']])if(s>=n)return Math.floor(s/n)+u+' ago';return'just now'}
function show(nodes){main.replaceChildren(...nodes);main.scrollTop=0}
// Every screen is a function, so "back" and the Locked in switch can draw it again.
async function go(fn){page=fn;const n=++seq;show([note('Loading...')]);
 try{const nodes=await fn();if(n===seq)show(nodes)}catch(e){if(n===seq)show([note('Error: '+e.message)])}}
function tab(name){stop();document.body.classList.remove('watch');document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('on',b.dataset.tab===name));go({home,subs,lib,set}[name])}

async function home(){
 const h=load('history',[]),out=[];
 const going=h.filter(v=>{const p=+localStorage['pos:'+v.id]||0;return p>30&&v.length&&p<v.length*.9}).slice(0,3);
 if(going.length)out.push(el('h2','','Continue watching'),...rows(going,false,true));
 let mix=[];
 if(google.in){try{mix=(await api('recommended')).items}catch(e){out.push(note(e.message))}}
 if(!mix.length){
  const seeds=h.slice(0,4),got=await Promise.all(seeds.map(v=>api('related?id='+v.id).then(r=>r.items,()=>[])));
  const seen=new Set(h.map(v=>v.id));
  for(let i=0;i<20;i++)for(const list of got){const v=list[i];if(v&&!seen.has(v.id)){seen.add(v.id);mix.push(v)}}
  if(!seeds.length)mix=await feed()}
 if(!settings.locked){const s=await shelf(h.length?h[0].channel:'trending');if(s)out.push(s)}
 if(mix.length)out.push(el('h2','','Recommended'),...rows(mix.slice(0,40),true));
 if(!out.length)out.push(note('Search for your first video. Recommendations follow from what you watch.'));
 return out}
// Shorts: a row of tall thumbnails. Locked in never asks for it.
async function shelf(query){
 const items=await api('shorts?q='+encodeURIComponent(query)).then(r=>r.items,()=>[]);
 if(!items.length)return null;
 const box=el('div'),line=el('div','shelf');
 line.append(...items.slice(0,15).map(v=>{const c=el('div','short'),img=el('img');img.src='https://i.ytimg.com/vi/'+v.id+'/oar2.jpg';img.onerror=()=>{img.onerror=null;img.src='https://i.ytimg.com/vi/'+v.id+'/hqdefault.jpg'};
  c.append(img,el('b','',v.title),el('div','dim',v.channel));c.onclick=()=>play(v.id,true);return c}));
 box.append(el('h2','','Shorts'),line);return box}

async function feed(){const channels=load('subs',[]).map(c=>c.id);
 if(!google.in&&!channels.length)return[];return(await api('feed',{channels})).items}
async function mySubs(){return google.in?(await api('subscriptions')).channels:load('subs',[])}
async function subs(){
 const list=await mySubs();
 if(!list.length)return[note('No subscriptions yet. Subscribe under a video, or sign in in Settings.')];
 const chips=el('div','row');chips.style.padding='4px 12px';
 chips.append(...list.map(c=>btn(c.name,()=>openChannel(c.id,c.name))));
 return[chips,...rows(await feed())]}
function openChannel(id,name){stop();document.body.classList.remove('watch');go(async()=>{const r=await api('channel?channel='+id);
 const head=el('div','channel');head.style.padding='0 12px';head.append(el('h2','',name||r.name),await subButton(id,name||r.name));
 return[head,...rows(r.items)]})}
async function subButton(id,name){
 let on=(await mySubs().catch(()=>[])).some(c=>c.id===id);
 const b=btn('',async()=>{b.disabled=true;try{
   if(google.in)await api('subscribe',{channel:id,on:!on});
   else{const l=load('subs',[]).filter(c=>c.id!==id);if(!on)l.push({id,name});save('subs',l)}
   on=!on;draw()}catch(e){alert_(e.message)}b.disabled=false});
 const draw=()=>{b.textContent=on?'Subscribed':'Subscribe';b.className=on?'':'on-state'};draw();return b}

async function lib(){
 const out=[],chips=el('div','row');chips.style.padding='4px 12px';
 const sub=(title,fn)=>chips.append(btn(title,()=>go(async()=>{const items=await fn();return[el('h2','',title),...(items.length?rows(items,false,true):[note('Nothing here.')])]})));
 sub('History',async()=>load('history',[]));
 if(google.in){sub('YouTube history',async()=>(await api('history')).items);
  sub('Watch later',async()=>(await api('playlist?list=WL')).items);
  sub('Liked',async()=>(await api('playlist?list=LL')).items);
  try{for(const p of (await api('playlists')).lists)sub(p.name,async()=>(await api('playlist?list='+encodeURIComponent(p.id))).items)}catch(e){out.push(note(e.message))}}
 chips.append(btn('Downloads',()=>go(downloads)));
 return[chips,...out,el('h2','','History'),...rows(load('history',[]),false,true)]}
async function downloads(){
 const r=await api('downloads'),n=seq;
 if(r.items.some(i=>i.state!=='done'&&!i.state.startsWith('error')))setTimeout(async()=>{if(n===seq&&page===downloads){const nodes=await downloads();if(n===seq)main.replaceChildren(...nodes)}},1500);
 const out=[el('h2','','Downloads'),el('div','note','Find them in the Files app: On My iPhone, a-Shell, Downloads. Keep a-Shell open while downloading.')];
 for(const i of r.items){const d=el('div','item'),t=el('div');t.append(el('b','',i.title),el('div','dim',(i.kind==='audio'?'audio':'video')+' · '+i.state+(i.state==='downloading'?' '+i.done+' %':'')));d.append(t);out.push(d)}
 return out}

async function set(){
 const box=el('div','set');
 const check=(label,key,then)=>{const l=el('label'),i=el('input');i.type='checkbox';i.checked=settings[key];i.onchange=()=>{settings[key]=i.checked;keep();then&&then()};l.append(el('span','',label),i);box.append(l)};
 check('Locked in: no Shorts, grey recommendations, calmer titles','locked',applyLock);
 check('SponsorBlock: skip sponsors, intros and outros','sb');
 check('Return YouTube Dislike: show dislike counts','dislikes');
 box.append(el('div','dim','There are no ads: the video stream is played directly, so there is nothing to block.'));
 box.append(el('h2','','Google account'));
 google=await api('account');
 if(google.in){box.append(el('div','','Signed in'+(google.name?': '+google.name:'')),
   el('div','dim','Recommendations, subscriptions, history, playlists and likes come from your account. Playback is anonymous, so what you watch here is not added to the account’s history.'),
   btn('Sign out',async()=>{google=await api('logout',{});go(set)}))}
 else{
  const state=el('div','dim','Opens Google’s sign-in page. Swipe down to close it.');
  box.append(state,btn('Sign in',async()=>{try{await api('login',{});state.textContent='Waiting for the sign-in...';const n=seq;
    const poll=async()=>{try{const s=await api('login/poll',{});
      if(s.in){google=s;if(n===seq)go(set);return}
      if(!s.open){state.textContent='Sign-in closed.';return}
      setTimeout(poll,1500)}catch(e){state.textContent=e.message}};
    setTimeout(poll,1500)}catch(e){state.textContent=e.message}},'on-state'))}
 box.append(el('h2','','App'),btn('Quit to a-Shell',()=>{stop();show([note('Bye.')]);fetch(base+'api/quit')}));
 return[box]}
function alert_(t){sheet([[t,()=>{}]])}
function applyLock(){document.body.classList.toggle('locked',settings.locked);$('lock').className=settings.locked?'on-state':''}

// ---------- the player
const v=$('v'),P=$('player');
let cur=null,segments=[],cues=[],hideTimer=0,dragging=false,skipped=new Set();
const icon=d=>'<svg viewBox="0 0 24 24"><path d="'+d+'"/></svg>',line=d=>'<svg class="line" viewBox="0 0 24 24"><path d="'+d+'"/></svg>';
const PLAY='M8 5v14l11-7z',PAUSE='M6 5h4v14H6zm8 0h4v14h-4z';
const THUMB='M7 11v9H4v-9zm0 0 4-7c1.5 0 2.5 1 2.3 2.6L13 10h5.5a1.5 1.5 0 0 1 1.5 1.8l-1.400 6.700A1.8 1.8 0 0 1 16.800 20H7';
const DOWN='M17 13V4h3v9zm0 0-4 7c-1.500 0-2.500-1-2.300-2.600L11 14H5.500A1.500 1.500 0 0 1 4 12.200l1.400-6.700A1.800 1.800 0 0 1 7.200 4H17';
$('pp').innerHTML=icon(PAUSE);
$('prev').innerHTML=icon('M6 6h2v12H6zm3.500 6 8.500 6V6z');
$('next').innerHTML=icon('M16 6h2v12h-2zM6 18l8.500-6L6 6z');
$('bclose').innerHTML=line('M5 9l7 7 7-7');
$('auto').firstChild.innerHTML=icon(PLAY);
$('bair').innerHTML=line('M6 17H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h16a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1h-2M12 14l5 6H7z');
$('bcc').innerHTML=line('M3 5h18v14H3zM11 10c-3-2-4 0-4 2s1 4 4 2M18 10c-3-2-4 0-4 2s1 4 4 2');
$('bset').innerHTML=line('M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM19.400 13.500a7.600 7.600 0 0 0 0-3l2-1.500-2-3.500-2.400 1a7.600 7.600 0 0 0-2.600-1.500L14 2.500h-4L9.600 5a7.600 7.600 0 0 0-2.600 1.500l-2.400-1-2 3.500 2 1.500a7.600 7.600 0 0 0 0 3l-2 1.500 2 3.500 2.400-1a7.600 7.600 0 0 0 2.600 1.500l.4 2.500h4l.4-2.500a7.600 7.600 0 0 0 2.600-1.500l2.400 1 2-3.500z');
$('bfs').innerHTML=line('M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5');
let upNext=null,before=[],chapters=[],leave=null;
function wake(stay){P.classList.add('show');clearTimeout(hideTimer);if(!stay&&!v.paused)hideTimer=setTimeout(()=>{if(!dragging)P.classList.remove('show')},2800)}
function flash(t){const f=$('flash');f.textContent=t;f.style.opacity=1;clearTimeout(f.t);f.t=setTimeout(()=>f.style.opacity=0,900)}
function seek(d){if(!isFinite(v.duration))return;v.currentTime=Math.max(0,Math.min(v.duration,v.currentTime+d));flash((d>0?'+':'')+d+' s');draw()}
function toggle(){v.paused?v.play():v.pause()}
function draw(){const d=v.duration,t=v.currentTime,live=cur&&cur.live;
 $('time').textContent=live?'LIVE':clock(t)+' / '+clock(isFinite(d)?d:cur&&cur.length);
 const c=[...chapters].reverse().find(c=>t>=c[0]);$('chapter').textContent=c?c[1]+' ›':'';
 if(!isFinite(d)||!d)return;
 if(!dragging){$('played').style.width=$('knob').style.left=t/d*100+'%'}
 $('buf').style.width=(v.buffered.length?v.buffered.end(v.buffered.length-1)/d*100:0)+'%'}
function marks(){const d=v.duration||(cur&&cur.length);$('marks').replaceChildren(...(d&&settings.sb?segments:[]).map(s=>{const i=el('i',s.kind);i.style.left=s.from/d*100+'%';i.style.width=Math.max(.4,(s.to-s.from)/d*100)+'%';return i}))}
const NAMES={sponsor:'sponsor',selfpromo:'self-promotion',interaction:'subscribe reminder',intro:'intro',outro:'outro',music_offtopic:'non-music part'};
function skip(){if(!settings.sb||dragging)return;const t=v.currentTime;
 for(const s of segments){const key=s.from+'-'+s.to;if(t>=s.from&&t<s.to-.5&&!skipped.has(key)){skipped.add(key);v.currentTime=s.to;flash('Skipped: '+(NAMES[s.kind]||s.kind));setTimeout(()=>skipped.delete(key),3000)}}}
function subtitle(){const t=v.currentTime,on=cues.filter(c=>t>=c[0]&&t<c[1]).slice(-2);const text=on.map(c=>c[2]).join('\n');
 if($('cc').dataset.t===text)return;$('cc').dataset.t=text;$('cc').replaceChildren(...(text?[el('span','',text)]:[]))}
async function setCaptions(c){cues=[];subtitle();settings.cc=c?c.lang+(c.auto?'*':''):'';keep();if(!c)return;const id=cur.id;
 try{const r=await api('captions?id='+id+'&lang='+encodeURIComponent(c.lang)+'&auto='+(c.auto?1:0));if(cur&&cur.id===id){cues=r.cues;subtitle();flash('Captions: '+c.name)}}catch(e){flash(e.message)}}
function chapterMenu(){sheet(chapters.map((c,i)=>[clock(c[0]||0.1).replace('0:00','0:00')+'  '+c[1],()=>{v.currentTime=c[0];v.play()},v.currentTime>=c[0]&&!(chapters[i+1]&&v.currentTime>=chapters[i+1][0])]))}
function panel(title,nodes){$('sheet').firstChild.replaceChildren(el('h2','',title),...nodes);$('sheet').firstChild.scrollTop=0;$('sheet').classList.add('open')}
function source(height,at){
 const src=height&&cur.heights.includes(height)?base+'hls?id='+cur.id+'&h='+height:cur.url;
 v.onloadedmetadata=()=>{if(at>0&&at<v.duration-5)v.currentTime=at;v.playbackRate=settings.speed;marks();v.play().catch(()=>wake(true))};
 v.src=src}
function sheet(entries){const d=$('sheet').firstChild;d.replaceChildren(...entries.map(([label,fn,on])=>btn(label,()=>{$('sheet').classList.remove('open');fn()},on?'on':'')));$('sheet').classList.add('open')}
$('sheet').onclick=e=>{if(e.target===$('sheet'))$('sheet').classList.remove('open')};
function captionsMenu(){if(!cur)return;const c=cur.captions;
 sheet([['Off',()=>setCaptions(null),!settings.cc],...c.map(x=>[x.name+(x.auto?' (auto)':''),()=>setCaptions(x),settings.cc===x.lang+(x.auto?'*':'')]),...(c.length?[]:[['This video has no captions',()=>{}]])])}
function menu(){if(!cur)return;
 const q=()=>sheet([0,...cur.heights].map(h=>[h?h+'p':'Auto',()=>{settings.height=h;keep();source(h,v.currentTime)},settings.height===h]));
 const s=()=>sheet([.5,.75,1,1.25,1.5,1.75,2].map(r=>[r+'×',()=>{settings.speed=r;keep();v.playbackRate=r},settings.speed===r]));
 const tracks=v.audioTracks?[...v.audioTracks]:[];
 const a=()=>sheet(tracks.map(t=>[t.label||t.language,()=>{tracks.forEach(x=>x.enabled=x===t)},t.enabled]));
 sheet([['Quality: '+(settings.height&&cur.heights.includes(settings.height)?settings.height+'p':'auto'),()=>setTimeout(q)],['Speed: '+settings.speed+'×',()=>setTimeout(s)],
  ...(tracks.length>1?[['Audio track (dubbing)',()=>setTimeout(a)]]:[]),['Captions',()=>setTimeout(captionsMenu)],['Picture in picture',pip]])}
function pip(){if(v.webkitSupportsPresentationMode&&v.webkitSupportsPresentationMode('picture-in-picture'))v.webkitSetPresentationMode(v.webkitPresentationMode==='picture-in-picture'?'inline':'picture-in-picture');else flash('Picture in picture is not available here')}
function close_(){const back=leave;stop();before=[];document.body.classList.remove('watch');if(back)go(back);else tab('home')}
function autoState(){$('auto').classList.toggle('on',settings.autoplay!==false&&!settings.locked)}
// Full screen is our own layer: an iPhone's web view has none for anything but Apple's player.
function full(on){P.classList.toggle('fs',on);P.classList.toggle('turned',on&&innerHeight>innerWidth);wake()}
addEventListener('resize',()=>{if(P.classList.contains('fs'))P.classList.toggle('turned',innerHeight>innerWidth)});
matchMedia('(orientation: landscape)').addEventListener('change',e=>{if(P.classList.contains('open'))full(e.matches)});

v.addEventListener('timeupdate',()=>{draw();skip();subtitle();if(cur&&v.currentTime>5&&!cur.live)localStorage['pos:'+cur.id]=v.currentTime|0});
v.addEventListener('play',()=>{$('pp').innerHTML=icon(PAUSE);wake()});
v.addEventListener('pause',()=>{$('pp').innerHTML=icon(PLAY);wake(true)});
v.addEventListener('waiting',()=>P.classList.add('wait'));
for(const n of ['playing','canplay','pause','error'])v.addEventListener(n,()=>P.classList.remove('wait'));
v.addEventListener('error',()=>{if(v.getAttribute('src'))flash('The player failed on this stream (code '+(v.error&&v.error.code)+')')});

v.addEventListener('ended',()=>{wake(true);if(settings.autoplay!==false&&!settings.locked&&upNext)play(upNext)});
$('pp').onclick=()=>{toggle();wake()};
$('next').onclick=()=>{if(upNext)play(upNext)};
$('prev').onclick=()=>{if(before.length){const id=before.pop();cur=null;play(id)}else{v.currentTime=0;wake()}};
$('bclose').onclick=()=>{if(P.classList.contains('fs'))full(false);else close_()};
$('bauto').onclick=()=>{if(settings.locked)return flash('No autoplay while locked in');settings.autoplay=settings.autoplay===false;keep();autoState();flash('Autoplay is '+(settings.autoplay?'on':'off'));wake()};
$('bair').onclick=()=>v.webkitShowPlaybackTargetPicker?v.webkitShowPlaybackTargetPicker():flash('AirPlay is not available here');
$('time').onclick=()=>wake();$('chapter').onclick=chapterMenu;
$('bfs').onclick=()=>full(!P.classList.contains('fs'));$('bcc').onclick=captionsMenu;$('bset').onclick=menu;
// The video's own coordinates, also when the layer is turned by a quarter.
function at(e,node){const r=node.getBoundingClientRect(),t=P.classList.contains('turned');
 return t?{x:(e.clientY-r.top)/r.height,y:(r.right-e.clientX)/r.width}:{x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height}}
const bar=$('bar');let want=0;
function drag(e){want=Math.max(0,Math.min(1,at(e,bar).x));$('played').style.width=$('knob').style.left=want*100+'%';if(isFinite(v.duration))$('time').textContent=clock(want*v.duration)+' / '+clock(v.duration)}
bar.onpointerdown=e=>{e.stopPropagation();dragging=true;bar.setPointerCapture(e.pointerId);wake(true);drag(e)};
bar.onpointermove=e=>{if(dragging)drag(e)};
bar.onpointerup=bar.onpointercancel=()=>{if(!dragging)return;dragging=false;if(isFinite(v.duration))v.currentTime=want*v.duration;wake()};
// Taps on the picture: once shows the buttons, twice seeks, held plays at double speed, a swipe up or down is full screen.
let tap=0,holdTimer=0,held=false,start=null,single=0;
P.addEventListener('pointerdown',e=>{if(e.target.closest('button,#bar'))return;start=at(e,P);held=false;holdTimer=setTimeout(()=>{if(!v.paused){held=true;v.playbackRate=2;flash('2×')}},450)});
P.addEventListener('pointerup',e=>{if(!start)return;clearTimeout(holdTimer);const end=at(e,P),dy=end.y-start.y;start=null;
 if(held){v.playbackRate=settings.speed;return}
 if(Math.abs(dy)>.2){if(dy<0)full(true);else if(P.classList.contains('fs'))full(false);else close_();return}
 const now=Date.now();
 if(now-tap<300&&(end.x<.35||end.x>.65)){clearTimeout(single);seek(end.x<.5?-10:10);tap=now;return}
 tap=now;single=setTimeout(()=>P.classList.contains('show')&&!v.paused?P.classList.remove('show'):wake(),220)});
P.addEventListener('pointercancel',()=>{clearTimeout(holdTimer);start=null;if(held)v.playbackRate=settings.speed});

function stop(){cur=null;cues=[];segments=[];chapters=[];upNext=null;subtitle();$('chapter').textContent='';v.onloadedmetadata=null;v.pause();v.removeAttribute('src');v.load();P.classList.remove('open','fs','turned','wait','show','tall');$('marks').replaceChildren();$('played').style.width=$('buf').style.width=$('knob').style.left='0'}
const pill=(svg,label,fn)=>{const b=btn('',fn);b.innerHTML=svg;if(label)b.append(el('span','',label));return b};
function commentNode(c){const row=el('div','comment'),t=el('div');t.append(el('div','dim',c.author+' · '+c.when),el('p','',c.text),el('div','dim',c.likes?c.likes+' likes':''));row.append(avatar(c.avatar),t);row.firstChild.style.cssText='width:28px;height:28px';return row}
function allComments(count,first){const list=el('div');list.append(...first.items.map(commentNode));
 let token=first.next;const more=btn('More comments',async()=>{more.disabled=true;try{const r=await api('comments',{token});list.append(...r.items.map(commentNode));token=r.next;if(!token)more.remove()}catch(e){flash(e.message)}more.disabled=false});
 panel('Comments'+(count?' '+big(count):''),[list,...(token?[more]:[])])}
async function play(id,tall){
 // leaving for another video: the one on screen is what "previous" goes back to
 if(cur&&cur.id!==id)before.push(cur.id);
 if(!document.body.classList.contains('watch')){leave=page;before=[]}
 const n=++seq;stop();document.body.classList.add('watch');P.classList.add('open','wait');P.classList.toggle('tall',!!tall);v.poster='https://i.ytimg.com/vi/'+id+'/hqdefault.jpg';show([note('Loading video...')]);
 v.muted=false;autoState();$('next').disabled=true;$('pp').innerHTML=icon(PAUSE);
 try{
  const around=api('related?id='+id).catch(()=>({items:[]}));
  const d=await api('video?id='+id);if(n!==seq)return;cur=d;skipped=new Set();chapters=d.chapters||[];
  source(settings.height,+localStorage['pos:'+id]||0);
  const c=d.captions.find(c=>settings.cc===c.lang+(c.auto?'*':''));if(c)setCaptions(c);
  const extras=api('extras?id='+id).catch(()=>({segments:[]}));
  const info=el('div','info'),meta=el('div','meta');
  const when=d.time?ago(d.time):d.date?d.date.replace(/(\d{4})(\d\d)(\d\d)/,'$3/$2/$1'):'';
  const tag=d.tag?'#'+d.tag.replace(/\s+/g,''):'';
  for(const t of [d.handle,d.views!=null&&big(d.views)+' views',when,tag])if(t)meta.append(el('span','',t));
  meta.append(el('b','','...more'));
  meta.onclick=()=>panel(d.title,[el('div','text',[d.views!=null&&d.views.toLocaleString('en')+' views',d.date&&d.date.replace(/(\d{4})(\d\d)(\d\d)/,'$3/$2/$1')].filter(Boolean).join(' · ')+'\n\n'+d.description)]);
  const actions=el('div','row'),face=el('img','av');face.onclick=()=>openChannel(d.channelId,d.channel);face.alt=d.channel;
  const likes=el('div','pill'),like=pill(line(THUMB),'Like',()=>rate('like')),dislike=pill(line(DOWN),'',()=>rate('dislike'));likes.append(like,dislike);let mine='none';
  const rate=async r=>{if(!google.in)return flash('Sign in in Settings to rate');const to=mine===r?'none':r;try{await api('rate',{id,rating:to});mine=to;like.className=to==='like'?'on':'';dislike.className=to==='dislike'?'on':''}catch(e){flash(e.message)}};
  const link='https://youtu.be/'+id;
  const share=pill(line('M14 9V5l7 7-7 7v-4c-6 0-9 2-11 5 0-7 4-11 11-11z'),'Share',()=>navigator.share?navigator.share({url:link,title:d.title}).catch(()=>{}):navigator.clipboard.writeText(link).then(()=>flash('Link copied')));
  const get=kind=>api('download',{id,title:d.title,kind}).then(()=>flash('Downloading, see Library, Downloads'),e=>flash(e.message));
  const save_=pill(line('M12 3v12m-5-5 5 5 5-5M4 21h16'),'Download',()=>sheet([['Video (MP4, up to 1080p)',()=>get('video')],['Audio only (M4A)',()=>get('audio')]]));
  actions.append(face,likes,share,save_);
  info.append(el('h1','',d.title),meta,actions);
  const talk=el('div','comments'),more=el('div');show([info,talk,more]);
  talk.style.display='none';
  subButton(d.channelId,d.channel).then(b=>{if(n===seq&&d.channelId)face.after(b)});
  const entry={id,title:d.title,channel:d.channel,channelId:d.channelId,length:d.length};
  save('history',[entry,...load('history',[]).filter(x=>x.id!==id)].slice(0,200));
  extras.then(x=>{if(n!==seq)return;segments=x.segments||[];marks();
   if(x.likes!=null){like.lastChild.textContent=big(x.likes);if(settings.dislikes)dislike.append(el('span','',big(x.dislikes)))}});
  more.replaceChildren(note('Loading...'));
  const r=await around;if(n!==seq)return;
  if(r.avatar)face.src=r.avatar;
  const next=r.items.filter(x=>!settings.locked||!isShort(x));
  upNext=(next.find(x=>!before.includes(x.id))||{}).id||null;$('next').disabled=!upNext;
  more.replaceChildren(...rows(next,true));
  if(r.comments){const first=await api('comments',{token:r.comments}).catch(()=>null);if(n!==seq||!first||!first.items.length)return;
   const head=el('div');head.append(el('b','','Comments '),el('span','dim',d.comments?big(d.comments):''));
   const top=el('div','first');top.append(avatar(first.items[0].avatar),el('span','',first.items[0].text));
   talk.append(head,top);talk.style.display='';talk.onclick=()=>allComments(d.comments,first)}
 }catch(e){if(n===seq){stop();show([note('Error: '+e.message),btn('Try again',()=>play(id,tall)),btn('Close',close_)])}}}

$('f').onsubmit=e=>{e.preventDefault();const q=$('q').value.trim();if(!q)return;$('q').blur();stop();
 document.body.classList.remove('watch');go(async function results(){const r=await api('search?q='+encodeURIComponent(q));if(r.go){setTimeout(()=>play(r.go));return[note('')]}const out=rows(r.items);if(!settings.locked){const s=await shelf(q);if(s)out.splice(Math.min(3,out.length),0,s)}return out.length?out:[note('Nothing found.')]})};
$('lock').onclick=()=>{settings.locked=!settings.locked;keep();applyLock();flash(settings.locked?'Locked in':'');if(!cur&&page)go(page)};
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{$('q').value='';tab(b.dataset.tab)});
applyLock();
api('account').then(g=>google=g,()=>{}).finally(()=>tab('home'));
</script></body></html>
"""
if len(PAGE) < 20:       # run from the sources: the page is beside this file
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")) as f:
        PAGE = f.read()


# ---------------------------------------------------------------- server

class App:
    """yt-dlp's jobs and a-Shell's commands run on the command's own thread, one at a time, as from a terminal;
    plain web requests run on the server's threads."""

    def __init__(self):
        self.jobs = queue.Queue()
        self.done = threading.Event()
        self.key = secrets.token_hex(12)
        self.account = Account()
        self.view = None
        self.downloads = Downloads(self)

    def ask(self, fn, wait=90):
        box, ready = {}, threading.Event()
        self.jobs.put((fn, box, ready))
        if not ready.wait(wait):
            raise Problem("That is taking too long")
        if "error" in box:
            raise box["error"]
        return box["answer"]

    def work(self):
        while not self.done.is_set():
            try:
                fn, box, ready = self.jobs.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                box["answer"] = fn()
            except Exception as e:
                log(traceback.format_exc())
                box["error"] = e
            ready.set()


def route(app, path, a, body):
    """The API's answer: `a` the query's arguments, `body` the POST's JSON."""
    g = app.account
    vid = a.get("id", "")
    if path in ("video", "captions", "extras", "related") and not re.fullmatch(r"[\w-]{11}", vid):
        raise Problem("Bad video ID")
    cid = a.get("channel") or body.get("channel") or ""
    if cid and not re.fullmatch(r"UC[\w-]{22}", cid):
        raise Problem("Bad channel ID")
    if path == "search":
        return app.ask(lambda: search(a.get("q", "")[:200]))
    if path == "shorts":
        return shorts(a.get("q", "")[:200])
    if path == "video":
        return app.ask(lambda: video(vid))
    if path == "captions":
        return app.ask(lambda: captions(vid, a.get("lang", ""), a.get("auto") == "1"))
    if path == "extras":
        return extras(vid)
    if path == "related":
        return related(vid)
    if path == "comments":
        return comments(str(body.get("token", ""))[:2000])
    if path == "channel":
        return app.ask(lambda: channel(cid))
    if path == "subscriptions":
        return {"channels": g.subscriptions()}
    if path == "feed":
        if g.state()["in"]:
            return {"items": g.videos("FEsubscriptions")}
        ids = body.get("channels") or []
        return {"items": newest([c for c in ids[:200] if re.fullmatch(r"UC[\w-]{22}", c)])}
    if path == "recommended":
        return {"items": g.videos("FEwhat_to_watch")}
    if path == "history":
        return {"items": g.videos("FEhistory")}
    if path == "playlists":
        return {"lists": g.playlists()}
    if path == "playlist":
        pid = a.get("list", "")
        if not re.fullmatch(r"[\w-]{2,60}", pid):
            raise Problem("Bad playlist")
        return {"items": g.videos("VL" + pid, 4)}
    if path == "account":
        return g.state()
    if path == "login":
        if not app.view:
            raise Problem("Signing in works only in the app on the iPhone")
        app.view.sign_in(SIGN_IN)
        return {}
    if path == "login/poll":
        if not app.view:
            return dict(g.state(), open=False)
        cookies, open_ = app.view.sign_in_cookies()
        if cookies and g.signed(cookies):
            app.view.sign_in_close()
            return dict(g.state(), open=False)
        if not open_:
            app.view.sign_in_close()
        return dict(g.state(), open=open_)
    if path == "logout":
        return g.logout()
    if path == "rate":
        rating = body.get("rating")
        if rating not in ("like", "dislike", "none") or not re.fullmatch(r"[\w-]{11}", str(body.get("id"))):
            raise Problem("Bad request")
        g.rate(body["id"], rating)
        return {}
    if path == "subscribe":
        g.subscribe(cid, bool(body.get("on")))
        return {}
    if path == "download":
        if not re.fullmatch(r"[\w-]{11}", str(body.get("id"))) or body.get("kind") not in ("video", "audio"):
            raise Problem("Bad request")
        return app.downloads.add(body["id"], str(body.get("title", "")), body["kind"])
    if path == "downloads":
        return {"items": app.downloads.items}
    raise Problem("Unknown request")


def handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, kind="application/json", status=200):
            self.send_response(status)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.handle_request({})

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(size, 100000)) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self.reply(b"{}", status=400)
            self.handle_request(body)

        def handle_request(self, body):
            url = urlparse(self.path)
            prefix = "/%s/" % app.key
            if not url.path.startswith(prefix):
                return self.reply(b"no", "text/plain", 404)
            path = url.path[len(prefix):]
            a = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if path == "":
                    return self.reply(PAGE.encode(), "text/html")
                if path == "hls":
                    if not re.fullmatch(r"[\w-]{11}", a.get("id", "")):
                        raise Problem("Bad video ID")
                    text = app.ask(lambda: quality(a["id"], int(a.get("h", 0))))
                    return self.reply(text.encode(), "application/vnd.apple.mpegurl")
                if path == "api/quit":
                    self.reply(b"{}")
                    app.done.set()
                    return
                if not path.startswith("api/"):
                    return self.reply(b"{}", status=404)
                out = route(app, path[4:], a, body)
            except Problem as e:
                out = {"error": str(e)}
            except Exception as e:
                log(traceback.format_exc())
                out = {"error": str(e)[:300]}
            self.reply(json.dumps(out).encode())

    return Handler


# ---------------------------------------------------------------- our own web view (iOS)

_id = ctypes.c_void_p
_bool, _long, _ulong, _double = ctypes.c_bool, ctypes.c_long, ctypes.c_ulong, ctypes.c_double


class BlockDescriptor(ctypes.Structure):
    _fields_ = [("reserved", _ulong), ("size", _ulong)]


class Block(ctypes.Structure):
    _fields_ = [("isa", _id), ("flags", ctypes.c_int), ("reserved", ctypes.c_int), ("invoke", _id),
                ("descriptor", ctypes.POINTER(BlockDescriptor))]


SAFARI = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
          "Version/27.0 Mobile/15E148 Safari/604.1")


class CGRect(ctypes.Structure):
    _fields_ = [("x", _double), ("y", _double), ("w", _double), ("h", _double)]


class View:
    def __init__(self):
        self.objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        for name in ("Foundation", "UIKit", "WebKit", "AVFoundation"):
            ctypes.CDLL("/System/Library/Frameworks/%s.framework/%s" % (name, name))
        self.objc.objc_getClass.restype, self.objc.objc_getClass.argtypes = _id, [ctypes.c_char_p]
        self.objc.sel_registerName.restype, self.objc.sel_registerName.argtypes = _id, [ctypes.c_char_p]
        self.msg = ctypes.cast(self.objc.objc_msgSend, _id).value
        self.vc = self.wv = self.login = None
        self.lock = threading.Lock()

    def cls(self, name):
        c = self.objc.objc_getClass(name.encode())
        if not c:
            raise RuntimeError("missing class " + name)
        return c

    def send(self, obj, name, *args, res=_id, types=()):
        fn = ctypes.CFUNCTYPE(res, _id, _id, *types)(self.msg)
        return fn(obj, self.objc.sel_registerName(name.encode()), *args)

    def string(self, text):
        return self.send(self.cls("NSString"), "stringWithUTF8String:", text.encode(), types=[ctypes.c_char_p])

    def on_main(self, fn):
        """fn() on the main thread (UIKit allows nothing else), waiting for it."""
        box = {}

        def run(_):
            try:
                box["answer"] = fn()
            except BaseException as e:
                box["error"] = e

        if self.send(self.cls("NSThread"), "isMainThread", res=_bool):
            run(None)
        else:
            work = ctypes.CFUNCTYPE(None, _id)(run)
            libc = ctypes.CDLL(None)
            main = ctypes.addressof(ctypes.c_char.in_dll(libc, "_dispatch_main_q"))
            libc.dispatch_sync_f.restype = None
            libc.dispatch_sync_f.argtypes = [_id, _id, type(work)]
            libc.dispatch_sync_f(main, None, work)
        if "error" in box:
            raise box["error"]
        return box.get("answer")

    def open(self, url):
        def make():
            app = self.send(self.cls("UIApplication"), "sharedApplication")
            scenes = self.send(self.send(app, "connectedScenes"), "allObjects")
            count = self.send(scenes, "count", res=_ulong)
            all_ = [self.send(scenes, "objectAtIndex:", i, types=[_ulong]) for i in range(count)]
            scene = next((s for s in all_ if self.send(s, "activationState", res=_long) == 0), all_[0])
            window = self.send(self.send(scene, "delegate"), "window")
            root = self.send(window, "rootViewController")
            if not root or self.send(root, "presentedViewController"):
                raise RuntimeError("a-Shell already shows something over its window")

            # Video inside the page (an iPhone's default is full screen only) and without a second tap.
            conf = self.send(self.send(self.cls("WKWebViewConfiguration"), "alloc"), "init")
            self.send(conf, "setAllowsInlineMediaPlayback:", True, res=None, types=[_bool])
            self.send(conf, "setMediaTypesRequiringUserActionForPlayback:", 0, res=None, types=[_ulong])
            self.send(conf, "setAllowsPictureInPictureMediaPlayback:", True, res=None, types=[_bool])
            wv = self.send(self.send(self.cls("WKWebView"), "alloc"), "initWithFrame:configuration:",
                           CGRect(0, 0, 0, 0), conf, types=[CGRect, _id])
            vc = self.send(self.send(self.cls("UIViewController"), "alloc"), "init")

            # Sound with the mute switch on, as in a video app.
            session = self.send(self.cls("AVAudioSession"), "sharedInstance")
            self.send(session, "setCategory:error:", self.string("AVAudioSessionCategoryPlayback"), None,
                      res=_bool, types=[_id, _id])

            self.send(window, "endEditing:", True, res=_bool, types=[_bool])
            view = self.send(vc, "view")
            self.send(view, "setBackgroundColor:", self.send(self.cls("UIColor"), "systemBackgroundColor"),
                      res=None, types=[_id])
            self.send(wv, "setTranslatesAutoresizingMaskIntoConstraints:", False, res=None, types=[_bool])
            self.send(wv, "setOpaque:", False, res=None, types=[_bool])
            self.send(view, "addSubview:", wv, res=None, types=[_id])

            # A message an object does not know would end a-Shell: the newer ones are asked about first.
            def knows(obj, name):
                return self.send(obj, "respondsToSelector:", self.objc.sel_registerName(name.encode()),
                                 res=_bool, types=[_id])

            if not knows(view, "keyboardLayoutGuide"):
                raise RuntimeError("needs iOS 15 or newer")
            guide = self.send(view, "keyboardLayoutGuide")
            if knows(guide, "setUsesBottomSafeArea:"):     # iOS 17
                self.send(guide, "setUsesBottomSafeArea:", False, res=None, types=[_bool])
            # The page runs to the screen's bottom and shrinks above the keyboard.
            for edge, other, anchor in (("topAnchor", view, "topAnchor"), ("leadingAnchor", view, "leadingAnchor"),
                                        ("trailingAnchor", view, "trailingAnchor"),
                                        ("bottomAnchor", guide, "topAnchor")):
                c = self.send(self.send(wv, edge), "constraintEqualToAnchor:", self.send(other, anchor), types=[_id])
                self.send(c, "setActive:", True, res=None, types=[_bool])
            address = self.send(self.cls("NSURL"), "URLWithString:", self.string(url), types=[_id])
            request = self.send(self.cls("NSURLRequest"), "requestWithURL:", address, types=[_id])
            self.send(wv, "loadRequest:", request, types=[_id])
            self.send(vc, "setModalPresentationStyle:", 0, res=None, types=[_long])
            self.send(root, "presentViewController:animated:completion:", vc, True, None, res=None,
                      types=[_id, _bool, _id])
            self.vc, self.wv = vc, wv

        self.on_main(make)

    def block(self, fn):
        """An Objective-C block of one object that calls fn. A "global" one: iOS never copies or frees it."""
        invoke = ctypes.CFUNCTYPE(None, _id, _id)(lambda block, value: fn(value))
        descriptor = BlockDescriptor(0, ctypes.sizeof(Block))
        isa = ctypes.addressof(ctypes.c_void_p.in_dll(ctypes.CDLL(None), "_NSConcreteGlobalBlock"))
        block = Block(isa, 1 << 28, 0, ctypes.cast(invoke, _id), ctypes.pointer(descriptor))
        block.keep = (invoke, descriptor)
        return block

    def text(self, obj):
        raw = self.send(obj, "UTF8String", res=ctypes.c_char_p) if obj else None
        return raw.decode("utf-8", "replace") if raw else ""

    def cookies(self, store):
        """Every cookie of a WKHTTPCookieStore. Not to be called on the main thread: the answer comes there."""
        out, ready = [], threading.Event()

        def got(array):
            try:
                for i in range(self.send(array, "count", res=_ulong)):
                    c = self.send(array, "objectAtIndex:", i, types=[_ulong])
                    out.append({k: self.text(self.send(c, k)) for k in ("name", "value", "domain")})
            except BaseException:
                log(traceback.format_exc())
            ready.set()

        block = self.block(got)
        self.blocks = getattr(self, "blocks", [])[-20:] + [block]      # a late answer still finds its block
        self.on_main(lambda: self.send(store, "getAllCookies:", ctypes.addressof(block), res=None, types=[_id]))
        ready.wait(5)
        return out

    def sign_in(self, url):
        """Google's sign-in as a sheet over our page (a swipe down closes it). Its web view keeps nothing on
        disk, so a-Shell's browser is left as it was."""
        def make():
            if self.login:
                return
            conf = self.send(self.send(self.cls("WKWebViewConfiguration"), "alloc"), "init")
            self.send(conf, "setWebsiteDataStore:", self.send(self.cls("WKWebsiteDataStore"),
                      "nonPersistentDataStore"), res=None, types=[_id])
            wv = self.send(self.send(self.cls("WKWebView"), "alloc"), "initWithFrame:configuration:",
                           CGRect(0, 0, 0, 0), conf, types=[CGRect, _id])
            self.send(wv, "setCustomUserAgent:", self.string(SAFARI), res=None, types=[_id])
            vc = self.send(self.send(self.cls("UIViewController"), "alloc"), "init")
            view = self.send(vc, "view")
            self.send(view, "setBackgroundColor:", self.send(self.cls("UIColor"), "systemBackgroundColor"),
                      res=None, types=[_id])
            self.send(wv, "setTranslatesAutoresizingMaskIntoConstraints:", False, res=None, types=[_bool])
            self.send(view, "addSubview:", wv, res=None, types=[_id])
            for edge, gap in (("topAnchor", 28), ("leadingAnchor", 0), ("trailingAnchor", 0), ("bottomAnchor", 0)):
                c = self.send(self.send(wv, edge), "constraintEqualToAnchor:constant:", self.send(view, edge), gap,
                              types=[_id, _double])
                self.send(c, "setActive:", True, res=None, types=[_bool])
            address = self.send(self.cls("NSURL"), "URLWithString:", self.string(url), types=[_id])
            self.send(wv, "loadRequest:", self.send(self.cls("NSURLRequest"), "requestWithURL:", address,
                      types=[_id]), types=[_id])
            self.send(vc, "setModalPresentationStyle:", 1, res=None, types=[_long])      # a sheet
            self.send(self.vc, "presentViewController:animated:completion:", vc, True, None, res=None,
                      types=[_id, _bool, _id])
            self.login = (vc, wv)

        with self.lock:
            self.on_main(make)

    def sign_in_cookies(self):
        """(cookies, whether the sheet is still up)."""
        with self.lock:
            if not self.login:
                return [], False
            vc, wv = self.login

            def look():
                up = bool(self.send(vc, "presentingViewController"))
                return up, self.send(self.send(self.send(wv, "configuration"), "websiteDataStore"), "httpCookieStore")

            up, store_ = self.on_main(look)
            return self.cookies(store_), up

    def sign_in_close(self):
        with self.lock:
            if not self.login:
                return
            vc, wv = self.login

            def drop():
                if self.send(vc, "presentingViewController"):
                    self.send(vc, "dismissViewControllerAnimated:completion:", True, None, res=None,
                              types=[_bool, _id])
                self.send(wv, "release", res=None)
                self.send(vc, "release", res=None)

            self.on_main(drop)
            self.login = None

    def close(self):
        self.sign_in_close()
        if not self.vc:
            return

        def drop():
            self.send(self.vc, "dismissViewControllerAnimated:completion:", True, None, res=None, types=[_bool, _id])
            self.send(self.wv, "release", res=None)
            self.send(self.vc, "release", res=None)

        self.on_main(drop)
        self.vc = self.wv = None


def main():
    global yt_dlp
    if sys.argv[1:] == ["update"]:
        os.system("pip install -U yt-dlp")
        return
    os.makedirs(DATA, exist_ok=True)
    yt_dlp = load_ytdlp()
    app = App()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), handler(app))
    except OSError:
        print("Port %d is taken: YT runs in another window, or close a-Shell and try again." % PORT)
        return
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/%s/" % (PORT, app.key)
    view = None
    if ASHELL:
        try:
            view = View()
            view.open(url)
            app.view = view
        except Exception as e:
            log(traceback.format_exc())
            print("No window of our own (%s), opening a-Shell's browser." % e)
            view = app.view = None
            os.system("internalbrowser " + url)
    else:
        print(url, flush=True)
    print("YT %s is running. Quit: in Settings. Log: %s" % (VERSION, LOG))
    try:
        app.work()
    except KeyboardInterrupt:
        pass
    finally:
        if view:
            view.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
