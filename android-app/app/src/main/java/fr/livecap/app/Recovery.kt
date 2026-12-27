package fr.livecap.app

import android.content.ContentValues
import android.content.Context
import android.media.MediaMetadataRetriever
import android.provider.MediaStore
import java.io.File
import java.util.concurrent.ConcurrentHashMap

/**
 * Recuperation des enregistrements interrompus (crash, app tuee par Android,
 * erreur reseau en fin de live...). Un live enregistre reste en .part dans le
 * dossier prive de l'app ; au redemarrage on le finalise et on le livre dans
 * Telechargements/LiveCap au lieu de le perdre ou de l'ecraser en relancant
 * un telechargement du meme live.
 */
object Recovery {
    /** Vidéos en cours d'enregistrement ou en pause : jamais à « récupérer ». */
    private val active: MutableSet<String> = ConcurrentHashMap.newKeySet()

    /** Attend la fin d'une récupération en cours avant de réserver la vidéo. */
    @Synchronized
    fun claim(videoId: String) {
        active.add(videoId)
    }

    fun release(videoId: String) {
        active.remove(videoId)
    }

    fun isPartialName(name: String): Boolean =
        name.endsWith(".part") || trackRegex.matches(name)

    private val trackRegex = Regex("^(.*)_(video|audio)\\.[^.]+$")
    private val idRegex = Regex("_live_([A-Za-z0-9_-]{11})$")

    private fun isFragOrMeta(name: String): Boolean =
        name.endsWith(".ytdl") || name.contains("-Frag")

    /** Duree reelle du media finalise (secondes), null si illisible. */
    fun mediaDurationSec(file: File): Long? {
        val retriever = MediaMetadataRetriever()
        return try {
            retriever.setDataSource(file.absolutePath)
            val ms = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)
                ?.toLongOrNull()
            if (ms != null && ms > 0) ms / 1000 else null
        } catch (_: Exception) {
            null
        } finally {
            try {
                retriever.release()
            } catch (_: Exception) {
            }
        }
    }

    private fun sizeLabel(bytes: Long): String = "%.1f Mo".format(bytes / 1e6)

    private fun videoIdOf(stem: String): String? =
        idRegex.find(stem)?.groupValues?.get(1)

    private fun jsRuntimePath(context: Context): String =
        File(context.applicationInfo.nativeLibraryDir, "libqjs.so")
            .takeIf { it.exists() }?.absolutePath.orEmpty()

    fun stemOf(name: String): String {
        val n = name.removeSuffix(".part")
        val m = trackRegex.find(n)
        if (m != null) return m.groupValues[1]
        return if (n.contains('.')) n.substringBeforeLast('.') else n
    }

    /** Vrai s'il reste des fichiers (pistes ou .part) pour ce stem. */
    fun hasPartial(dir: File, stem: String): Boolean =
        dir.listFiles()?.any { f ->
            f.isFile && f.length() > 0 &&
                (f.name.startsWith("$stem.") ||
                    f.name.startsWith("${stem}_video.") ||
                    f.name.startsWith("${stem}_audio."))
        } ?: false

    /** Scanne le dossier temporaire et finalit tout enregistrement orphelin. */
    @Synchronized
    fun recoverOrphans(context: Context) {
        try {
            val dir = Store.downloadDir(context)
            val files = dir.listFiles()?.filter { it.isFile } ?: return
            val historyNames = Store.loadHistory(context).map { it.filename }.toSet()
            val done = Store.doneIds()
            val stems = LinkedHashSet<String>()
            for (f in files) {
                if (isFragOrMeta(f.name) || f.length() == 0L) continue
                val isTrack = trackRegex.matches(f.name.removeSuffix(".part"))
                val isPartial = f.name.endsWith(".part")
                if (!isTrack && !isPartial) continue
                stems.add(stemOf(f.name))
            }
            for (stem in stems) {
                if (stem.isBlank()) continue
                val vid = videoIdOf(stem)
                if (vid != null && vid in active) continue
                if (vid != null && done.contains(vid)) continue
                if (historyNames.any { it == stem || it.startsWith("$stem.") }) continue

                var endedConfirmed = false
                if (vid != null) {
                    val live = try {
                        YtBridge.checkLive(
                            "https://www.youtube.com/watch?v=$vid",
                            jsRuntimePath(context)
                        )
                    } catch (e: Exception) {
                        LiveInfo(error = e.message ?: "exception")
                    }
                    if (live.isLive && (live.id.isBlank() || live.id == vid)) {
                        // Le live tourne toujours : on garde .part + .ytdl
                        // pour que yt-dlp reprenne au dernier fragment au
                        // prochain cycle au lieu de finaliser/marquer termine.
                        val partial = files.filter { it.name.startsWith("$stem") && !isFragOrMeta(it.name) }
                            .maxByOrNull { it.length() }
                        LiveCapBus.log(
                            "Live toujours en cours après arrêt de l'app : reprise du partiel conservé " +
                                "(${partial?.let { sizeLabel(it.length()) } ?: "?"})",
                            context
                        )
                        continue
                    }
                    endedConfirmed = live.error.isBlank() && !live.isLive && live.id.isNotBlank()
                    if (!endedConfirmed) {
                        LiveCapBus.log(
                            "Fin du live non confirmée (${live.error.ifBlank { "réponse incomplète" }}) : " +
                                "partiel récupéré sans marquer le live comme terminé",
                            context
                        )
                    }
                }
                finalizeStem(
                    context, dir, stem, null, null,
                    "Enregistrement interrompu", markDone = endedConfirmed
                )
            }
        } catch (e: Exception) {
            LiveCapBus.log("Récupération des enregistrements impossible : ${e.message}", context)
        }
    }

    /**
     * Finalise le stem donne (pistes video+audio -> remux MP4, ou fichier
     * audio principal .part -> fichier final), le copie dans
     * Telechargements/LiveCap, l'ajoute a l'historique et nettoie les
     * fragments temporaires. Retourne false sans rien supprimer en cas d'echec.
     */
    @Synchronized
    fun finalizeStem(
        context: Context,
        dir: File,
        stem: String,
        title: String?,
        durationSec: Long?,
        logPrefix: String = "Enregistrement finalisé",
        markDone: Boolean = true
    ): Boolean {
        val files = dir.listFiles()?.filter { it.isFile } ?: return false
        val clean = files.filter { !isFragOrMeta(it.name) && it.length() > 0 }
        val vTracks = clean.filter { it.name.startsWith("${stem}_video.") }
        val aTracks = clean.filter { it.name.startsWith("${stem}_audio.") }
        val mains = clean.filter {
            it.name.startsWith("$stem.") &&
                !it.name.startsWith("${stem}_video.") &&
                !it.name.startsWith("${stem}_audio.")
        }
        var finalFile: File? = null
        var kind = "audio"
        if (vTracks.isNotEmpty() && aTracks.isNotEmpty()) {
            val v = vTracks.maxByOrNull { it.length() }!!
            val a = aTracks.maxByOrNull { it.length() }!!
            val out = File(dir, "$stem.mp4")
            // Toujours refaire le remux depuis les pistes : un ancien MP4
            // laisse par un crash peut etre tronque.
            if (!remuxMp4(v, a, out)) return false
            finalFile = out
            kind = "video"
        } else if (mains.isNotEmpty()) {
            val main = mains.maxByOrNull { it.length() }!!
            finalFile = finalizeMain(dir, main) ?: return false
            kind = if (finalFile.extension.equals("mp4", true)) "video" else "audio"
        } else if (vTracks.isNotEmpty() || aTracks.isNotEmpty()) {
            // Une seule piste disponible : on livre quand meme pour ne rien perdre.
            val track = (vTracks + aTracks).maxByOrNull { it.length() } ?: return false
            finalFile = finalizeMain(dir, track) ?: return false
            kind = if (vTracks.isNotEmpty()) "video" else "audio"
        }
        val f = finalFile ?: return false
        if (!f.exists() || f.length() == 0L) return false

        val realDuration = durationSec ?: mediaDurationSec(f)
        val uri = copyToDownloads(context, f, kind)
        Store.appendHistory(
            context,
            HistoryRecord(
                filename = f.name,
                kind = kind,
                size = f.length(),
                durationSec = realDuration,
                finishedAt = System.currentTimeMillis(),
                downloadsUri = uri,
                title = title
            )
        )
        val vid = videoIdOf(stem)
        if (vid != null && markDone) Store.markDone(vid)
        LiveCapBus.log(
            "$logPrefix : ${f.name} (${sizeLabel(f.length())}, durée " +
                "${realDuration?.let { fmtDuration(it) } ?: "?"}, " +
                "copie=${if (uri != null) "Téléchargements/LiveCap" else "dossier app"})",
            context
        )

        // Nettoyage des fragments/pistes temporaires une fois le fichier livre.
        for (tmp in files) {
            if (tmp.absolutePath != f.absolutePath && tmp.name.startsWith(stem)) {
                try {
                    tmp.delete()
                } catch (_: Exception) {
                }
            }
        }
        return true
    }

    private fun finalizeMain(dir: File, main: File): File? {
        val target = File(dir, main.name.removeSuffix(".part"))
        if (main == target) return target
        if (target.exists()) target.delete()
        if (main.renameTo(target)) return target
        return try {
            main.copyTo(target, overwrite = true)
            main.delete()
            target
        } catch (_: Exception) {
            null
        }
    }

    private fun copyToDownloads(context: Context, file: File, kind: String): String? {
        try {
            val resolver = context.contentResolver
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, file.name)
                put(
                    MediaStore.MediaColumns.MIME_TYPE,
                    when {
                        kind == "video" -> "video/mp4"
                        file.extension.equals("mp3", true) -> "audio/mpeg"
                        else -> "audio/mp4"
                    }
                )
                put(MediaStore.MediaColumns.RELATIVE_PATH, "Download/LiveCap/")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            }
            val uri = resolver.insert(
                MediaStore.Downloads.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY), values
            ) ?: return null
            try {
                val out = resolver.openOutputStream(uri)
                    ?: throw IllegalStateException("flux de sortie nul")
                out.use { os -> file.inputStream().use { it.copyTo(os) } }
                val done = ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }
                resolver.update(uri, done, null, null)
                return uri.toString()
            } catch (e: Exception) {
                try {
                    resolver.delete(uri, null, null)
                } catch (_: Exception) {
                }
                throw e
            }
        } catch (e: Exception) {
            LiveCapBus.log(
                "Copie vers Téléchargements impossible : ${e.message} (fichier conservé dans le dossier de l'app)",
                context
            )
            return null
        }
    }
}
