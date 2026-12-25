package com.aiops.centre

import android.app.AlarmManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.os.Build
import android.os.IBinder
import android.os.SystemClock
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import com.aiops.core.Api
import com.aiops.core.ApiException
import com.aiops.core.LiveEvent
import com.aiops.core.Note
import com.aiops.core.Notes
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.FlowPreview
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.debounce
import kotlinx.coroutines.flow.receiveAsFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeoutOrNull
import java.util.concurrent.ConcurrentHashMap

/** Listens to the owner's platform while the app is closed. Google's push needs an outside account and cannot reach
 * a computer that only exists inside the owner's Tailscale network, so the phone holds the connection itself.
 *
 * The feed only says that something changed; what to ring for is read again from the platform (core/Notes), so a
 * note that was missed while offline still comes and one that is settled elsewhere goes away. */
@OptIn(FlowPreview::class)
class WatchService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val wake = Channel<Unit>(Channel.CONFLATED)
    private val changed = Channel<Unit>(Channel.CONFLATED)
    private val looking = Mutex()
    private val titles = ConcurrentHashMap<Int, String>()
    private val store get() = (application as App).store
    private var started = false

    private val network = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) { wake.trySend(Unit) }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        show("正在连接你的平台")
        val server = store.server
        if (server == null || !store.watching) { stopSelf(); return START_NOT_STICKY }
        alarm(this, true)
        if (started) { wake.trySend(Unit); changed.trySend(Unit); return START_STICKY }   // the alarm, or the app opened
        started = true
        getSystemService(ConnectivityManager::class.java).registerDefaultNetworkCallback(network)
        val api = Api(server)
        scope.launch { listen(api) }
        // Three seconds of calm: a failed task that is retried and an approval an agent decides are no news (ADR-232).
        scope.launch { changed.receiveAsFlow().debounce(3000).collect { runCatching { look(api) } } }
        return START_STICKY
    }

    private suspend fun listen(api: Api) {
        var pause = 2_000L
        while (true) {
            try {
                if (store.cursor < 0) store.cursor = api.eventCursor()
                api.events(store.cursor, pingSeconds = 120).collect { ev ->
                    pause = 2_000L
                    onEvent(ev)
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: ApiException) {
                if (e.unauthorized) { show("登录已失效，点这里重新登录"); return }
            } catch (_: Exception) { /* offline: below */ }
            show("连不上平台，会自动重连")
            withTimeoutOrNull(pause) { wake.receive() }   // a network that comes back is tried at once
            delay(500)
            pause = (pause * 2).coerceAtMost(300_000)
        }
    }

    private suspend fun onEvent(ev: LiveEvent) {
        when (ev.type) {
            Api.OPENED -> { show("已连接，有事会通知你"); state.value = true; changed.trySend(Unit) }
            "idle" -> Unit
            else -> {
                Notes.done(ev, titles::get)?.let { note ->
                    val title = titles[ev.taskId!!] ?: runCatching { Api(store.server!!).task(ev.taskId!!).title }.getOrNull()
                    ring(if (title == null) note else note.copy(body = "#${ev.taskId} $title"))
                }
                if (ev.id > store.cursor) store.cursor = ev.id
                changed.trySend(Unit)
            }
        }
    }

    private suspend fun look(api: Api) = looking.withLock {
        coroutineScope {
            val approvals = api.approvals()
            approvals.forEach { a -> a.taskTitle?.let { titles[a.taskId] = it } }
            val change = Notes.change(store.known.orEmpty(), Notes.open(approvals, api.waiting(), api.attention()))
            if (store.known != null) change.ring.forEach(::ring)
            change.clear.forEach { Notifier.clear(this@WatchService, it) }
            store.known = change.known
            val chats = api.conversations()
            Notes.answered(store.thinking, chats).forEach(::ring)
            store.thinking = chats.filter { it.thinking }.map { it.id }.toSet()
            store.quiet = api.quietHours()
        }
    }

    private fun ring(note: Note) {
        val app = application as App
        if (app.inFront && (app.visible == note.target)) return   // the owner is looking at it
        Notifier.ring(this, note, quiet = store.quiet?.covers() == true)
    }

    private fun show(text: String) {
        if (text != "已连接，有事会通知你") state.value = false
        val type = if (Build.VERSION.SDK_INT >= 34) ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE else 0
        runCatching { ServiceCompat.startForeground(this, Notifier.WATCH_ID, Notifier.watching(this, text), type) }
    }

    override fun onDestroy() {
        state.value = false
        runCatching { getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(network) }
        scope.cancel()
        super.onDestroy()
    }

    companion object {
        /** Is the background connection up; the settings page shows it. */
        val state = MutableStateFlow(false)
        private const val EVERY = 15 * 60_000L

        fun start(c: Context) {
            val store = (c.applicationContext as App).store
            if (store.server == null || !store.watching) return
            // Refused when the system does not let a background app start one now; the next alarm or opening does it.
            runCatching { ContextCompat.startForegroundService(c, Intent(c, WatchService::class.java)) }
        }

        fun stop(c: Context) {
            alarm(c, false)
            c.stopService(Intent(c, WatchService::class.java))
        }

        /** While the phone sleeps deeply timers stand still. This wakes the watch now and then to check the line. */
        private fun alarm(c: Context, on: Boolean) {
            val m = c.getSystemService(AlarmManager::class.java)
            val pi = PendingIntent.getBroadcast(c, 0, Intent(c, WakeReceiver::class.java), PendingIntent.FLAG_IMMUTABLE)
            if (on) m.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, SystemClock.elapsedRealtime() + EVERY, pi)
            else m.cancel(pi)
        }
    }
}

/** The phone started, the app was updated, or the 15-minute alarm. */
class WakeReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) = WatchService.start(context)
}
