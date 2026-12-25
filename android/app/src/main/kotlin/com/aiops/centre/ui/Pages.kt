package com.aiops.centre.ui

import android.app.Activity
import android.content.Intent
import android.speech.RecognizerIntent
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.aiops.centre.Model
import com.aiops.centre.R
import com.aiops.core.Message
import com.aiops.core.Words
import com.aiops.core.actionsFor
import com.aiops.core.str

@OptIn(ExperimentalLayoutApi::class)
@Composable fun TaskPage(m: Model, id: Int, modifier: Modifier) {
    val t = m.task?.takeIf { it.id == id }
    if (t == null) { Box(modifier.fillMaxSize(), Alignment.Center) { CircularProgressIndicator() }; return }
    val web = LocalUriHandler.current
    var adding by rememberSaveable { mutableStateOf(false) }
    var cancelling by rememberSaveable { mutableStateOf(false) }
    Rows(modifier) {
        item {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(t.title, fontSize = 19.sp, fontWeight = FontWeight.Bold, lineHeight = 26.sp)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                    Chip(Words.state(t), stateColor(t.state))
                    Dim(listOf(m.data?.project(t.projectId).orEmpty(), Words.ago(t.updatedAt)).filter { it.isNotBlank() }.joinToString(" · "))
                }
            }
        }
        val e = m.explain
        if (e != null && e.headline.isNotBlank()) item {
            Panel(edge = C.crit.copy(alpha = .5f)) {
                Text(e.headline, fontWeight = FontWeight.SemiBold)
                if (e.cause.isNotBlank()) { Section("原因"); Text(e.cause, fontSize = 14.sp, lineHeight = 20.sp) }
                if (e.fix.isNotBlank()) { Section("怎么办"); Text(e.fix, fontSize = 14.sp, lineHeight = 20.sp) }
            }
        } else if (t.reason.isNotBlank()) item { Panel { Text(Words.reason(t.reason), fontSize = 14.sp) } }
        if (m.data?.approvals?.any { it.taskId == id && !it.delegated } == true) item {
            Primary("去审批", Modifier.fillMaxWidth()) { m.go(com.aiops.core.Target.Inbox) }
        }
        if (m.canAct) item {
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for ((action, label) in actionsFor(t.state)) {
                    if (action == "cancel") Plain(label, enabled = !m.busy, color = C.crit) { cancelling = true }
                    else Primary(label, enabled = !m.busy) { m.taskAction(id, action) }
                }
                if (t.state == "failed" || t.state == "blocked") Plain("加条件继续做", enabled = !m.busy) { adding = true }
            }
        }
        if (adding) item {
            Panel { ReasonBox("比如：不要改数据库，只修这个页面", true, "继续做", m.busy, { adding = false }) { adding = false; m.continueTask(id, it) } }
        }
        if (t.description.isNotBlank()) { item { Section("说明") }; item { Panel { MarkdownText(t.description) } } }
        if (t.criteria.isNotEmpty()) { item { Section("验收标准") }; item { Panel { t.criteria.forEach { Text("· $it", fontSize = 14.sp, lineHeight = 20.sp) } } } }
        item {
            Dim(listOfNotNull(t.developer?.let { "开发 $it" }, t.reviewer?.let { "评审 $it" }, if (t.cycle > 0) "第 ${t.cycle} 轮" else null).joinToString(" · "))
            Quiet("在网页上看代码改动和完整过程") { m.api?.let { web.openUri("${it.server.url}/tasks/$id") } }
        }
    }
    if (cancelling) Confirm("取消这个任务？", "正在做的会停下。", "取消任务", { cancelling = false }) { cancelling = false; m.taskAction(id, "cancel") }
}

@Composable fun Confirm(title: String, text: String, yes: String, no: () -> Unit, ok: () -> Unit) =
    androidx.compose.material3.AlertDialog(no, { TextButton(ok) { Text(yes, color = C.crit) } }, containerColor = C.card,
        dismissButton = { TextButton(no) { Text("返回") } }, title = { Text(title) }, text = { Text(text) })

@Composable fun ChatPage(m: Model, id: Int?, modifier: Modifier) {
    val chat = m.chat?.takeIf { it.id == id }
    val list = rememberLazyListState()
    val messages = chat?.messages.orEmpty()
    // Follow the answer as it grows, but not while the owner is reading further up.
    val atEnd by remember { derivedStateOf { !list.canScrollForward } }
    var seen by remember(id) { mutableStateOf(false) }
    LaunchedEffect(messages.size, messages.lastOrNull()?.shown?.length) {
        if (messages.isNotEmpty() && (atEnd || !seen)) { list.scrollToItem(messages.size, Int.MAX_VALUE / 2); seen = true }
    }
    Column(modifier.fillMaxSize().imePadding()) {
        LazyColumn(Modifier.weight(1f).fillMaxWidth(), list, contentPadding = PaddingValues(12.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            if (id == null) item { NewChat(m) }
            else if (chat == null) item { Box(Modifier.fillMaxWidth().padding(40.dp), Alignment.Center) { CircularProgressIndicator() } }
            items(messages, key = { it.id }) { Bubble(m, it) }
            item("end") { Column { chat?.tasks?.forEach { t ->
                Panel(Modifier.padding(bottom = 8.dp), onClick = { m.openTask(t.id) }) {
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                        Text("#${t.id} ${t.title}", Modifier.weight(1f), maxLines = 1); Chip(Words.state(t.state), stateColor(t.state))
                    }
                }
            } } }
        }
        if (m.canAct) Composer(m, chat?.thinking == true, canTask = chat != null && chat.projectId != null && chat.tasks.isEmpty() && !chat.thinking)
    }
}

@Composable private fun NewChat(m: Model) = Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
    Text("问一句，或者交代一件事", fontSize = 18.sp, fontWeight = FontWeight.Bold)
    Dim("选了项目，Agent 会对着那个项目的代码回答，之后也能把对话变成任务。")
    Row(Modifier.horizontalScroll(rememberScrollState()), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        FilterChip(m.project == null, { m.chooseProject(null) }, { Text("不选项目") })
        for (p in m.data?.projects.orEmpty()) FilterChip(m.project == p.id, { m.chooseProject(p.id) }, { Text(p.name) })
    }
}

@Composable private fun Bubble(m: Model, msg: Message) {
    when (msg.author) {
        "owner" -> Row(Modifier.fillMaxWidth(), Arrangement.End) {
            Text(msg.text, Modifier.widthIn(max = 300.dp).background(C.raised, RoundedCornerShape(14.dp, 14.dp, 4.dp, 14.dp)).padding(horizontal = 12.dp, vertical = 8.dp),
                fontSize = 15.sp, lineHeight = 22.sp)
        }
        "platform" -> msg.card.let { card -> if (card != null) ChatCard(m, msg, card) else Dim(msg.text, Modifier.padding(horizontal = 4.dp)) }
        else -> Column(Modifier.fillMaxWidth(), Arrangement.spacedBy(6.dp)) {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                Text(msg.agentName.ifBlank { "Agent" }, color = C.accent, fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
                if (msg.role == "reviewer") Chip("评审", C.accent2)
                if (msg.writing) Chip(if (msg.ask != null) "等你点头" else if (msg.status == "pending") "排队中" else "正在写", if (msg.ask != null) C.warn else C.accent)
            }
            if (msg.shown.isNotBlank()) MarkdownText(msg.shown)
            msg.ask?.let { ask -> Panel(edge = C.warn.copy(alpha = .5f)) { AskBody(m, ask) { allow, always -> m.answer(msg.id, ask, allow, always) } } }
        }
    }
}

@Composable private fun Composer(m: Model, thinking: Boolean, canTask: Boolean) {
    val c = LocalContext.current
    val speech = remember { Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
        .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
        .putExtra(RecognizerIntent.EXTRA_LANGUAGE, "zh-CN").putExtra(RecognizerIntent.EXTRA_PROMPT, "说出要交代的事") }
    val canSpeak = remember { speech.resolveActivity(c.packageManager) != null }
    val listen = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { r ->
        val said = r.data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()
        // Into the box, not sent: words may have been misheard.
        if (r.resultCode == Activity.RESULT_OK && !said.isNullOrBlank()) m.draft = (m.draft.trimEnd() + " " + said).trim()
    }
    Column(Modifier.fillMaxWidth().background(C.card).padding(horizontal = 8.dp, vertical = 6.dp)) {
        if (canTask) Row(Modifier.padding(start = 4.dp)) { Quiet("把这段对话变成任务", !m.busy) { m.toTask() } }
        Row(verticalAlignment = Alignment.Bottom) {
            OutlinedTextField(m.draft, { m.draft = it }, Modifier.weight(1f), placeholder = { Text("问一句，或者交代一件事") }, maxLines = 6, shape = RoundedCornerShape(14.dp))
            if (canSpeak) IconButton({ listen.launch(speech) }) { Icon(painterResource(R.drawable.ic_mic), "说话", tint = C.accent) }
            if (thinking && m.draft.isBlank()) IconButton({ m.stopAnswer() }) { Icon(painterResource(R.drawable.ic_stop), "停下", tint = C.crit) }
            else IconButton({ m.send() }, enabled = m.draft.isNotBlank() && !m.busy) {
                Icon(painterResource(R.drawable.ic_send), "发送", tint = if (m.draft.isBlank() || m.busy) C.dim else C.accent)
            }
        }
    }
}
