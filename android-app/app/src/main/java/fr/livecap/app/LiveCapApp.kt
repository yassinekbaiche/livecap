package fr.livecap.app

import android.app.Application
import com.chaquo.python.android.AndroidPlatform
import com.chaquo.python.Python

class LiveCapApp : Application() {
    override fun onCreate() {
        super.onCreate()
        Store.init(this)
        LiveCapBus.loadFromDisk(this)
        // Trace les crashs Java non gérés dans le journal persistant.
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, error ->
            try {
                val stack = error.stackTrace.take(6).joinToString(" <- ") { "${it.className}.${it.methodName}:${it.lineNumber}" }
                LiveCapBus.log(
                    "Crash non géré (${thread.name}) : ${error.javaClass.simpleName}: " +
                        "${error.message ?: ""} | $stack",
                    this
                )
            } catch (_: Exception) {
            }
            previous?.uncaughtException(thread, error)
        }
        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(this))
        }
    }
}
