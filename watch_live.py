#!/usr/bin/env python3
"""Surveille des chaines YouTube et telecharge leurs lives (MP3 ou MP4)
des leur lancement, dans le dossier choisi dans l'app.

Reglages partages avec l'app : live_settings.json (ecrit par l'interface).
A lancer DANS le conteneur Distrobox 'tools' (yt-dlp + ffmpeg dedans) :
    distrobox enter tools -- python3 watch_live.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

CHECK_INTERVAL = 600  # secondes entre deux verifications (reglable dans l'app)

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "downloaded_live_ids.txt"
SETTINGS_FILE = BASE / "live_settings.json"
HISTORY_FILE = BASE / "history.jsonl"
HEIGHTS = [144, 240, 360, 480, 720, 1080]
BITRATES = ["128K", "192K", "320K", "0"]
# Aucune chaine configuree par defaut : voir live_settings.json genere par l'app.
# Dans le conteneur Distrobox 'tools', preferer le binaire du conteneur
# plutot que celui de l'hote, malgre le PATH partage par Distrobox.
YTDLP = "/usr/bin/yt-dlp" if Path("/usr/bin/yt-dlp").exists() else "yt-dlp"


def ytdlp_cmd():
    """yt-dlp via le Python du conteneur directement (evite les surprises
    du shebang `env python3` selon le PATH herite)."""
    if Path(YTDLP).exists() and Path("/usr/bin/python3").exists():
        return ["/usr/bin/python3", YTDLP, "--ignore-config"]
    return [YTDLP, "--ignore-config"]


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def notify(title: str, message: str) -> None:
    if shutil.which("notify-send"):
        try:
            # LD_LIBRARY_PATH peut pointer vers de mauvaises libs (ex. libs
            # embarquees par l'app agent) et casser notify-send : on l'enleve.
            env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
            subprocess.run(["notify-send", "-a", "Enregistreur de Lives", title, message],
                           timeout=5, capture_output=True, env=env)
        except Exception:
            pass


def load_settings() -> dict:
    settings = {
        "format": "mp3",
        "height": 1080,
        "bitrate": "192K",
        "download_dir": str(Path.home() / "Téléchargements"),
        "cleanup": True,
        "check_interval": 600,
        "channels": [],
    }
    try:
        data = json.loads(SETTINGS_FILE.read_text())
    except Exception:
        return settings
    if not isinstance(data, dict):
        return settings
    if data.get("format") in ("mp3", "mp4"):
        settings["format"] = data["format"]
    try:
        if int(data.get("height", 1080)) in HEIGHTS:
            settings["height"] = int(data["height"])
    except (TypeError, ValueError):
        pass
    if data.get("bitrate") in BITRATES:
        settings["bitrate"] = data["bitrate"]
    if isinstance(data.get("download_dir"), str) and data["download_dir"].strip():
        settings["download_dir"] = data["download_dir"]
    if isinstance(data.get("cleanup"), bool):
        settings["cleanup"] = data["cleanup"]
    try:
        if int(data.get("check_interval", 600)) in (30, 60, 300, 600):
            settings["check_interval"] = int(data["check_interval"])
    except (TypeError, ValueError):
        pass
    channels = []
    if isinstance(data.get("channels"), list):
        for entry in data["channels"]:
            if isinstance(entry, dict) and str(entry.get("id", "")).strip():
                channels.append({"id": str(entry["id"]).strip(),
                                 "label": str(entry.get("label") or entry["id"]).strip()})
            elif isinstance(entry, str) and entry.strip():
                channels.append({"id": entry.strip(), "label": entry.strip()})
    if channels:
        settings["channels"] = channels
    return settings


def channel_url(entry: dict) -> str:
    raw = str(entry.get("id") or entry.get("url") or "").strip()
    if raw.startswith("http"):
        return raw if raw.rstrip("/").endswith("/live") else raw.rstrip("/") + "/live"
    if raw.startswith("@"):
        return f"https://www.youtube.com/{raw}/live"
    if raw.startswith("UC"):
        return f"https://www.youtube.com/channel/{raw}/live"
    return f"https://www.youtube.com/@{raw}/live"


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    slug = re.sub(r"[^\w]+", "-", text.lower(), flags=re.UNICODE).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:48].strip("-")
    return slug or "chaine"


def load_done() -> set:
    if STATE_FILE.exists():
        return {line.strip() for line in STATE_FILE.read_text().splitlines() if line.strip()}
    return set()


def mark_done(video_id: str, done: set) -> None:
    done.add(video_id)
    with STATE_FILE.open("a") as f:
        f.write(video_id + "\n")


def check_live(url: str):
    """Retourne les metadonnees du live en cours, ou None si hors ligne."""
    try:
        r = subprocess.run(
            [*ytdlp_cmd(), "--skip-download", "--no-playlist",
             "--print", "id=%(id)s",
             "--print", "status=%(live_status)s",
             "--print", "channel=%(channel)s",
             "--print", "release=%(release_timestamp)s",
             "--print", "title=%(title)s",
             "--", url],
            capture_output=True, text=True, timeout=90,
        )
    except Exception as e:
        log(f"verification impossible ({e}), nouvel essai dans {CHECK_INTERVAL}s")
        return None
    meta = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            meta[key.strip()] = value.strip()
    if meta.get("status") == "is_live" and meta.get("id"):
        try:
            meta["release_ts"] = int(meta.get("release") or 0)
        except ValueError:
            meta["release_ts"] = 0
        return meta
    return None


def final_file(video_id: str, ext: str, download_dir: Path):
    for pattern in (f"live_{video_id}.{ext}", f"*_live_{video_id}.{ext}"):
        for p in download_dir.glob(pattern):
            if p.is_file():
                return p
    return None


def existing_stem(video_id: str, ext: str, download_dir: Path):
    """Nom de base d'un fichier deja commence (pour reprendre, pas recommencer)."""
    source_exts = [ext] + ([] if ext == "mp4" else ["m4a"])
    for e in source_exts:
        f = final_file(video_id, e, download_dir)
        if f is not None:
            return f.name[: -(len(e) + 1)]
    if ext == "mp4":
        for p in download_dir.glob(f"*live_{video_id}.f*.mp4"):
            m = re.match(r"(.+)\.f\d+\.mp4$", p.name)
            if m:
                return m.group(1)
    return None


def probe_duration(path: Path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True, timeout=15)
        return float(r.stdout.strip())
    except Exception:
        return None


def media_valid(path: Path) -> bool:
    """Verifie qu'un fichier final est lisible (pas un partiel tronque)."""
    try:
        if not path.exists() or path.stat().st_size <= 0:
            return False
    except OSError:
        return False
    if not shutil.which("ffprobe"):
        return True
    dur = probe_duration(path)
    return dur is not None and dur > 0.5


def rename_partial(path: Path, stem: str, suffix: str) -> Path:
    backup = path.with_name(f"{stem}_{suffix}{path.suffix}")
    counter = 2
    while backup.exists():
        backup = path.with_name(f"{stem}_{suffix}{counter}{path.suffix}")
        counter += 1
    path.rename(backup)
    return backup


def append_history(record: dict) -> None:
    try:
        with HISTORY_FILE.open("a") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def cleanup_temps(video_id: str, final_path: Path, download_dir: Path) -> None:
    for p in download_dir.glob(f"*{video_id}*"):
        if p.is_file() and p.resolve() != final_path.resolve():
            try:
                p.unlink()
            except OSError:
                pass


def download(meta: dict, channel_entry: dict) -> bool:
    settings = load_settings()
    fmt = settings["format"]
    height = settings["height"]
    download_dir = Path(settings["download_dir"]).expanduser()
    download_dir.mkdir(parents=True, exist_ok=True)
    video_id = meta["id"]
    ext = "mp4" if fmt == "mp4" else "mp3"
    channel_name = meta.get("channel") or channel_entry.get("label") or "live"
    release_ts = meta.get("release_ts") or 0
    start_dt = datetime.fromtimestamp(release_ts) if release_ts else datetime.now()
    dated_stem = f"{start_dt:%Y-%m-%d_%H-%M}_{slugify(channel_name)}_live_{video_id}"
    stem = existing_stem(video_id, ext, download_dir) or dated_stem
    template = f"{stem}.%(ext)s"
    url = f"https://www.youtube.com/watch?v={video_id}"

    if fmt == "mp4":
        label = f"MP4 (max {height}p)"
        fmt_string = (f"bv*[height<={height}]+ba/bv*[height<={height}]"
                      f"/b[height<={height}]/best[height<={height}]")
        args = [*ytdlp_cmd(), "--live-from-start",
                "-f", fmt_string, "--merge-output-format", "mp4",
                "--no-part", "--restrict-filenames", "-o", template, "--", url]
    else:
        label = "MP3"
        args = [*ytdlp_cmd(), "--live-from-start", "-x",
                "--audio-format", "mp3", "--audio-quality", settings["bitrate"],
                "-f", "234/bestaudio/best",
                "--no-part", "--restrict-filenames", "-o", template, "--", url]

    log(f"LIVE DETECTE : {video_id} -> telechargement {label} lance")
    log(f"SUIVI id={video_id} debut={release_ts} chaine={channel_name}")
    notify("Live démarré", f"{channel_name} : téléchargement {label} lancé")
    r = subprocess.run(args, cwd=download_dir)

    final = final_file(video_id, ext, download_dir)
    if final is not None and final.exists() and not media_valid(final):
        # Fichier final tronque/corrompu (crash, coupure) : on le met de cote
        # pour ne pas le livrer ni le considerer comme deja telecharge.
        backup = rename_partial(final, stem, "incomplet")
        log(f"fichier incomplet mis de cote sous {backup.name} ; "
            "le live sera retente au prochain cycle")
        notify("Téléchargement interrompu",
               f"{channel_name} : fichier incomplet conservé, nouvel essai automatique")
        return False
    if final is not None and final.exists() and r.returncode != 0:
        # yt-dlp a pu convertir un partiel malgre l'erreur (ex. 503 sur des
        # fragments) : si le live tourne encore, ce n'est pas un succes.
        if check_live(url) is not None:
            backup = rename_partial(final, stem, "partiel")
            log(f"fichier incomplet conserve sous {backup.name} ; "
                "le live sera retente au prochain cycle")
            notify("Téléchargement interrompu",
                   f"{channel_name} : fichier partiel conservé, nouvel essai automatique")
            return False
    if final is not None and final.exists():
        append_history({
            "video_id": video_id,
            "title": meta.get("title"),
            "channel": channel_name,
            "format": fmt,
            "height": height if fmt == "mp4" else None,
            "bitrate": settings["bitrate"] if fmt == "mp3" else None,
            "filename": final.name,
            "size": final.stat().st_size,
            "duration": probe_duration(final),
            "started_at": start_dt.isoformat(timespec="seconds"),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        })
        if settings["cleanup"]:
            cleanup_temps(video_id, final, download_dir)
        log(f"telechargement termine pour {video_id} (code {r.returncode}) : {final.name}")
        notify("Téléchargement prêt", final.name)
        return True
    log(f"telechargement interrompu pour {video_id} (code {r.returncode}) ; "
        "le fichier partiel est conserve pour une reprise")
    notify("Téléchargement interrompu",
           f"{channel_name} : le fichier partiel est conservé, reprise possible")
    return False


def main() -> int:
    global CHECK_INTERVAL
    done = load_done()
    settings = load_settings()
    CHECK_INTERVAL = settings["check_interval"]
    log(f"surveillance lancee ({len(settings['channels'])} chaine(s), "
        f"toutes les {CHECK_INTERVAL}s, format {settings['format'].upper()})")
    log(f"lives deja traites : {sorted(done) if done else 'aucun'}")
    try:
        while True:
            settings = load_settings()
            CHECK_INTERVAL = settings["check_interval"]
            download_dir = Path(settings["download_dir"]).expanduser()
            for entry in settings["channels"]:
                meta = check_live(channel_url(entry))
                if not meta:
                    continue
                video_id = meta["id"]
                ext = "mp4" if settings["format"] == "mp4" else "mp3"
                final = final_file(video_id, ext, download_dir) \
                    if download_dir.exists() else None
                if final is not None and not media_valid(final):
                    log(f"fichier existant invalide ignore : {final.name} (nouvel essai)")
                    final = None
                if video_id in done or final is not None:
                    log(f"live {video_id} deja telecharge, ignore")
                elif download(meta, entry):
                    mark_done(video_id, done)
            time.sleep(CHECK_INTERVAL)
    except KeyboardInterrupt:
        log("arret demande")
    return 0


if __name__ == "__main__":
    sys.exit(main())
