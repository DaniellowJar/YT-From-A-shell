# YT From A-shell

A YouTube client that runs inside [a-Shell](https://apps.apple.com/app/id1473805438) on the iPhone. No
sideloading, no computer, no server: one Python file.

## Install

1. Install [a-Shell](https://apps.apple.com/app/id1473805438) and open it.
2. Paste this and press return:

```
curl -fsSL https://raw.githubusercontent.com/DaniellowJar/yt-app/main/yt.py -o yt.py
```

3. Then this:

```
python3 yt.py
```

Run them one at a time (a-Shell does not take `&&`). The first start installs a current `yt-dlp`.

## Home Screen icon

The tutorial on first start does this with you, and it is in Settings under "Add to Home Screen": in Shortcuts, make
a shortcut with the action "Open URLs" and the address `ashell:python3%20~/Documents/yt.py`, name it YT and choose
"Add to Home Screen".

To update, run the two commands above again.

## What it does

- Plays YouTube's HLS streams in its own player: seek gestures, speed, quality, dubbed audio tracks, captions
- No ads, SponsorBlock, Return YouTube Dislike
- Phone-app layout: watch page with chapters and comments, miniplayer, channel pages, library, search suggestions
- Shorts, and a "Locked in" mode: no Shorts, grey recommendation thumbnails, calmer titles
- Downloads video or audio to the Files app
- Optional Google sign-in: recommendations, subscriptions, history, playlists, likes

## Privacy and risk

Everything stays in `~/Documents/.yt` on the phone. Signing in keeps youtube.com's cookies there and sends them
to youtube.com only; playback and downloads stay anonymous. Return YouTube Dislike is sent the video ID,
SponsorBlock four characters of its hash; both can be turned off.

Sign-in uses Google's web page with Safari's user agent, and unofficial clients are against YouTube's terms.
Use a second account.

## Develop

Edit `src/yt.py` and `src/page.html`, then `python3 build.py` writes `yt.py`.

## Status

Tested on a Mac (server, interface in WebKit, downloads). On the iPhone the window and playback are known to
work; sign-in, touch gestures, picture in picture, downloads and the Home Screen icon are not confirmed there yet.

Not made by or connected with Google or YouTube.

## License

MIT, see [LICENSE](LICENSE). Third parties: [THIRD_PARTY.md](THIRD_PARTY.md).
