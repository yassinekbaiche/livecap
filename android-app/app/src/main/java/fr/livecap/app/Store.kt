package fr.livecap.app

import android.content.Context
import android.content.SharedPreferences
import kotlinx.coroutines.flow.MutableStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

data class Channel(val id: String, val label: String)

data class HistoryRecord(
    val filename: String,
    val kind: String,
    val size: Long,
    val durationSec: Long?,
    val finishedAt: Long,
    val downloadsUri: String?,
    val title: String?
)

data class ServiceUiState(
    val running: Boolean = false,
    val downloading: Boolean = false,
    val paused: Boolean = false,
    val channelName: String = "",
    val videoTitle: String = "",
    val currentFile: String = "",
    val downloadedBytes: Long = 0,
    val totalBytes: Long = 0,
    val speed: Double = 0.0,
    val percent: Double = 0.0,
    val downloadedDurSec: Long = 0,
    val liveElapsedSec: Long = 0,
    val thumbVideoId: String = "",
    val logLines: List<String> = emptyList()
)

object LiveCapBus {
    val state = MutableStateFlow(ServiceUiState())

    fun update(transform: (ServiceUiState) -> ServiceUiState) {
        synchronized(this) {
            state.value = transform(state.value)
        }
    }

    private fun stamp(): String =
        "[${SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.getDefault()).format(Date())}]"

    /** Recharge le journal persistant (filesDir/livecap.log) au demarrage. */
    fun loadFromDisk(context: Context) {
        try {
            val logFile = File(context.filesDir, "livecap.log")
            if (!logFile.exists()) return
            val lines = logFile.readLines().filter { it.isNotBlank() }.takeLast(300)
            if (lines.isNotEmpty()) {
                update { it.copy(logLines = lines) }
            }
        } catch (_: Exception) {
        }
    }

    fun log(msg: String, context: Context? = null) {
        val clean = msg.replace("\r", " ").replace("\n", " ").trim()
        val line = "${stamp()} $clean"
        val ctx = context ?: Store.appContext
        synchronized(this) {
            state.value = state.value.copy(logLines = (state.value.logLines + line).takeLast(300))
            if (ctx != null) {
                try {
                    val logFile = File(ctx.filesDir, "livecap.log")
                    // Rotation simple : au-dela de ~300 Ko on ne garde que la
                    // moitie recente (coupee sur un debut de ligne).
                    if (logFile.exists() && logFile.length() > 300_000L) {
                        val data = logFile.readBytes()
                        val cut = (data.size - 150_000).coerceAtLeast(0)
                        var start = cut
                        while (start < data.size && data[start] != '\n'.code.toByte()) start++
                        if (start < data.size) start++
                        logFile.writeBytes(data.copyOfRange(start, data.size))
                    }
                    logFile.appendText("$line\n")
                } catch (_: Exception) {
                }
            }
        }
    }
}

object Store {
    var appContext: Context? = null
        private set

    private lateinit var prefs: SharedPreferences

    fun init(context: Context) {
        if (appContext != null) return
        appContext = context.applicationContext
        prefs = context.applicationContext.getSharedPreferences("livecap", Context.MODE_PRIVATE)
    }

    fun downloadDir(context: Context): File {
        val base = context.getExternalFilesDir(null) ?: context.filesDir
        return File(base, "LiveCap").apply { mkdirs() }
    }

    // ------------------------------------------------------------ reglages
    var format: String
        get() = prefs.getString("format", "audio") ?: "audio"
        set(v) = prefs.edit().putString("format", v).apply()

    var height: Int
        get() = prefs.getInt("height", 1080)
        set(v) = prefs.edit().putInt("height", v).apply()

    /** Plafond bitrate audio en kbps, 0 = automatique (meilleure piste). */
    var audioBitrate: Int
        get() = prefs.getInt("audio_bitrate", 0)
        set(v) = prefs.edit().putInt("audio_bitrate", v).apply()

    var checkIntervalSec: Int
        get() = prefs.getInt("check_interval", 600)
        set(v) = prefs.edit().putInt("check_interval", v).apply()

    var autoWatch: Boolean
        get() = prefs.getBoolean("auto_watch", true)
        set(v) = prefs.edit().putBoolean("auto_watch", v).apply()

    var liveNotify: Boolean
        get() = prefs.getBoolean("live_notify", true)
        set(v) = prefs.edit().putBoolean("live_notify", v).apply()

    var cleanup: Boolean
        get() = prefs.getBoolean("cleanup", true)
        set(v) = prefs.edit().putBoolean("cleanup", v).apply()

    // ------------------------------------------------------------ chaines
    fun loadChannels(): MutableList<Channel> {
        val raw = prefs.getString("channels_json", null) ?: return mutableListOf()
        val out = mutableListOf<Channel>()
        try {
            val arr = JSONArray(raw)
            for (i in 0 until arr.length()) {
                val o = arr.getJSONObject(i)
                out.add(Channel(o.optString("id"), o.optString("label")))
            }
        } catch (_: Exception) {
        }
        return out
    }

    fun saveChannels(channels: List<Channel>) {
        val arr = JSONArray()
        channels.forEach { arr.put(JSONObject().put("id", it.id).put("label", it.label)) }
        prefs.edit().putString("channels_json", arr.toString()).apply()
    }

    fun channelLiveUrl(raw: String): String {
        val v = raw.trim()
        return when {
            v.startsWith("http") -> if (v.trimEnd('/').endsWith("/live")) v else v.trimEnd('/') + "/live"
            v.startsWith("@") -> "https://www.youtube.com/$v/live"
            v.startsWith("UC") -> "https://www.youtube.com/channel/$v/live"
            else -> "https://www.youtube.com/@$v/live"
        }
    }

    // ------------------------------------------------------------ ids deja traites
    fun doneIds(): MutableSet<String> =
        (prefs.getStringSet("done_ids", emptySet()) ?: emptySet()).toMutableSet()

    fun markDone(id: String) {
        val s = doneIds()
        if (s.add(id)) prefs.edit().putStringSet("done_ids", s).apply()
    }

    fun unmarkDone(id: String) {
        val s = doneIds()
        if (s.remove(id)) prefs.edit().putStringSet("done_ids", s).apply()
    }

    /**
     * Un enregistrement interrompu a pu etre finalise en "sauvetage" par
     * Recovery (titre vide) alors que le live etait encore en cours. Dans ce
     * cas l'id ne doit pas rester dans done_ids : le live doit pouvoir etre
     * detecte/relance au cycle suivant.
     */
    fun wasInterruptedRecovery(context: Context, videoId: String): Boolean =
        loadHistory(context).any {
            it.filename.contains("_live_$videoId") && it.title.isNullOrBlank()
        }

    // ------------------------------------------------------------ historique
    private fun historyFile(context: Context): File = File(context.filesDir, "history.json")

    fun loadHistory(context: Context): List<HistoryRecord> {
        val f = historyFile(context)
        if (!f.exists()) return emptyList()
        val out = mutableListOf<HistoryRecord>()
        try {
            val arr = JSONArray(f.readText())
            for (i in 0 until arr.length()) {
                val o = arr.getJSONObject(i)
                out.add(
                    HistoryRecord(
                        filename = o.optString("filename"),
                        kind = o.optString("kind"),
                        size = o.optLong("size"),
                        durationSec = if (o.has("duration") && !o.isNull("duration")) o.optLong("duration") else null,
                        finishedAt = o.optLong("finishedAt"),
                        downloadsUri = if (o.has("downloadsUri") && !o.isNull("downloadsUri")) o.optString("downloadsUri") else null,
                        title = o.optString("title")
                    )
                )
            }
        } catch (_: Exception) {
        }
        return out.sortedByDescending { it.finishedAt }
    }

    fun appendHistory(context: Context, record: HistoryRecord) {
        try {
            val list = loadHistory(context).toMutableList()
            list.add(0, record)
            val arr = JSONArray()
            list.forEach { r ->
                arr.put(
                    JSONObject()
                        .put("filename", r.filename)
                        .put("kind", r.kind)
                        .put("size", r.size)
                        .put("duration", r.durationSec ?: JSONObject.NULL)
                        .put("finishedAt", r.finishedAt)
                        .put("downloadsUri", r.downloadsUri ?: JSONObject.NULL)
                        .put("title", r.title ?: "")
                )
            }
            historyFile(context).writeText(arr.toString())
        } catch (_: Exception) {
        }
    }

    fun removeHistory(context: Context, filename: String) {
        try {
            val list = loadHistory(context).filter { it.filename != filename }
            val arr = JSONArray()
            list.forEach { r ->
                arr.put(
                    JSONObject()
                        .put("filename", r.filename)
                        .put("kind", r.kind)
                        .put("size", r.size)
                        .put("duration", r.durationSec ?: JSONObject.NULL)
                        .put("finishedAt", r.finishedAt)
                        .put("downloadsUri", r.downloadsUri ?: JSONObject.NULL)
                        .put("title", r.title ?: "")
                )
            }
            historyFile(context).writeText(arr.toString())
        } catch (_: Exception) {
        }
    }

    fun saveHistory(context: Context, records: List<HistoryRecord>) {
        try {
            val arr = JSONArray()
            records.forEach { r ->
                arr.put(
                    JSONObject()
                        .put("filename", r.filename)
                        .put("kind", r.kind)
                        .put("size", r.size)
                        .put("duration", r.durationSec ?: JSONObject.NULL)
                        .put("finishedAt", r.finishedAt)
                        .put("downloadsUri", r.downloadsUri ?: JSONObject.NULL)
                        .put("title", r.title ?: "")
                )
            }
            historyFile(context).writeText(arr.toString())
        } catch (_: Exception) {
        }
    }
}

fun fmtDuration(seconds: Long): String {
    val s = seconds.coerceAtLeast(0)
    val h = s / 3600
    val m = (s % 3600) / 60
    val sec = s % 60
    return if (h > 0) "%d:%02d:%02d".format(h, m, sec) else "%02d:%02d".format(m, sec)
}
