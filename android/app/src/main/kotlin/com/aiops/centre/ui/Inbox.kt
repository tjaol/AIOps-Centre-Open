package com.aiops.centre.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.aiops.centre.Model
import com.aiops.centre.Snapshot
import com.aiops.core.Approval
import com.aiops.core.Ask
import com.aiops.core.Waiting
import com.aiops.core.Words
import com.aiops.core.bool
import com.aiops.core.objects
import com.aiops.core.str
import com.aiops.core.strings
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.JsonObject

@Composable fun InboxPage(m: Model, d: Snapshot) {
    val mine = d.approvals.filter { !it.delegated }
    val list = rememberLazyListState()
    val first by rememberUpdatedState(d.waiting.firstOrNull()?.key ?: mine.firstOrNull()?.id)
    // A list keeps its place when something is added above, so a thumb never lands on another card's button. Coming from a
    // notification it is the new card that counts: go to the top, and once more when the list has been read again.
    LaunchedEffect(m.arrivals) {
        if (m.arrivals == 0) return@LaunchedEffect
        list.scrollToItem(0)
        val before = first
        if (withTimeoutOrNull(5000) { snapshotFlow { first }.first { it != before } } != null && list.firstVisibleItemIndex <= 1) list.scrollToItem(0)
    }
    Rows(state = list) {
        if (mine.isEmpty() && d.waiting.isEmpty()) item { Dim("没有等你决定的事。") }
        items(d.waiting, key = { it.key }) { WaitingCard(m, it) }
        items(mine, key = { "a${it.id}" }) { ApprovalCard(m, it) }
    }
}

@Composable private fun WaitingCard(m: Model, w: Waiting) {
    val ask = Ask.of(w.ask)
    Panel(edge = C.warn.copy(alpha = .5f)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            Chip(if (w.kind == "chat") "对话里等你点头" else if (w.kind == "terminal") "终端命令" else if (w.kind == "align") "开工前确认" else if (w.kind == "relay") "接力等你决定" else "等你决定", C.warn)
            Dim(Words.ago(w.since))
        }
        Text(w.title, fontWeight = FontWeight.SemiBold)
        if (ask != null) AskBody(m, ask) { allow, always -> m.answer(w, allow, always) }
        else {
            if (w.command.isNotBlank()) Mono("$ ${w.command}")
            if (w.reason.isNotBlank()) Dim(w.reason)
            if (m.canAct && w.kind == "terminal") Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Primary("允许", enabled = !m.busy) { m.answer(w, true) }
                Plain("拒绝", enabled = !m.busy, color = C.crit) { m.answer(w, false) }
            }
        }
        w.conversationId?.let { id ->
            if (ask != null || w.kind == "terminal") Quiet("看这段对话") { m.openChat(id) } else Row { Primary("去看看") { m.openChat(id) } }
        }
    }
}

/** The step an agent stopped at, and the answers to it; the same card in the inbox and in the conversation. */
@OptIn(ExperimentalLayoutApi::class)
@Composable fun AskBody(m: Model, ask: Ask, answer: (Boolean, Boolean) -> Unit) {
    Mono((if (ask.tool == "Bash") "$ " else "${ask.tool}  ") + ask.what)
    if (ask.personOnly.isNotBlank()) Text("只有你能允许：${ask.personOnly}", color = C.warn, fontSize = 13.sp)
    if (m.canAct) FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Primary("允许", enabled = !m.busy) { answer(true, false) }
        if (ask.key.isNotBlank() && ask.personOnly.isBlank())
            Plain("本对话总是允许 ${ask.key.removePrefix("Bash:")}", enabled = !m.busy) { answer(true, true) }
        Plain("拒绝", enabled = !m.busy, color = C.crit) { answer(false, false) }
    }
}

private enum class Sending { REWORK, REJECT }

@OptIn(ExperimentalLayoutApi::class)
@Composable private fun ApprovalCard(m: Model, a: Approval) {
    var sending by rememberSaveable(a.id) { mutableStateOf<Sending?>(null) }
    var open by rememberSaveable(a.id) { mutableStateOf(false) }
    val s = a.snapshot
    Panel(edge = C.warn.copy(alpha = .5f)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            Chip(Words.approval(a.category), C.warn); Dim(Words.ago(a.createdAt))
        }
        Text("#${a.taskId} ${a.taskTitle.orEmpty()}", fontWeight = FontWeight.SemiBold)
        // What must be known before saying yes is never folded away: a delivery that never ran, simulated work.
        for (u in s.objects("unverified").take(5)) Text("没有真正跑过：${u.str("file")}: ${u.str("text")}", color = C.crit, fontSize = 13.sp)
        if (s.objects("simulated_runs").isNotEmpty()) Text("注意：里面有模拟出来的步骤，不是真实 Agent 做的", color = C.warn, fontSize = 13.sp)
        when (a.category) {
            "tool" -> {
                val input = s["input"] as? JsonObject
                Mono(input?.str("command")?.ifBlank { null }?.let { "$ $it" } ?: "${s.str("tool")} ${s["input"] ?: ""}")
                Dim(listOf("风险 ${if (s.str("risk") == "high") "高" else s.str("risk")}", s.str("agent_id"), Words.reason(s.str("reason"))).filter { it.isNotBlank() }.joinToString(" · "))
            }
            "plan" -> {
                if (s.str("description").isNotBlank()) Dim(s.str("description"), maxLines = if (open) Int.MAX_VALUE else 4)
                s.strings("acceptance_criteria").forEach { Text("· $it", fontSize = 14.sp) }
            }
            "breakdown" -> {
                if (s.str("summary").isNotBlank()) Dim(s.str("summary"), maxLines = if (open) Int.MAX_VALUE else 4)
                s.objects("subtasks").forEachIndexed { i, t ->
                    Text("${i + 1}. ${t.str("title")}", fontSize = 14.sp)
                    if (open && t.str("description").isNotBlank()) Dim(t.str("description"))
                }
            }
            else -> {
                val facts = listOfNotNull(s.bool("tests_passed")?.let { if (it) "测试通过" else "测试没通过" }, Words.diff(s.str("diff_stat")))
                if (facts.isNotEmpty()) Text(facts.joinToString(" · "), fontSize = 14.sp, color = if (s.bool("tests_passed") == false) C.crit else C.good)
                if (s.str("reason").isNotBlank()) Dim(Words.reason(s.str("reason")))
                val gaps = (s["challenge"] as? JsonObject)?.objects("gaps").orEmpty().filter { it.str("status") != "closed" }
                for (g in gaps) Text("未关闭：${g.str("summary")}", color = C.warn, fontSize = 13.sp)
                val reasons = (s["policy"] as? JsonObject)?.strings("reasons").orEmpty()
                if (open && reasons.isNotEmpty()) Dim("为什么要你批：${reasons.joinToString("；")}")
                if (open && s.str("diff_stat").isNotBlank()) Mono(s.str("diff_stat").trim())
            }
        }
        Row {
            if (a.category != "tool") Quiet(if (open) "收起" else "详情") { open = !open }
            Quiet("看任务") { m.openTask(a.taskId) }
        }
        val how = sending
        if (how != null) {
            val must = how == Sending.REWORK && a.category == "breakdown"
            ReasonBox(if (must) "写上要改什么" else "理由（可不填）", must, if (how == Sending.REWORK) "确定退回" else "确定拒绝", m.busy, { sending = null }) {
                sending = null; m.reject(a, it, rework = how == Sending.REWORK)
            }
        } else if (m.canAct) FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Primary(when (a.category) { "tool" -> "允许这一次"; "breakdown" -> "批准并建任务"; "escalation" -> "再给一轮"; else -> "批准" }, enabled = !m.busy) { m.approve(a) }
            if (a.category == "final" || a.category == "breakdown")
                Plain(if (a.category == "final") "要求返工" else "重新拆分", enabled = !m.busy) { sending = Sending.REWORK }
            Plain(when (a.category) { "plan" -> "退回修改"; "breakdown" -> "放弃目标"; "escalation" -> "取消任务"; else -> "拒绝" }, enabled = !m.busy, color = C.crit) { sending = Sending.REJECT }
        }
    }
}

/** Sending back and refusing ask for the reason right in the card, as the web page does on a phone. The second tap also
 * catches a slip of the thumb. */
@Composable fun ReasonBox(hint: String, must: Boolean, yes: String, busy: Boolean, cancel: () -> Unit, ok: (String) -> Unit) {
    var text by rememberSaveable { mutableStateOf("") }
    OutlinedTextField(text, { text = it }, Modifier.fillMaxWidth(), placeholder = { Text(hint) }, maxLines = 5)
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Primary(yes, enabled = !busy && (!must || text.isNotBlank())) { ok(text) }
        Plain("返回", onClick = cancel)
    }
}
