package com.aiops.centre

import android.app.Application
import com.aiops.core.Target

open class App : Application() {
    open val store by lazy { Store(this) }
    /** The conversation or page in front of the owner needs no notification. Set by the screen, read by the watch. */
    @Volatile var visible: Target? = null
    @Volatile var inFront = false

    override fun onCreate() {
        super.onCreate()
        Notifier.channels(this)
    }
}
