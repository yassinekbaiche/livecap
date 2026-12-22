import json
import os
import re
import threading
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
        # Bornes volontairement courtes : l'arret (STOP/pause) n'est vu qu'entre
        # deux fragments, des retries trop longs retardaient l'arret de
        # plusieurs minutes sur une connexion qui stalle.
        "socket_timeout": 15,
        "retries": 2,
        "fragment_retries": 5,
        "retry_sleep_functions": {
            "http": lambda n: min(2 ** n, 8),
            "fragment": lambda n: min(2 ** n, 8),
        },
        # Contournement SABR/PO-token (comme NewPipeExtractor) : les clients
        # visionos et ios_producer ne requierent ni JS player ni PO token et
        # donnent encore des URLs directes. tv_samsung en complement.
        # (web est volontairement absent : uniquement des formats SABR,
        # qui tombent en 403 sans PO token. android_vr aussi : 403 sur
        # tous les formats depuis aout 2026, retire des clients yt-dlp.)
        "extractor_args": {
            "youtube": {
                "player_client": ["visionos", "ios_producer", "tv_samsung"],
                # En live, les pistes adaptatives HTTPS sont marquees
                # "incomplete" par yt-dlp et filtrees sans cet argument.
                "formats": ["incomplete"],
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


def _audio_selector(bitrate=0):
    try:
        b = int(bitrate or 0)
    except (TypeError, ValueError):
        b = 0
    if b > 0:
        # Plafond sur la piste source (pas de transcodage : l'Android n'a pas
        # de ffmpeg), avec 15 % de marge pour ne pas retomber sur une piste
        # tres inferieure (ex. 49 kbps pour un choix de 128). Les formats
        # HTTPS directs sont preferes aux formats SABR (403 sans PO token).
        cap = int(b * 1.15)
        return (
            f"bestaudio[ext=m4a][abr<={cap}][protocol=https]"
            f"/bestaudio[abr<={cap}][protocol=https]"
            "/bestaudio[ext=m4a]/bestaudio/best"
        )
    return "bestaudio[ext=m4a][protocol=https]/bestaudio[ext=m4a]/bestaudio/best"


def _pick_video_format(info, height):
    """Meilleure piste video MP4 <= height (avc1 de preference, pour MediaMuxer)."""
    try:
        limit = int(height)
    except (TypeError, ValueError):
        limit = 1080
    fmts = info.get("formats") or []
    cand = [
        f for f in fmts
        if f.get("vcodec") not in (None, "none")
        and f.get("ext") == "mp4"
        and f.get("height")
        and f["height"] <= limit
    ]
    if not cand:
        return None
    avc = [f for f in cand if (f.get("vcodec") or "").startswith("avc1")]
    pool = avc or cand
    # HTTPS (DASH) avant HLS (m3u8) : fichier plus simple pour MediaMuxer.
    return max(
        pool,
        key=lambda f: (
            (f.get("height") or 0),
            1 if f.get("protocol") in ("https", "http") else 0,
            f.get("tbr") or 0,
        ),
    )


def _pick_audio_format(info, bitrate=0):
    """Meilleure piste audio seule (m4a de preference), plafonnee si demande."""
    try:
        b = int(bitrate or 0)
    except (TypeError, ValueError):
        b = 0
    fmts = info.get("formats") or []
    cand = [
        f for f in fmts
        if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")
    ]
    if not cand:
        return None
    m4a = [f for f in cand if f.get("ext") == "m4a"]
    pool = m4a or cand
    if b > 0:
        # Bitrate cible : piste au bitrate le plus proche (le plafond sec
        # ferait par exemple retomber de 129 kbps a 49 kbps pour 128).
        pool = [f for f in pool if f.get("abr")]
        if pool:
            return min(pool, key=lambda f: (abs(f["abr"] - b), -(f.get("abr") or 0)))
    return max(pool, key=lambda f: f.get("abr") or 0)


def _existing(path):
    """Fichier reellement present (yt-dlp garde .part tant que non termine)."""
    for candidate in (path, path + ".part"):
        if os.path.exists(candidate):
            return candidate
    return path


def _find_track(base, part):
    """Fichier d'une piste (video/audio), extension reelle et .part inclus."""
    cands = [
        p for p in __import__("glob").glob(f"{base}_{part}.*")
        if not p.endswith(".ytdl") and "-Frag" not in p
    ]
    cands.sort(key=lambda p: os.path.getsize(p) if os.path.exists(p) else 0, reverse=True)
    return cands[0] if cands else ""


def download(url, outtmpl, height, mode, reporter=None, control=None,
             js_runtime_path="", bitrate=0):
    # Etat partage entre les deux pistes telechargees en parallele.
    lock = threading.Lock()
    state = {
        "last": 0.0,
        "video_done": 0, "audio_done": 0,
        "video_total": 0, "audio_total": 0,
    }

    def make_hook(part):
        def hook(d):
            if d.get("status") != "downloading":
                return
            if control is not None:
                if control.isStopRequested():
                    raise StopAbort()
                if control.isPauseRequested():
                    raise PauseAbort()
            now = time.time()
            with lock:
                if now - state["last"] < 1:
                    return
                state["last"] = now
                done = d.get("downloaded_bytes") or 0
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                speed = d.get("speed") or 0
                state[part + "_done"] = done
                if total:
                    state[part + "_total"] = total
                sum_done = state["video_done"] + state["audio_done"]
                sum_total = state["video_total"] + state["audio_total"]
                pct = (sum_done / sum_total * 100.0) if sum_total > 0 else 0.0
                if reporter is not None:
                    try:
                        reporter.onProgress(
                            float(min(pct, 100.0)), int(sum_done), int(sum_total), float(speed)
                        )
                    except Exception:
                        pass
        return hook

    try:
        if mode == "video":
            # Depuis SABR, les formats video+audio muxes ont disparu :
            # on telecharge les pistes separees EN PARALLELE (indispensable
            # pour un live, qui ne se termine jamais tout seul), la fusion
            # en MP4 est faite cote Android par MediaMuxer (aucun ffmpeg).
            with yt_dlp.YoutubeDL(_base_opts(js_runtime_path)) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            vfmt = _pick_video_format(info, height)
            if vfmt is None:
                return json.dumps({
                    "status": "error",
                    "error": f"Aucun format video MP4 <= {height}p disponible pour cette video/live",
                })
            afmt = _pick_audio_format(info, bitrate)
            if afmt is None:
                return json.dumps({
                    "status": "error",
                    "error": "Aucun format audio disponible pour cette video/live",
                })
            base = outtmpl.rsplit(".%(ext)s", 1)[0] if ".%(ext)s" in outtmpl else outtmpl

            files = {}
            aborts = {}

            def run_track(part, fmt_id):
                o = _base_opts(js_runtime_path)
                o["format"] = str(fmt_id)
                tmpl = base + f"_{part}.%(ext)s"
                o["outtmpl"] = tmpl
                o["live_from_start"] = True
                o["progress_hooks"] = [make_hook(part)]
                try:
                    with yt_dlp.YoutubeDL(o) as ydl2:
                        inf = ydl2.extract_info(url, download=True) or {}
                        fname = ydl2.prepare_filename(inf) if inf else tmpl
                    files[part] = _existing(fname)
                except PauseAbort:
                    aborts[part] = "paused"
                    files[part] = _find_track(base, part)
                except StopAbort:
                    aborts[part] = "stopped"
                    files[part] = _find_track(base, part)
                except Exception as e:
                    aborts[part] = "error"
                    aborts[part + "_error"] = str(e)[:160]

            threads = [
                threading.Thread(target=run_track, args=("video", vfmt["format_id"])),
                threading.Thread(target=run_track, args=("audio", afmt["format_id"])),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            if "error" in aborts.values():
                err = aborts.get("video_error") or aborts.get("audio_error") or "erreur inconnue"
                return json.dumps({"status": "error", "error": err})
            if "paused" in aborts.values():
                return json.dumps({"status": "paused"})
            status = "stopped_remux" if "stopped" in aborts.values() else "done_remux"
            return json.dumps({
                "status": status,
                "video_filename": files.get("video", ""),
                "audio_filename": files.get("audio", ""),
                "duration": info.get("duration"),
                "title": info.get("title") or "",
            })

        opts = _base_opts(js_runtime_path)
        opts["progress_hooks"] = [make_hook("audio")]
        opts["outtmpl"] = outtmpl
        opts["live_from_start"] = True
        opts["format"] = _audio_selector(bitrate)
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
        # Arret manuel : on renvoie le fichier partiel pour que l'app le
        # finalise et le livre dans Telechargements (un live s'arrete ainsi).
        base = outtmpl.rsplit(".%(ext)s", 1)[0] if ".%(ext)s" in outtmpl else outtmpl
        found = [
            p for p in __import__("glob").glob(base + ".*")
            if not p.endswith(".ytdl") and "-Frag" not in p
        ]
        # Le fichier principal est le plus gros (les fragments temporaires
        # -Frag sont exclus ci-dessus).
        found.sort(key=lambda p: os.path.getsize(p) if os.path.exists(p) else 0, reverse=True)
        return json.dumps({"status": "stopped", "filename": found[0] if found else ""})
    except Exception as e:
        return json.dumps({"status": "error", "error": str(e)})
