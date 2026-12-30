#!/usr/bin/env python3
"""YT: a YouTube client that runs inside a-Shell.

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

VERSION = "0.6"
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


def short_lockups(data):
    out = []
    for item in walk(data, "shortsLockupViewModel"):
        vid = next((e.get("videoId") for e in walk(item, "reelWatchEndpoint")), "")
        words = item.get("overlayMetadata") or {}
        title = (words.get("primaryText") or {}).get("content")
        if len(vid) == 11 and title:
            out.append({"id": vid, "title": title, "channel": "",
                        "views": (words.get("secondaryText") or {}).get("content", "")})
    return out


def shorts(text):
    def make():
        return short_lockups(get_json("https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
                                      data={"context": INNERTUBE, "query": text}))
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
                    playlists.append({"id": item.get("contentId"), "name": title,
                                      "thumb": next((x[-1]["url"] for x in walk(item.get("contentImage"), "sources") if x), ""),
                                      "badge": next((b.get("text", "") for b in walk(item.get("contentImage"),
                                                     "thumbnailBadgeViewModel")), "")})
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
        for menu in walk(data, "sortFilterSubMenuRenderer"):
            tokens = [next(walk(i, "token"), "") for i in menu.get("subMenuItems") or []]
            if len(tokens) == 2 and all(tokens):
                out["sort"] = tokens        # top, newest
        return out
    return lists.get("related " + vid, make)


def comments(token):
    data = get_json("https://www.youtube.com/youtubei/v1/next?prettyPrint=false",
                    data={"context": INNERTUBE, "continuation": token})
    # where each thread's replies are, by the comment's key
    replies = {}
    for thread in walk(data, "commentThreadRenderer"):
        key = next(walk(thread.get("commentViewModel"), "commentKey"), "")
        replies[key] = next(walk(thread.get("replies"), "token"), "")
    out = []
    for c in walk(data, "commentEntityPayload"):
        prop, author, bar = c.get("properties") or {}, c.get("author") or {}, c.get("toolbar") or {}
        out.append({"author": author.get("displayName", ""), "avatar": author.get("avatarThumbnailUrl", ""),
                    "text": (prop.get("content") or {}).get("content", ""), "when": prop.get("publishedTime", ""),
                    "likes": bar.get("likeCountNotliked", "").strip(), "count": bar.get("replyCount", "").strip(),
                    "replies": replies.get(c.get("key"), "")})
    # the page after this one: the last continuation that is not a comment's replies
    more = [i for i in walk(data, "continuationItems") if isinstance(i, list) and i]
    token = ""
    if more and "commentThreadRenderer" not in more[-1][-1]:
        token = next(walk(more[-1][-1], "token"), "")
    return {"items": out, "next": token}


def browse(**body):
    return get_json("https://www.youtube.com/youtubei/v1/browse?prettyPrint=false",
                    data=dict(context=INNERTUBE, **body))


def page_of(data):
    """A browse answer's videos, its sort chips and the token of its next page."""
    chips = [{"label": c.get("text", ""), "token": next(walk(c, "token"), "")} for c in walk(data, "chipViewModel")]
    after = [next(walk(c, "token"), "") for c in walk(data, "continuationItemRenderer")]
    return {"items": lockups(data)[0], "chips": [c for c in chips if c["token"]], "next": after[-1] if after else ""}


def more(token):
    return page_of(browse(continuation=token))


TABS = {"videos": "EgZ2aWRlb3PyBgQKAjoA", "shorts": "EgZzaG9ydHPyBgUKA5oBAA%3D%3D",
        "playlists": "EglwbGF5bGlzdHPyBgoKCEIGCgIQaCIA"}


def channel(channel_id, tab):
    """A channel's header and one of its tabs."""
    def make():
        data = browse(browseId=channel_id, params=TABS[tab])
        out = page_of(data)
        meta = next(walk(data, "channelMetadataRenderer"), {})
        head = next(walk(data, "pageHeaderViewModel"), {})
        texts = [p["text"]["content"] for parts in walk(head.get("metadata"), "metadataParts")
                 for p in parts if p.get("text")]
        out.update(name=meta.get("title", ""), description=meta.get("description", ""),
                   avatar=next((x[-1]["url"] for x in walk(meta, "thumbnails") if x), ""),
                   banner=next((x[-1]["url"] for x in walk(head.get("banner"), "sources") if x), ""),
                   about=texts)
        for v in out["items"]:          # a channel's own list does not repeat its name on every row
            v["meta"] = [t for t in [v["channel"], *v["meta"]] if t]
            v["channel"], v["channelId"] = out["name"], channel_id
        if tab == "shorts":
            out["items"] = short_lockups(data)
        if tab == "playlists":
            out["playlists"] = lockups(data)[1]
        return out
    return lists.get("channel %s %s" % (channel_id, tab), make)


def public_playlist(pid):
    return lists.get("public " + pid, lambda: {"items": lockups(browse(browseId="VL" + pid))[0]})


def suggest(text):
    """What YouTube's search box would offer."""
    status, body = fetch("https://suggestqueries.google.com/complete/search?client=firefox&ds=yt&hl=en&q=" + quote(text))
    try:
        return {"items": json.loads(body.decode("utf-8", "replace"))[1][:10] if status == 200 else []}
    except (ValueError, IndexError):
        return {"items": []}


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
        return {"in": bool(self.data.get("cookies")), "name": self.data.get("name", ""),
                "handle": self.data.get("handle", ""), "photo": self.data.get("photo", ""), "can": ASHELL}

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
            self.data["handle"] = next(walk(menu, "channelHandle"), {}).get("simpleText", "")
            self.data["photo"] = next((x[-1]["url"] for x in walk(next(walk(menu, "accountPhoto"), {}), "thumbnails") if x), "")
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
            return [{"id": c["channelId"], "name": c["title"]["simpleText"],
                     "avatar": next(("https:" + x[-1]["url"] if x[-1]["url"].startswith("//") else x[-1]["url"]
                                     for x in walk(c.get("thumbnail"), "thumbnails") if x), "")}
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

PAGE = r"""@@PAGE@@"""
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
        self.quit_asked = False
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


def launch_url():
    """The address that makes a-Shell start this file: for a Home Screen shortcut."""
    here, home = os.path.realpath(__file__), os.path.realpath(os.path.expanduser("~"))
    if here.startswith(home + os.sep):
        here = "~" + here[len(home):]
    return "ashell:" + quote("python3 " + here, safe="~/._-")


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
        tab = a.get("tab", "videos")
        if tab not in TABS or not cid:
            raise Problem("Bad request")
        return channel(cid, tab)
    if path == "more":
        return more(str(body.get("token", ""))[:4000])
    if path == "suggest":
        return suggest(a.get("q", "")[:100])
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
        if not g.state()["in"]:
            return public_playlist(pid)
        return {"items": g.videos("VL" + pid, 4)}
    if path == "setup":
        return {"url": launch_url()}
    if path == "shortcuts":
        if not ASHELL or app.ask(lambda: {"code": os.system("open shortcuts://create-shortcut")})["code"]:
            raise Problem("Open the Shortcuts app yourself")
        return {}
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
                    app.quit_asked = True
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
    # A tap on the Home Screen icon while YT runs waits in a-Shell and starts right after Quit: not wanted.
    if ASHELL and time.time() - stored("quit.json", 0) < 2:
        return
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
            for attempt in range(12):       # started from the icon, a-Shell's window may still be coming up
                try:
                    view.open(url)
                    break
                except Exception:
                    if attempt == 11:
                        raise
                    time.sleep(0.4)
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
        if app.quit_asked:
            store("quit.json", time.time())


if __name__ == "__main__":
    main()
