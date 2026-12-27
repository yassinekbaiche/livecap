package fr.livecap.app

import android.content.ContentResolver
import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.provider.MediaStore
import java.io.File

/**
 * Copie un fichier interne dans Téléchargements/LiveCap (MediaStore) en
 * vérifiant que la copie publique est complète : URI non nulle et taille
 * identique au fichier source. Retourne l'URI publique, ou null en cas
 * d'échec (la copie publique partielle est alors supprimée et le fichier
 * interne est conservé).
 */
internal object PublicDownloads {
    fun copy(context: Context, file: File, kind: String): String? {
        val expectedSize = file.length()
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
            )
            if (uri == null) {
                LiveCapBus.log("Copie Téléchargements impossible : insertion MediaStore refusée", context)
                return null
            }
            try {
                val out = resolver.openOutputStream(uri)
                    ?: throw IllegalStateException("flux de sortie nul")
                out.use { os -> file.inputStream().use { it.copyTo(os) } }
                val done = ContentValues().apply {
                    put(MediaStore.MediaColumns.IS_PENDING, 0)
                }
                resolver.update(uri, done, null, null)
                val copiedSize = sizeOf(resolver, uri)
                if (copiedSize != expectedSize) {
                    throw IllegalStateException(
                        "taille copiée différente ($copiedSize au lieu de $expectedSize)"
                    )
                }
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

    /** Taille de la copie publique désignée par l'URI, ou -1 si absente. */
    fun publicSizeOf(context: Context, uriString: String?): Long {
        if (uriString.isNullOrBlank()) return -1L
        return try {
            sizeOf(context.contentResolver, Uri.parse(uriString))
        } catch (_: Exception) {
            -1L
        }
    }

    private fun sizeOf(resolver: ContentResolver, uri: Uri): Long {
        try {
            resolver.query(
                uri, arrayOf(MediaStore.MediaColumns.SIZE), null, null, null
            )?.use { cursor ->
                if (cursor.moveToFirst()) {
                    val idx = cursor.getColumnIndex(MediaStore.MediaColumns.SIZE)
                    if (idx >= 0 && !cursor.isNull(idx)) {
                        val size = cursor.getLong(idx)
                        if (size >= 0) return size
                    }
                }
            }
        } catch (_: Exception) {
        }
        try {
            resolver.openAssetFileDescriptor(uri, "r")?.use { afd ->
                if (afd.length >= 0) return afd.length
            }
        } catch (_: Exception) {
        }
        try {
            resolver.openFileDescriptor(uri, "r")?.use { pfd ->
                if (pfd.statSize >= 0) return pfd.statSize
            }
        } catch (_: Exception) {
        }
        return -1L
    }
}
