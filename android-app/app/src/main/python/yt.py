import glob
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


def _base_opts(js_runtime_path="", logger=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        # Bornes courtes pour la surveillance (check_live) : l'arret
        # (STOP/pause) n'est vu qu'entre deux fragments. Les telechargements
        # utilisent _download_opts() avec des retries plus patients, mais
        # dont les attentes restent interruptibles (Pause/Stop).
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
    if logger is not None:
        opts["logger"] = logger
        # Avec un logger custom, yt-dlp lui transmet aussi les warnings.
        opts["no_warnings"] = False
    # Runtime JS externe (QuickJS embarque, comme Seal) pour les challenges
    # EJS des clients qui l'exigent. Sans lui, extraction degradee et 403.
    if js_runtime_path:
        opts["js_runtimes"] = {"quickjs": {"path": js_runtime_path}}
    return opts


def _is_no_space_error(message):
    """Ecriture impossible faute d'espace : inutile de reessayer."""
    text = str(message or "").lower()
    return "no space left on device" in text or "enospc" in text


def _check_control(control):
    if control is None:
        return
    try:
        stop = bool(control.isStopRequested())
        pause = bool(control.isPauseRequested())
    except Exception:
        return
    if stop:
        raise StopAbort()
    if pause:
        raise PauseAbort()


def _abortable_sleep(seconds, control):
    """Dort en petits pas pour reagir immediatement a Pause/Stop."""
    deadline = time.time() + max(0.0, float(seconds))
    while True:
        _check_control(control)
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))
    _check_control(control)


def _abortable_retry_sleep(control, cap):
    def sleep_func(n):
        # yt-dlp passe n = numero de tentative (1, 2, 3...).
        try:
            attempt = max(1, int(n))
        except (TypeError, ValueError):
            attempt = 1
        delay = min(2 ** min(attempt, 6), cap)
        _abortable_sleep(delay, control)

    return sleep_func


def _download_opts(js_runtime_path, logger, control):
    opts = _base_opts(js_runtime_path, logger=logger)
    opts.update({
        "socket_timeout": 20,
        # Plus patient qu'avant face aux coupures reseau / 5xx / timeouts,
        # tout en restant arretable pendant les attentes.
        "retries": 8,
        "fragment_retries": 12,
        "extractor_retries": 4,
        "file_access_retries": 4,
        "retry_sleep_functions": {
            "http": _abortable_retry_sleep(control, 10),
            "fragment": _abortable_retry_sleep(control, 8),
            "extractor": _abortable_retry_sleep(control, 10),
            "file_access": _abortable_retry_sleep(control, 5),
        },
    })
    return opts


class _YtLogger:
    """Capture les messages yt-dlp (warnings/erreurs/infos) pour le journal."""

    def __init__(self, label, max_lines=160):
        self.label = label
        self.max_lines = max_lines
        self.lines = []
        self.lock = threading.Lock()

    def _record(self, level, message):
        try:
            text = str(message).replace("\r", " ").replace("\n", " ").strip()
            if not text:
                return
            # Les lignes de progression "[download] 12.3MiB at ..." sont
            # inutiles dans le journal et tres nombreuses.
            if level == "D" and (
                "iB at" in text or "iB/s" in text or
                re.search(r"\(\d+\.\d+%\)", text) or "ETA " in text
            ):
                return
            line = f"[{self.label}] {level}: {text}" if level else f"[{self.label}] {text}"
            with self.lock:
                self.lines.append(line)
                if len(self.lines) > self.max_lines:
                    del self.lines[: len(self.lines) - self.max_lines]
        except Exception:
            pass

    def debug(self, message):
        self._record("D", message)

    def info(self, message):
        self._record("I", message)

    def warning(self, message):
        self._record("WARN", message)

    def error(self, message):
        self._record("ERR", message)

    def tail(self, count=30):
        with self.lock:
            return list(self.lines[-count:])


def _emit(reporter, message):
    if reporter is None:
        return
    try:
        reporter.onLog(message)
    except Exception:
        pass


def _live_state(url, js_runtime_path=""):
    """True = live encore actif, False = live termine / video normale,
    None = verification impossible (reseau/erreur d'extraction)."""
    try:
        opts = _base_opts(js_runtime_path)
        opts["socket_timeout"] = 10
        opts["retries"] = 1
        opts["fragment_retries"] = 1
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        if not info or not info.get("id"):
            return None
        return bool(info.get("is_live"))
    except Exception:
        return None


class _LiveGuard:
    """Decide s'il faut reprendre un telechargement de live interrompu.

    Cause typique : le generateur de fragments live de yt-dlp s'arrete
    silencieusement (plus de nouveau fragment / erreur transitoire) et
    finalise le fichier alors que le direct continue. On verifie donc
    aupres de YouTube si le live est toujours actif, et on reprend depuis
    le dernier fragment deja ecrit (.part + .ytdl) sans repartir de zero.
    """

    def __init__(self, url, js_runtime_path, control, reporter, live_expected, label):
        self.url = url
        self.js_runtime_path = js_runtime_path
        self.control = control
        self.reporter = reporter
        self.label = label
        # true si on sait que cet enregistrement est/sera un live
        self.live_session = bool(live_expected)
        self.attempts = 0
        self.unknown_failures = 0
        self.post_live_tries = 0
        self.consecutive_retries = 0
        self.max_attempts = 1500

    def begin_attempt(self):
        _check_control(self.control)
        self.attempts += 1
        if self.attempts > self.max_attempts:
            raise RuntimeError(
                f"Trop de tentatives de reprise ({self.attempts}) pour ce live"
            )

    def note_info(self, info):
        try:
            if info and info.get("is_live"):
                self.live_session = True
        except Exception:
            pass

    def after_success(self):
        live = _live_state(self.url, self.js_runtime_path)
        if live is True:
            self.live_session = True
            self.unknown_failures = 0
            self.post_live_tries = 0
            return "retry_premature"
        if live is False:
            return "done"
        # Verification impossible (reseau) : si c'etait un live, on reprend
        # plutot que de finaliser un fichier tronque.
        if self.live_session:
            return "retry_unverified"
        return "done"

    def after_failure(self):
        live = _live_state(self.url, self.js_runtime_path)
        if live is True:
            self.live_session = True
            self.unknown_failures = 0
            self.post_live_tries = 0
            return "retry_live"
        if live is False:
            if self.live_session and self.post_live_tries < 2:
                self.post_live_tries += 1
                return "retry_post_live"
            return "fail"
        # Verification impossible : probablement reseau coupe.
        if self.live_session:
            self.unknown_failures += 1
            if self.attempts < self.max_attempts:
                return "retry_unverified"
            return "fail"
        self.unknown_failures += 1
        if self.unknown_failures <= 5:
            return "retry_unknown"
        return "fail"

    def wait_retry(self, reason, logger=None):
        delays = [2, 5, 10, 20, 30]
        delay = delays[min(self.consecutive_retries, len(delays) - 1)]
        self.consecutive_retries += 1
        if logger is not None:
            logger.info(f"{reason} -> reprise dans {delay} s (tentative {self.attempts + 1})")
        _emit(
            self.reporter,
            f"[{self.label}] {reason} — reprise automatique dans {delay} s "
            f"(tentative {self.attempts + 1})",
        )
        _abortable_sleep(delay, self.control)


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
    # HTTPS direct prefere (les formats SABR/HLS sont moins fiables en direct).
    https_pool = [f for f in pool if f.get("protocol") in ("https", "http")]
    if https_pool:
        pool = https_pool
    if b > 0:
        # Bitrate cible : piste au bitrate le plus proche (le plafond sec
        # ferait par exemple retomber de 129 kbps a 49 kbps pour 128).
        pool_b = [f for f in pool if f.get("abr")]
        if pool_b:
            return min(pool_b, key=lambda f: (abs(f["abr"] - b), -(f.get("abr") or 0)))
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
        p for p in glob.glob(f"{base}_{part}.*")
        if not p.endswith(".ytdl") and "-Frag" not in p
    ]
    cands.sort(key=lambda p: os.path.getsize(p) if os.path.exists(p) else 0, reverse=True)
    return cands[0] if cands else ""


def _find_main(base):
    cands = [
        p for p in glob.glob(base + ".*")
        if not p.endswith(".ytdl") and "-Frag" not in p
    ]
    cands.sort(key=lambda p: os.path.getsize(p) if os.path.exists(p) else 0, reverse=True)
    return cands[0] if cands else ""


def _strip_part(path):
    if not path:
        return ""
    return path[:-5] if path.endswith(".part") else path


def _size_of(path):
    try:
        return os.path.getsize(path) if path and os.path.exists(path) else 0
    except Exception:
        return 0


def _restore_premature_finish(final_path, last_frag, logger=None):
    """Apres une fin 'normale' mais prematuree, yt-dlp a renomme .part en
    fichier final et supprime le .ytdl. On remet l'etat de reprise
    (.part + .ytdl avec l'index du dernier fragment) pour que la tentative
    suivante continue exactement ou on s'etait arrete.

    Retourne True si la reprise est prete, False s'il faut repartir de zero.
    """
    if not final_path:
        return False
    final_path = _strip_part(final_path)
    part = final_path + ".part"
    ytdl = final_path + ".ytdl"
    if not os.path.exists(final_path):
        # Rien de final a deplacer : soit deja un .part/.ytdl, soit vide.
        if os.path.exists(part) and os.path.exists(ytdl):
            return True
        if os.path.exists(part) and last_frag and int(last_frag) > 0:
            try:
                with open(ytdl, "w") as f:
                    json.dump({"downloader": {"current_fragment": {"index": int(last_frag)}}}, f)
                return True
            except Exception:
                return False
        return False
    try:
        frag_index = int(last_frag or 0)
    except (TypeError, ValueError):
        frag_index = 0
    if frag_index <= 0:
        if logger is not None:
            logger.warning(
                f"Index de fragment inconnu pour {os.path.basename(final_path)} ; reprise depuis le debut"
            )
        return False
    try:
        if os.path.exists(part):
            os.remove(part)
        os.replace(final_path, part)
        with open(ytdl, "w") as f:
            json.dump(
                {"downloader": {"current_fragment": {"index": frag_index}}},
                f,
            )
        if logger is not None:
            logger.info(
                f"Reprise preparee : {os.path.basename(part)} "
                f"({_size_of(part)} octets, fragment {frag_index})"
            )
        return True
    except Exception as e:
        if logger is not None:
            logger.warning(f"Preparation de la reprise impossible : {e}")
        return False


def _discard_completed_for_clean_restart(final_path, logger=None):
    try:
        final_path = _strip_part(final_path)
        if final_path and os.path.exists(final_path):
            os.remove(final_path)
            if logger is not None:
                logger.warning(
                    f"Fichier {os.path.basename(final_path)} supprime pour relancer proprement"
                )
        for p in (final_path + ".part", final_path + ".ytdl"):
            if final_path and os.path.exists(p):
                os.remove(p)
    except Exception:
        pass


def _collect_log_tail(loggers, count=40):
    lines = []
    for lg in loggers:
        lines.extend(lg.tail(count))
    # On garde les dernieres lignes utiles, toutes pistes confondues.
    return "\n".join(lines[-count:])


def _result_common(guard, loggers):
    return {
        "attempts": guard.attempts if guard is not None else 0,
        "log_tail": _collect_log_tail(loggers),
    }


def _run_audio(url, outtmpl, bitrate, js_runtime_path, reporter, control,
               live_expected, loggers):
    base = outtmpl.rsplit(".%(ext)s", 1)[0] if ".%(ext)s" in outtmpl else outtmpl
    logger = _YtLogger("audio")
    loggers.append(logger)
    guard = _LiveGuard(url, js_runtime_path, control, reporter, live_expected, "audio")
    state = {
        "last": 0.0,
        "audio_done": 0, "audio_total": 0, "audio_frag": 0, "audio_files": 0,
    }

    def make_hook():
        def hook(d):
            frag = d.get("fragment_index")
            if isinstance(frag, int) and frag > state["audio_frag"]:
                state["audio_frag"] = frag
            status = d.get("status")
            if status not in ("downloading", "finished"):
                return
            if control is not None:
                if status == "downloading":
                    if control.isStopRequested():
                        raise StopAbort()
                    if control.isPauseRequested():
                        raise PauseAbort()
            now = time.time()
            if now - state["last"] < 1:
                return
            state["last"] = now
            done = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            speed = d.get("speed") or 0
            if done:
                state["audio_done"] = max(state["audio_done"], done)
                state["audio_files"] = max(state["audio_files"], done)
            if total:
                state["audio_total"] = max(state["audio_total"], total)
            sum_done = state["audio_done"]
            sum_total = state["audio_total"]
            pct = (sum_done / sum_total * 100.0) if sum_total > 0 else 0.0
            if reporter is not None:
                try:
                    reporter.onProgress(
                        float(min(pct, 100.0)), int(sum_done), int(sum_total), float(speed)
                    )
                except Exception:
                    pass

        return hook

    format_id = None
    expected_final = ""
    last_err = ""
    while True:
        guard.begin_attempt()
        # 1) Extraction / choix du format (une seule fois, puis on reutilise
        # le meme format_id pour que les fragments repris restent alignes).
        if format_id is None:
            info = None
            try:
                opts = _download_opts(js_runtime_path, logger, control)
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False) or {}
                guard.note_info(info)
                afmt = _pick_audio_format(info, bitrate)
                if afmt is None:
                    return json.dumps(dict(
                        _result_common(guard, loggers),
                        status="error",
                        error="Aucun format audio disponible pour cette video/live",
                        stop_reason="no_format",
                    ))
                format_id = str(afmt["format_id"])
                _emit(
                    reporter,
                    f"[audio] Format choisi : {format_id} "
                    f"({afmt.get('ext') or '?'}, {afmt.get('abr') or '?'} kbps)",
                )
            except (PauseAbort, StopAbort):
                raise
            except Exception as e:
                last_err = str(e)[:400]
                logger.error(f"Extraction audio echouee : {last_err}")
                if _is_no_space_error(last_err):
                    return json.dumps(dict(
                        _result_common(guard, loggers),
                        status="error",
                        error=last_err,
                        stop_reason="no_space",
                        filename=_find_main(base),
                    ))
                action = guard.after_failure()
                if action == "fail":
                    return json.dumps(dict(
                        _result_common(guard, loggers),
                        status="error",
                        error=last_err,
                        stop_reason="error",
                        filename=_find_main(base),
                    ))
                guard.wait_retry(f"Extraction audio impossible ({last_err[:90]})", logger)
                continue

        # 2) Telechargement de la piste audio.
        opts = _download_opts(js_runtime_path, logger, control)
        opts["format"] = format_id
        opts["outtmpl"] = outtmpl
        opts["live_from_start"] = True
        opts["progress_hooks"] = [make_hook()]
        succeeded = False
        info = {}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True) or {}
                filename = ydl.prepare_filename(info) if info else outtmpl
                expected_final = _strip_part(filename)
            succeeded = True
            guard.note_info(info)
        except (PauseAbort, StopAbort):
            raise
        except Exception as e:
            last_err = str(e)[:400]
            logger.error(f"Telechargement audio interrompu : {last_err}")

        if succeeded:
            action = guard.after_success()
            restored = False
            if action != "done":
                restored = _restore_premature_finish(expected_final, state["audio_frag"], logger)
                # Fin non vérifiable et reprise impossible : garder le fichier.
                if not restored and action == "retry_unverified" and os.path.exists(expected_final):
                    action = "done"
            if action == "done":
                final = expected_final if os.path.exists(expected_final) else _existing(expected_final)
                if not final or not os.path.exists(final):
                    final = _find_main(base)
                return json.dumps(dict(
                    _result_common(guard, loggers),
                    status="done",
                    stop_reason="live_ended" if guard.live_session else "completed",
                    filename=final,
                    video_filename="",
                    audio_filename=final,
                    duration=info.get("duration"),
                    title=info.get("title") or "",
                    audio_fragments=state["audio_frag"],
                ))
            # Fin prematuree ou non verifiable alors que le live continue :
            # on remet .part + .ytdl puis on reprend au fragment suivant.
            if not restored:
                _discard_completed_for_clean_restart(expected_final, logger)
            else:
                _emit(
                    reporter,
                    f"[audio] Flux interrompu à {_size_of(_strip_part(expected_final) + '.part') / 1e6:.1f} Mo "
                    f"(fragment {state['audio_frag']}) mais le live continue",
                )
            guard.wait_retry(
                "Flux audio termine prematurement (live toujours actif)"
                if action == "retry_premature"
                else "Fin du flux audio non confirmee (reseau)",
                logger,
            )
            continue

        # Echec : on regarde si le live continue pour reprendre.
        partial = _find_main(base)
        if _is_no_space_error(last_err):
            return json.dumps(dict(
                _result_common(guard, loggers),
                status="error",
                error=last_err or "No space left on device",
                stop_reason="no_space",
                filename=partial,
                audio_filename=partial,
                audio_fragments=state["audio_frag"],
            ))
        action = guard.after_failure()
        if action == "fail":
            return json.dumps(dict(
                _result_common(guard, loggers),
                status="error",
                error=last_err or "erreur inconnue",
                stop_reason="error",
                filename=partial,
                audio_filename=partial,
                audio_fragments=state["audio_frag"],
            ))
        guard.wait_retry(f"Erreur audio ({last_err[:90]})", logger)


def _run_video(url, outtmpl, height, bitrate, js_runtime_path, reporter, control,
               live_expected, loggers):
    base = outtmpl.rsplit(".%(ext)s", 1)[0] if ".%(ext)s" in outtmpl else outtmpl
    lock = threading.Lock()
    state = {
        "last": 0.0,
        "video_done": 0, "audio_done": 0,
        "video_total": 0, "audio_total": 0,
        "video_frag": 0, "audio_frag": 0,
    }

    def make_hook(part):
        def hook(d):
            frag = d.get("fragment_index")
            if isinstance(frag, int) and frag > state[part + "_frag"]:
                state[part + "_frag"] = frag
            status = d.get("status")
            if status not in ("downloading", "finished"):
                return
            if control is not None and status == "downloading":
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
                if done:
                    state[part + "_done"] = max(state[part + "_done"], done)
                if total:
                    state[part + "_total"] = max(state[part + "_total"], total)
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

    # Extraction initiale (avec reprise si reseau/YouTube temporairement KO).
    extract_logger = _YtLogger("extract")
    loggers.append(extract_logger)
    extract_guard = _LiveGuard(
        url, js_runtime_path, control, reporter, live_expected, "extract"
    )
    info = None
    vfmt = None
    afmt = None
    while True:
        extract_guard.begin_attempt()
        try:
            opts = _download_opts(js_runtime_path, extract_logger, control)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            extract_guard.note_info(info)
            vfmt = _pick_video_format(info, height)
            if vfmt is None:
                return json.dumps(dict(
                    _result_common(extract_guard, loggers),
                    status="error",
                    error=f"Aucun format video MP4 <= {height}p disponible pour cette video/live",
                    stop_reason="no_format",
                ))
            afmt = _pick_audio_format(info, bitrate)
            if afmt is None:
                return json.dumps(dict(
                    _result_common(extract_guard, loggers),
                    status="error",
                    error="Aucun format audio disponible pour cette video/live",
                    stop_reason="no_format",
                ))
            break
        except (PauseAbort, StopAbort):
            raise
        except Exception as e:
            err = str(e)[:400]
            extract_logger.error(f"Extraction video echouee : {err}")
            if _is_no_space_error(err):
                return json.dumps(dict(
                    _result_common(extract_guard, loggers),
                    status="error",
                    error=err,
                    stop_reason="no_space",
                ))
            action = extract_guard.after_failure()
            if action == "fail":
                return json.dumps(dict(
                    _result_common(extract_guard, loggers),
                    status="error",
                    error=err,
                    stop_reason="error",
                ))
            extract_guard.wait_retry(f"Extraction video impossible ({err[:90]})", extract_logger)

    _emit(
        reporter,
        f"[video] Format choisi : video {vfmt['format_id']} "
        f"({vfmt.get('height') or '?'}p, {vfmt.get('vcodec') or '?'}) + audio {afmt['format_id']} "
        f"({afmt.get('abr') or '?'} kbps)",
    )

    files = {}
    aborts = {}
    err_msgs = {}
    track_attempts = {}

    def run_track(part, fmt_id):
        logger = _YtLogger(part)
        loggers.append(logger)
        guard = _LiveGuard(url, js_runtime_path, control, reporter, live_expected, part)
        if info.get("is_live"):
            guard.note_info(info)
        tmpl = base + f"_{part}.%(ext)s"
        expected_final = ""
        last_err = ""
        try:
            while True:
                guard.begin_attempt()
                track_attempts[part] = guard.attempts
                opts = _download_opts(js_runtime_path, logger, control)
                opts["format"] = str(fmt_id)
                opts["outtmpl"] = tmpl
                opts["live_from_start"] = True
                opts["progress_hooks"] = [make_hook(part)]
                succeeded = False
                track_info = {}
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        track_info = ydl.extract_info(url, download=True) or {}
                        filename = ydl.prepare_filename(track_info) if track_info else tmpl
                        expected_final = _strip_part(filename)
                    succeeded = True
                    guard.note_info(track_info)
                except (PauseAbort, StopAbort):
                    raise
                except Exception as e:
                    last_err = str(e)[:400]
                    logger.error(f"Telechargement {part} interrompu : {last_err}")

                if succeeded:
                    action = guard.after_success()
                    restored = False
                    if action != "done":
                        restored = _restore_premature_finish(
                            expected_final, state[part + "_frag"], logger
                        )
                        if not restored and action == "retry_unverified" and os.path.exists(expected_final):
                            action = "done"
                    if action == "done":
                        path = expected_final if os.path.exists(expected_final) else _find_track(base, part)
                        files[part] = path
                        return
                    if not restored:
                        _discard_completed_for_clean_restart(expected_final, logger)
                    else:
                        _emit(
                            reporter,
                            f"[{part}] Flux interrompu à "
                            f"{_size_of(_strip_part(expected_final) + '.part') / 1e6:.1f} Mo "
                            f"(fragment {state[part + '_frag']}) mais le live continue",
                        )
                    guard.wait_retry(
                        f"Flux {part} termine prematurement (live toujours actif)"
                        if action == "retry_premature"
                        else f"Fin du flux {part} non confirmee (reseau)",
                        logger,
                    )
                    continue

                if _is_no_space_error(last_err):
                    aborts[part] = "error"
                    err_msgs[part] = last_err or "No space left on device"
                    files[part] = _find_track(base, part)
                    return
                action = guard.after_failure()
                if action == "fail":
                    aborts[part] = "error"
                    err_msgs[part] = last_err or "erreur inconnue"
                    files[part] = _find_track(base, part)
                    return
                guard.wait_retry(f"Erreur {part} ({last_err[:90]})", logger)
        except PauseAbort:
            aborts[part] = "paused"
            files[part] = _find_track(base, part)
        except StopAbort:
            aborts[part] = "stopped"
            files[part] = _find_track(base, part)
        except Exception as e:
            aborts[part] = "error"
            err_msgs[part] = str(e)[:400]
            files[part] = _find_track(base, part)
            logger.error(f"Erreur {part} : {str(e)[:300]}")

    threads = [
        threading.Thread(target=run_track, args=("video", vfmt["format_id"])),
        threading.Thread(target=run_track, args=("audio", afmt["format_id"])),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    common = {
        "log_tail": _collect_log_tail(loggers),
        "attempts": max([1, extract_guard.attempts] + list(track_attempts.values())),
        "video_fragments": state["video_frag"],
        "audio_fragments": state["audio_frag"],
    }
    if "paused" in aborts.values():
        return json.dumps(dict(
            common,
            status="paused",
            stop_reason="paused",
            video_filename=files.get("video", ""),
            audio_filename=files.get("audio", ""),
        ))
    if "error" in aborts.values():
        err = err_msgs.get("video") or err_msgs.get("audio") or "erreur inconnue"
        return json.dumps(dict(
            common,
            status="error",
            stop_reason="error",
            error=err,
            video_filename=files.get("video", ""),
            audio_filename=files.get("audio", ""),
        ))
    stopped = "stopped" in aborts.values()
    return json.dumps(dict(
        common,
        status="stopped_remux" if stopped else "done_remux",
        stop_reason="user_stop" if stopped else ("live_ended" if extract_guard.live_session else "completed"),
        video_filename=files.get("video", ""),
        audio_filename=files.get("audio", ""),
        duration=info.get("duration"),
        title=info.get("title") or "",
    ))


def download(url, outtmpl, height, mode, reporter=None, control=None,
             js_runtime_path="", bitrate=0, live_expected=False):
    loggers = []
    base = outtmpl.rsplit(".%(ext)s", 1)[0] if ".%(ext)s" in outtmpl else outtmpl
    try:
        _check_control(control)
        if mode == "video":
            # Depuis SABR, les formats video+audio muxes ont disparu :
            # on telecharge les pistes separees EN PARALLELE (indispensable
            # pour un live, qui ne se termine jamais tout seul), la fusion
            # en MP4 est faite cote Android par MediaMuxer (aucun ffmpeg).
            return _run_video(
                url, outtmpl, height, bitrate, js_runtime_path,
                reporter, control, live_expected, loggers,
            )
        return _run_audio(
            url, outtmpl, bitrate, js_runtime_path,
            reporter, control, live_expected, loggers,
        )
    except PauseAbort:
        found = _find_main(base)
        return json.dumps({
            "status": "paused",
            "stop_reason": "paused",
            "filename": found,
            "video_filename": _find_track(base, "video") if mode == "video" else "",
            "audio_filename": _find_track(base, "audio") if mode == "video" else found,
            "log_tail": _collect_log_tail(loggers),
        })
    except StopAbort:
        # Arret manuel : on renvoie le fichier partiel pour que l'app le
        # finalise et le livre dans Telechargements (un live s'arrete ainsi).
        found = _find_main(base)
        return json.dumps({
            "status": "stopped" if mode != "video" else "stopped_remux",
            "stop_reason": "user_stop",
            "filename": found,
            "video_filename": _find_track(base, "video") if mode == "video" else "",
            "audio_filename": _find_track(base, "audio") if mode == "video" else found,
            "log_tail": _collect_log_tail(loggers),
        })
    except Exception as e:
        return json.dumps({
            "status": "error",
            "stop_reason": "error",
            "error": str(e)[:400],
            "filename": _find_main(base),
            "log_tail": _collect_log_tail(loggers),
        })
