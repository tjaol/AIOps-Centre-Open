package com.aiops.centre

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.aiops.core.Note
import com.aiops.core.Target

/** Notifications: one channel each for "you decide", "stopped" and "done", so each can be muted in the system. */
object Notifier {
    const val WATCH_ID = 1
    private const val NOTE_ID = 2   // told apart by tag
    const val EXTRA = "target"
    private const val WATCH = "watch"
    private const val QUIET = "quiet"

    fun channels(c: Context) {
        val m = c.getSystemService(NotificationManager::class.java)
        fun add(id: String, name: String, importance: Int, about: String) =
            m.createNotificationChannel(NotificationChannel(id, name, importance).apply { description = about })
        add(Note.Kind.DECIDE.name, "等你决定", NotificationManager.IMPORTANCE_HIGH, "审批、对话里要点头的步骤、终端命令")
        add(Note.Kind.PROBLEM.name, "任务停下", NotificationManager.IMPORTANCE_DEFAULT, "任务失败或被挡住")
        add(Note.Kind.DONE.name, "做好了", NotificationManager.IMPORTANCE_DEFAULT, "任务完成、回答写好")
        add(QUIET, "免打扰时段", NotificationManager.IMPORTANCE_LOW, "平台设置的免打扰时段里的通知，不出声")
        add(WATCH, "保持连接", NotificationManager.IMPORTANCE_MIN, "应用在后台等平台消息时的常驻提示，可以关掉显示")
    }

    fun allowed(c: Context): Boolean = NotificationManagerCompat.from(c).areNotificationsEnabled()

    private fun open(c: Context, target: Target?, code: Int): PendingIntent = PendingIntent.getActivity(c, code,
        Intent(c, MainActivity::class.java).putExtra(EXTRA, target?.encode()).setAction("open:${target?.encode()}")
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)

    fun watching(c: Context, text: String): Notification = NotificationCompat.Builder(c, WATCH)
        .setSmallIcon(R.drawable.ic_radar).setContentTitle(text).setOngoing(true).setShowWhen(false)
        .setContentIntent(open(c, null, 0)).build()

    fun ring(c: Context, note: Note, quiet: Boolean) {
        if (ContextCompat.checkSelfPermission(c, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
            && android.os.Build.VERSION.SDK_INT >= 33) return
        val n = NotificationCompat.Builder(c, if (quiet) QUIET else note.kind.name)
            .setSmallIcon(R.drawable.ic_radar).setColor(0xFF3EE0FF.toInt())
            .setContentTitle(note.title).setContentText(note.body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(note.body))
            // On the lock screen only that something waits, not which command.
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setAutoCancel(true).setContentIntent(open(c, note.target, note.key.hashCode())).build()
        NotificationManagerCompat.from(c).notify(note.key, NOTE_ID, n)
    }

    fun clear(c: Context, key: String) = NotificationManagerCompat.from(c).cancel(key, NOTE_ID)
}
