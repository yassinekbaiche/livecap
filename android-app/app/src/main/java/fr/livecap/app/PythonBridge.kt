package fr.livecap.app

import com.chaquo.python.Python
import org.json.JSONObject

data class LiveInfo(
    val isLive: Boolean = false,
    val id: String = "",
    val channel: String = "",
    val releaseTs: Long = 0,
    val title: String = "",
    val error: String = ""
)

data class DownloadResult(
    val status: String = "error", // done | done_remux | paused | stopped | stopped_remux | error
    val filename: String = "",
    val videoFilename: String = "",
    val audioFilename: String = "",
    val durationSec: Long? = null,
    val title: String = "",
    val error: String = "",
    val stopReason: String = "",
    val logTail: String = "",
    val attempts: Int = 0,
    val videoFragments: Long = 0,
    val audioFragments: Long = 0
)

class DownloadControl {
    @Volatile var pauseRequested = false
    @Volatile var stopRequested = false
    fun isPauseRequested(): Boolean = pauseRequested
    fun isStopRequested(): Boolean = stopRequested
}

class ProgressReporter(
    private val cb: (percent: Double, downloaded: Long, total: Long, speed: Double) -> Unit,
    private val logCb: (String) -> Unit = {}
) {
    fun onProgress(percent: Double, downloaded: Long, total: Long, speed: Double) {
        cb(percent, downloaded, total, speed)
    }

    /** Messages de diagnostic envoye par Python (coupure, reprise, format...). */
    fun onLog(message: String) {
        try {
            logCb(message)
        } catch (_: Exception) {
        }
    }
}

/** Tous les appels Python sont serialises sur un seul verrou. */
object YtBridge {
    private val lock = Any()

    fun checkLive(url: String, jsRuntimePath: String = ""): LiveInfo {
        synchronized(lock) {
            val raw = Python.getInstance().getModule("yt")
                .callAttr("check_live", url, jsRuntimePath).toString()
            val o = JSONObject(raw)
            return LiveInfo(
                isLive = o.optBoolean("is_live"),
                id = o.optString("id"),
                channel = o.optString("channel"),
                releaseTs = o.optLong("release_ts"),
                title = o.optString("title"),
                error = o.optString("error")
            )
        }
    }

    fun download(
        url: String,
        outTmpl: String,
        height: Int,
        mode: String,
        control: DownloadControl,
        reporter: ProgressReporter,
        jsRuntimePath: String = "",
        bitrate: Int = 0,
        liveExpected: Boolean = false
    ): DownloadResult {
        synchronized(lock) {
            val raw = Python.getInstance().getModule("yt")
                .callAttr(
                    "download", url, outTmpl, height, mode, reporter, control,
                    jsRuntimePath, bitrate, liveExpected
                )
                .toString()
            val o = JSONObject(raw)
            return DownloadResult(
                status = o.optString("status", "error"),
                filename = o.optString("filename"),
                videoFilename = o.optString("video_filename"),
                audioFilename = o.optString("audio_filename"),
                durationSec = if (o.has("duration") && !o.isNull("duration")) o.optLong("duration") else null,
                title = o.optString("title"),
                error = o.optString("error"),
                stopReason = o.optString("stop_reason"),
                logTail = o.optString("log_tail"),
                attempts = o.optInt("attempts"),
                videoFragments = o.optLong("video_fragments"),
                audioFragments = o.optLong("audio_fragments")
            )
        }
    }
}
