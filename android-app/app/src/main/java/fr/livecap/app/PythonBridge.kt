package fr.livecap.app

import com.chaquo.python.Python
import org.json.JSONObject

data class LiveInfo(
    val isLive: Boolean = false,
    val id: String = "",
    val channel: String = "",
    val releaseTs: Long = 0,
    val title: String = ""
)

data class DownloadResult(
    val status: String = "error", // done | done_remux | paused | stopped | error
    val filename: String = "",
    val videoFilename: String = "",
    val audioFilename: String = "",
    val durationSec: Long? = null,
    val title: String = "",
    val error: String = ""
)

class DownloadControl {
    @Volatile var pauseRequested = false
    @Volatile var stopRequested = false
    fun isPauseRequested(): Boolean = pauseRequested
    fun isStopRequested(): Boolean = stopRequested
}

class ProgressReporter(
    private val cb: (percent: Double, downloaded: Long, total: Long, speed: Double) -> Unit
) {
    fun onProgress(percent: Double, downloaded: Long, total: Long, speed: Double) {
        cb(percent, downloaded, total, speed)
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
                title = o.optString("title")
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
        bitrate: Int = 0
    ): DownloadResult {
        synchronized(lock) {
            val raw = Python.getInstance().getModule("yt")
                .callAttr("download", url, outTmpl, height, mode, reporter, control, jsRuntimePath, bitrate)
                .toString()
            val o = JSONObject(raw)
            return DownloadResult(
                status = o.optString("status", "error"),
                filename = o.optString("filename"),
                videoFilename = o.optString("video_filename"),
                audioFilename = o.optString("audio_filename"),
                durationSec = if (o.has("duration") && !o.isNull("duration")) o.optLong("duration") else null,
                title = o.optString("title"),
                error = o.optString("error")
            )
        }
    }
}
