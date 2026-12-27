package fr.livecap.app

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.MediaStore
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.wrapContentWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Checkbox
import androidx.compose.material3.FilterChip
import androidx.compose.material3.FilterChipDefaults
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.ScrollableTabRow
import androidx.compose.material3.Tab
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.MutableState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

private val BgDark = Color(0xFF101B27)
private val CardDark = Color(0xFF1A2B3D)
private val LineDark = Color(0xFF2B4054)
private val Red = Color(0xFFD92B2B)
private val Teal = Color(0xFF1FB6B2)
private val Green = Color(0xFF1E9E57)

class MainActivity : ComponentActivity() {
    /** Lien reçu par « Partager → LiveCap » : pré-remplit le champ, sans lancer. */
    private val sharedUrl = mutableStateOf("")

    private fun readSharedUrl(intent: Intent?) {
        if (intent?.action != Intent.ACTION_SEND) return
        val text = intent.getStringExtra(Intent.EXTRA_TEXT).orEmpty()
        Regex("https?://(www\\.|m\\.)?(youtube\\.com|youtu\\.be)/\\S+").find(text)
            ?.let { sharedUrl.value = it.value }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        readSharedUrl(intent)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        Store.init(this)
        if (savedInstanceState == null) readSharedUrl(intent)
        if (savedInstanceState == null && Store.autoWatch && Store.loadChannels().isNotEmpty()) {
            try {
                ContextCompat.startForegroundService(this, LiveService.startIntent(this))
            } catch (e: Exception) {
                LiveCapBus.log("Démarrage automatique impossible : ${e.message}", this)
            }
        }
        // Filet de securite : si Android tue l'app (batterie), un controle
        // periodique relance la surveillance quand elle est demandee.
        try {
            val req = PeriodicWorkRequestBuilder<LiveCheckWorker>(15, TimeUnit.MINUTES).build()
            WorkManager.getInstance(this).enqueueUniquePeriodicWork(
                "livecap-watchdog", ExistingPeriodicWorkPolicy.KEEP, req
            )
        } catch (_: Exception) {
        }
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 42)
        }
        setContent { LiveCapRoot(sharedUrl) }
    }
}

private fun jsRuntimePath(context: Context): String =
    File(context.applicationInfo.nativeLibraryDir, "libqjs.so")
        .takeIf { it.exists() }?.absolutePath.orEmpty()

private fun sendAction(context: Context, action: String, url: String? = null) {
    val intent = Intent(context, LiveService::class.java).setAction(action)
    if (url != null) intent.putExtra(LiveService.EXTRA_URL, url)
    try {
        when (action) {
            LiveService.ACTION_START, LiveService.ACTION_MANUAL ->
                ContextCompat.startForegroundService(context, intent)
            else -> context.startService(intent)
        }
    } catch (e: Exception) {
        LiveCapBus.log("Action impossible ($action) : ${e.message}", context)
    }
}

@Composable
private fun rememberBitmap(url: String?): Bitmap? {
    val state = produceState<Bitmap?>(initialValue = null, url) {
        if (url.isNullOrBlank()) {
            value = null
        } else {
            value = withContext(Dispatchers.IO) {
                var bmp: Bitmap? = null
                var u: URL? = URL(url)
                var tries = 0
                while (bmp == null && u != null && tries < 2) {
                    try {
                        val conn = u.openConnection() as HttpURLConnection
                        conn.connectTimeout = 15000
                        conn.readTimeout = 20000
                        conn.inputStream.use { bmp = BitmapFactory.decodeStream(it) }
                        conn.disconnect()
                    } catch (_: Exception) {
                        bmp = null
                    }
                    tries++
                    u = if (tries == 1 && url.contains("maxresdefault")) {
                        URL(url.replace("maxresdefault", "hqdefault"))
                    } else null
                }
                bmp
            }
        }
    }
    return state.value
}

@Composable
private fun rememberChannelAvatar(channelId: String?): Bitmap? {
    val state = produceState<Bitmap?>(initialValue = null, channelId) {
        value = withContext(Dispatchers.IO) {
            if (channelId.isNullOrBlank()) {
                null
            } else {
                try {
                    val pageUrl = Store.channelLiveUrl(channelId).removeSuffix("/live")
                    val html = (URL(pageUrl).openConnection() as HttpURLConnection).apply {
                        setRequestProperty("User-Agent", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36")
                        connectTimeout = 15000
                        readTimeout = 20000
                    }.inputStream.bufferedReader().use { it.readText() }
                    val urls = Regex("""https://yt3\.googleusercontent\.com/[A-Za-z0-9_=\-]+""")
                        .findAll(html).map { it.value }.toList()
                    val chosen = urls.firstOrNull { it.contains("=s160") } ?: urls.firstOrNull()
                    if (chosen == null) null else try {
                        (URL(chosen).openConnection() as HttpURLConnection).apply {
                            connectTimeout = 15000
                            readTimeout = 20000
                        }.inputStream.use { BitmapFactory.decodeStream(it) }
                    } catch (_: Exception) {
                        null
                    }
                } catch (_: Exception) {
                    null
                }
            }
        }
    }
    return state.value
}

@Composable
private fun LiveCapRoot(sharedUrl: MutableState<String>) {
    val context = LocalContext.current
    val prefs = remember { context.getSharedPreferences("livecap", Context.MODE_PRIVATE) }
    var dark by remember { mutableStateOf(prefs.getBoolean("theme_dark", true)) }
    val scheme = if (dark) {
        darkColorScheme(primary = Red, background = BgDark, surface = CardDark, outline = LineDark)
    } else {
        lightColorScheme(primary = Red, background = Color(0xFFEDF1F5), surface = Color.White, outline = Color(0xFFD5DEE7))
    }
    MaterialTheme(colorScheme = scheme) {
        Surface(modifier = Modifier.fillMaxSize(), color = MaterialTheme.colorScheme.background) {
            Column(
                modifier = Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()
                    .padding(horizontal = 16.dp, vertical = 10.dp)
            ) {
                Header(dark = dark, onToggleTheme = {
                    dark = !dark
                    prefs.edit().putBoolean("theme_dark", dark).apply()
                })
                Spacer(Modifier.height(8.dp))
                var tab by remember { mutableIntStateOf(0) }
                LaunchedEffect(sharedUrl.value) { if (sharedUrl.value.isNotBlank()) tab = 0 }
                val labels = listOf("Surveillance", "Téléchargements", "Réglages", "Journal")
                ScrollableTabRow(selectedTabIndex = tab, edgePadding = 8.dp) {
                    labels.forEachIndexed { i, text ->
                        Tab(
                            selected = tab == i, onClick = { tab = i },
                            modifier = Modifier.wrapContentWidth(),
                            text = { Text(text, fontSize = 13.sp, maxLines = 1) }
                        )
                    }
                }
                Spacer(Modifier.height(10.dp))
                when (tab) {
                    0 -> SurveillanceTab(sharedUrl, onOpenSettings = { tab = 2 })
                    1 -> DownloadsTab()
                    2 -> SettingsTab()
                    else -> JournalTab()
                }
            }
        }
    }
}

@Composable
private fun Header(dark: Boolean, onToggleTheme: () -> Unit) {
    val context = LocalContext.current
    val state by LiveCapBus.state.collectAsStateWithLifecycle()
    val logo = remember { BitmapFactory.decodeResource(context.resources, R.mipmap.ic_launcher) }
    Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
        if (logo != null) {
            Image(bitmap = logo.asImageBitmap(), contentDescription = null, modifier = Modifier.size(38.dp))
            Spacer(Modifier.width(10.dp))
        }
        Text("LiveCap", fontSize = 20.sp, fontWeight = FontWeight.ExtraBold)
        Spacer(Modifier.weight(1f))
        OutlinedButton(onClick = onToggleTheme) { Text(if (dark) "Mode clair" else "Mode sombre") }
        Spacer(Modifier.width(8.dp))
        val (label, color) = when {
            state.downloading -> "EN DIRECT" to Red
            state.running -> "SURVEILLANCE" to Green
            else -> "ARRÊTÉ" to Color(0xFF8CA0B5)
        }
        Box(
            modifier = Modifier.clip(RoundedCornerShape(50)).background(color)
                .semantics { liveRegion = LiveRegionMode.Polite }
                .padding(horizontal = 14.dp, vertical = 7.dp)
        ) {
            Text(label, color = Color.White, fontSize = 12.sp, fontWeight = FontWeight.ExtraBold)
        }
    }
}

@Composable
private fun CardBox(content: @Composable () -> Unit) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
        shape = RoundedCornerShape(16.dp)
    ) {
        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            content()
        }
    }
}

@Composable
private fun SurveillanceTab(sharedUrl: MutableState<String>, onOpenSettings: () -> Unit) {
    val context = LocalContext.current
    val state by LiveCapBus.state.collectAsStateWithLifecycle()
    var showStopConfirm by remember { mutableStateOf(false) }
    var urlText by remember { mutableStateOf("") }
    val notifLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { }

    fun ensureNotifPermission() {
        if (Build.VERSION.SDK_INT >= 33 &&
            context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            notifLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    LaunchedEffect(sharedUrl.value) {
        if (sharedUrl.value.isNotBlank()) {
            urlText = sharedUrl.value
            sharedUrl.value = ""
        }
    }

    val channels = remember { Store.loadChannels() }
    val activeChannel = if (state.downloading || state.paused) {
        channels.firstOrNull { it.label == state.channelName || it.id == state.channelName }
    } else null
    val channelLabel = if ((state.downloading || state.paused) && state.channelName.isNotBlank()) {
        state.channelName
    } else {
        channels.firstOrNull()?.label ?: "Aucune chaîne"
    }
    val thumbUrl = if (state.thumbVideoId.isNotBlank()) {
        "https://i.ytimg.com/vi/${state.thumbVideoId}/maxresdefault.jpg"
    } else null
    val thumb = rememberBitmap(thumbUrl)
    val avatar = rememberChannelAvatar((activeChannel ?: channels.firstOrNull())?.id)

    Column(
        modifier = Modifier.fillMaxSize().verticalScroll(rememberScrollState()),
        verticalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        CardBox {
            Row(verticalAlignment = Alignment.Top) {
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    val isStop = state.running || state.downloading || state.paused
                    Box(
                        modifier = Modifier.size(120.dp)
                            .clip(if (isStop) RoundedCornerShape(28.dp) else CircleShape)
                            .background(
                                if (isStop) Brush.linearGradient(listOf(Color(0xFF2B4054), Color(0xFF16202E)))
                                else Brush.linearGradient(listOf(Color(0xFFE84545), Color(0xFFC81E1E)))
                            )
                            .semantics {
                                role = Role.Button
                                contentDescription = when {
                                    state.downloading -> "Arrêter l'enregistrement en cours"
                                    isStop -> "Arrêter la surveillance"
                                    else -> "Démarrer la surveillance et l'enregistrement des lives"
                                }
                            }
                            .clickable {
                                ensureNotifPermission()
                                if (isStop) {
                                    if (state.downloading) showStopConfirm = true
                                    else sendAction(context, LiveService.ACTION_STOP)
                                } else {
                                    sendAction(context, LiveService.ACTION_START)
                                }
                            },
                        contentAlignment = Alignment.Center
                    ) {
                        Text(if (isStop) "STOP" else "REC", color = Color.White, fontSize = 24.sp, fontWeight = FontWeight.ExtraBold)
                    }
                    if (state.downloading || state.paused) {
                        Spacer(Modifier.height(8.dp))
                        OutlinedButton(
                            onClick = {
                                sendAction(context, if (state.paused && !state.downloading) LiveService.ACTION_RESUME else LiveService.ACTION_PAUSE)
                            },
                            modifier = Modifier.width(120.dp)
                        ) { Text(if (state.paused && !state.downloading) "Reprendre" else "Pause") }
                    }
                }
                Spacer(Modifier.width(16.dp))
                Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        if (channels.isNotEmpty()) {
                            if (avatar != null) {
                                Image(
                                    bitmap = avatar.asImageBitmap(), contentDescription = "Logo de la chaîne",
                                    modifier = Modifier.size(40.dp).clip(CircleShape),
                                    contentScale = ContentScale.Crop
                                )
                            } else {
                                Box(
                                    modifier = Modifier.size(40.dp).clip(CircleShape).background(Color(0xFF14919B)),
                                    contentAlignment = Alignment.Center
                                ) {
                                    val initials = channelLabel.split(Regex("\\s+"))
                                        .filter { it.isNotBlank() }.take(2)
                                        .joinToString("") { it.first().uppercase() }.ifBlank { "?" }
                                    Text(initials, color = Color.White, fontWeight = FontWeight.ExtraBold, fontSize = 15.sp)
                                }
                            }
                            Spacer(Modifier.width(10.dp))
                        }
                        if (channels.isNotEmpty()) {
                            Text(
                                channelLabel, fontWeight = FontWeight.Bold,
                                modifier = Modifier.weight(1f), maxLines = 2,
                                overflow = TextOverflow.Ellipsis
                            )
                        } else {
                            Spacer(Modifier.weight(1f))
                            OutlinedButton(onClick = onOpenSettings) { Text("Ajouter une chaîne") }
                        }
                    }
                    Text(
                        when {
                            state.paused && !state.downloading -> "Live en pause"
                            state.downloading -> "Live en téléchargement"
                            state.running -> "En surveillance"
                            else -> "Surveillance arrêtée"
                        },
                        fontSize = 20.sp, fontWeight = FontWeight.ExtraBold
                    )
                    Text(
                        when {
                            state.downloading -> "Ton fichier sera prêt dès la fin du live — même si la VOD est supprimée ensuite."
                            state.running -> "La chaîne est vérifiée régulièrement : le prochain live sera téléchargé dès sa détection."
                            else -> "Appuie sur REC : dès que la chaîne passe en live, l'enregistrement démarre automatiquement."
                        },
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    if (thumb != null) {
                        Image(
                            bitmap = thumb.asImageBitmap(), contentDescription = "Miniature du live",
                            modifier = Modifier.fillMaxWidth().height(105.dp).clip(RoundedCornerShape(12.dp)),
                            contentScale = ContentScale.Crop
                        )
                    }
                    if (state.downloading) {
                        val pct = state.percent
                        if (state.totalBytes > 0) {
                            LinearProgressIndicator(
                                progress = { (pct / 100).toFloat().coerceIn(0f, 1f) },
                                modifier = Modifier.fillMaxWidth()
                            )
                        } else {
                            LinearProgressIndicator(modifier = Modifier.fillMaxWidth())
                        }
                        val lag = state.liveElapsedSec - state.downloadedDurSec
                        val etaText = when {
                            state.downloadedDurSec <= 0 -> ""
                            lag <= 20L -> " · à jour avec le direct"
                            state.speed > 0 && state.downloadedDurSec > 0 -> {
                                val genRate = state.downloadedBytes.toDouble() / state.downloadedDurSec
                                val ratio = if (genRate > 0) state.speed / genRate else 0.0
                                if (ratio > 1.05) " · rattrape le direct dans ~${fmtDuration((lag / (ratio - 1)).toLong())}" else ""
                            }
                            else -> ""
                        }
                        Text(
                            "${"%.1f".format(state.downloadedBytes / 1e6)} Mo · " +
                                "${fmtDuration(state.downloadedDurSec)} téléchargées" +
                                (if (state.liveElapsedSec > 0) " / ${fmtDuration(state.liveElapsedSec)} en live" else "") +
                                (if (state.totalBytes > 0) " (${pct.toInt()} %)" else "") +
                                (if (state.speed > 0) " · ${"%.2f".format(state.speed / 1e6)} Mo/s$etaText" else etaText),
                            fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant,
                            modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite }
                        )
                    }
                }
            }
        }

        CardBox {
            var fmt by remember { mutableStateOf(Store.format) }
            var height by remember { mutableIntStateOf(Store.height) }
            var bitrate by remember { mutableIntStateOf(Store.audioBitrate) }
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("Format", fontWeight = FontWeight.Bold)
                FilterChip(
                    selected = fmt == "audio", onClick = { fmt = "audio"; Store.format = "audio" },
                    label = { Text("Audio") },
                    colors = FilterChipDefaults.filterChipColors(
                        selectedContainerColor = MaterialTheme.colorScheme.primary,
                        selectedLabelColor = Color.White
                    )
                )
                FilterChip(
                    selected = fmt == "video", onClick = { fmt = "video"; Store.format = "video" },
                    label = { Text("Vidéo MP4") },
                    colors = FilterChipDefaults.filterChipColors(
                        selectedContainerColor = MaterialTheme.colorScheme.primary,
                        selectedLabelColor = Color.White
                    )
                )
                if (fmt == "video") {
                    Text("Qualité max :", fontSize = 13.sp)
                }
            }
            if (fmt == "video") {
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.horizontalScroll(rememberScrollState())) {
                    listOf(144, 240, 360, 480, 720, 1080).forEach { h ->
                        FilterChip(
                            selected = height == h,
                            onClick = { height = h; Store.height = h },
                            label = { Text("${h}p") },
                            colors = FilterChipDefaults.filterChipColors(
                                selectedContainerColor = MaterialTheme.colorScheme.primary,
                                selectedLabelColor = Color.White
                            )
                        )
                    }
                }
            } else {
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.horizontalScroll(rememberScrollState())) {
                    Text("Bitrate max :", fontSize = 13.sp, modifier = Modifier.align(Alignment.CenterVertically))
                    listOf(0, 128, 160, 192, 256, 320).forEach { b ->
                        FilterChip(
                            selected = bitrate == b,
                            onClick = { bitrate = b; Store.audioBitrate = b },
                            label = { Text(if (b == 0) "Auto" else "$b kbps") },
                            colors = FilterChipDefaults.filterChipColors(
                                selectedContainerColor = MaterialTheme.colorScheme.primary,
                                selectedLabelColor = Color.White
                            )
                        )
                    }
                }
                Text(
                    if (bitrate == 0) "Audio seul (M4A, meilleure qualité disponible)"
                    else "Audio seul (M4A, piste source plafonnée à $bitrate kbps)",
                    fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        }

        CardBox {
            Text("Télécharger un lien précis", fontWeight = FontWeight.Bold)
            Text("Colle le lien d'un live, d'une vidéo ou d'une chaîne YouTube.", fontSize = 13.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(
                    value = urlText, onValueChange = { urlText = it },
                    placeholder = { Text("https://www.youtube.com/watch?v=…") },
                    modifier = Modifier.weight(1f), singleLine = true
                )
                Button(
                    onClick = {
                        ensureNotifPermission()
                        sendAction(context, LiveService.ACTION_MANUAL, urlText.trim())
                    },
                    enabled = urlText.isNotBlank() && !state.downloading
                ) { Text("Télécharger") }
            }
            if (state.downloading) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    LinearProgressIndicator(
                        progress = { (state.percent / 100).toFloat().coerceIn(0f, 1f) },
                        modifier = Modifier.weight(1f)
                    )
                    OutlinedButton(onClick = { sendAction(context, LiveService.ACTION_CANCEL) }) { Text("Annuler") }
                }
            }
        }
        Spacer(Modifier.height(8.dp))
    }

    if (showStopConfirm) {
        AlertDialog(
            onDismissRequest = { showStopConfirm = false },
            title = { Text("Arrêter pendant le live ?") },
            text = {
                Text("Un live est toujours en cours. Arrêter maintenant produira un fichier partiel. Pour reprendre plus tard sans repartir de zéro, utilise plutôt Pause.\n\nArrêter quand même ?")
            },
            confirmButton = {
                TextButton(onClick = {
                    showStopConfirm = false
                    sendAction(context, LiveService.ACTION_STOP)
                }) { Text("Arrêter") }
            },
            dismissButton = {
                TextButton(onClick = { showStopConfirm = false }) { Text("Continuer") }
            }
        )
    }
}

@Composable
private fun DownloadsTab() {
    val context = LocalContext.current
    val state by LiveCapBus.state.collectAsStateWithLifecycle()
    var history by remember { mutableStateOf(Store.loadHistory(context)) }
    var toDelete by remember { mutableStateOf<HistoryRecord?>(null) }

    LaunchedEffect(Unit) {
        withContext(Dispatchers.IO) {
            Recovery.recoverOrphans(context)
            migrateOldFiles(context)
        }
        history = Store.loadHistory(context)
    }
    LaunchedEffect(state.downloading) {
        if (!state.downloading) history = Store.loadHistory(context)
    }
    val lifecycleOwner = LocalLifecycleOwner.current
    LifecycleResumeEffect(lifecycleOwner, Unit) {
        history = Store.loadHistory(context)
        onPauseOrDispose { }
    }

    Column(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Text("Fichiers terminés dans Téléchargements/LiveCap", fontWeight = FontWeight.Bold)
        if (state.downloading) {
            CardBox {
                Text("En cours de téléchargement", fontWeight = FontWeight.Bold)
                Text(
                    "Dossier temporaire : ${Store.downloadDir(context).absolutePath}",
                    fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Text(
                    "Le fichier sera copié dans Téléchargements/LiveCap à la fin du téléchargement.",
                    fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        }
        if (history.isEmpty()) {
            CardBox {
                Text("Aucun téléchargement terminé pour le moment.")
                Text(
                    "Lance la surveillance (REC) ou colle un lien dans l'onglet Surveillance : les fichiers terminés apparaîtront ici.",
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        } else {
            LazyColumn(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                items(history, key = { it.filename + it.finishedAt }, contentType = { "history" }) { rec ->
                    Card(
                        modifier = Modifier.fillMaxWidth(),
                        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
                        shape = RoundedCornerShape(14.dp)
                    ) {
                        Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            val dateTxt = SimpleDateFormat("dd/MM HH:mm", Locale.getDefault()).format(Date(rec.finishedAt))
                            Text(
                                "${rec.kind.uppercase()} · ${rec.durationSec?.let { fmtDuration(it) } ?: "?"} · ${"%.1f".format(rec.size / 1e6)} Mo · $dateTxt",
                                fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Text(rec.filename, fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
                            Text(
                                if (rec.downloadsUri != null) "Téléchargements/LiveCap/${rec.filename}"
                                else "Dans l'app : ${Store.downloadDir(context).absolutePath}/${rec.filename}",
                                fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                OutlinedButton(onClick = {
                                    openPublicDownloads(context)
                                }) { Text("Dossier") }
                                Button(onClick = { playFile(context, rec) }) { Text("Lire") }
                                OutlinedButton(onClick = { toDelete = rec }) { Text("Supprimer") }
                            }
                        }
                    }
                }
            }
        }
        Text(
            if (history.isEmpty()) "" else "${history.size} fichier(s) terminé(s).",
            fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant
        )
        OutlinedButton(
            onClick = { openPublicDownloads(context) },
            modifier = Modifier.fillMaxWidth()
        ) { Text("Ouvrir Téléchargements/LiveCap") }
    }

    toDelete?.let { rec ->
        AlertDialog(
            onDismissRequest = { toDelete = null },
            title = { Text("Supprimer le fichier ?") },
            text = { Text("Supprimer définitivement\n${rec.filename}\n(${"%.1f".format(rec.size / 1e6)} Mo) ?") },
            confirmButton = {
                TextButton(onClick = {
                    deleteRecord(context, rec)
                    history = Store.loadHistory(context)
                    toDelete = null
                }) { Text("Supprimer") }
            },
            dismissButton = { TextButton(onClick = { toDelete = null }) { Text("Annuler") } }
        )
    }
}

private fun openPublicDownloads(context: Context) {
    val candidates = listOf(
        Uri.parse("content://com.android.externalstorage.documents/document/primary%3ADownload%2FLiveCap"),
        MediaStore.Downloads.EXTERNAL_CONTENT_URI,
        Uri.parse("content://com.android.externalstorage.documents/document/primary%3ADownload")
    )
    for (data in candidates) {
        try {
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(data, "vnd.android.document/directory")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            context.startActivity(intent)
            return
        } catch (_: Exception) {
        }
    }
    try {
        val dir = Store.downloadDir(context)
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", dir)
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, "resource/folder")
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        context.startActivity(intent)
    } catch (_: Exception) {
    }
}

private fun copyFileToDownloads(context: Context, file: File, kind: String): String? {
    try {
        val resolver = context.contentResolver
        val values = android.content.ContentValues().apply {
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
        )
        if (uri == null) {
            LiveCapBus.log("Copie Téléchargements impossible : insertion MediaStore refusée", context)
            return null
        }
        try {
            val out = resolver.openOutputStream(uri)
                ?: throw IllegalStateException("flux de sortie nul")
            out.use { os -> file.inputStream().use { it.copyTo(os) } }
            val done = android.content.ContentValues().apply {
                put(MediaStore.MediaColumns.IS_PENDING, 0)
            }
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
        LiveCapBus.log("Copie Téléchargements impossible : ${e.message}", context)
        return null
    }
}

/** Recopie dans Téléchargements/LiveCap les anciens fichiers restés dans le dossier de l'app. */
private fun migrateOldFiles(context: Context) {
    val updated = Store.loadHistory(context).toMutableList()
    for (i in updated.indices) {
        val rec = updated[i]
        if (rec.downloadsUri != null) continue
        val f = File(Store.downloadDir(context), rec.filename)
        if (!f.exists()) continue
        val uri = copyFileToDownloads(context, f, rec.kind) ?: continue
        // Sauvegarde immediate apres chaque copie : un crash ne provoque pas
        // de doublon public au prochain lancement.
        updated[i] = rec.copy(downloadsUri = uri)
        Store.saveHistory(context, updated)
        LiveCapBus.log("Ancien fichier copié dans Téléchargements/LiveCap : ${rec.filename}", context)
    }
}

private fun playFile(context: Context, rec: HistoryRecord) {
    try {
        val file = File(Store.downloadDir(context), rec.filename)
        val uri = if (file.exists()) {
            FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", file)
        } else {
            // Le fichier interne a ete nettoye/supprime : on lit directement
            // la copie publique Téléchargements/LiveCap.
            rec.downloadsUri?.let { Uri.parse(it) } ?: return
        }
        val ext = rec.filename.substringAfterLast('.', "").lowercase()
        val mime = when (ext) {
            "mp3" -> "audio/mpeg"
            "m4a" -> "audio/mp4"
            "mp4" -> "video/mp4"
            else -> "*/*"
        }
        val intent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, mime)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        context.startActivity(intent)
    } catch (e: Exception) {
        LiveCapBus.log("Lecture impossible : ${e.message}", context)
    }
}

private fun deleteRecord(context: Context, rec: HistoryRecord) {
    try {
        File(Store.downloadDir(context), rec.filename).delete()
    } catch (_: Exception) {
    }
    try {
        rec.downloadsUri?.let { context.contentResolver.delete(Uri.parse(it), null, null) }
    } catch (_: Exception) {
    }
    Store.removeHistory(context, rec.filename)
    LiveCapBus.log("Fichier supprimé : ${rec.filename}", context)
}

@Composable
private fun SettingsTab() {
    val context = LocalContext.current
    var channels by remember { mutableStateOf(Store.loadChannels()) }
    val scope = rememberCoroutineScope()
    var newChannel by remember { mutableStateOf("") }
    var autoWatch by remember { mutableStateOf(Store.autoWatch) }
    var liveNotify by remember { mutableStateOf(Store.liveNotify) }
    var cleanup by remember { mutableStateOf(Store.cleanup) }
    var interval by remember { mutableIntStateOf(Store.checkIntervalSec) }
    val state by LiveCapBus.state.collectAsStateWithLifecycle()

    Column(
        modifier = Modifier.fillMaxSize().verticalScroll(rememberScrollState()),
        verticalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        CardBox {
            Text("Réglages", fontWeight = FontWeight.Bold, fontSize = 16.sp)
            Text("Vérification des chaînes toutes les :", fontSize = 13.sp)
            Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                listOf(30 to "30 s", 60 to "1 min", 300 to "5 min", 600 to "10 min").forEach { (sec, label) ->
                    FilterChip(
                        selected = interval == sec,
                        onClick = {
                            interval = sec
                            Store.checkIntervalSec = sec
                            LiveCapBus.log("Vérification des chaînes : toutes les $label", context)
                        },
                        label = { Text(label) }
                    )
                }
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Checkbox(checked = liveNotify, onCheckedChange = {
                    liveNotify = it; Store.liveNotify = it
                })
                Text("Notifications (live détecté, fichier prêt, échec)", fontSize = 13.sp)
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Checkbox(checked = autoWatch, onCheckedChange = { checked ->
                    autoWatch = checked
                    Store.autoWatch = checked
                    if (checked && !state.running) {
                        sendAction(context, LiveService.ACTION_START)
                    }
                })
                Text("Démarrer la surveillance automatiquement au lancement de l'app", fontSize = 13.sp)
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Checkbox(checked = cleanup, onCheckedChange = {
                    cleanup = it; Store.cleanup = it
                })
                Text("Nettoyage auto (supprime les fichiers temporaires après conversion)", fontSize = 13.sp)
            }
            HorizontalDivider()
            Text("Batterie : autorise « Illimité » pour LiveCap, sinon Android peut couper les téléchargements écran éteint.", fontSize = 13.sp)
            OutlinedButton(
                onClick = {
                    try {
                        context.startActivity(
                            Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)
                        )
                    } catch (_: Exception) {
                    }
                }
            ) { Text("Ouvrir les réglages de batterie") }
            Text(
                "Dossier : Téléchargements/LiveCap (via le stockage du téléphone)",
                fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant
            )
        }

        CardBox {
            Text("Chaînes surveillées", fontWeight = FontWeight.Bold, fontSize = 16.sp)
            if (channels.isEmpty()) {
                Text("Aucune chaîne pour le moment. Ajoute la première ci-dessous (comme @pseudo, un ID UC… ou l'URL d'une chaîne).")
            }
            channels.forEach { ch ->
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text(ch.label, fontWeight = FontWeight.SemiBold)
                        Text(ch.id, fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                    TextButton(onClick = {
                        channels = channels.filter { it.id != ch.id }.toMutableList()
                        Store.saveChannels(channels)
                    }) { Text("Retirer") }
                }
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(
                    value = newChannel, onValueChange = { newChannel = it },
                    placeholder = { Text("Colle un @pseudo, un ID (UC…) ou l'URL…") },
                    modifier = Modifier.weight(1f), singleLine = true
                )
                Button(
                    onClick = {
                        val raw = newChannel.trim()
                        if (raw.isNotBlank() && channels.none { it.id.equals(raw, true) }) {
                            val label = Regex("@([\\w.-]+)").find(raw)?.groupValues?.get(1)
                                ?: if (raw.startsWith("UC")) raw.take(12) + "…" else raw
                            channels = (channels + Channel(raw, label)).toMutableList()
                            Store.saveChannels(channels)
                            newChannel = ""
                            LiveCapBus.log("Chaîne ajoutée : $label", context)
                            scope.launch {
                                val fetched = withContext(Dispatchers.IO) {
                                    try {
                                        YtBridge.checkLive(Store.channelLiveUrl(raw), jsRuntimePath(context)).channel
                                    } catch (_: Exception) {
                                        ""
                                    }
                                }
                                if (fetched.isNotBlank()) {
                                    channels = channels.map {
                                        if (it.id == raw) it.copy(label = fetched) else it
                                    }.toMutableList()
                                    Store.saveChannels(channels)
                                }
                            }
                        }
                    }
                ) { Text("Ajouter") }
            }
        }
    }
}

private fun prepareJournalShare(context: Context): File? {
    return try {
        val dir = File(context.cacheDir, "exports").apply { mkdirs() }
        val stamp = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.getDefault()).format(Date())
        val out = File(dir, "livecap-journal-$stamp.txt")
        val pkg = context.packageManager.getPackageInfo(context.packageName, 0)
        @Suppress("DEPRECATION")
        val code = if (Build.VERSION.SDK_INT >= 28) pkg.longVersionCode else pkg.versionCode
        val quality = if (Store.format == "video") {
            "vidéo ≤ ${Store.height}p"
        } else {
            "audio ${if (Store.audioBitrate > 0) "≤ ${Store.audioBitrate} kbps" else "auto"}"
        }
        val header = buildString {
            appendLine("LiveCap — journal de diagnostic")
            appendLine("Date : ${SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.getDefault()).format(Date())}")
            appendLine("Version : ${pkg.versionName} ($code)")
            appendLine("Appareil : ${Build.MANUFACTURER} ${Build.MODEL} · Android ${Build.VERSION.RELEASE} (SDK ${Build.VERSION.SDK_INT})")
            appendLine("Format : ${Store.format} · $quality · vérif toutes les ${Store.checkIntervalSec} s")
            appendLine("---")
        }
        val src = File(context.filesDir, "livecap.log")
        val body = if (src.exists() && src.length() > 0) {
            src.readText()
        } else {
            LiveCapBus.state.value.logLines.joinToString("\n")
        }
        out.writeText(header + body)
        if (body.isNotBlank() && !body.endsWith("\n")) out.appendText("\n")
        out
    } catch (_: Exception) {
        null
    }
}

@Composable
private fun JournalTab() {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val state by LiveCapBus.state.collectAsStateWithLifecycle()
    Column(modifier = Modifier.fillMaxSize(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Text("Journal", fontWeight = FontWeight.Bold, fontSize = 16.sp, modifier = Modifier.weight(1f))
            OutlinedButton(onClick = {
                scope.launch {
                    val file = withContext(Dispatchers.IO) { prepareJournalShare(context) }
                    if (file == null) {
                        LiveCapBus.log("Export du journal impossible", context)
                        return@launch
                    }
                    try {
                        val uri = FileProvider.getUriForFile(
                            context, "${context.packageName}.fileprovider", file
                        )
                        val send = Intent(Intent.ACTION_SEND).apply {
                            type = "text/plain"
                            putExtra(Intent.EXTRA_STREAM, uri)
                            putExtra(Intent.EXTRA_SUBJECT, "Journal LiveCap")
                            putExtra(Intent.EXTRA_TEXT, "Journal de diagnostic LiveCap")
                            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        }
                        context.startActivity(Intent.createChooser(send, "Partager le journal LiveCap"))
                    } catch (e: Exception) {
                        LiveCapBus.log("Partage du journal impossible : ${e.message}", context)
                    }
                }
            }) { Text("Partager") }
            OutlinedButton(onClick = {
                LiveCapBus.update { it.copy(logLines = emptyList()) }
                try {
                    File(context.filesDir, "livecap.log").writeText("")
                } catch (_: Exception) {
                }
            }) { Text("Effacer") }
        }
        Surface(
            modifier = Modifier.fillMaxSize(),
            color = Color(0xFF0B141D),
            shape = RoundedCornerShape(12.dp)
        ) {
            if (state.logLines.isEmpty()) {
                Text(
                    "Rien à afficher pour le moment.\nLes événements de la surveillance apparaîtront ici.",
                    color = Color(0xFF93A8BC), modifier = Modifier.padding(14.dp)
                )
            } else {
                val listState = androidx.compose.foundation.lazy.rememberLazyListState()
                LaunchedEffect(state.logLines.size) {
                    if (state.logLines.isNotEmpty()) listState.animateScrollToItem(state.logLines.lastIndex)
                }
                LazyColumn(state = listState, modifier = Modifier.padding(10.dp)) {
                    itemsIndexed(state.logLines, key = { index, _ -> index }, contentType = { _, _ -> "log" }) { _, line ->
                        Text(line, fontSize = 12.sp, color = Color(0xFFCFE0EE))
                    }
                }
            }
        }
    }
}
