package fr.livecap.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.wifi.WifiManager
import android.os.Build
import android.os.PowerManager
import androidx.annotation.RequiresApi
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleService
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import java.io.File
import java.text.Normalizer
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

data class DownloadRequest(
    val url: String,
    val videoId: String,
    val channelLabel: String,
    val releaseTs: Long,
    val title: String,
    val manual: Boolean = false,
    // Figés à la création : changer les réglages pendant un live ne doit pas
    // changer le format en cours de route (ni à la reprise).
    val format: String = Store.format,
    val height: Int = Store.height,
    val bitrate: Int = Store.audioBitrate
)

class LiveService : LifecycleService() {

    companion object {
        const val ACTION_START = "fr.livecap.app.START"
        const val ACTION_STOP = "fr.livecap.app.STOP"
        const val ACTION_PAUSE = "fr.livecap.app.PAUSE"
        const val ACTION_RESUME = "fr.livecap.app.RESUME"
        const val ACTION_MANUAL = "fr.livecap.app.MANUAL"
        const val ACTION_CANCEL = "fr.livecap.app.CANCEL_DOWNLOAD"
        const val EXTRA_URL = "url"
        private const val FG_ID = 1001
        private const val MIN_FREE_BYTES = 1L * 1024 * 1024 * 1024
        private const val STORAGE_ALERT_ID = 4001

        fun startIntent(context: Context): Intent =
            Intent(context, LiveService::class.java).setAction(ACTION_START)

        fun manualIntent(context: Context, url: String): Intent =
            Intent(context, LiveService::class.java).setAction(ACTION_MANUAL)
                .putExtra(EXTRA_URL, url)

        fun controlIntent(context: Context, action: String): Intent =
            Intent(context, LiveService::class.java).setAction(action)
    }

    @Volatile private var running = false
    @Volatile private var downloading = false
    @Volatile private var pausedVideoId: String? = null
    @Volatile private var pausedRequest: DownloadRequest? = null
    @Volatile private var pausedStem: String? = null
    @Volatile private var cancelRequested = false
    @Volatile private var destroyed = false
    // Incrémenté à chaque STOP : annule les demandes encore en attente.
    @Volatile private var stopGeneration = 0
    private val pollLock = Any()
    private val control = DownloadControl()
    private val activeIds = mutableSetOf<String>()
    private val downloadLock = Any()
    private var pollThread: Thread? = null
    private val manualExecutor = Executors.newSingleThreadExecutor()
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    // ------------------------------------------------------------------ cycle de vie
    override fun onCreate() {
        super.onCreate()
        Store.init(this)
        LiveCapBus.log("Service LiveCap créé", this)
        createChannels()
        if (!File(applicationInfo.nativeLibraryDir, "libqjs.so").exists()) {
            LiveCapBus.log(
                "Runtime JavaScript (QuickJS) introuvable : extraction YouTube dégradée possible",
                this
            )
        }
    }

    /** Chemin du binaire QuickJS embarque (libqjs.so), "" s'il est absent pour cet ABI. */
    private fun jsRuntimePath(): String =
        File(applicationInfo.nativeLibraryDir, "libqjs.so")
            .takeIf { it.exists() }?.absolutePath.orEmpty()

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                Store.userStopped = true
                stopGeneration++
                synchronized(pollLock) { running = false }
                control.stopRequested = true
                LiveCapBus.update { it.copy(running = false) }
                // Un live en pause est livré aussi (après le téléchargement en cours).
                if (pausedVideoId != null) {
                    manualExecutor.execute {
                        finalizePaused("Arrêt pendant la pause")
                        if (!running && !downloading) stopSelf()
                    }
                } else if (!downloading) {
                    stopSelf()
                }
                return START_NOT_STICKY
            }
            ACTION_PAUSE -> {
                control.pauseRequested = true
                return START_STICKY
            }
            ACTION_CANCEL -> {
                // Annule uniquement le téléchargement en cours (la surveillance continue)
                if (downloading) {
                    cancelRequested = true
                    control.stopRequested = true
                } else {
                    manualExecutor.execute {
                        finalizePaused("Enregistrement annulé")
                        if (!running && !downloading) stopSelf()
                    }
                }
                return START_STICKY
            }
            ACTION_RESUME -> {
                val req = pausedRequest
                if (req != null) {
                    if (!hasFreeSpace()) return START_STICKY
                    control.pauseRequested = false
                    clearPaused()
                    val generation = stopGeneration
                    manualExecutor.execute { doDownload(req, generation) }
                }
                return START_STICKY
            }
            ACTION_MANUAL -> {
                if (!startForegroundCompat(buildNotification("Téléchargement manuel…", ""))) {
                    return START_NOT_STICKY
                }
                val url = intent.getStringExtra(EXTRA_URL).orEmpty()
                if (url.isNotBlank()) {
                    val generation = stopGeneration
                    manualExecutor.execute { handleManual(url, generation) }
                }
                return START_STICKY
            }
            else -> {
                if (!startForegroundCompat(
                        buildNotification("Surveillance en cours", "Vérification des chaînes…")
                    )
                ) {
                    return START_NOT_STICKY
                }
                Store.userStopped = false
                startPollLoopIfNeeded()
                return START_STICKY
            }
        }
    }

    private fun clearPaused() {
        pausedVideoId = null
        pausedRequest = null
        pausedStem = null
        LiveCapBus.update { it.copy(paused = false) }
    }

    /** Livre le partiel d'un enregistrement en pause et oublie la pause. */
    private fun finalizePaused(reason: String) {
        val req = pausedRequest ?: return
        val stem = pausedStem
        clearPaused()
        if (stem != null) {
            Recovery.finalizeStem(
                this, Store.downloadDir(this), stem, req.title.ifBlank { null }, null, reason
            )
        }
        Store.markDone(req.videoId)
        Recovery.release(req.videoId)
    }

    @RequiresApi(Build.VERSION_CODES.VANILLA_ICE_CREAM)
    override fun onTimeout(startId: Int, fgsType: Int) {
        super.onTimeout(startId, fgsType)
        // Android 15+ : quota dataSync atteint -> on reprogramme un redemarrage propre
        LiveCapBus.log(
            "Limite de temps du service en arrière-plan atteinte par Android (type=$fgsType) : relance différée",
            this
        )
        try {
            val work = OneTimeWorkRequestBuilder<LiveCheckWorker>()
                .setInitialDelay(30, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(applicationContext).enqueue(work)
        } catch (_: Exception) {
        }
        stopSelf()
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        LiveCapBus.log("App retirée des applications récentes (service maintenu)", this)
        super.onTaskRemoved(rootIntent)
    }

    override fun onDestroy() {
        LiveCapBus.log(
            "Service LiveCap arrêté (téléchargement=${downloading}, pause=${pausedVideoId != null})",
            this
        )
        destroyed = true
        synchronized(pollLock) { running = false }
        // Service détruit par Android (quota, mémoire) : on suspend au lieu
        // d'arrêter, pour garder le .part et reprendre au prochain démarrage.
        control.pauseRequested = true
        manualExecutor.shutdown()
        pausedVideoId?.let { Recovery.release(it) }
        releaseLocks()
        LiveCapBus.update { it.copy(running = false, downloading = false, paused = false) }
        super.onDestroy()
    }

    // ------------------------------------------------------------------ boucle de surveillance
    private fun startPollLoopIfNeeded() {
        synchronized(pollLock) {
            running = true
            LiveCapBus.update { it.copy(running = true) }
            // REC juste après STOP : la boucle encore vivante reprend son travail.
            if (pollThread != null) return
            pollThread = Thread({ pollLoop() }, "livecap-poll").apply { isDaemon = false; start() }
        }
    }

    private fun pollLoop() {
        // Avant de relancer la surveillance : récupérer un éventuel
        // enregistrement laissé en .part par un crash/arrêt forcé.
        try {
            Recovery.recoverOrphans(this)
        } catch (_: Exception) {
        }
        LiveCapBus.log("Surveillance démarrée (${Store.loadChannels().size} chaîne(s))", this)
        while (true) {
            synchronized(pollLock) {
                if (!running) {
                    pollThread = null
                    if (!downloading && pausedVideoId == null) stopSelf()
                    return
                }
            }
            try {
                pollCycle()
            } catch (e: Exception) {
                LiveCapBus.log("Erreur de surveillance : ${e.message}", this)
            }
            val interval = Store.checkIntervalSec.coerceAtLeast(30)
            var slept = 0
            while (running && slept < interval) {
                try {
                    Thread.sleep(1000)
                } catch (_: InterruptedException) {
                    break
                }
                slept++
            }
        }
    }

    private fun checkPausedLive() {
        val req = pausedRequest ?: return
        if (req.releaseTs <= 0) return // vidéo classique en pause : on la garde
        val info = try {
            YtBridge.checkLive(req.url, jsRuntimePath())
        } catch (_: Exception) {
            return
        }
        // Seule une réponse complète prouve que le direct est fini.
        if (info.error.isBlank() && info.id == req.videoId && !info.isLive && pausedRequest === req) {
            finalizePaused("Live terminé pendant la pause")
        }
    }

    private fun pollCycle() {
        checkPausedLive()
        val generation = stopGeneration
        for (ch in Store.loadChannels()) {
            if (!running) return
            val info = try {
                YtBridge.checkLive(Store.channelLiveUrl(ch.id), jsRuntimePath())
            } catch (e: Exception) {
                LiveCapBus.log("Vérification ${ch.label} impossible : ${e.message}", this)
                LiveInfo()
            }
            if (!info.isLive || info.id.isBlank()) continue
            if (info.id in Store.doneIds() || pausedVideoId == info.id) continue
            val alreadyActive = synchronized(activeIds) { activeIds.contains(info.id) }
            if (alreadyActive) continue
            doDownload(
                DownloadRequest(
                    url = "https://www.youtube.com/watch?v=${info.id}",
                    videoId = info.id,
                    channelLabel = info.channel.ifBlank { ch.label },
                    releaseTs = info.releaseTs,
                    title = info.title
                ),
                generation
            )
        }
    }

    // ------------------------------------------------------------------ telechargement
    private fun slugify(text: String): String {
        val nfd = Normalizer.normalize(text, Normalizer.Form.NFD)
        val noMarks = nfd.replace(Regex("\\p{Mn}+"), "")
        val slug = noMarks.lowercase(Locale.getDefault())
            .replace(Regex("[^\\p{L}\\p{N}]+"), "-")
            .trim('-')
            .replace(Regex("-{2,}"), "-")
            .take(48).trim('-')
        return slug.ifBlank { "chaine" }
    }

    /** Stem d'un partiel existant de cette vidéo (pistes séparées comprises). */
    private fun existingStem(dir: File, videoId: String): String? =
        dir.listFiles()
            ?.filter {
                it.isFile && it.name.contains("_live_$videoId") &&
                    !it.name.endsWith(".ytdl") && !it.name.endsWith(".tmp") &&
                    !it.name.contains("-Frag") && Recovery.isPartialName(it.name)
            }
            ?.maxByOrNull { it.lastModified() }
            ?.let { Recovery.stemOf(it.name) }

    /** Nouveau nom qui n'écrase pas un fichier déjà livré pour ce même live. */
    private fun newStem(dir: File, prefix: String, videoId: String): String {
        val used = Store.loadHistory(this).map { it.filename } + (dir.list()?.toList() ?: emptyList())
        var stem = "${prefix}_live_$videoId"
        var n = 2
        while (used.any { it.startsWith("$stem.") }) {
            stem = "$prefix-${n}_live_$videoId"
            n++
        }
        return stem
    }

    private fun handleManual(rawUrl: String, generation: Int) {
        try {
            Recovery.recoverOrphans(this)
        } catch (_: Exception) {
        }
        val url = rawUrl.trim()
        val vid = Regex("(?:[?&]v=|youtu\\.be/|/live/|/shorts/|/embed/)([\\w-]{11})")
            .find(url)?.groupValues?.get(1)
        val target = if (vid != null) {
            "https://www.youtube.com/watch?v=$vid"
        } else {
            Store.channelLiveUrl(url) // lien de chaîne : on cherche son live en cours
        }
        val info = try {
            YtBridge.checkLive(target, jsRuntimePath())
        } catch (_: Exception) {
            LiveInfo()
        }
        val id = vid ?: info.id.takeIf { info.isLive && it.isNotBlank() }
        if (id != null) {
            doDownload(
                DownloadRequest(
                    url = "https://www.youtube.com/watch?v=$id",
                    videoId = id,
                    channelLabel = info.channel.ifBlank { "Manuel" },
                    releaseTs = if (info.isLive) info.releaseTs else 0,
                    title = info.title,
                    manual = true
                ),
                generation
            )
        } else {
            LiveCapBus.log("Chaîne hors ligne pour le moment : rien à télécharger", this)
            notifyEvent(3001, "Chaîne hors ligne", "Aucun live en cours sur ce lien pour le moment.")
            if (!running && !downloading && pausedVideoId == null) stopSelf()
        }
    }

    private fun doDownload(req: DownloadRequest, generation: Int) {
        // Un seul téléchargement à la fois (surveillance et manuel partagent
        // l'état UI et les boutons Pause/STOP).
        synchronized(downloadLock) {
            // Revérifié après l'attente du verrou : STOP, service détruit,
            // ou live déjà enregistré entre-temps.
            if (generation != stopGeneration || destroyed) return
            if (!req.manual && req.videoId in Store.doneIds()) return
            if (!hasFreeSpace()) {
                if (!running && pausedVideoId == null) stopSelf()
                return
            }
            synchronized(activeIds) {
                if (!activeIds.add(req.videoId)) return
            }
            downloading = true
            Recovery.claim(req.videoId)
            try {
                doDownloadLocked(req)
            } catch (e: Exception) {
                LiveCapBus.log("Erreur pendant le téléchargement : ${e.message}", this)
            } finally {
                finishDownload(req)
            }
        }
    }

    private fun finishDownload(req: DownloadRequest) {
        downloading = false
        cancelRequested = false
        val paused = pausedVideoId != null
        if (pausedVideoId != req.videoId) Recovery.release(req.videoId)
        synchronized(activeIds) { activeIds.remove(req.videoId) }
        releaseLocks()
        if (destroyed) return
        LiveCapBus.update { it.copy(downloading = false, paused = paused, speed = 0.0) }
        when {
            paused -> updateForeground(
                buildNotification("En pause", pausedRequest?.channelLabel.orEmpty())
            )
            running -> updateForeground(
                buildNotification("Surveillance en cours", "Vérification des chaînes…")
            )
            else -> stopSelf()
        }
    }

    private fun doDownloadLocked(req: DownloadRequest) {
        control.stopRequested = false
        control.pauseRequested = false
        cancelRequested = false
        acquireLocks()
        LiveCapBus.update {
            it.copy(
                running = running, downloading = true, paused = false,
                channelName = req.channelLabel, videoTitle = req.title,
                thumbVideoId = req.videoId,
                liveElapsedSec = if (req.releaseTs > 0) (System.currentTimeMillis() / 1000 - req.releaseTs) else 0
            )
        }
        updateForeground(buildNotification("Téléchargement en cours", req.channelLabel))
        if (!req.manual) {
            notifyEvent(
                req.videoId.hashCode(), "Live démarré",
                "${req.channelLabel} : téléchargement lancé"
            )
        }
        val quality = if (req.format == "video") {
            "vidéo ≤ ${req.height}p"
        } else {
            "audio ${if (req.bitrate > 0) "≤ ${req.bitrate} kbps" else "auto"}"
        }
        LiveCapBus.log(
            "Live détecté : ${req.channelLabel} -> téléchargement lancé " +
                "(${req.format}, $quality, reprise auto=${if (!req.manual || req.releaseTs > 0) "oui" else "non"})",
            this
        )

        val dir = Store.downloadDir(this)
        val startDt = if (req.releaseTs > 0) Date(req.releaseTs * 1000) else Date()
        val datePrefix = SimpleDateFormat("yyyy-MM-dd_HH-mm", Locale.US).format(startDt)
        val stem = existingStem(dir, req.videoId)
            ?: newStem(dir, "$datePrefix-${slugify(req.channelLabel)}", req.videoId)
        val outTmpl = File(dir, "$stem.%(ext)s").absolutePath
        LiveCapBus.update { it.copy(currentFile = stem, downloadedBytes = 0, totalBytes = 0, percent = 0.0, speed = 0.0) }

        var lastNotif = 0L
        var lastHeartbeat = System.currentTimeMillis()
        val reporter = ProgressReporter(
            { pct, down, total, speed ->
                val elapsed = if (req.releaseTs > 0) (System.currentTimeMillis() / 1000 - req.releaseTs) else 0
                val downloadedDur = when {
                    req.releaseTs > 0 && pct > 0 -> (elapsed * pct / 100).toLong()
                    req.videoId.isNotBlank() -> down * 8 / 140000
                    else -> 0
                }
                LiveCapBus.update {
                    it.copy(
                        downloading = true, percent = pct, downloadedBytes = down,
                        totalBytes = total, speed = speed,
                        downloadedDurSec = downloadedDur, liveElapsedSec = elapsed,
                        currentFile = stem
                    )
                }
                val now = System.currentTimeMillis()
                if (now - lastHeartbeat > 300_000L) {
                    lastHeartbeat = now
                    LiveCapBus.log(
                        "En cours : ${"%.1f".format(down / 1e6)} Mo téléchargés (${pct.toInt()} %), " +
                            "réseau=${networkSummary()}",
                        this
                    )
                }
                if (now - lastNotif > 2000) {
                    lastNotif = now
                    updateForeground(
                        buildNotification(
                            "Téléchargement : ${req.channelLabel}",
                            "${"%.1f".format(down / 1e6)} Mo · ${pct.toInt()} %",
                            percent = pct.toInt()
                        )
                    )
                }
            },
            { msg ->
                val detailed = if (msg.contains("reprise", true) || msg.contains("Erreur", true) ||
                    msg.contains("impossible", true) || msg.contains("interrompu", true)
                ) {
                    "$msg [réseau: ${networkSummary()}]"
                } else {
                    msg
                }
                LiveCapBus.log(detailed, this)
            }
        )

        val liveExpected = !req.manual || req.releaseTs > 0
        val rawResult = try {
            YtBridge.download(
                req.url, outTmpl, req.height, req.format, control, reporter,
                jsRuntimePath(), req.bitrate, liveExpected
            )
        } catch (e: Exception) {
            DownloadResult(status = "error", error = e.message ?: "erreur inconnue", stopReason = "exception")
        }

        // Diagnostic detaille : arret, nombre de tentatives, fragments,
        // tailles des pistes et dernieres lignes du journal yt-dlp.
        logDownloadDiagnostics(rawResult)

        // Mode video : les pistes separees sont fusionnees ici en MP4
        // (MediaMuxer), faute de formats muxes chez YouTube (SABR).
        // stopped_remux : arret manuel d'un live -> on finalise quand meme
        // ce qui a ete enregistre au lieu de perdre les fichiers partiels.
        val result = if (rawResult.status == "done_remux" || rawResult.status == "stopped_remux") {
            val vFile = File(rawResult.videoFilename)
            val aFile = File(rawResult.audioFilename)
            val outFile = File(dir, "$stem.mp4")
            if (vFile.exists() && aFile.exists() && remuxMp4(vFile, aFile, outFile)) {
                LiveCapBus.log(
                    if (rawResult.status == "stopped_remux") {
                        "Enregistrement arrêté : pistes fusionnées en MP4 " +
                            "(${formatSize(vFile.length())} vidéo + ${formatSize(aFile.length())} audio -> ${formatSize(outFile.length())})"
                    } else {
                        "Pistes vidéo et audio fusionnées en MP4 " +
                            "(${formatSize(vFile.length())} + ${formatSize(aFile.length())} -> ${formatSize(outFile.length())})"
                    },
                    this
                )
                rawResult.copy(
                    status = "done",
                    filename = outFile.absolutePath,
                    error = ""
                )
            } else {
                LiveCapBus.log(
                    "Fusion MP4 impossible : vidéo=${fileSummary(rawResult.videoFilename)}, " +
                        "audio=${fileSummary(rawResult.audioFilename)}",
                    this
                )
                rawResult.copy(
                    status = "error",
                    stopReason = "remux_failed",
                    filename = "",
                    error = "Fusion MP4 impossible (pistes séparées conservées dans le dossier de l'app)"
                )
            }
        } else {
            rawResult
        }

        when (result.status) {
            "done" -> {
                val finalFile = locateFinal(dir, stem, result.filename)
                if (finalFile != null) {
                    val uri = PublicDownloads.copy(this, finalFile, req.format)
                    val realDuration = result.durationSec ?: Recovery.mediaDurationSec(finalFile)
                    Store.appendHistory(
                        this,
                        HistoryRecord(
                            filename = finalFile.name,
                            kind = req.format,
                            size = finalFile.length(),
                            durationSec = realDuration,
                            finishedAt = System.currentTimeMillis(),
                            downloadsUri = uri,
                            title = result.title.ifBlank { req.title }
                        )
                    )
                    Store.markDone(req.videoId)
                    if (Store.cleanup) cleanupTemps(dir, stem, finalFile)
                    LiveCapBus.log(
                        "Téléchargement terminé : ${finalFile.name} " +
                            "(${formatSize(finalFile.length())}, durée " +
                            "${realDuration?.let { fmtDuration(it) } ?: "?"}, " +
                            "raison=${result.stopReason.ifBlank { "fin" }}, " +
                            "copie=${if (uri != null) "Téléchargements/LiveCap" else "dossier app"})",
                        this
                    )
                    notifyEvent(req.videoId.hashCode() + 1, "Téléchargement prêt", finalFile.name)
                    // Copie publique vérifiée (URI non nulle, taille identique) +
                    // historique écrit : suppression de la copie interne en dernier
                    // (le journal ci-dessus lit encore la taille du fichier).
                    if (uri != null) {
                        try {
                            finalFile.delete()
                        } catch (_: Exception) {
                        }
                    }
                } else {
                    LiveCapBus.log("Fichier introuvable après téléchargement (${result.filename})", this)
                }
            }
            "paused" -> {
                // Service détruit : le partiel reste sur disque pour la reprise.
                if (destroyed) return
                // Une seule pause à la fois : on livre l'ancienne.
                if (pausedRequest != null && pausedVideoId != req.videoId) {
                    finalizePaused("Ancienne pause finalisée")
                }
                pausedStem = stem
                pausedRequest = req
                pausedVideoId = req.videoId
                LiveCapBus.update { it.copy(downloading = false, paused = true) }
                LiveCapBus.log(
                    "Téléchargement mis en pause : ${req.videoId} (reprise possible ; " +
                        "partiel=${fileSummary(result.audioFilename.ifBlank { result.filename })})",
                    this
                )
            }
            "stopped" -> {
                // Arret manuel : on finalise le fichier partiel (live
                // enregistre) et on le livre dans Telechargements.
                LiveCapBus.log("Arrêt manuel demandé pour ${req.videoId} : finalisation du partiel", this)
                if (!Recovery.finalizeStem(
                        this, dir, stem, req.title.ifBlank { null }, null, "Enregistrement arrêté"
                    )
                ) {
                    LiveCapBus.log("Téléchargement arrêté : fichier partiel conservé", this)
                }
                // « Annuler » : ne pas relancer ce live au cycle suivant.
                if (cancelRequested) Store.markDone(req.videoId)
            }
            else -> {
                // Erreur en cours de live (flux termine, reseau coupe, service
                // tue...) : si un fichier partiel existe, on le finalise et on
                // le livre au lieu de perdre l'enregistrement ou de l'ecraser
                // au prochain cycle de surveillance.
                val salvaged = Recovery.finalizeStem(
                    this, dir, stem, req.title.ifBlank { null }, result.durationSec,
                    "Enregistrement interrompu (${result.stopReason.ifBlank { "erreur" }})"
                )
                if (salvaged) {
                    notifyEvent(req.videoId.hashCode() + 1, "Téléchargement prêt", "$stem (enregistrement interrompu)")
                } else {
                    val spaceMissing = lacksSpaceForMergeRetry(dir, stem, result.error)
                    if (Recovery.hasPartial(dir, stem) && !spaceMissing) {
                        // Fichiers presents mais finalisation impossible
                        // (ex. remux rate) : on empeche un nouvel essai de les
                        // ecraser et on les garde dans le dossier de l'app.
                        Store.markDone(req.videoId)
                    } else if (spaceMissing) {
                        // Pas assez de place pour la fusion/le remux : ne pas
                        // marquer comme terminé pour pouvoir réessayer.
                        LiveCapBus.log(
                            "Finalisation de ${req.videoId} reportée (espace insuffisant) : " +
                                "nouvel essai au prochain cycle",
                            this
                        )
                    }
                    LiveCapBus.log(
                        "Échec téléchargement ${req.videoId} " +
                            "(raison=${result.stopReason.ifBlank { "erreur" }}, " +
                            "tentatives=${result.attempts}) : ${result.error.take(200)}",
                        this
                    )
                    notifyEvent(req.videoId.hashCode() + 2, "Échec du téléchargement", result.error.take(120))
                }
            }
        }

        if (result.status == "done") LiveCapBus.update { it.copy(percent = 100.0) }
    }

    private fun lacksSpaceForMergeRetry(dir: File, stem: String, error: String): Boolean {
        if (error.contains("No space left", ignoreCase = true)) return true
        val tracksSize = dir.listFiles()
            ?.filter { it.isFile && it.name.startsWith("${stem}_") }
            ?.sumOf { it.length() } ?: 0L
        return tracksSize > 0 && dir.usableSpace < tracksSize * 2
    }

    private fun hasFreeSpace(): Boolean {
        val free = Store.downloadDir(this).usableSpace
        if (free >= MIN_FREE_BYTES) return true
        LiveCapBus.log(
            "Stockage insuffisant (${formatSize(free)} libre, au moins 1 Go requis) : téléchargement non démarré",
            this
        )
        notifyEvent(
            STORAGE_ALERT_ID,
            "Stockage insuffisant",
            "Il faut au moins 1 Go libre pour enregistrer un live (${formatSize(free)} disponible)."
        )
        return false
    }

    private fun formatSize(bytes: Long): String =
        if (bytes >= 1_000_000_000L) "%.2f Go".format(Locale.US, bytes / 1e9)
        else "%.1f Mo".format(Locale.US, bytes / 1e6)

    private fun fileSummary(path: String): String {
        if (path.isBlank()) return "absent"
        val f = File(path)
        return if (f.exists()) "${f.name} (${formatSize(f.length())})" else "${f.name} (introuvable)"
    }

    private fun networkSummary(): String {
        return try {
            val cm = getSystemService(CONNECTIVITY_SERVICE) as ConnectivityManager
            val network = cm.activeNetwork ?: return "aucun réseau actif"
            val caps = cm.getNetworkCapabilities(network) ?: return "réseau inconnu"
            val transport = when {
                caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "Wi-Fi"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "mobile"
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "Ethernet"
                else -> "autre"
            }
            "$transport (internet=${caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)}, " +
                "validé=${caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)})"
        } catch (e: Exception) {
            "inconnu (${e.message})"
        }
    }

    private fun logDownloadDiagnostics(r: DownloadResult) {
        val errTxt = if (r.error.isNotBlank()) " · erreur=${r.error.take(200)}" else ""
        LiveCapBus.log(
            "Bilan téléchargement : statut=${r.status}, raison=${r.stopReason.ifBlank { "?" }}, " +
                "tentatives=${r.attempts}, fragments vidéo=${r.videoFragments}, " +
                "fragments audio=${r.audioFragments}, réseau=${networkSummary()}$errTxt",
            this
        )
        if (r.videoFilename.isNotBlank()) {
            LiveCapBus.log("Piste vidéo : ${fileSummary(r.videoFilename)}", this)
        }
        if (r.audioFilename.isNotBlank()) {
            LiveCapBus.log("Piste audio : ${fileSummary(r.audioFilename)}", this)
        } else if (r.filename.isNotBlank() && r.videoFilename.isBlank()) {
            LiveCapBus.log("Fichier audio : ${fileSummary(r.filename)}", this)
        }
        val tail = r.logTail.lines()
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .takeLast(25)
        if (tail.isNotEmpty()) {
            LiveCapBus.log("Journal yt-dlp (${tail.size} dernière(s) ligne(s)) :", this)
            tail.forEach { LiveCapBus.log("  $it", this) }
        }
    }

    private fun locateFinal(dir: File, stem: String, reported: String): File? {
        if (reported.isNotBlank()) {
            val f = File(reported)
            if (f.exists()) return f
            val byName = dir.listFiles()?.firstOrNull { it.name == f.name }
            if (byName != null) return byName
        }
        return dir.listFiles()?.filter {
            it.isFile() && it.name.startsWith(stem) && !it.name.endsWith(".part") &&
                !it.name.contains("-Frag") && !it.name.endsWith(".ytdl")
        }?.maxByOrNull { it.lastModified() }
    }

    private fun cleanupTemps(dir: File, stem: String, finalFile: File) {
        dir.listFiles()?.forEach { f ->
            if (f.isFile && (f.name.startsWith("$stem.") || f.name.startsWith("${stem}_")) &&
                f.absolutePath != finalFile.absolutePath) {
                try { f.delete() } catch (_: Exception) {
                }
            }
        }
    }

    // ------------------------------------------------------------------ verrous + notifications
    private fun acquireLocks() {
        try {
            val pm = getSystemService(POWER_SERVICE) as PowerManager
            if (wakeLock?.isHeld != true) {
                wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "LiveCap:download")
                    .apply { setReferenceCounted(false); acquire() }
            }
        } catch (_: Exception) {
        }
        try {
            val wm = applicationContext.getSystemService(WIFI_SERVICE) as WifiManager
            @Suppress("DEPRECATION")
            if (wifiLock?.isHeld != true) {
                wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_LOW_LATENCY, "LiveCap:wifi")
                    .apply { setReferenceCounted(false); acquire() }
            }
        } catch (_: Exception) {
        }
    }

    private fun releaseLocks() {
        try {
            if (wakeLock?.isHeld == true) wakeLock?.release()
        } catch (_: Exception) {
        }
        try {
            @Suppress("DEPRECATION")
            if (wifiLock?.isHeld == true) wifiLock?.release()
        } catch (_: Exception) {
        }
        wakeLock = null
        wifiLock = null
    }

    private fun createChannels() {
        val nm = NotificationManagerCompat.from(this)
        nm.createNotificationChannel(
            NotificationChannel("service", "Surveillance", android.app.NotificationManager.IMPORTANCE_LOW).apply {
                description = "Surveillance des chaînes et progression des téléchargements"
                setShowBadge(false)
            }
        )
        nm.createNotificationChannel(
            NotificationChannel("events", "Événements", android.app.NotificationManager.IMPORTANCE_DEFAULT).apply {
                description = "Détection de live, téléchargement terminé ou échoué"
            }
        )
    }

    private fun openAppIntent(): PendingIntent {
        val i = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        return PendingIntent.getActivity(this, 0, i, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    }

    private fun buildNotification(title: String, text: String, percent: Int = -1): Notification {
        val stopIntent = PendingIntent.getService(
            this, 1,
            Intent(this, LiveService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        val builder = NotificationCompat.Builder(this, "service")
            .setSmallIcon(R.drawable.ic_stat_livecap)
            .setContentTitle(title)
            .setContentText(text)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(openAppIntent())
            .addAction(0, "Arrêter", stopIntent)
        if (percent >= 0) {
            builder.setProgress(100, percent.coerceIn(0, 100), false)
        } else {
            builder.setProgress(0, 0, true)
        }
        return builder.build()
    }

    /** false si Android refuse (quota dataSync épuisé, démarrage au boot...). */
    private fun startForegroundCompat(notification: Notification): Boolean =
        try {
            // Android 14+ : specialUse (déclaré dans le manifest) pour éviter
            // la limite des 6 h du type dataSync sur Android 15.
            val type = if (Build.VERSION.SDK_INT >= 34) {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
            } else {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            }
            ServiceCompat.startForeground(this, FG_ID, notification, type)
            true
        } catch (e: Exception) {
            LiveCapBus.log("Android refuse le service en arrière-plan : ${e.message}. Ouvre LiveCap.", this)
            stopSelf()
            false
        }

    private fun updateForeground(notification: Notification) {
        try {
            NotificationManagerCompat.from(this).notify(FG_ID, notification)
        } catch (_: Exception) {
        }
    }

    private fun notifyEvent(id: Int, title: String, text: String) {
        if (!Store.liveNotify) return
        try {
            val builder = NotificationCompat.Builder(this, "events")
                .setSmallIcon(R.drawable.ic_stat_livecap)
                .setContentTitle(title)
                .setContentText(text)
                .setStyle(NotificationCompat.BigTextStyle().bigText(text))
                .setPriority(NotificationCompat.PRIORITY_DEFAULT)
                .setContentIntent(openAppIntent())
                .setAutoCancel(true)
            if (id == STORAGE_ALERT_ID) builder.setOnlyAlertOnce(true)
            NotificationManagerCompat.from(this).notify(id, builder.build())
        } catch (_: Exception) {
        }
    }
}

class BootReceiver : android.content.BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        // Le receiver est exporte pour le systeme : n'accepter que les
        // actions de demarrage prevues (pas de declenchement par une autre app).
        val action = intent?.action
        if (action != Intent.ACTION_BOOT_COMPLETED &&
            action != "android.intent.action.QUICKBOOT_POWERON"
        ) return
        Store.init(context)
        if (!Store.autoWatch || Store.loadChannels().isEmpty()) return
        Store.userStopped = false
        try {
            ContextCompat.startForegroundService(context, LiveService.startIntent(context))
        } catch (_: Exception) {
            try {
                val work = OneTimeWorkRequestBuilder<LiveCheckWorker>()
                    .setInitialDelay(1, TimeUnit.MINUTES)
                    .build()
                WorkManager.getInstance(context).enqueue(work)
            } catch (_: Exception) {
            }
        }
    }
}

class LiveCheckWorker(appContext: Context, params: androidx.work.WorkerParameters) :
    androidx.work.CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        Store.init(applicationContext)
        if (!Store.autoWatch || Store.userStopped || Store.loadChannels().isEmpty()) return Result.success()
        return try {
            ContextCompat.startForegroundService(applicationContext, LiveService.startIntent(applicationContext))
            Result.success()
        } catch (_: Exception) {
            Result.retry()
        }
    }
}
