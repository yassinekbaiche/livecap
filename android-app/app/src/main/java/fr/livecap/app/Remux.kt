package fr.livecap.app

import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import java.io.File
import java.nio.ByteBuffer

private class TrackSrc(
    val extractor: MediaExtractor,
    val mimePrefix: String,
    val buffer: ByteBuffer
) {
    var muxTrack = -1
    var firstTimeUs: Long = -1
    var curSize = -1
    var curTimeUs = 0L

    fun loadCurrent(): Boolean {
        val size = extractor.readSampleData(buffer, 0)
        if (size < 0) {
            curSize = -1
            return false
        }
        val t = extractor.sampleTime
        if (firstTimeUs < 0) firstTimeUs = t
        curSize = size
        curTimeUs = (t - firstTimeUs).coerceAtLeast(0)
        return true
    }

    /** Passe au sample suivant (indispensable : readSampleData relit le courant). */
    fun moveNext(): Boolean {
        extractor.advance()
        return loadCurrent()
    }
}

private fun findTrack(extractor: MediaExtractor, mimePrefix: String): Int {
    for (i in 0 until extractor.trackCount) {
        val mime = extractor.getTrackFormat(i).getString(MediaFormat.KEY_MIME) ?: continue
        if (mime.startsWith(mimePrefix)) return i
    }
    return -1
}

/**
 * Fusionne (remux, sans re-encodage) une piste video seule et une piste audio
 * seule dans un MP4, via MediaMuxer. Remplace le merge ffmpeg de yt-dlp,
 * absent de l'APK. Les samples sont ecrits par ordre de timestamp croissant.
 */
fun remuxMp4(videoFile: File, audioFile: File, output: File): Boolean {
    val vEx = MediaExtractor()
    val aEx = MediaExtractor()
    var muxer: MediaMuxer? = null
    var started = false
    var done = false
    // Remux atomique : on ecrit dans un fichier temporaire puis on renomme.
    // Un crash pendant le remux laisse un .tmp (ignore) au lieu d'un MP4
    // tronque qui serait pris pour un fichier valide au redemarrage.
    val tmp = File(output.parentFile, output.name + ".tmp")
    try {
        try {
            if (tmp.exists()) tmp.delete()
            if (output.exists()) output.delete()
        } catch (_: Exception) {
        }
        vEx.setDataSource(videoFile.absolutePath)
        aEx.setDataSource(audioFile.absolutePath)
        val vTrack = findTrack(vEx, "video/")
        val aTrack = findTrack(aEx, "audio/")
        if (vTrack < 0 || aTrack < 0) {
            LiveCapBus.log("Fusion MP4 impossible : piste vidéo=$vTrack audio=$aTrack", null)
            return false
        }

        fun bufferFor(format: MediaFormat): ByteBuffer {
            val cap = if (format.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) {
                format.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE)
            } else {
                8 * 1024 * 1024
            }
            return ByteBuffer.allocate(cap.coerceAtLeast(64 * 1024))
        }

        val vSrc = TrackSrc(vEx, "video/", bufferFor(vEx.getTrackFormat(vTrack)))
        val aSrc = TrackSrc(aEx, "audio/", bufferFor(aEx.getTrackFormat(aTrack)))

        muxer = MediaMuxer(tmp.absolutePath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
        vSrc.muxTrack = muxer.addTrack(vEx.getTrackFormat(vTrack))
        aSrc.muxTrack = muxer.addTrack(aEx.getTrackFormat(aTrack))
        vEx.selectTrack(vTrack)
        aEx.selectTrack(aTrack)
        muxer.start()
        started = true

        vSrc.loadCurrent()
        aSrc.loadCurrent()
        var samples = 0L
        while (vSrc.curSize >= 0 || aSrc.curSize >= 0) {
            val src = when {
                aSrc.curSize < 0 -> vSrc
                vSrc.curSize < 0 -> aSrc
                vSrc.curTimeUs <= aSrc.curTimeUs -> vSrc
                else -> aSrc
            }
            val info = MediaCodec.BufferInfo().apply {
                offset = 0
                size = src.curSize
                presentationTimeUs = src.curTimeUs
                flags = src.extractor.sampleFlags
            }
            muxer.writeSampleData(src.muxTrack, src.buffer, info)
            samples++
            src.moveNext()
        }
        // stop() ecrit l'index final : obligatoire AVANT de verifier le fichier.
        muxer.stop()
        started = false
        muxer.release()
        muxer = null
        if (!tmp.exists() || tmp.length() <= 0L) return false
        if (output.exists()) output.delete()
        if (!tmp.renameTo(output)) {
            tmp.copyTo(output, overwrite = true)
            tmp.delete()
        }
        done = output.exists() && output.length() > 0
        LiveCapBus.log("Fusion MP4 : $samples samples écrits", null)
        return done
    } catch (e: Exception) {
        LiveCapBus.log("Fusion MP4 impossible : ${e.message}", null)
        return false
    } finally {
        try {
            if (started) muxer?.stop()
        } catch (_: Exception) {
        }
        try {
            muxer?.release()
        } catch (_: Exception) {
        }
        if (!done) {
            try {
                if (tmp.exists()) tmp.delete()
            } catch (_: Exception) {
            }
        }
        try {
            vEx.release()
        } catch (_: Exception) {
        }
        try {
            aEx.release()
        } catch (_: Exception) {
        }
    }
}
