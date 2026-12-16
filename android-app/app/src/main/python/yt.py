import json
import time

import yt_dlp


class PauseAbort(Exception):
    pass


class StopAbort(Exception):
    pass


def _base_opts():
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 10,
    }


def check_live(url):
    try:
        with yt_dlp.YoutubeDL(_base_opts()) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        try:
            release_ts = int(info.get("release_timestamp") or 0)
        except (TypeError, ValueError):
            release_ts = 0
        return json.dumps({
            "is_live": bool(info.get("is_live")),
            "id": info.get("id") or "",
            "channel": info.get("channel") or info.get("uploader") or "",
            "release_ts": release_ts,
            "title": info.get("title") or "",
        })
    except Exception as e:
        return json.dumps({"is_live": False, "error": str(e)})


def download(url, outtmpl, height, mode, reporter=None, control=None):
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

    opts = _base_opts()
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
