package com.aiops.centre.ui

import android.content.Intent
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.aiops.centre.Model
import com.aiops.centre.Snapshot
import com.aiops.centre.Tab
import com.aiops.core.Conversation
import com.aiops.core.Task
import com.aiops.core.Words

@Composable fun Rows(modifier: Modifier = Modifier, state: LazyListState = rememberLazyListState(), content: LazyListScope.() -> Unit) = LazyColumn(modifier.fillMaxSize(), state,
    contentPadding = PaddingValues(start = 12.dp, end = 12.dp, top = 4.dp, bottom = 88.dp), verticalArrangement = Arrangement.spacedBy(8.dp), content = content)

/** Not one answer yet: say what usually is the reason, and open Tailscale right here. */
@Composable fun Waiting(m: Model) {
    val c = LocalContext.current
    val tailscale = c.packageManager.getLaunchIntentForPackage("com.tailscale.ipn")
    Column(Modifier.padding(24.dp), Arrangement.spacedBy(12.dp), Alignment.CenterHorizontally) {
        Text("正在连接电脑上的平台", fontWeight = FontWeight.SemiBold)
        Dim("一直连不上时，看看 Tailscale 是否已连接，电脑是否开着、没有睡眠。")
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (tailscale != null) Plain("打开 Tailscale") { c.startActivity(tailscale.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
            Primary("再试一次") { m.refresh() }
        }
    }
}

private val WORKING = setOf("queued", "running", "reviewing", "rework", "awaiting_tool_approval")
private val STUCK = setOf("failed", "blocked")

@Composable fun HomePage(m: Model, d: Snapshot) = Rows {
    m.update?.let { r -> item("update") { UpdateCard(m, r) } }
    item("numbers") {
        val s = d.dashboard.states
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Tile("等你决定", d.toDecide, if (d.toDecide > 0) C.warn else C.dim, Modifier.weight(1f)) { m.tab = Tab.INBOX }
            Tile("进行中", WORKING.sumOf { s[it] ?: 0 } + d.dashboard.delivering, C.accent, Modifier.weight(1f)) { m.tab = Tab.TASKS }
            val stuck = STUCK.sumOf { s[it] ?: 0 }
            Tile("停下了", stuck, if (stuck > 0) C.crit else C.dim, Modifier.weight(1f)) { m.tab = Tab.TASKS }
        }
    }
    val stopped = d.attention.filter { it.kind == "task_failed" || it.kind == "task_blocked" }
    if (stopped.isNotEmpty()) item("h1") { Section("需要注意") }
    items(stopped, key = { "stop${it.taskId}" }) { i ->
        Panel(edge = C.crit.copy(alpha = .5f), onClick = { i.taskId?.let(m::openTask) }) {
            Text("#${i.taskId} ${i.title}", fontWeight = FontWeight.SemiBold, maxLines = 2, overflow = TextOverflow.Ellipsis)
            if (i.headline.isNotBlank()) Text(i.headline, fontSize = 14.sp)
            if (i.fix.isNotBlank()) Dim(i.fix, maxLines = 3)
        }
    }
    val now = d.tasks.filter { it.state in WORKING || it.waitingOn == "local_ci" || it.waitingOn == "merge" }.take(8)
    if (now.isNotEmpty()) item("h2") { Section("正在做") }
    items(now, key = { "t${it.id}" }) { TaskRow(m, d, it) }
    if (d.chats.isNotEmpty()) item("h3") { Section("最近对话") }
    items(d.chats.take(4), key = { "c${it.id}" }) { ChatRow(m, d, it) }
    item("h4") { Section("Agent") }
    item("agents") {
        Panel {
            for (a in d.dashboard.agents.filter { it.enabled }) Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(a.name.ifBlank { a.id }, Modifier.weight(1f), maxLines = 1, overflow = TextOverflow.Ellipsis, fontSize = 14.sp)
                when {
                    a.health == "unhealthy" -> Chip("不可用", C.crit)
                    a.limitedUntil != null -> Chip("额度用完，等恢复", C.warn)
                    a.activeRuns > 0 -> Chip("在做 ${a.activeRuns} 件", C.accent)
                    else -> Chip("空闲", C.dim)
                }
            }
        }
    }
}

@Composable private fun Tile(label: String, n: Int, color: androidx.compose.ui.graphics.Color, modifier: Modifier, onClick: () -> Unit) =
    Panel(modifier, onClick = onClick) {
        Text("$n", color = color, fontSize = 26.sp, fontWeight = FontWeight.Bold)
        Dim(label)
    }

@Composable fun TaskRow(m: Model, d: Snapshot, t: Task) = Panel(onClick = { m.openTask(t.id) }) {
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Text("#${t.id} ${t.title}", Modifier.weight(1f), maxLines = 2, overflow = TextOverflow.Ellipsis, fontSize = 15.sp)
        Chip(Words.state(t), stateColor(t.state))
    }
    Dim(listOf(d.project(t.projectId), Words.ago(t.updatedAt)).filter { it.isNotBlank() }.joinToString(" · "), maxLines = 1)
}

@Composable fun ChatRow(m: Model, d: Snapshot, c: Conversation) = Panel(onClick = { m.openChat(c.id) }) {
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(c.title.ifBlank { "对话 #${c.id}" }, Modifier.weight(1f), maxLines = 1, overflow = TextOverflow.Ellipsis, fontSize = 15.sp)
        if (c.thinking) Chip("回答中", C.accent)
    }
    if (c.last.isNotBlank()) Dim(c.last.replace("\n", " "), maxLines = 2)
    Dim(listOf(d.project(c.projectId), Words.ago(c.updatedAt)).filter { it.isNotBlank() }.joinToString(" · "), maxLines = 1)
}

@Composable fun ChatsPage(m: Model, d: Snapshot) = Rows {
    if (d.chats.isEmpty()) item { Dim("还没有对话。点右下角的加号，问一句或交代一件事。") }
    items(d.chats, key = { it.id }) { ChatRow(m, d, it) }
}

private enum class Filter(val label: String, val keep: (Task) -> Boolean) {
    OPEN("进行中", { it.state !in setOf("completed", "cancelled", "failed", "blocked", "draft") }),
    STOPPED("停下了", { it.state in STUCK }),
    DONE("已完成", { it.state == "completed" }),
    ALL("全部", { true }),
}

@Composable fun TasksPage(m: Model, d: Snapshot) {
    var filter by rememberSaveable { mutableStateOf(Filter.OPEN) }
    val shown = d.tasks.filter(filter.keep)
    Rows {
        item("filter") {
            Row(Modifier.horizontalScroll(rememberScrollState()), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for (f in Filter.entries) FilterChip(f == filter, { filter = f }, { Text("${f.label} ${d.tasks.count(f.keep)}") })
            }
        }
        if (shown.isEmpty()) item { Dim("这里没有任务。") }
        items(shown, key = { it.id }) { TaskRow(m, d, it) }
    }
}
