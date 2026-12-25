package com.aiops.core

import java.time.Duration
import java.time.Instant
import java.time.OffsetDateTime
import java.time.ZoneId

/** One thing worth a notification. [key] names what it is about, so the same thing never rings twice. */
data class Note(val key: String, val kind: Kind, val title: String, val body: String, val target: Target) {
    enum class Kind { DECIDE, PROBLEM, DONE }
}

/** The place in the app a notification opens. */
sealed interface Target {
    data object Inbox : Target
    data class OfTask(val id: Int) : Target
    data class OfChat(val id: Int) : Target

    fun encode(): String = when (this) { Inbox -> "inbox"; is OfTask -> "task:$id"; is OfChat -> "chat:$id" }

    companion object {
        fun decode(s: String?): Target? {
            val id = s?.substringAfter(':', "")?.toIntOrNull()
            return when (s?.substringBefore(':')) {
                "inbox" -> Inbox
                "task" -> id?.let(::OfTask)
                "chat" -> id?.let(::OfChat)
                else -> null
            }
        }
    }
}

/** The same rules as the web page's banner (frontend/src/features/missed.ts, ADR-259): what still waits for the owner. */
object Notes {
    fun open(approvals: List<Approval>, waiting: List<Waiting>, attention: List<AttentionItem>): List<Note> {
        val out = mutableListOf<Note>()
        for (a in approvals) {
            if (a.delegated) continue   // an agent is deciding it (ADR-131)
            out += Note("approval:${a.id}", Note.Kind.DECIDE, Words.approval(a.category), "#${a.taskId} ${a.taskTitle.orEmpty()}".trim(), Target.Inbox)
        }
        for (w in waiting) {
            val what = when (w.kind) { "chat" -> Ask.of(w.ask)?.what.orEmpty(); "terminal" -> w.command; else -> w.reason }
            val title = when (w.kind) { "chat" -> "Agent 等你点头"; "terminal" -> "终端命令等你点头"; else -> "有件事等你决定" }
            // A command is answered in the inbox; a card has its picture and its buttons in the chat.
            val at = w.conversationId?.takeIf { w.kind != "chat" && w.kind != "terminal" }?.let { Target.OfChat(it) } ?: Target.Inbox
            out += Note("wait:${w.key}", Note.Kind.DECIDE, title,
                listOf(w.title, what).filter { it.isNotBlank() }.joinToString("\n"), at)
        }
        val asked = approvals.map { it.taskId }.toSet()
        for (i in attention) {
            val id = i.taskId ?: continue
            if (id in asked) continue   // blocked by its own approval: that is the note
            val title = when (i.kind) { "task_failed" -> "任务失败"; "task_blocked" -> "任务停下了"; else -> continue }
            // It may stop again later: then it is news again, so the time it stopped is part of the name.
            out += Note("task:$id:${i.stoppedAt}", Note.Kind.PROBLEM, title,
                listOf("#$id ${i.title}", i.headline).filter { it.isNotBlank() }.joinToString("\n"), Target.OfTask(id))
        }
        return out
    }

    /** A task was merged. Old news (the phone was off for a day) stays quiet. */
    fun done(ev: LiveEvent, titleOf: (Int) -> String?, now: Instant = Instant.now()): Note? {
        val id = ev.taskId ?: return null
        if (ev.type != "task.state_changed" || ev.payload.str("to") != "completed") return null
        val at = instant(ev.timestamp) ?: return null
        if (Duration.between(at, now) > Duration.ofHours(12)) return null
        return Note("done:$id", Note.Kind.DONE, "任务完成", "#$id ${titleOf(id).orEmpty()}".trim(), Target.OfTask(id))
    }

    /** Conversations that were being answered at the last look and are not any more. */
    fun answered(before: Set<Int>, now: List<Conversation>): List<Note> = now.filter { it.id in before && !it.thinking }
        .map { Note("answer:${it.id}", Note.Kind.DONE, "回答好了：${it.title.take(40)}", it.last, Target.OfChat(it.id)) }

    /** What to ring for, and what to take off the notification list because it is settled. */
    data class Change(val ring: List<Note>, val clear: Set<String>, val known: Set<String>)

    fun change(known: Set<String>, open: List<Note>): Change {
        val keys = open.map { it.key }.toSet()
        return Change(open.filter { it.key !in known }, known - keys, keys)
    }
}

fun instant(iso: String?): Instant? = iso?.let { runCatching { OffsetDateTime.parse(it).toInstant() }.getOrNull() }

/** "22:00-08:00" in the platform's time zone; may pass midnight (backend: parse_work_hours, in_quiet_hours). */
data class QuietHours(val start: Int, val end: Int, val zone: ZoneId) {
    fun covers(now: Instant = Instant.now()): Boolean {
        val t = now.atZone(zone).let { it.hour * 60 + it.minute }
        return if (start < end) t in start until end else t >= start || t < end
    }

    fun encode() = "%02d:%02d-%02d:%02d %s".format(start / 60, start % 60, end / 60, end % 60, zone.id)

    companion object {
        private val SHAPE = Regex("""\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*""")

        fun parse(hours: String, zone: String): QuietHours? {
            val (a, b, c, d) = SHAPE.matchEntire(hours)?.destructured ?: return null
            val start = a.toInt() * 60 + b.toInt()
            val end = c.toInt() * 60 + d.toInt()
            val z = runCatching { ZoneId.of(zone) }.getOrDefault(ZoneId.of("UTC"))
            return if (start == end) null else QuietHours(start, end, z)
        }

        fun decode(s: String?): QuietHours? = s?.let { parse(it.substringBefore(' '), it.substringAfter(' ')) }
    }
}
