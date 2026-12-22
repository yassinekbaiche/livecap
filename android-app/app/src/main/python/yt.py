import json
import re
import time
import urllib.request

import yt_dlp


class PauseAbort(Exception):
    pass


class StopAbort(Exception):
    pass


def _base_opts(js_runtime_path=""):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 10,
        # Contournement SABR/PO-token (comme NewPipeExtractor) : les clients
        # visionos et ios_producer ne requierent ni JS player ni PO token et
        # donnent encore des URLs directes. tv_samsung/web en complement
        # pour les formats que les deux premiers ne fournissent pas.
        # (android_vr est volontairement absent : 403 sur tous les formats
        # depuis aout 2026, retire des clients par defaut de yt-dlp.)
        "extractor_args": {
            "youtube": {
                "player_client": ["visionos", "ios_producer", "tv_samsung", "web"],
            }
        },
    }
    # Runtime JS externe (QuickJS embarque, comme Seal) pour les challenges
    # EJS des clients qui l'exigent. Sans lui, extraction degradee et 403.
    if js_runtime_path:
        opts["js_runtimes"] = {"quickjs": {"path": js_runtime_path}}
    return opts


def check_live(url, js_runtime_path=""):
    try:
        with yt_dlp.YoutubeDL(_base_opts(js_runtime_path)) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        try:
            release_ts = int(info.get("release_timestamp") or 0)
        except (TypeError, ValueError):
            release_ts = 0
        channel = info.get("channel") or info.get("uploader") or ""
        if not channel:
            # extraction hors-ligne : le nom peut etre dans la 1re entree
            for entry in info.get("entries") or []:
                if entry and (entry.get("channel") or entry.get("uploader")):
                    channel = entry.get("channel") or entry.get("uploader")
                    break
        return json.dumps({
            "is_live": bool(info.get("is_live")),
            "id": info.get("id") or "",
            "channel": channel,
            "release_ts": release_ts,
            "title": info.get("title") or "",
        })
    except Exception as e:
        # Hors ligne : yt-dlp refuse l'URL /live, on recupere le nom dans le
        # titre de la page de la chaine (utile pour l'affichage dans l'app).
        channel = ""
        base = url.rstrip("/")
        if base.endswith("/live"):
            try:
                req = urllib.request.Request(
                    base[: -len("/live")],
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
                m = re.search(r"<title>([^<]+) - YouTube</title>", html)
                if m:
                    channel = m.group(1).strip()
            except Exception:
                pass
        return json.dumps({"is_live": False, "channel": channel, "error": str(e)})


def download(url, outtmpl, height, mode, reporter=None, control=None, js_runtime_path=""):
    state = {"last": 0.0}

    def hook(d):
        if d.get("status") != "downloading":
            return
        if control is not None:
            if control.isStopRequested():
                raise StopAbort()
            if control.isPauseRequested():
                raise PauseAbort()
        now = time.time()
        if now - state["last"] < 1:
            return
        state["last"] = now
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        done = d.get("downloaded_bytes") or 0
        speed = d.get("speed") or 0
        pct = (done / total * 100.0) if total else 0.0
        if reporter is not None:
            try:
                reporter.onProgress(float(pct), int(done), int(total), float(speed))
            except Exception:
                pass

    opts = _base_opts(js_runtime_path)
    opts["progress_hooks"] = [hook]
    opts["outtmpl"] = outtmpl
    opts["live_from_start"] = True
    if mode == "video":
        opts["format"] = f"best[height<={height}]/best"
    else:
        opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
            filename = ydl.prepare_filename(info) if info else outtmpl
        return json.dumps({
            "status": "done",
            "filename": filename,
            "duration": info.get("duration"),
            "title": info.get("title") or "",
        })
    except PauseAbort:
        return json.dumps({"status": "paused"})
    except StopAbort:
        return json.dumps({"status": "stopped"})
    except Exception as e:
        return json.dumps({"status": "error", "error": str(e)})
