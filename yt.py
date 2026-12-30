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

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="referrer" content="no-referrer">
<title>YT</title><style>
:root{color-scheme:dark;--bg:#0f0f0f;--fg:#f1f1f1;--dim:#aaa;--box:#272727;--card:#1c1c1c;--line:#2c2c2c;--blue:#3ea6ff;
--st:env(safe-area-inset-top);--sb:env(safe-area-inset-bottom)}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent;-webkit-user-select:none;-webkit-touch-callout:none}
input,.text,.comment p{-webkit-user-select:text}
html,body{height:100%;overflow:hidden;background:var(--bg)}
body{font:14px/1.35 -apple-system,sans-serif;color:var(--fg)}
input,button{font:inherit;border:0;background:none;color:inherit}
button{display:flex;align-items:center;justify-content:center;gap:7px}
button:active,.tap:active{opacity:.6}
svg{width:24px;height:24px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none}
svg.fill,.on svg.can{fill:currentColor}
h1,h2,h3,.cond{font-stretch:condensed;letter-spacing:-.1px}
h2{font-size:19px;padding:18px 12px 10px;display:flex;align-items:center;gap:6px}
.dim{color:var(--dim);font-size:12px}
img{display:block;background:var(--box)}
img.av{width:36px;height:36px;border-radius:50%;flex:none;object-fit:cover}
.pill{height:36px;padding:0 16px;border-radius:18px;background:var(--box);font-weight:600;white-space:nowrap;flex:none}
.pill.white{background:var(--fg);color:#0f0f0f}
.icon{width:40px;height:40px;flex:none}
.clip2{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.scroll{overflow-y:auto;overflow-x:hidden;-webkit-overflow-scrolling:touch;overscroll-behavior:contain}
.strip{display:flex;gap:8px;overflow-x:auto;overscroll-behavior-x:contain;flex:none;scrollbar-width:none}
.strip::-webkit-scrollbar{display:none}
.note{padding:28px 24px;text-align:center;color:var(--dim)}
.note .pill{margin:14px auto 0}

/* the screens: the four roots share one, everything pushed on top is its own */
.screen{position:fixed;inset:0;background:var(--bg);display:flex;flex-direction:column;padding-top:var(--st)}
.screen>.scroll{flex:1;padding-bottom:calc(var(--sb) + 84px)}
.screen.pushed{z-index:10;animation:in .25s ease-out}
.screen.leaving{animation:out .22s ease-in forwards}
@keyframes in{from{transform:translateX(100%)}}
@keyframes out{to{transform:translateX(100%)}}
.bar{display:flex;align-items:center;gap:2px;padding:4px 6px;min-height:48px;flex:none}
.bar .title{flex:1;font-size:19px;font-weight:700;font-stretch:condensed;padding-left:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.logo{font-size:22px;font-weight:800;font-stretch:condensed;letter-spacing:-1px;padding-left:8px;flex:1}
.tabs{display:flex;gap:22px;overflow-x:auto;padding:0 14px;border-bottom:1px solid var(--line);flex:none;scrollbar-width:none}
.tabs button{padding:10px 0 9px;color:var(--dim);font-weight:500;border-bottom:2px solid transparent;flex:none}
.tabs button.on{color:var(--fg);border-color:var(--fg)}
.chips{padding:10px 12px}.chips button{height:32px;border-radius:8px;background:var(--box);padding:0 12px;font-size:13px;font-weight:600;flex:none}
.chips button.on{background:var(--fg);color:#0f0f0f}
nav{position:fixed;z-index:20;left:12px;right:12px;bottom:calc(var(--sb) * .55 + 8px);height:56px;display:flex;padding:4px;border-radius:30px;
background:#1f1f1fcc;border:1px solid #ffffff1f;-webkit-backdrop-filter:blur(22px) saturate(1.6);backdrop-filter:blur(22px) saturate(1.6)}
nav button{flex:1;border-radius:26px}nav button.on{background:#ffffff1c}nav button svg{width:25px;height:25px}

/* videos in lists */
.pic{position:relative;flex:none}.pic img{width:100%;aspect-ratio:16/9;object-fit:cover}
.pic .dur{position:absolute;right:8px;bottom:8px;background:#000b;font-size:12px;font-weight:600;border-radius:10px;padding:1px 7px}
.pic .prog{position:absolute;left:0;bottom:0;height:3px;background:#f03}
.card{background:var(--card);margin-bottom:10px}
.card .body{padding:11px 12px 6px}.card .t{font-size:14.5px;font-weight:500}
.card .who{display:flex;align-items:center;gap:10px;margin-top:8px}.who .av{width:32px;height:32px}
.who .names{flex:1;min-width:0;font-size:12px;color:var(--dim)}.names div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.who .icon{width:36px;height:36px}.who svg{width:20px;height:20px}
.wide{padding-bottom:6px}.wide>.body{display:flex;gap:11px;padding:11px 6px 8px 12px}
.wide .t,.lrow .t{font-weight:500;font-size:14px}
.wide .txt,.lrow .txt{flex:1;min-width:0}
.more{width:30px;height:28px;align-self:flex-start;flex:none}.more svg{width:19px;height:19px}
.lrow{display:flex;gap:12px;padding:7px 6px 7px 12px}.lrow>.pic{width:41%;align-self:flex-start}.lrow>.pic img{border-radius:10px}
.lrow .dur{right:5px;bottom:5px}
.stack{position:relative;width:36%;flex:none;margin-top:6px}.stack:before{content:"";position:absolute;left:8px;right:8px;top:-5px;height:12px;border-radius:8px;background:#555}
.stack img{position:relative;width:100%;aspect-ratio:16/10;object-fit:cover;border-radius:10px;border-top:1px solid var(--bg)}
.stack span{position:absolute;right:5px;bottom:5px;background:#000b;font-size:11px;font-weight:600;border-radius:8px;padding:1px 6px;display:flex;gap:4px;align-items:center}
.stack span svg{width:13px;height:13px}
body.locked .rec .pic img{filter:grayscale(1) contrast(.9)}
.grid{display:grid;gap:2px;margin-bottom:10px}.grid.two{grid-template-columns:1fr 1fr}.grid.three{grid-template-columns:1fr 1fr 1fr}
.short{position:relative;aspect-ratio:9/15;overflow:hidden}.short img{width:100%;height:100%;object-fit:cover}
.short div{position:absolute;left:0;right:0;bottom:0;padding:30px 8px 7px;background:linear-gradient(#0000,#000c);font-size:12.5px;font-weight:600}
.skel{background:var(--box);border-radius:8px}

/* watch: full screen, dragged down it becomes the small player in the corner */
#watch{position:fixed;inset:0;z-index:30;background:var(--bg);display:flex;flex-direction:column;padding-top:var(--st);transform:translateY(105%);transition:transform .28s ease;visibility:hidden}
#watch.open{transform:none;visibility:visible}
#watch.mini{visibility:visible;transform:none;inset:auto 10px calc(var(--sb) * .55 + 74px) auto;width:52vw;padding:0;border-radius:12px;overflow:hidden;box-shadow:0 8px 30px #000a;z-index:25}
#watch.mini #lower,#watch.mini #ui,#watch.mini #knob,#watch.mini #cc{display:none}
#watch.mini #minis{display:flex}
#minis{display:none;position:absolute;inset:0;align-items:flex-start;justify-content:space-between;padding:4px;z-index:3}
#minis button{width:32px;height:32px;border-radius:50%;background:#0009;color:#fff}#minis svg{width:18px;height:18px}
#lower{flex:1;position:relative;min-height:0;overflow:hidden}
#under{position:absolute;inset:0;padding-bottom:var(--sb)}
.info{padding:13px 12px 4px}.info h1{font-size:19px;line-height:1.22}
.meta{color:var(--dim);font-size:12px;margin-top:7px;display:flex;gap:9px;white-space:nowrap;overflow:hidden}.meta b{color:var(--fg);font-weight:600}
.acts{display:flex;align-items:center;gap:4px;padding:12px 0 6px;overflow-x:auto;scrollbar-width:none}
.acts .gap{flex:1}.acts>button.act{min-width:32px;height:36px;gap:5px;font-size:12px;font-weight:600;flex:none}
.acts .act svg{width:22px;height:22px}.act.on{color:var(--fg)}
.acts .pill{padding:0 13px;margin-left:4px}
.talk{margin:6px 12px 14px;background:var(--box);border-radius:12px;padding:11px 12px}
.talk .first{display:flex;gap:9px;margin-top:9px;font-size:12.5px}.talk .first img{width:24px;height:24px}

/* the panel under the player: comments, description, chapters */
.panel{position:absolute;inset:0;background:#141414;border-radius:12px 12px 0 0;display:flex;flex-direction:column;z-index:4;animation:up .28s ease-out}
.panel.leaving{animation:down .2s ease-in forwards}
@keyframes up{from{transform:translateY(100%)}}
@keyframes down{to{transform:translateY(100%)}}
.grab{padding:7px 0 0;touch-action:none}.grab i{display:block;width:38px;height:4px;border-radius:2px;background:#555;margin:0 auto}
.panel .head{display:flex;align-items:center;justify-content:space-between;padding:4px 8px 6px 14px}.panel .head h2{padding:4px 0;font-size:18px}
.panel .chips{border-bottom:1px solid var(--line);padding-top:0}
.panel>.scroll{flex:1;padding-bottom:var(--sb)}
.comment{display:flex;gap:11px;padding:11px 8px 3px 12px}.comment .av{width:26px;height:26px}
.comment .c{flex:1;min-width:0}.comment p{white-space:pre-wrap;word-break:break-word;margin-top:3px;font-size:13.5px}
.comment p.short_{display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}
.comment .does{display:flex;align-items:center;gap:6px;color:var(--fg);font-size:12px;padding:7px 0 4px;min-height:32px}
.comment .does svg{width:16px;height:16px}.comment .does .n{min-width:34px;color:var(--dim)}
.thread{margin-left:24px;border-left:1.5px solid #3a3a3a}
.openr{margin-left:38px;font-weight:600;font-size:13px;padding:5px 0;gap:4px}.openr svg{width:16px;height:16px}
.desc{margin:0 12px;background:var(--box);border-radius:12px;padding:12px;font-size:13.5px;white-space:pre-wrap;word-break:break-word}
.desc a{color:var(--blue)}.desc.cut{max-height:118px;overflow:hidden;-webkit-mask-image:linear-gradient(#000 60%,#0000)}
.stats{display:flex;justify-content:space-around;text-align:center;padding:12px}.stats b{display:block;font-size:19px;font-stretch:condensed}
.chap{width:150px;flex:none;border:2px solid transparent;border-radius:10px;padding:8px;background:var(--box)}.chap.on{border-color:var(--fg)}
.chap b{display:inline-block;color:var(--blue);font-size:12px;margin-bottom:4px}
.kv{display:flex;align-items:center;gap:12px;padding:11px 14px;color:var(--dim)}.kv b{margin-left:auto;color:var(--fg)}.kv svg{width:18px;height:18px}

/* the player */
#player{position:relative;width:100%;aspect-ratio:16/9;background:#000;flex:none;color:#fff;touch-action:none;z-index:5}
#player.fs{position:fixed;inset:0;width:100%;height:100%;aspect-ratio:auto;z-index:50}
#player.fs.turned{inset:auto;top:0;left:100vw;width:100vh;height:100vw;transform-origin:0 0;transform:rotate(90deg)}
#v{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
#cc{position:absolute;left:5%;right:5%;bottom:7%;text-align:center;pointer-events:none;font-size:13.5px;white-space:pre-line}
#player.show #cc{bottom:46px}#player.fs #cc{font-size:19px}
#cc span{background:#000b;padding:2px 6px;border-radius:3px;-webkit-box-decoration-break:clone}
#ui{position:absolute;inset:0;background:#0006;opacity:0;transition:opacity .2s}
#player.show #ui{opacity:1}#player:not(.show) #ui *{pointer-events:none}
#ui button{color:#fff;border-radius:22px;padding:8px}
#top{position:absolute;top:2px;left:4px;right:4px;display:flex;gap:4px;align-items:center}#top .gap{flex:1}
#auto{width:36px;height:16px;border-radius:8px;background:#fff5;position:relative;display:block}
#auto i{position:absolute;top:-2px;left:0;width:20px;height:20px;border-radius:50%;background:#ddd;color:#222;transition:left .2s}
#auto.on i{left:17px;background:#fff}#auto i svg{width:12px;height:12px;margin:4px}
#mid{position:absolute;top:50%;left:0;right:0;transform:translateY(-50%);display:flex;justify-content:center;gap:40px;align-items:center}
#ui #mid button{background:#0006;width:50px;height:50px;border-radius:50%}
#ui #mid #pp{width:64px;height:64px}#pp svg{width:34px;height:34px}#mid button:disabled{opacity:.4}
#bottom{position:absolute;left:8px;right:6px;bottom:8px;display:flex;gap:7px;align-items:center}
#ui #bottom button{background:#0007;font-size:12px;font-weight:600;padding:4px 10px;border-radius:14px}
#chapter{max-width:48%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block!important}#chapter:empty{display:none!important}
#ui #bottom #bfs{margin-left:auto;padding:7px}#bfs svg{width:19px;height:19px}
#bar{position:absolute;left:0;right:0;bottom:-10px;height:20px;touch-action:none;z-index:2}
#track{position:absolute;left:0;right:0;top:9px;height:2.5px;background:#fff4}
#track i{position:absolute;top:0;bottom:0;left:0}#buf{background:#fff6}#played{background:#f03}
#marks i{background:#00d400}#marks i.intro,#marks i.outro{background:#00c8ff}#marks i.selfpromo{background:#ffe600}#marks i.interaction{background:#c0f}#marks i.music_offtopic{background:#f90}
#gaps i{background:var(--bg);width:2.5px}
#knob{position:absolute;top:4px;width:13px;height:13px;margin-left:-6px;border-radius:50%;background:#f03;display:none}
#player.show #knob{display:block}
#player.fs #bar{left:max(28px,var(--sb));right:max(28px,var(--st));bottom:22px}
#player.fs:not(.show) #bar{display:none}
#player.fs #bottom{left:max(28px,var(--sb));right:max(28px,var(--st));bottom:42px}
#player.fs #top{left:max(28px,var(--sb));right:max(28px,var(--st));top:8px}
#flash{position:absolute;top:20%;left:0;right:0;text-align:center;font-weight:600;pointer-events:none;text-shadow:0 1px 4px #000;opacity:0;transition:opacity .2s}
.spin{width:38px;height:38px;border:3px solid #fff3;border-top-color:#fff;border-radius:50%;animation:s .8s linear infinite}
#player>.spin{position:absolute;top:50%;left:50%;margin:-19px;display:none;pointer-events:none}
@keyframes s{to{transform:rotate(360deg)}}
#player.wait>.spin{display:block}

/* shorts */
#shorts{position:fixed;inset:0;z-index:15;background:#000;display:none;padding-top:var(--st);touch-action:none}
#shorts.open{display:block}
#stage{position:absolute;left:0;right:0;top:var(--st);bottom:calc(var(--sb) * .55 + 72px);overflow:hidden}
#stage video,#stage>img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:#000}
#side{position:absolute;right:4px;bottom:16px;display:flex;flex-direction:column;gap:6px}
#side button{flex-direction:column;gap:2px;width:52px;min-height:52px;font-size:11.5px;font-weight:600;text-shadow:0 1px 3px #000}
#side svg{width:28px;height:28px;filter:drop-shadow(0 1px 2px #000a)}
#about{position:absolute;left:12px;right:66px;bottom:14px;text-shadow:0 1px 3px #000}
#about .ch{display:flex;align-items:center;gap:10px;font-weight:600;margin-bottom:8px}#about .ch .pill{height:30px;padding:0 12px;text-shadow:none}
#sbar{position:absolute;left:0;right:0;bottom:0;height:2px;background:#fff4}#sbar i{display:block;height:100%;width:0;background:#f03}
#stage>.spin{position:absolute;top:50%;left:50%;margin:-19px}
#shorts .panel{top:30%;z-index:6}#shorts .panel>.scroll{padding-bottom:calc(var(--sb) + 80px)}

#sheet{position:fixed;inset:0;background:#0009;z-index:60;display:none;align-items:flex-end;justify-content:center}
#sheet.open{display:flex}
#sheet>div{background:#212121;width:calc(100% - 16px);max-width:520px;max-height:72%;border-radius:18px;margin-bottom:calc(var(--sb) * .55 + 8px);padding:4px 0 10px;animation:up .25s ease-out}
#sheet .entry{width:100%;justify-content:flex-start;gap:18px;padding:13px 20px;font-size:15px;text-align:left}
#sheet .entry b{margin-left:auto;font-weight:400;color:var(--dim)}
#intro{position:fixed;inset:0;z-index:65;background:var(--bg);display:flex;flex-direction:column;padding:calc(var(--st) + 12px) 22px calc(var(--sb) + 16px)}
#intro .scroll{flex:1;display:flex;flex-direction:column}#intro .page{margin:auto 0;padding:10px 0}
#intro h1{font-size:30px;margin-bottom:8px}#intro p{color:var(--dim);font-size:15px;margin-bottom:6px}
#intro .tip{display:flex;gap:16px;align-items:flex-start;margin-top:20px;font-size:15px}#intro .tip div div{color:var(--dim);font-size:13px;margin-top:2px}
#intro .num{width:26px;height:26px;border-radius:50%;background:var(--box);display:flex;align-items:center;justify-content:center;flex:none;font-weight:700;font-size:13px}
#intro .tip+p{margin-top:20px}
#intro code{display:block;background:var(--box);border-radius:10px;padding:11px 12px;margin:20px 0 12px;font:12px ui-monospace,monospace;word-break:break-all;-webkit-user-select:text}
#intro .pill{width:100%;height:44px;border-radius:22px;margin-top:8px}
#dots{display:flex;justify-content:center;gap:7px;padding:10px}#dots i{width:7px;height:7px;border-radius:50%;background:#555}#dots i.on{background:var(--fg)}
#toast{position:fixed;z-index:70;left:14px;right:14px;bottom:calc(var(--sb) + 76px);background:#f1f1f1;color:#0f0f0f;border-radius:10px;padding:12px 14px;opacity:0;pointer-events:none;transition:opacity .2s}
#toast.on{opacity:1}

.field{flex:1;display:flex;align-items:center;background:var(--box);border-radius:20px;padding:0 6px 0 14px;height:38px}
.field input{flex:1;min-width:0;font-size:16px;outline:0;-webkit-appearance:none}.field input::-webkit-search-cancel-button{display:none}
.sug{display:flex;align-items:center;gap:16px;padding:11px 8px 11px 14px;font-size:15px}.sug span{flex:1}.sug svg{width:20px;height:20px}
.circle{width:74px;flex:none;text-align:center;font-size:12px;color:var(--dim)}.circle img{width:56px;height:56px;margin:0 auto 6px}
.circle .letter{width:56px;height:56px;margin:0 auto 6px;border-radius:50%;background:var(--box);display:flex;align-items:center;justify-content:center;font-size:22px;color:var(--fg)}
.hero{text-align:center;padding:6px 14px 4px}.hero>img.av{width:76px;height:76px;margin:0 auto 10px}.hero h1{font-size:28px}
.hero .dim{margin-top:4px}.hero .pill{width:100%;margin-top:12px}
.me{display:flex;align-items:center;gap:14px;padding:8px 14px}.me .av{width:66px;height:66px}.me .letter{width:66px;height:66px;border-radius:50%;background:#7b2d8e;display:flex;align-items:center;justify-content:center;font-size:26px}
.me h1{font-size:24px}
.hist{width:140px;flex:none}.hist .pic img{border-radius:10px}.hist .clip2{font-size:12.5px;font-weight:500;margin-top:6px}
.srow{display:flex;align-items:center;gap:18px;padding:12px 16px;width:100%;text-align:left}
.srow .label{flex:1;font-size:15px}.srow small{display:block;color:var(--dim);font-size:12px;margin-top:3px}.srow>b{font-weight:400;color:var(--dim);font-size:13px}
.sw{width:40px;height:22px;border-radius:11px;background:#555;position:relative;flex:none}.sw i{position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#ddd;transition:left .2s}
.sw.on{background:#2b7fd4}.sw.on i{left:20px;background:#fff}
</style></head><body>

<div class="screen" id="root"></div>
<nav id="nav"></nav>

<div id="shorts">
 <div id="stage">
  <img id="sposter" alt=""><video id="sv" playsinline webkit-playsinline loop></video><div class="spin" id="sspin"></div>
  <div id="side"></div><div id="about"></div><div id="sbar"><i></i></div>
 </div>
</div>

<div id="watch">
 <div id="player">
  <video id="v" playsinline webkit-playsinline autoplay></video>
  <div id="cc"></div>
  <div id="ui">
   <div id="top"><button id="bclose" aria-label="Minimise"></button><span class="gap"></span>
    <button id="bauto" aria-label="Autoplay"><span id="auto"><i></i></span></button><button id="bair" aria-label="AirPlay"></button><button id="bcc" aria-label="Captions"></button><button id="bset" aria-label="Player settings"></button></div>
   <div id="mid"><button id="prev" aria-label="Previous"></button><button id="pp" aria-label="Play"></button><button id="next" aria-label="Next"></button></div>
   <div id="bottom"><button id="time">0:00</button><button id="chapter"></button><button id="bfs" aria-label="Full screen"></button></div>
  </div>
  <div id="bar"><div id="track"><i id="buf"></i><i id="played"></i><span id="marks"></span><span id="gaps"></span></div><i id="knob"></i></div>
  <div id="minis"><button id="mpp" aria-label="Play"></button><button id="mx" aria-label="Close"></button></div>
  <div id="flash"></div><div class="spin"></div>
 </div>
 <div id="lower"><div id="under" class="scroll"></div></div>
</div>
<div id="sheet"><div class="scroll"></div></div>
<div id="toast"></div>

<script>
const $=id=>document.getElementById(id),base=location.pathname;
const api=async(p,body)=>{const r=await fetch(base+'api/'+p,body?{method:'POST',body:JSON.stringify(body)}:undefined);const j=await r.json();if(j.error)throw new Error(j.error);return j};
const el=(tag,cls,...kids)=>{const e=document.createElement(tag);if(cls)e.className=cls;for(const k of kids)if(k!=null&&k!==false&&k!=='')e.append(k);return e};
const load=(k,d)=>{try{return JSON.parse(localStorage[k])??d}catch{return d}},save=(k,v)=>{localStorage[k]=JSON.stringify(v)};
const settings=Object.assign({locked:false,sb:true,dislikes:true,speed:1,height:0,cc:'',skip:10,autoplay:true},load('settings',{}));
const keep=()=>save('settings',settings);
const clock=s=>{if(s==null||!isFinite(s))return'';s=Math.floor(s);const h=s/3600|0,m=s/60%60|0;return(h?h+':'+String(m).padStart(2,'0'):m)+':'+String(s%60).padStart(2,'0')};
const big=n=>n==null?'':new Intl.NumberFormat('en',{notation:'compact',maximumFractionDigits:1}).format(n);
function ago(t){if(!t)return'';const s=Date.now()/1000-t;for(const[n,u]of[[31536000,'y'],[2592000,'mo'],[604800,'w'],[86400,'d'],[3600,'h'],[60,'min']])if(s>=n)return Math.floor(s/n)+u+' ago';return'just now'}
const day=d=>d?d.replace(/(\d{4})(\d\d)(\d\d)/,'$3/$2/$1'):'';
let google={in:false};

// ---------- icons (drawn here, 24x24)
const P_={
 home:'M3 11 12 3.500 21 11v9.500h-6v-6H9v6H3z',shorts:'M14.500 3.500a3.800 3.800 0 0 1 2.800 6.600l-1 .9 1 .3a3.900 3.900 0 0 1 .4 7l-7.700 3.300a3.800 3.800 0 0 1-3.300-6.800l1-.8-1-.4a3.900 3.900 0 0 1-.3-7zM10 9.200l5 2.800-5 2.800z',
 down:'M12 3.500v12m-5.500-5.500 5.500 5.500 5.500-5.500M4 20.500h16',user:'M12 12a4.200 4.200 0 1 0 0-8.400 4.200 4.200 0 0 0 0 8.400zM4.500 20.500c1-4 4-5.500 7.500-5.500s6.500 1.500 7.500 5.500',
 search:'M10.500 17.500a7 7 0 1 0 0-14 7 7 0 0 0 0 14zm5-2 5 5',back:'M15 4l-8 8 8 8',close:'M5 5l14 14M19 5 5 19',lock:'M6 10.500h12V20H6zM8.500 10.500V8a3.500 3.500 0 0 1 7 0v2.500',
 dots:'M12 5.500h.01M12 12h.01M12 18.500h.01',like:'M7 11v9H3.500v-9zm0 0 4.200-7.500c1.600 0 2.600 1.200 2.300 2.900L13 10h5.700a1.800 1.800 0 0 1 1.700 2.200l-1.500 6.300a2 2 0 0 1-2 1.500H7',
 dislike:'M17 13V4h3.500v9zm0 0-4.200 7.500c-1.600 0-2.600-1.200-2.300-2.900L11 14H5.300a1.800 1.800 0 0 1-1.700-2.200l1.500-6.3a2 2 0 0 1 2-1.500H17',
 comment:'M4 4.500h16v12H13l-5 4v-4H4zM8 9h8M8 12.500h5',save:'M6 3.500h12v17l-6-4.500-6 4.500z',share:'M14 8.500V4l7.500 7-7.500 7v-4.500C8 13.500 4.800 15.500 3 19c0-6 3.500-10.500 11-10.500z',
 chev:'M5 9l7 7 7-7',right:'M9 5l7 7-7 7',up:'M5 15l7-7 7 7',gear:'M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM19.400 13.500a7.600 7.600 0 0 0 0-3l2-1.500-2-3.500-2.400 1a7.600 7.600 0 0 0-2.600-1.500L14 2.500h-4L9.600 5A7.600 7.600 0 0 0 7 6.500l-2.400-1-2 3.500 2 1.500a7.600 7.600 0 0 0 0 3l-2 1.500 2 3.500 2.400-1a7.600 7.600 0 0 0 2.600 1.500l.4 2.500h4l.4-2.500a7.600 7.600 0 0 0 2.600-1.500l2.400 1 2-3.500z',
 history:'M4 12a8 8 0 1 0 2.500-5.800L4 8.500m0-5v5h5M12 8v4.500l3 2',clock:'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3.500 2',list:'M4 6h12M4 11h12M4 16h7M15 14l6 3.500-6 3.500z',
 views:'M3.500 5h17v14h-17zM10 9l5 3-5 3z',cal:'M4 5.500h16V20H4zM4 10h16M8 3.500v4M16 3.500v4',arrow:'M17 17 7 7m0 9V7h9',hide:'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM6 6l12 12',
 play:'M7 4.500v15l12.500-7.500z',pause:'M6.500 4.500h3.500v15H6.500zm7.500 0h3.500v15H14z',prev:'M5.500 5h2v14h-2zM19 5v14L8.500 12z',next:'M16.500 5h2v14h-2zM5 5v14l10.500-7z',
 air:'M6 17H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h16a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1h-2M12 14l5 6H7z',cc:'M3 5h18v14H3zM11 10c-3-2-4 0-4 2s1 4 4 2M18 10c-3-2-4 0-4 2s1 4 4 2',
 full:'M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5',speed:'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM10 8.500l6 3.500-6 3.500z',hd:'M3 5h18v14H3zM7 9v6m3-6v6M7 12h3m4-3v6h1.500a2 2 0 0 0 2-2v-2a2 2 0 0 0-2-2z',
 pip:'M3 5h18v14H3zM12 12h7v5h-7z',audio:'M9 18.500a2.500 2.500 0 1 1-5 0 2.500 2.500 0 0 1 5 0zm0 0V5.500l11-2v13m0 0a2.500 2.500 0 1 1-5 0 2.500 2.500 0 0 1 5 0z',
 skip:'M5 5v14l9-7zm12 0v14',info:'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 11v6M12 7.500h.01',out:'M14 4h6v16h-6M4 12h11m-4-4 4 4-4 4',check:'M4 12.500 9.500 18 20 6.500'};
const svg=(n,cls)=>{const s=document.createElementNS('http://www.w3.org/2000/svg','svg');s.setAttribute('viewBox','0 0 24 24');if(cls)s.setAttribute('class',cls);
 const p=document.createElementNS('http://www.w3.org/2000/svg','path');p.setAttribute('d',P_[n]);if(n==='dots')p.style.strokeWidth=3;s.append(p);return s};
const solid=n=>svg(n,'fill');
const button=(cls,fn,...kids)=>{const b=el('button',cls,...kids);if(fn)b.onclick=e=>{e.stopPropagation();fn(e)};return b};
const iconButton=(n,label,fn,cls)=>{const b=button('icon'+(cls?' '+cls:''),fn,svg(n));b.setAttribute('aria-label',label);return b};
const pic=(src,fallback)=>{const i=el('img');i.alt='';i.loading='lazy';i.onerror=()=>{i.onerror=null;if(fallback)i.src=fallback};i.src=src;return i};
const thumb=(id,size)=>'https://i.ytimg.com/vi/'+id+'/'+(size||'hq720')+'.jpg';
function avatar(url,name,cls){if(!url){const d=el('div','letter',(name||'?').replace('@','').charAt(0).toUpperCase());d.classList.add(cls||'av');return d}const i=el('img',cls||'av');i.src=url;i.alt='';return i}

// ---------- small overlays
function toast(t){const n=$('toast');n.textContent=t;n.classList.add('on');clearTimeout(n.t);n.t=setTimeout(()=>n.classList.remove('on'),2600)}
function sheet(entries){
 const box=$('sheet').firstChild;box.replaceChildren(el('div','grab',el('i')),...entries.filter(Boolean).map(([icon,label,fn,value])=>
  button('entry',()=>{$('sheet').classList.remove('open');fn&&fn()},icon?svg(icon):null,el('span','',label),value?el('b','',value):null)));
 box.scrollTop=0;$('sheet').classList.add('open')}
const choose=(list,current,fn)=>setTimeout(()=>sheet(list.map(([value,label])=>[value===current?'check':null,label,()=>fn(value)])));
$('sheet').onclick=e=>{if(e.target===$('sheet'))$('sheet').classList.remove('open')};
const share=(id,title)=>{const url='https://youtu.be/'+id;navigator.share?navigator.share({url,title}).catch(()=>{}):navigator.clipboard.writeText(url).then(()=>toast('Link copied'))};
const download=(id,title,kind)=>api('download',{id,title,kind}).then(()=>toast('Downloading, see the Downloads tab'),e=>toast(e.message));
const downloadMenu=x=>sheet([['views','Video (MP4, up to 1080p)',()=>download(x.id,x.title,'video')],['audio','Audio only (M4A)',()=>download(x.id,x.title,'audio')]]);
const saved=id=>load('saved',[]).some(x=>x.id===id);
function toggleSaved(x){const on=saved(x.id),l=load('saved',[]).filter(y=>y.id!==x.id);if(!on)l.unshift({id:x.id,title:x.title,channel:x.channel,channelId:x.channelId,length:x.length,meta:x.meta});save('saved',l);toast(on?'Removed from Saved':'Saved on this iPhone');return!on}
function videoMenu(x,node){sheet([['down','Download',()=>setTimeout(()=>downloadMenu(x))],['save',saved(x.id)?'Remove from Saved':'Save',()=>toggleSaved(x)],['share','Share',()=>share(x.id,x.title)],
 x.channelId&&['user','Go to channel',()=>openChannel(x.channelId,x.channel)],node&&['hide','Not interested',()=>{save('hidden',[x.id,...load('hidden',[])].slice(0,500));node.remove()}]])}

// ---------- videos in lists
const isShort=v=>v.short||(v.length!=null&&v.length<=61)||/#shorts?\b/i.test(v.title);
const calm=t=>{const l=t.replace(/[^A-Za-zÀ-ž]/g,'');return l.length>8&&l.replace(/[^A-ZÀ-Þ]/g,'').length>l.length*.6?t.charAt(0)+t.slice(1).toLowerCase():t};
const title=x=>settings.locked?calm(x.title):x.title;
const allowed=items=>{const hidden=new Set(load('hidden',[]));return items.filter(x=>!hidden.has(x.id)&&!(settings.locked&&isShort(x)))};
function stats(x){const m=[...(x.meta||[])];if(x.date)m.push(ago(Date.parse(x.date)/1000));
 return m.map(t=>/ views?$/.test(t)?'▷ '+t.replace(/ views?$/,''):t.replace(/ (year|month|week|day|hour|minute|second)s?/,(_,u)=>({year:'y',month:'mo',week:'w',day:'d',hour:'h',minute:'min',second:'s'}[u]))).join(' · ')}
function picture(x,size){const p=el('div','pic',pic(thumb(x.id,size),thumb(x.id,'mqdefault')));
 if(x.length)p.append(el('span','dur',clock(x.length)));
 const at=+localStorage['pos:'+x.id]||0;if(at&&x.length){const i=el('i','prog');i.style.width=Math.min(100,at/x.length*100)+'%';p.append(i)}return p}
function card(x,rec){
 const node=el('div','card tap'+(rec?' rec':''));
 const like=iconButton('like','Like',async()=>{if(!google.in)return toast('Sign in to like videos');try{const on=like.classList.toggle('on');await api('rate',{id:x.id,rating:on?'like':'none'})}catch(e){toast(e.message)}});
 like.firstChild.classList.add('can');
 const mark=iconButton('save','Save',()=>mark.classList.toggle('on',toggleSaved(x)),saved(x.id)?'on':'');mark.firstChild.classList.add('can');
 const who=el('div','who',avatar(x.avatar,x.channel),el('div','names',el('div','',x.channel),el('div','',stats(x))),like,
  iconButton('comment','Comments',()=>play(x.id,{comments:true})),mark,iconButton('dots','More',()=>videoMenu(x,node)));
 if(x.channelId)who.firstChild.onclick=e=>{e.stopPropagation();openChannel(x.channelId,x.channel)};
 node.append(picture(x),el('div','body',el('div','t clip2',title(x)),who));
 node.onclick=()=>play(x.id);return node}
function wide(x,rec){
 const node=el('div','wide tap'+(rec?' rec':''));
 const more=iconButton('dots','More',()=>videoMenu(x,rec?node:null),'more');more.classList.remove('icon');
 const a=avatar(x.avatar,x.channel);if(x.channelId)a.onclick=e=>{e.stopPropagation();openChannel(x.channelId,x.channel)};
 node.append(picture(x),el('div','body',a,el('div','txt',el('div','t clip2',title(x)),el('div','dim',[x.channel,stats(x)].filter(Boolean).join('  '))),more));
 node.onclick=()=>play(x.id);return node}
function row(x){
 const more=iconButton('dots','More',()=>videoMenu(x),'more');more.classList.remove('icon');
 const node=el('div','lrow tap',picture(x,'mqdefault'),el('div','txt',el('div','t clip2',title(x)),el('div','dim',x.channel),el('div','dim',stats(x))),more);
 node.onclick=()=>play(x.id);return node}
function shortGrid(items,cls){const g=el('div','grid '+(cls||'two'));
 g.append(...items.map((x,i)=>{const c=el('div','short tap',pic(thumb(x.id,'oar2'),thumb(x.id,'hqdefault')),el('div','clip2',x.views?x.views:x.title));c.onclick=()=>openShorts(items,i);return c}));return g}
function skeleton(kind){const bone=(w,h,m)=>{const d=el('div','skel');d.style.cssText='width:'+w+';height:'+h+';margin:'+(m||'0');return d};
 const one=()=>kind==='row'?el('div','lrow',bone('41%','86px'),el('div','txt',bone('90%','14px'),bone('60%','12px','8px 0')))
  :el('div','',bone('100%',(innerWidth*9/16)+'px'),el('div','lrow',bone('34px','34px'),el('div','txt',bone('92%','13px'),bone('55%','11px','8px 0 14px'))));
 return[one(),one(),one()]}
const note=(text,action,label)=>el('div','note',el('div','',text),action?button('pill white',action,label):null);
// Fills a box from a function that returns nodes, with placeholders meanwhile and the error in its place.
async function fill(box,fn,kind){const n=box.n=(box.n||0)+1;box.replaceChildren(...skeleton(kind));
 try{const nodes=await fn();if(box.n===n)box.replaceChildren(...nodes)}catch(e){if(box.n===n)box.replaceChildren(note(e.message,()=>fill(box,fn,kind),'Try again'))}}

// ---------- screens
const stack=[];
function push(bar,...parts){
 const screen=el('div','screen pushed'),body=el('div','scroll');
 screen.append(el('div','bar',iconButton('back','Back',pop),...bar),...parts,body);
 let from=null;
 screen.addEventListener('touchstart',e=>{const t=e.touches[0];from=t.clientX<28?t.clientX:null},{passive:true});
 screen.addEventListener('touchend',e=>{if(from!=null&&e.changedTouches[0].clientX-from>70)pop();from=null},{passive:true});
 document.body.append(screen);stack.push(screen);minimise();return body}
function pop(){const s=stack.pop();if(!s)return;s.classList.add('leaving');setTimeout(()=>s.remove(),220)}
function popAll(){while(stack.length)stack.pop().remove()}
const header=name=>[el('span','title',name),iconButton('search','Search',openSearch)];

const NAV=[['home','home','Home'],['shorts','shorts','Shorts'],['downloads','down','Downloads'],['you','user','You']];
let current='home',homeTab='Home';
function drawNav(){$('nav').replaceChildren(...NAV.filter(n=>!(settings.locked&&n[0]==='shorts')).map(([key,icon,label])=>{
 const b=iconButton(icon,label,()=>go(key),current===key?'on':'');b.classList.remove('icon');return b}))}
function go(key){
 const again=current===key&&!stack.length;
 popAll();minimise();closeShorts();
 if(key==='shorts'){current=key;drawNav();return openShorts()}
 current=key;drawNav();
 if(again){const s=$('root').querySelector('.scroll');if(s&&s.scrollTop>0)return s.scrollTo({top:0,behavior:'smooth'})}
 ({home,downloads,you})[key]()}
function root(bar,...parts){const body=el('div','scroll');$('root').replaceChildren(el('div','bar',...bar),...parts,body);return body}
function redraw(){if(current!=='shorts')({home,downloads,you})[current]()}

// ---------- home and its tabs
const TOPICS={Music:'new music',Gaming:'gaming',News:'news today',Podcasts:'podcast full episode',Science:'science explained'};
const cache={};
function home(){
 const lock=iconButton('lock','Locked in',()=>{settings.locked=!settings.locked;keep();applyLock();toast(settings.locked?'Locked in':'Locked in is off');home()},settings.locked?'on':'');
 lock.style.color=settings.locked?'#f03':'';
 const tabs=el('div','tabs',...['Home','Subscriptions',...Object.keys(TOPICS)].map(name=>button(name===homeTab?'on':'',()=>{homeTab=name;home()},name)));
 const body=root([el('span','logo','YT'),lock,iconButton('search','Search',openSearch)],tabs);
 let y=null;body.addEventListener('touchstart',e=>{y=body.scrollTop<=0?e.touches[0].clientY:null},{passive:true});
 body.addEventListener('touchend',e=>{if(y!=null&&e.changedTouches[0].clientY-y>120){delete cache[homeTab];home()}},{passive:true});
 fill(body,async()=>{const make=homeTab==='Home'?homeFeed:homeTab==='Subscriptions'?subsFeed:()=>topicFeed(TOPICS[homeTab]);
  return(cache[homeTab]=cache[homeTab]||await make())()})}
// Each feed returns a function that draws it, so switching tabs does not ask again (and Locked in only redraws).
async function homeFeed(){
 const h=load('history',[]);
 let mix=[],problem='';
 if(google.in){try{mix=(await api('recommended')).items}catch(e){problem=e.message}}
 if(!mix.length){
  const seeds=h.slice(0,4),got=await Promise.all(seeds.map(x=>api('related?id='+x.id).then(r=>r.items,()=>[])));
  const seen=new Set(h.map(x=>x.id));
  for(let i=0;i<20;i++)for(const list of got){const x=list[i];if(x&&!seen.has(x.id)){seen.add(x.id);mix.push(x)}}
  if(!seeds.length)mix=await feed()}
 const shorts=await api('shorts?q='+encodeURIComponent(h.length?h[0].channel:'trending')).then(r=>r.items,()=>[]);
 return()=>{const out=[];if(problem)out.push(note(problem));
  const going=h.filter(x=>{const p=+localStorage['pos:'+x.id]||0;return p>30&&x.length&&p<x.length*.9}).slice(0,1);
  out.push(...going.map(x=>card(x)));
  const cards=allowed(mix).slice(0,40).map(x=>card(x,true));
  if(!settings.locked&&shorts.length>1)cards.splice(3,0,el('div','',el('h2','',svg('shorts'),'Shorts'),shortGrid(shorts.slice(0,4))));
  out.push(...cards);
  if(!out.length)out.push(note('Search for your first video. Recommendations follow from what you watch.',openSearch,'Search'));
  return out}}
async function feed(){const channels=load('subs',[]).map(c=>c.id);
 if(!google.in&&!channels.length)return[];return(await api('feed',{channels})).items}
async function mySubs(){return google.in?(await api('subscriptions')).channels:load('subs',[])}
async function subsFeed(){
 const list=await mySubs();
 if(!list.length)return()=>[note('No subscriptions yet. Subscribe under a video, or sign in on the You tab.')];
 const items=await feed();
 return()=>{const line=el('div','strip',...list.map(c=>{const d=el('div','circle tap',avatar(c.avatar,c.name,'av'),el('div','clip2',c.name));d.onclick=()=>openChannel(c.id,c.name);return d}));
  line.style.padding='12px 6px';return[line,...allowed(items).map(x=>card(x))]}}
async function topicFeed(q){const r=await api('search?q='+encodeURIComponent(q));return()=>allowed(r.items).map(x=>card(x,true))}

// ---------- search
function openSearch(){
 const input=el('input');input.type='search';input.placeholder='Search or paste a link';input.autocomplete='off';
 const clear=iconButton('close','Clear',()=>{input.value='';suggestions();input.focus()});
 const form=el('form','field',input,clear);
 const body=push([form]);let asked=0,timer=0;
 const line=(icon,text)=>{const fillIn=iconButton('arrow','Put into the box',()=>{input.value=text;input.focus();suggestions()});
  const d=el('div','sug tap',svg(icon),el('span','',text),fillIn);d.onclick=()=>run(text);return d};
 async function suggestions(){const q=input.value.trim(),n=++asked;clear.style.visibility=q?'':'hidden';
  if(!q)return body.replaceChildren(...load('searches',[]).map(s=>line('history',s)));
  const r=await api('suggest?q='+encodeURIComponent(q)).catch(()=>({items:[]}));if(n===asked)body.replaceChildren(...r.items.map(s=>line('search',s)))}
 function run(q){q=q.trim();if(!q)return;asked++;clearTimeout(timer);input.value=q;input.blur();save('searches',[q,...load('searches',[]).filter(s=>s!==q)].slice(0,20));
  fill(body,async()=>{const r=await api('search?q='+encodeURIComponent(q));if(r.go){pop();setTimeout(()=>play(r.go));return[]}
   const out=allowed(r.items).map(x=>wide(x));
   if(!settings.locked){const s=await api('shorts?q='+encodeURIComponent(q)).then(r=>r.items,()=>[]);if(s.length>1)out.splice(Math.min(2,out.length),0,el('div','',el('h2','',svg('shorts'),'Shorts'),shortGrid(s.slice(0,6),'three')))}
   return out.length?out:[note('Nothing found.')]})}
 input.oninput=()=>{clearTimeout(timer);timer=setTimeout(suggestions,200)};
 input.onfocus=()=>{if(body.querySelector('.wide'))suggestions()};
 form.onsubmit=e=>{e.preventDefault();run(input.value)};
 suggestions();input.focus()}

// ---------- channel
function subscribeButton(id,name,picture_){
 const b=button('pill white',null,'Subscribe');let on=false;
 const draw=()=>{b.textContent=on?'Subscribed':'Subscribe';b.className='pill'+(on?'':' white')};
 mySubs().then(l=>{on=l.some(c=>c.id===id);draw()},()=>{});
 b.onclick=async e=>{e.stopPropagation();b.disabled=true;try{
   if(google.in)await api('subscribe',{channel:id,on:!on});
   else{const l=load('subs',[]).filter(c=>c.id!==id);if(!on)l.push({id,name,avatar:picture_()});save('subs',l)}
   on=!on;delete cache.Subscriptions;draw()}catch(e){toast(e.message)}b.disabled=false};
 return b}
function openChannel(id,name){
 const titleNode=el('span','title',name||'');
 const body=push([titleNode,iconButton('search','Search',openSearch)]);
 const hero=el('div','hero'),tabs=el('div','tabs'),list=el('div');body.append(hero,tabs,list);
 let tab='videos',headed=false,picture_='';
 function paged(box,r,draw){box.append(...r.items.map(draw));
  if(!r.next)return;
  const more=button('pill',async()=>{more.disabled=true;try{const n=await api('more',{token:r.next});more.remove();paged(box,{items:n.items,next:n.next},draw)}catch(e){toast(e.message);more.disabled=false}},'Show more');
  more.style.margin='12px auto';box.append(more)}
 const named=x=>(x.channel=x.channel||name,x.channelId=id,x);
 function show(){
  tabs.replaceChildren(...[['videos','Videos'],['shorts','Shorts'],['playlists','Playlists']].filter(t=>!(settings.locked&&t[0]==='shorts')).map(([k,label])=>button(k===tab?'on':'',()=>{tab=k;show()},label)));
  fill(list,async()=>{const r=await api('channel?channel='+id+'&tab='+tab);
   if(!headed){headed=true;name=r.name||name;titleNode.textContent=name;picture_=r.avatar;
    const text=el('div','dim clip2',r.description);text.onclick=()=>text.classList.toggle('clip2');
    hero.append(avatar(r.avatar,name),el('h1','',name),el('div','dim',r.about.join(' · ')),text,subscribeButton(id,name,()=>picture_))}
   if(tab==='shorts')return r.items.length?[shortGrid(r.items,'three')]:[note('No Shorts.')];
   if(tab==='playlists')return(r.playlists||[]).length?r.playlists.map(p=>playlistRow(p.name,p.badge,p.thumb,'list',()=>openList(p.name,async()=>(await api('playlist?list='+encodeURIComponent(p.id))).items))):[note('No playlists.')];
   const videos=el('div');
   const drawList=x=>row(named(x));
   const chips=el('div','strip chips');
   chips.append(...r.chips.map((c,i)=>{const b=button(i?'':'on',()=>{chips.querySelectorAll('button').forEach(x=>x.className='');b.className='on';
     if(!i){videos.replaceChildren();paged(videos,r,drawList)}else fill(videos,async()=>{const n=await api('more',{token:c.token});const box=el('div');paged(box,n,drawList);return[box]},'row')},c.label);return b}));
   paged(videos,r,drawList);
   return[chips,videos]},'row')}
 show()}

// ---------- lists, library, downloads
function openList(name,fn){const body=push(header(name));fill(body,async()=>{const items=await fn();return items.length?items.map(row):[note('Nothing here.')]},'row')}
function playlistRow(name,sub,thumb_,icon,fn){
 const st=el('div','stack',thumb_?pic(thumb_):el('img'),el('span','',svg(icon),sub||''));
 const node=el('div','lrow tap',st,el('div','txt',el('div','t clip2',name),el('div','dim',google.in||icon!=='list'?'Private':'Playlist')));node.onclick=fn;return node}
function you(){
 const body=root([el('span','title',''),iconButton('search','Search',openSearch),iconButton('gear','Settings',openSettings)]);
 const me=el('div','me',google.photo?avatar(google.photo,google.name):el('div','letter',(google.name||'Y').charAt(0).toUpperCase()),
  el('div','',el('h1','',google.in?google.name||'Signed in':'You'),el('div','dim',google.in?google.handle:'Not signed in, everything stays on this iPhone')));
 const action=button('pill '+(google.in?'':'white'),google.in?openSettings:signIn,google.in?'Account':'Sign in with Google');action.style.margin='6px 14px';
 const h=load('history',[]);
 const head=el('h2','tap','History',svg('right'));head.onclick=()=>openList('History',async()=>load('history',[]));
 const line=el('div','strip',...h.slice(0,12).map(x=>{const d=el('div','hist tap',picture(x,'mqdefault'),el('div','clip2',title(x)),el('div','dim',x.channel));d.onclick=()=>play(x.id);return d}));
 line.style.padding='0 12px';
 body.append(me,action,head,h.length?line:el('div','dim','   Nothing watched yet.'),el('h2','','Library'));
 const lists=el('div');body.append(lists);
 const local=load('saved',[]);
 const remote=(name,id,icon)=>playlistRow(name,'','',icon,()=>openList(name,async()=>(await api('playlist?list='+encodeURIComponent(id))).items));
 if(google.in)lists.append(remote('Liked videos','LL','like'),remote('Watch later','WL','clock'),
   playlistRow('YouTube history','','','history',()=>openList('YouTube history',async()=>(await api('history')).items)));
 lists.append(playlistRow('Saved',String(local.length),local[0]?thumb(local[0].id,'mqdefault'):'','save',()=>openList('Saved',async()=>load('saved',[]))));
 if(google.in)api('playlists').then(r=>lists.append(...r.lists.map(p=>playlistRow(p.name,p.badge,p.thumb,'list',()=>openList(p.name,async()=>(await api('playlist?list='+encodeURIComponent(p.id))).items)))),e=>lists.append(note(e.message)))}
async function downloads(){
 const body=root(header('Downloads')),list=el('div');
 body.append(list,el('div','note','Files are in the Files app: On My iPhone, a-Shell, Downloads. Keep a-Shell open while downloading.'));
 const draw=async()=>{if(!list.isConnected)return;const r=await api('downloads').catch(()=>({items:[]}));
  list.replaceChildren(...(r.items.length?r.items.map(i=>{const node=el('div','lrow tap',el('div','pic',pic(thumb(i.id,'mqdefault'))),el('div','txt',el('div','t clip2',i.title),el('div','dim',(i.kind==='audio'?'Audio':'Video')+' · '+i.state+(i.state==='downloading'?' '+i.done+' %':''))));node.onclick=()=>play(i.id);return node}):[note('No downloads yet. Use Download under a video.')]));
  if(r.items.some(i=>i.state!=='done'&&!i.state.startsWith('error')))setTimeout(draw,1500)};
 draw()}

// ---------- the tutorial, shown once; its last page makes the Home Screen icon
const tip=(icon,name,text)=>el('div','tip',typeof icon==='number'?el('span','num',String(icon)):svg(icon),el('div','',el('b','',name),text?el('div','',text):null));
async function intro(only){
 const setup=await api('setup').catch(()=>({url:'ashell:python3%20~/Documents/yt.py'}));
 const link=el('code','',setup.url);
 const add=button('pill white',async()=>{
  try{await navigator.clipboard.writeText(setup.url)}catch{return toast('Copy the link above yourself')}
  toast('Link copied');try{await api('shortcuts',{})}catch(e){toast(e.message)}},'Copy link and open Shortcuts');
 const pages=[
  [el('h1','','Welcome to YT'),el('p','','A video app that runs on your iPhone, inside a-Shell. No sideloading, no computer, no ads.'),
   tip('lock','Locked in','The lock at the top hides Shorts, greys recommendations and stops autoplay.'),
   tip('down','Downloads','Under a video. The files land in the Files app.'),
   tip('user','Account','Optional, on the You tab. Use a second Google account: unofficial apps are against the terms.')],
  [el('h1','','Gestures'),
   tip('chev','Swipe the video down','It keeps playing in the corner. Tap it to come back.'),
   tip('next','Double tap left or right','Jumps back or forward.'),
   tip('speed','Press and hold','Plays at double speed until you let go.'),
   tip('full','Swipe up','Full screen. Swipe down to leave it.'),
   tip('shorts','Shorts','Swipe up for the next one.')],
  [el('h1','','Add to Home Screen'),el('p','','One icon that starts YT, so you never type the command again.'),
   link,add,
   tip(1,'Add Action, then “Open URLs”'),
   tip(2,'Tap “URL” and paste'),
   tip(3,'Tap the name at the top','Rename it to YT, choose Add to Home Screen, then Add.'),
   el('p','','Then come back to a-Shell and press Done.')]];
 let i=only??0;
 const body=el('div','scroll'),dots=el('div','',...pages.map(()=>el('i'))),next=button('pill',null,''),box=el('div','',body,dots,next);
 box.id='intro';dots.id='dots';dots.hidden=only!=null;
 const done=()=>{box.remove();save('intro',1)};
 const draw=()=>{body.replaceChildren(el('div','page',...pages[i]));body.scrollTop=0;[...dots.children].forEach((d,n)=>d.className=n===i?'on':'');
  next.textContent=only!=null||i===pages.length-1?'Done':'Next';next.className='pill'+(i===pages.length-1?'':' white')};
 next.onclick=()=>{if(only!=null||i===pages.length-1)return done();i++;draw()};
 $('intro')?.remove();document.body.append(box);draw()}

// ---------- settings
const srow=(icon,label,fn,value,small)=>button('srow',fn,icon?svg(icon):null,el('span','label',label,small?el('small','',small):null),value!=null?el('b','',value):null);
function toggleRow(icon,label,small,key,then){const sw=el('span','sw'+(settings[key]?' on':''),el('i'));
 const b=srow(icon,label,()=>{settings[key]=!settings[key];keep();sw.classList.toggle('on',settings[key]);then&&then()},null,small);b.append(sw);return b}
function subpage(name,...rows_){push(header(name)).append(...rows_.filter(Boolean))}
const qualityName=h=>h?h+'p':'Auto';
function openSettings(){
 const body=push([el('span','title','Settings')]);
 const draw=()=>body.replaceChildren(...[el('h2','','Account'),
  google.in?srow('user',google.name||'Signed in',null,null,'Recommendations, subscriptions, history, playlists and likes come from this account. Playback stays anonymous.'):null,
  google.in?srow('out','Sign out',async()=>{google=await api('logout',{});for(const k in cache)delete cache[k];draw();redraw()}):srow('user','Sign in with Google',signIn),
  el('h2','','Video and sound'),
  srow('hd','Video quality',()=>choose([0,1080,720,480,360].map(h=>[h,qualityName(h)]),settings.height,h=>{settings.height=h;keep();draw()}),qualityName(settings.height)),
  srow('play','Playback',()=>subpage('Playback',toggleRow(null,'Autoplay the next video','Off while locked in.','autoplay',autoState),
    srow(null,'Double tap to seek',()=>choose([5,10,15,30].map(s=>[s,s+' s']),settings.skip,s=>{settings.skip=s;keep();pop();toast('Seek step: '+s+' s')}),settings.skip+' s'),
    srow(null,'Speed',()=>choose([.75,1,1.25,1.5,1.75,2].map(s=>[s,s+'×']),settings.speed,s=>{settings.speed=s;keep();v.playbackRate=s;pop();toast('Speed: '+s+'×')}),settings.speed+'×'))),
  el('h2','','Extras'),
  toggleRow('lock','Locked in','No Shorts, grey recommendations, calmer titles, no autoplay.','locked',()=>{applyLock();for(const k in cache)delete cache[k];redraw()}),
  toggleRow('skip','SponsorBlock','Skips sponsors, intros and outros.','sb'),
  toggleRow('dislike','Return YouTube Dislike','Shows dislike counts.','dislikes'),
  srow('home','Add to Home Screen',()=>intro(2)),
  srow('play','Tutorial',()=>intro()),
  srow('info','About',()=>subpage('About',el('div','note','There are no ads: the video stream is played directly, so there is nothing to block. Built on yt-dlp, SponsorBlock and Return YouTube Dislike. Not made by or connected with Google.'))),
  srow('out','Quit to a-Shell',()=>{stopVideo();closeShorts();fetch(base+'api/quit');popAll();$('nav').remove();$('root').replaceChildren(note('Bye.'))})].filter(Boolean));
 draw()}
async function signIn(){
 try{await api('login',{});toast('Sign in on Google’s page. Swipe it down to close it.');
  const poll=async()=>{try{const s=await api('login/poll',{});
    if(s.in){google=s;for(const k in cache)delete cache[k];popAll();redraw();toast('Signed in');return}
    if(!s.open)return toast('Sign-in closed');
    setTimeout(poll,1500)}catch(e){toast(e.message)}};
  setTimeout(poll,1500)}catch(e){toast(e.message)}}
function applyLock(){document.body.classList.toggle('locked',settings.locked);drawNav();autoState()}

// ---------- the panel (comments, description, chapters)
function closePanel(host){const p=(host||$('lower')).querySelector('.panel:not(.leaving)');if(!p)return;p.classList.add('leaving');setTimeout(()=>p.remove(),200)}
function panel(name,head,content,host){
 host=host||$('lower');host.querySelectorAll('.panel').forEach(p=>p.remove());
 const grab=el('div','grab',el('i')),body=el('div','scroll',...content);
 const top=el('div','',grab,el('div','head',el('h2','',name),iconButton('close','Close',()=>closePanel(host))));
 const p=el('div','panel',top,head,body);host.append(p);
 let y=null;top.style.touchAction='none';
 top.addEventListener('touchstart',e=>{y=e.touches[0].clientY},{passive:true});
 top.addEventListener('touchmove',e=>{if(y!=null)p.style.transform='translateY('+Math.max(0,e.touches[0].clientY-y)+'px)'},{passive:true});
 top.addEventListener('touchend',e=>{if(y!=null&&e.changedTouches[0].clientY-y>70)closePanel(host);else p.style.transform='';y=null},{passive:true});
 for(const t of ['touchstart','pointerdown','pointerup'])p.addEventListener(t,e=>e.stopPropagation(),{passive:true});
 return body}
function commentNode(c,reply){
 const text=el('p',c.text.length>220?'short_':'',c.text);text.onclick=()=>text.classList.remove('short_');
 const node=el('div','comment',avatar(c.avatar,c.author),el('div','c',el('div','dim',c.author+' · '+c.when),text,
  el('div','does',svg('like'),el('span','n',c.likes),svg('dislike'),el('span','n',''),svg('comment'))));
 const out=el('div','',node);
 if(c.replies&&!reply){
  const thread=el('div','thread');
  let token=c.replies,open=false;
  const load_=async()=>{const r=await api('comments',{token});thread.querySelector('.openr')?.remove();thread.append(...r.items.map(x=>commentNode(x,true)));token=r.next;
    if(token){const m=button('openr',()=>load_().catch(e=>toast(e.message)),'More replies',svg('chev'));thread.append(m)}};
  const toggle_=button('openr',async()=>{open=!open;thread.hidden=!open;toggle_.lastChild.replaceWith(svg(open?'up':'chev'));
    if(open&&!thread.childNodes.length){try{await load_()}catch(e){toast(e.message)}}},(c.count||'')+(c.count==='1'?' reply':' replies'),svg('chev'));
  thread.hidden=true;out.append(toggle_,thread)}
 return out}
function commentsPanel(around,count,host){
 const chips=el('div','strip chips');
 const body=panel('Comments',chips,[],host);
 async function show(token){body.replaceChildren(el('div','note',el('div','spin')));body.firstChild.firstChild.style.margin='0 auto';
  const n=body.n=(body.n||0)+1;
  try{const r=await api('comments',{token});if(body.n!==n)return;
   const list=el('div','',...r.items.map(c=>commentNode(c)));let next=r.next,busy=false;
   body.replaceChildren(r.items.length?list:note('No comments.'));
   body.onscroll=async()=>{if(busy||!next||body.scrollTop+body.clientHeight<body.scrollHeight-500)return;busy=true;
    try{const m=await api('comments',{token:next});list.append(...m.items.map(c=>commentNode(c)));next=m.next}catch(e){next='';toast(e.message)}busy=false}}
  catch(e){body.replaceChildren(note(e.message))}}
 if(around.sort)chips.append(...['Top','Newest'].map((label,i)=>{const b=button(i?'':'on',()=>{chips.querySelectorAll('button').forEach(x=>x.className='');b.className='on';show(around.sort[i])},label);return b}));
 else chips.remove();
 show(around.sort?around.sort[0]:around.comments)}
function linked(text){const out=[];let last=0;
 for(const m of text.matchAll(/(https?:\/\/\S+)|\b((?:\d{1,2}:)?\d{1,2}:\d\d)\b/g)){
  out.push(text.slice(last,m.index));last=m.index+m[0].length;const a=el('a','',m[0]);
  a.onclick=e=>{e.stopPropagation();if(m[2]){v.currentTime=m[2].split(':').reduce((s,x)=>s*60+ +x,0);v.play()}else navigator.clipboard.writeText(m[1]).then(()=>toast('Link copied'))};out.push(a)}
 out.push(text.slice(last));return out}
function descriptionPanel(d,around,likes){
 const desc=el('div','desc'+(d.description.length>240?' cut':''),...linked(d.description||'No description.'));desc.onclick=()=>desc.classList.remove('cut');
 const stat=(n,label)=>el('div','',el('b','',n),el('span','dim',label));
 const kv=(icon,k,val)=>el('div','kv',svg(icon),k,el('b','',val));
 const head=el('h1','',d.title);head.style.cssText='font-size:20px;padding:4px 14px 10px';
 const who=el('div','lrow',avatar(around.avatar,d.channel),el('div','txt',el('div','t',d.channel),el('div','dim',around.subscribers)));who.onclick=()=>openChannel(d.channelId,d.channel);
 panel('Description',null,[head,who,el('div','stats',stat(big(likes)||'–','Likes'),stat(big(d.views)||'–','Views'),stat(day(d.date)||'–','Uploaded')),desc,
  d.chapters.length?el('h2','','Chapters'):null,d.chapters.length?chapterStrip():null,el('h2','','Video details'),
  kv('cal','Date',day(d.date)),kv('views','Views',d.views!=null?d.views.toLocaleString('en'):'–'),kv('like','Likes',likes!=null?likes.toLocaleString('en'):'–')].filter(Boolean))}
const chapterAt=()=>{let n=-1;chapters.forEach((c,i)=>{if(v.currentTime>=c[0])n=i});return n};
function chapterStrip(){const now=chapterAt();const s=el('div','strip',...chapters.map((c,i)=>{const d=el('div','chap tap'+(i===now?' on':''),el('b','',clock(c[0])||'0:00'),el('div','clip2',c[1]));d.onclick=()=>{v.currentTime=c[0];v.play()};return d}));s.style.padding='0 12px';return s}
function chaptersPanel(){const now=chapterAt();panel('Chapters',null,chapters.map((c,i)=>{const r=srow(null,c[1],()=>{v.currentTime=c[0];v.play()},clock(c[0])||'0:00');if(i===now)r.style.background='var(--box)';return r}))}

// ---------- the player
const v=$('v'),P=$('player'),W=$('watch');
let cur=null,segments=[],cues=[],hideTimer=0,dragging=false,skipped=new Set(),upNext=null,before=[],chapters=[],seq=0;
$('pp').append(solid('pause'));$('prev').append(solid('prev'));$('next').append(solid('next'));$('bclose').append(svg('chev'));$('auto').firstChild.append(solid('play'));
$('bair').append(svg('air'));$('bcc').append(svg('cc'));$('bset').append(svg('gear'));$('bfs').append(svg('full'));$('mx').append(svg('close'));$('mpp').append(solid('pause'));
const playIcon=name=>{$('pp').replaceChildren(solid(name));$('mpp').replaceChildren(solid(name))};
function wake(stay){P.classList.add('show');clearTimeout(hideTimer);if(!stay&&!v.paused)hideTimer=setTimeout(()=>{if(!dragging)P.classList.remove('show')},2800)}
function flash(t){const f=$('flash');f.textContent=t;f.style.opacity=1;clearTimeout(f.t);f.t=setTimeout(()=>f.style.opacity=0,900)}
function seek(d){if(!isFinite(v.duration))return;v.currentTime=Math.max(0,Math.min(v.duration,v.currentTime+d));flash((d>0?'+':'')+d+' s');draw()}
function toggle(){v.paused?v.play():v.pause()}
function draw(){const d=v.duration,t=v.currentTime,live=cur&&cur.live;
 $('time').textContent=live?'LIVE':(clock(t)||'0:00')+' / '+clock(isFinite(d)?d:cur&&cur.length);
 const c=chapters[chapterAt()];$('chapter').textContent=c?c[1]+' ›':'';
 if(!isFinite(d)||!d)return;
 if(!dragging){$('played').style.width=$('knob').style.left=t/d*100+'%'}
 $('buf').style.width=(v.buffered.length?v.buffered.end(v.buffered.length-1)/d*100:0)+'%'}
function marks(){const d=v.duration||(cur&&cur.length);
 $('marks').replaceChildren(...(d&&settings.sb?segments:[]).map(s=>{const i=el('i',s.kind);i.style.left=s.from/d*100+'%';i.style.width=Math.max(.4,(s.to-s.from)/d*100)+'%';return i}));
 $('gaps').replaceChildren(...(d?chapters:[]).filter(c=>c[0]>0).map(c=>{const i=el('i');i.style.left=c[0]/d*100+'%';return i}))}
const NAMES={sponsor:'sponsor',selfpromo:'self-promotion',interaction:'subscribe reminder',intro:'intro',outro:'outro',music_offtopic:'non-music part'};
function skip(){if(!settings.sb||dragging)return;const t=v.currentTime;
 for(const s of segments){const key=s.from+'-'+s.to;if(t>=s.from&&t<s.to-.5&&!skipped.has(key)){skipped.add(key);v.currentTime=s.to;flash('Skipped: '+(NAMES[s.kind]||s.kind));setTimeout(()=>skipped.delete(key),3000)}}}
function subtitle(){const t=v.currentTime,on=cues.filter(c=>t>=c[0]&&t<c[1]).slice(-2);const text=on.map(c=>c[2]).join('\n');
 if($('cc').dataset.t===text)return;$('cc').dataset.t=text;$('cc').replaceChildren(...(text?[el('span','',text)]:[]))}
async function setCaptions(c){cues=[];subtitle();settings.cc=c?c.lang+(c.auto?'*':''):'';keep();if(!c)return;const id=cur.id;
 try{const r=await api('captions?id='+id+'&lang='+encodeURIComponent(c.lang)+'&auto='+(c.auto?1:0));if(cur&&cur.id===id){cues=r.cues;subtitle();flash('Captions: '+c.name)}}catch(e){toast(e.message)}}
function source(height,at){
 const src=height&&cur.heights.includes(height)?base+'hls?id='+cur.id+'&h='+height:cur.url;
 v.onloadedmetadata=()=>{if(at>0&&at<v.duration-5)v.currentTime=at;v.playbackRate=settings.speed;marks();v.play().catch(()=>wake(true))};
 v.src=src}
function captionsMenu(){if(!cur)return;const c=cur.captions,at=x=>x.lang+(x.auto?'*':'');
 sheet([[!settings.cc?'check':null,'Off',()=>setCaptions(null)],...c.map(x=>[settings.cc===at(x)?'check':null,x.name+(x.auto?' (auto)':''),()=>setCaptions(x)]),!c.length&&['info','This video has no captions']])}
function menu(){if(!cur)return;
 const tracks=v.audioTracks?[...v.audioTracks]:[];
 sheet([['hd','Quality',()=>choose([0,...cur.heights].map(h=>[h,qualityName(h)]),settings.height,h=>{settings.height=h;keep();source(h,v.currentTime)}),settings.height&&cur.heights.includes(settings.height)?settings.height+'p':'Auto'],
  ['speed','Playback speed',()=>choose([.25,.5,.75,1,1.25,1.5,1.75,2].map(r=>[r,r+'×']),settings.speed,r=>{settings.speed=r;keep();v.playbackRate=r}),settings.speed+'×'],
  ['cc','Captions',()=>setTimeout(captionsMenu)],
  tracks.length>1&&['audio','Audio track',()=>choose(tracks.map(t=>[t,t.label||t.language]),tracks.find(t=>t.enabled),t=>tracks.forEach(x=>x.enabled=x===t))],
  ['pip','Picture in picture',pip]])}
function pip(){if(v.webkitSupportsPresentationMode&&v.webkitSupportsPresentationMode('picture-in-picture'))v.webkitSetPresentationMode(v.webkitPresentationMode==='picture-in-picture'?'inline':'picture-in-picture');else toast('Picture in picture is not available here')}
function autoState(){$('auto').classList.toggle('on',settings.autoplay&&!settings.locked)}
// Full screen is our own layer: an iPhone's web view has none for anything but Apple's player.
function full(on){W.style.transition='none';W.style.paddingTop=on?'0':'';P.classList.toggle('fs',on);P.classList.toggle('turned',on&&innerHeight>innerWidth);$('nav').style.visibility=on?'hidden':'';wake();setTimeout(()=>W.style.transition='')}
addEventListener('resize',()=>{if(P.classList.contains('fs'))P.classList.toggle('turned',innerHeight>innerWidth)});
matchMedia('(orientation: landscape)').addEventListener('change',e=>{if(W.classList.contains('open'))full(e.matches)});
const watching=()=>W.classList.contains('open');
function expand(){W.classList.remove('mini');W.classList.add('open');W.style.transform=''}
function minimise(){if(!watching())return;if(P.classList.contains('fs'))full(false);W.classList.remove('open');W.style.transform='';if(cur||v.getAttribute('src'))W.classList.add('mini');P.classList.remove('show')}
function stopVideo(){seq++;cur=null;cues=[];segments=[];chapters=[];upNext=null;before=[];subtitle();$('chapter').textContent='';v.onloadedmetadata=null;v.pause();v.removeAttribute('src');v.load();
 P.classList.remove('wait','show');$('marks').replaceChildren();$('gaps').replaceChildren();$('played').style.width=$('buf').style.width=$('knob').style.left='0'}
function closeWatch(){if(P.classList.contains('fs'))full(false);stopVideo();W.classList.remove('open','mini');closePanel()}

v.addEventListener('timeupdate',()=>{draw();skip();subtitle();if(cur&&v.currentTime>5&&!cur.live)localStorage['pos:'+cur.id]=v.currentTime|0});
v.addEventListener('play',()=>{playIcon('pause');wake()});
v.addEventListener('pause',()=>{playIcon('play');wake(true)});
v.addEventListener('waiting',()=>P.classList.add('wait'));
for(const n of ['playing','canplay','pause','error'])v.addEventListener(n,()=>P.classList.remove('wait'));
v.addEventListener('error',()=>{if(v.getAttribute('src'))toast('The player failed on this stream (code '+(v.error&&v.error.code)+')')});
v.addEventListener('ended',()=>{wake(true);if(settings.autoplay&&!settings.locked&&upNext)play(upNext,{keep:true})});
$('pp').onclick=()=>{toggle();wake()};
$('next').onclick=()=>{if(upNext)play(upNext,{keep:true})};
$('prev').onclick=()=>{if(before.length)play(before.pop(),{keep:true,backwards:true});else{v.currentTime=0;wake()}};
$('bclose').onclick=()=>{if(P.classList.contains('fs'))full(false);else minimise()};
$('mpp').onclick=e=>{e.stopPropagation();toggle()};$('mx').onclick=e=>{e.stopPropagation();closeWatch()};
$('bauto').onclick=()=>{if(settings.locked)return flash('No autoplay while locked in');settings.autoplay=!settings.autoplay;keep();autoState();flash('Autoplay is '+(settings.autoplay?'on':'off'));wake()};
$('bair').onclick=()=>v.webkitShowPlaybackTargetPicker?v.webkitShowPlaybackTargetPicker():toast('AirPlay is not available here');
$('time').onclick=()=>wake();$('chapter').onclick=chaptersPanel;
$('bfs').onclick=()=>full(!P.classList.contains('fs'));$('bcc').onclick=captionsMenu;$('bset').onclick=menu;
// The video's own coordinates, also when the layer is turned by a quarter.
function at(e,node){const r=node.getBoundingClientRect(),t=P.classList.contains('turned');
 return t?{x:(e.clientY-r.top)/r.height,y:(r.right-e.clientX)/r.width}:{x:(e.clientX-r.left)/r.width,y:(e.clientY-r.top)/r.height}}
const bar=$('bar');let want=0;
function drag(e){want=Math.max(0,Math.min(1,at(e,bar).x));$('played').style.width=$('knob').style.left=want*100+'%';if(isFinite(v.duration))$('time').textContent=(clock(want*v.duration)||'0:00')+' / '+clock(v.duration)}
bar.onpointerdown=e=>{e.stopPropagation();if(W.classList.contains('mini'))return;dragging=true;bar.setPointerCapture(e.pointerId);wake(true);drag(e)};
bar.onpointermove=e=>{if(dragging)drag(e)};
bar.onpointerup=bar.onpointercancel=()=>{if(!dragging)return;dragging=false;if(isFinite(v.duration))v.currentTime=want*v.duration;wake()};
// Taps on the picture: once shows the buttons, twice seeks, held plays at double speed; dragged down the page goes
// with the finger and becomes the small player, a swipe up is full screen.
let tap=0,holdTimer=0,held=false,start=null,single=0,pulled=0;
P.addEventListener('pointerdown',e=>{if(e.target.closest('button,#bar'))return;start={...at(e,P),cy:e.clientY};held=false;pulled=0;P.setPointerCapture(e.pointerId);
 if(!W.classList.contains('mini'))holdTimer=setTimeout(()=>{if(!v.paused){held=true;v.playbackRate=2;flash('2×')}},450)});
P.addEventListener('pointermove',e=>{if(!start||held||P.classList.contains('fs')||W.classList.contains('mini'))return;
 const d=e.clientY-start.cy;if(d>12){clearTimeout(holdTimer);pulled=d;W.style.transition='none';W.style.transform='translateY('+d+'px)'}});
P.addEventListener('pointerup',e=>{if(!start)return;clearTimeout(holdTimer);const end=at(e,P),dy=end.y-start.y,moved=e.clientY-start.cy;start=null;W.style.transition='';
 if(held){v.playbackRate=settings.speed;return}
 if(W.classList.contains('mini')){if(Math.abs(moved)<10||moved<-30)expand();else if(moved>50)closeWatch();return}
 if(pulled){if(pulled>110)minimise();else W.style.transform='';return}
 if(Math.abs(dy)>.2){if(dy<0)full(true);else if(P.classList.contains('fs'))full(false);return}
 const now=Date.now();
 if(now-tap<300&&(end.x<.35||end.x>.65)){clearTimeout(single);seek(end.x<.5?-settings.skip:settings.skip);tap=now;return}
 tap=now;single=setTimeout(()=>P.classList.contains('show')&&!v.paused?P.classList.remove('show'):wake(),220)});
P.addEventListener('pointercancel',()=>{clearTimeout(holdTimer);start=null;W.style.transition='';W.style.transform='';if(held)v.playbackRate=settings.speed});

// options: keep = leaving for another video from the player (history of "previous" stays), comments = open them
async function play(id,options={}){
 closeShorts();
 if(cur&&cur.id===id){expand();if(options.comments)$('under').querySelector('.talk')?.click();return}
 const past=options.keep||watching()||W.classList.contains('mini')?before:[];
 if(cur&&!options.backwards)past.push(cur.id);
 stopVideo();before=past;const n=seq;
 popAll();closePanel();expand();P.classList.add('wait');v.poster=thumb(id,'hqdefault');v.muted=false;autoState();$('next').disabled=true;playIcon('pause');
 const under=$('under');under.replaceChildren(...skeleton('row'));under.scrollTop=0;
 try{
  const aroundP=api('related?id='+id).catch(()=>({items:[]}));
  const d=await api('video?id='+id);if(n!==seq)return;cur=d;skipped=new Set();chapters=d.chapters||[];
  source(settings.height,+localStorage['pos:'+id]||0);
  const c=d.captions.find(c=>settings.cc===c.lang+(c.auto?'*':''));if(c)setCaptions(c);
  const extras=api('extras?id='+id).catch(()=>({segments:[]}));
  let around={items:[],avatar:'',subscribers:'',comments:''},likes=null,mine='none';
  const when=d.time?ago(d.time):day(d.date);
  const likeCount=el('span'),meta=el('div','meta',d.handle?el('span','',d.handle):null,d.views!=null?el('span','',big(d.views)+' views'):null,likeCount,el('span','',when),el('b','','...more'));
  meta.onclick=()=>descriptionPanel(d,around,likes);
  const who=el('span');who.append(avatar('',d.channel));who.onclick=()=>openChannel(d.channelId,d.channel);
  const act=(icon,label,fn)=>{const b=button('act',fn,svg(icon,'can'));b.setAttribute('aria-label',label);return b};
  const like=act('like','Like',()=>rate('like')),dislike=act('dislike','Dislike',()=>rate('dislike'));
  const rate=async r=>{if(!google.in)return toast('Sign in on the You tab to rate');const to=mine===r?'none':r;try{await api('rate',{id,rating:to});mine=to;like.classList.toggle('on',to==='like');dislike.classList.toggle('on',to==='dislike')}catch(e){toast(e.message)}};
  const entry={id,title:d.title,channel:d.channel,channelId:d.channelId,length:d.length,meta:d.views!=null?[big(d.views)+' views']:[]};
  const acts=el('div','acts',who,d.channelId?subscribeButton(d.channelId,d.channel,()=>around.avatar):null,el('span','gap'),like,dislike,
   act('share','Share',()=>share(id,d.title)),act('down','Download',()=>downloadMenu(entry)),act('dots','More',()=>videoMenu(entry)));
  const talk=el('div','talk tap'),list=el('div','',...skeleton('row'));talk.hidden=true;
  under.replaceChildren(el('div','info',el('h1','',d.title),meta,acts),talk,list);
  save('history',[entry,...load('history',[]).filter(x=>x.id!==id)].slice(0,200));delete cache.Home;
  if('mediaSession'in navigator)navigator.mediaSession.metadata=new MediaMetadata({title:d.title,artist:d.channel,artwork:[{src:thumb(id,'hqdefault')}]});
  extras.then(x=>{if(n!==seq)return;segments=x.segments||[];marks();
   if(x.likes!=null){likes=x.likes;likeCount.textContent=big(x.likes)+' likes';if(settings.dislikes)dislike.append(big(x.dislikes))}});
  around=await aroundP;if(n!==seq)return;
  if(around.avatar)who.replaceChildren(avatar(around.avatar,d.channel));
  const next=allowed(around.items);
  upNext=(next.find(x=>!before.includes(x.id))||{}).id||null;$('next').disabled=!upNext;
  list.replaceChildren(...next.map(x=>wide(x,true)));
  if(around.comments){
   if(options.comments)commentsPanel(around,d.comments);
   const first=await api('comments',{token:around.comments}).catch(()=>null);if(n!==seq||!first||!first.items.length)return;
   talk.append(el('div','',el('b','','Comments '),el('span','dim',d.comments?big(d.comments):'')),el('div','first',avatar(first.items[0].avatar,first.items[0].author),el('span','clip2',first.items[0].text)));
   talk.hidden=false;talk.onclick=()=>commentsPanel(around,d.comments)}
 }catch(e){if(n===seq){P.classList.remove('wait');under.replaceChildren(note(e.message,()=>{cur=null;play(id,{keep:true})},'Try again'),note('',closeWatch,'Close'))}}}

// ---------- shorts: one on the screen, swiped up for the next
const sv=$('sv'),shortsState={list:[],i:0,n:0,info:{}};
const shortsOpen=()=>$('shorts').classList.contains('open');
const shortInfo=id=>shortsState.info[id]=shortsState.info[id]||api('video?id='+id).catch(e=>{delete shortsState.info[id];throw e});
async function moreShorts(){
 const h=load('history',[]),seeds=[...new Set([...h.map(x=>x.channel),'trending','oddly satisfying','science','comedy'])].filter(Boolean);
 shortsState.seed=(shortsState.seed||0)+1;
 const r=await api('shorts?q='+encodeURIComponent(seeds[(shortsState.seed-1)%seeds.length]));
 const have=new Set(shortsState.list.map(x=>x.id));shortsState.list.push(...r.items.filter(x=>!have.has(x.id)))}
async function openShorts(items,i){
 if(settings.locked)return toast('No Shorts while locked in');
 if(watching()||W.classList.contains('mini'))closeWatch();
 popAll();$('shorts').classList.add('open');
 if(items){shortsState.list=items.slice();shortsState.i=i}
 else if(!shortsState.list.length){shortsState.i=0;try{await moreShorts()}catch(e){return toast(e.message)}}
 showShort()}
function closeShorts(){if(!shortsOpen())return;shortsState.n++;$('shorts').classList.remove('open');sv.pause();sv.removeAttribute('src');sv.load();closePanel($('shorts'))}
async function showShort(){
 const x=shortsState.list[shortsState.i];if(!x)return;const n=++shortsState.n;
 sv.pause();sv.removeAttribute('src');sv.load();$('sposter').src=thumb(x.id,'oar2');$('sspin').hidden=false;$('sbar').firstChild.style.width='0';closePanel($('shorts'));
 const count=(icon,label,fn,text)=>{const b=button('',fn,svg(icon,'can'),el('span','',text));b.setAttribute('aria-label',label);return b};
 let d=null,around=null;
 const like=count('like','Like',async()=>{if(!google.in)return toast('Sign in on the You tab to rate');const on=like.classList.toggle('on');api('rate',{id:x.id,rating:on?'like':'none'}).catch(e=>toast(e.message))},'Like');
 const dislike=count('dislike','Dislike',async()=>{if(!google.in)return toast('Sign in on the You tab to rate');const on=dislike.classList.toggle('on');api('rate',{id:x.id,rating:on?'dislike':'none'}).catch(e=>toast(e.message))},'Dislike');
 const talk=count('comment','Comments',async()=>{around=around||await api('related?id='+x.id).catch(()=>null);if(around&&around.comments)commentsPanel(around,d&&d.comments,$('shorts'));else toast('No comments')},'');
 $('side').replaceChildren(like,dislike,talk,count('share','Share',()=>share(x.id,x.title),'Share'),count('down','Download',()=>downloadMenu(x),'Save'));
 $('about').replaceChildren(el('div','clip2',x.title||''));
 try{
  d=await shortInfo(x.id);if(n!==shortsState.n)return;
  x.title=d.title;x.channel=d.channel;x.channelId=d.channelId;
  const who=el('span','',d.handle||d.channel);who.onclick=()=>openFromShorts(d);
  $('about').replaceChildren(el('div','ch',who,d.channelId?subscribeButton(d.channelId,d.channel,()=>''):null),el('div','clip2',d.title));
  sv.muted=false;sv.src=d.url;sv.play().catch(()=>{});
  api('extras?id='+x.id).then(e=>{if(n!==shortsState.n||e.likes==null)return;like.lastChild.textContent=big(e.likes);if(settings.dislikes)dislike.lastChild.textContent=big(e.dislikes)},()=>{});
  if(d.comments!=null)talk.lastChild.textContent=big(d.comments);
  const next=shortsState.list[shortsState.i+1];if(next)shortInfo(next.id).catch(()=>{});
  if(shortsState.i>shortsState.list.length-3)moreShorts().catch(()=>{});
 }catch(e){if(n===shortsState.n){$('sspin').hidden=true;toast(e.message)}}}
function openFromShorts(d){closeShorts();current='home';drawNav();home();openChannel(d.channelId,d.channel)}
sv.addEventListener('playing',()=>{$('sspin').hidden=true});
sv.addEventListener('timeupdate',()=>{if(sv.duration)$('sbar').firstChild.style.width=sv.currentTime/sv.duration*100+'%'});
sv.addEventListener('loadeddata',()=>{$('sposter').removeAttribute('src')});
let sy=null;
$('stage').addEventListener('pointerdown',e=>{if(e.target.closest('button,.ch,.panel'))return;sy=e.clientY;$('stage').setPointerCapture(e.pointerId)});
$('stage').addEventListener('pointermove',e=>{if(sy!=null)$('stage').style.transform='translateY('+(e.clientY-sy)+'px)'});
$('stage').addEventListener('pointercancel',()=>{sy=null;$('stage').style.transform=''});
$('stage').addEventListener('pointerup',e=>{if(sy==null)return;const d=e.clientY-sy;sy=null;const s=$('stage');
 const to=d<-70&&shortsState.i<shortsState.list.length-1?1:d>70&&shortsState.i>0?-1:0;
 if(to){shortsState.i+=to;s.style.transition='none';s.style.transform='translateY('+(to*100)+'%)';showShort();requestAnimationFrame(()=>requestAnimationFrame(()=>{s.style.transition='transform .22s ease-out';s.style.transform='';setTimeout(()=>s.style.transition='',240)}))}
 else{s.style.transform='';if(Math.abs(d)<8)sv.paused?sv.play():sv.pause()}});

applyLock();
api('account').then(g=>google=g,()=>{}).finally(()=>{go('home');if(!load('intro',0))intro()});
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
