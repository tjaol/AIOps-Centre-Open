package com.aiops.core

import java.time.Duration
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/** The Chinese words for the codes the platform stores (frontend/src/locales/zh.ts "st.*", features/labels.ts). A code
 * without a word is shown as it is, so a new one is never hidden. */
object Words {
    private val STATES = mapOf(
        "draft" to "草稿", "ready" to "就绪", "queued" to "排队中", "running" to "执行中",
        "awaiting_tool_approval" to "等命令审批", "reviewing" to "评审中", "rework" to "返工中",
        "awaiting_approval" to "待审批", "completed" to "已完成", "paused" to "已暂停", "blocked" to "阻塞",
        "failed" to "失败", "cancelled" to "已取消",
    )
    private val APPROVALS = mapOf(
        "tool" to "命令审批", "final" to "最终交付审批", "plan" to "计划审批", "breakdown" to "拆分审批",
        "escalation" to "评审多轮未过，需要你决定",
    )
    private val REASONS = listOf(
        Regex("^merged into (.+)$") to "已合并进 $1",
        Regex("^cancelled by user$") to "你取消了这个任务",
        Regex("^broken down into (\\d+) tasks$") to "已拆成 $1 个任务",
        Regex("^breakdown ready for review$") to "拆分方案已写好，等确认",
        Regex("^review passed; waiting for human final approval$") to "评审已通过，等最终批准",
        Regex("^(escalated to human: )?max_review_cycles reached$") to "评审轮数用完，还没通过",
        Regex("^(escalated to human: )?reviewer reported blocked$") to "评审说做不下去，要你决定",
        Regex("^waiting for plan approval$") to "等计划批准",
        Regex("^(.+) requested changes \\(cycle (\\d+)\\)$") to "$1 要求修改（第 $2 轮）",
        Regex("^review asked for changes \\(cycle (\\d+)\\); platform adds a round$") to "评审要求修改（第 $1 轮），平台自动加一轮",
        Regex("^developer (.+) cycle (\\d+)$") to "$1 开发中（第 $2 轮）",
        Regex("^independent review of (.+)$") to "正在独立评审提交 $1",
        Regex("^planner (.+)$") to "$1 规划中",
        Regex("^planning \\((.+)\\)$") to "规划中（$1）",
        Regex("^pull request opened: (.+)$") to "已开 Pull Request：$1",
        Regex("^human requested rework: (.*)$") to "你要求返工：$1",
        Regex("^approval rejected: (.*)$") to "审批没通过：$1",
        Regex("^escalated to human: (.*)$") to "需要你决定：$1",
        Regex("^started$") to "已开始",
        Regex("^resumed(?: \\(.+\\))?$") to "已继续",
        Regex("^paused by user$") to "你暂停了这个任务",
    )

    fun state(code: String): String = STATES[code] ?: code

    /** Approved already, but a program still has to finish (ADR-197): not "待审批". */
    fun state(t: Task): String = when (t.waitingOn) { "local_ci" -> "等本机 CI"; "merge" -> "合并中"; else -> state(t.state) }

    fun approval(category: String): String = APPROVALS[category] ?: "有一项审批"

    fun reason(text: String): String {
        for ((shape, words) in REASONS) if (shape.containsMatchIn(text)) return shape.replace(text, words)
        return text
    }

    /** "刚刚", "12 分钟前", "3 小时前", then the date. */
    fun ago(iso: String, now: Instant = Instant.now(), zone: ZoneId = ZoneId.systemDefault()): String {
        val at = instant(iso) ?: return ""
        val d = Duration.between(at, now)
        return when {
            d.toMinutes() < 1 -> "刚刚"
            d.toHours() < 1 -> "${d.toMinutes()} 分钟前"
            d.toHours() < 24 -> "${d.toHours()} 小时前"
            else -> DateTimeFormatter.ofPattern("M月d日 HH:mm").withZone(zone).format(at)
        }
    }

    /** "2 files changed, 19 insertions(+), 3 deletions(-)" -> "改了 2 个文件，+19 −3". */
    fun diff(stat: String): String? {
        val files = Regex("(\\d+) files? changed").find(stat)?.groupValues?.get(1) ?: return null
        fun n(re: String) = Regex(re).find(stat)?.groupValues?.get(1) ?: "0"
        return "改了 $files 个文件，+${n("(\\d+) insertions?\\(\\+\\)")} −${n("(\\d+) deletions?\\(-\\)")}"
    }
}

/** What can be done with a task now, as the web page offers it. */
fun actionsFor(state: String): List<Pair<String, String>> = when (state) {
    "ready" -> listOf("start" to "开始", "cancel" to "取消任务")
    "queued", "running", "reviewing", "rework" -> listOf("pause" to "暂停", "cancel" to "取消任务")
    "paused" -> listOf("resume" to "继续", "cancel" to "取消任务")
    "failed", "blocked" -> listOf("retry" to "重试", "cancel" to "取消任务")
    else -> emptyList()
}
