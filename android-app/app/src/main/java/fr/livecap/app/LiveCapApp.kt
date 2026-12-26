package fr.livecap.app

import android.app.Application
import com.chaquo.python.android.AndroidPlatform
import com.chaquo.python.Python

class LiveCapApp : Application() {
    override fun onCreate() {
        super.onCreate()
        Store.init(this)
        LiveCapBus.loadFromDisk(this)
        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(this))
        }
    }
}
