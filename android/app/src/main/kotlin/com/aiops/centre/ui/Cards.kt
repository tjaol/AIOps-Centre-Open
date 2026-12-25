package com.aiops.centre.ui

import android.graphics.BitmapFactory
import android.webkit.WebView
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import com.aiops.centre.Model
import com.aiops.core.Message
import com.aiops.core.bool
import com.aiops.core.int
import com.aiops.core.objects
import com.aiops.core.str
import com.aiops.core.strings
import com.aiops.core.instant
import kotlinx.coroutines.CancellationException
import kotlinx.serialization.json.JsonObject
import java.time.ZoneId
import java.time.format.DateTimeFormatter

// The cards an agent or the platform puts into a chat (ADR-265 to 267); the same as frontend/src/components/ChatCards.tsx.

@Composable fun ChatCard(m: Model, msg: Message, c: JsonObject) {
    val act: Act = { action, text, answers -> m.card(msg.id, action, text, answers) }
    when (c.str("type")) {
        "align" -> AlignCard(m, c, act)
        "preview" -> PreviewCard(m, c, act)
        "words" -> WordsCard(m, c, act)
        "relay" -> RelayCard(m, c, act)
        "result" -> ResultCard(m, c, act)
        else -> {   // a kind this version does not know yet: lead to where it can be answered, never hide it
            val web = LocalUriHandler.current
            Column {
                if (msg.text.isNotBlank()) Dim(msg.text, Modifier.padding(horizontal = 4.dp))
                Quiet("在网页上处理这张卡片") { m.api?.let { web.openUri("${it.server.url}/answers/${m.chat?.id}") } }
            }
        }
    }
}

private typealias Act = (action: String, text: String, answers: List<String>) -> Unit

@Composable private fun Head(text: String, tag: String? = null, color: Color = C.dim) = Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
    Text(text, Modifier.weight(1f, fill = false), fontWeight = FontWeight.SemiBold)
    if (tag != null) Chip(tag, color)
}

@Composable private fun Part(label: String, lines: List<String>, color: Color = C.text) {
    if (lines.isEmpty()) return
    Dim(label)
    for (l in lines) Text("· $l", fontSize = 14.sp, lineHeight = 20.sp, color = color)
}

/** One open question at a time under the buttons: which of them asks for a sentence, or null. */
private data class Say(val action: String, val hint: String, val yes: String = "发送")

@Composable private fun Sentence(say: Say, busy: Boolean, act: Act, close: () -> Unit) =
    ReasonBox(say.hint, true, say.yes, busy, close) { close(); act(say.action, it, emptyList()) }

// ------------------------------------------------------------------ before the work
@OptIn(ExperimentalLayoutApi::class)
@Composable private fun AlignCard(m: Model, c: JsonObject, act: Act) {
    val state = c.str("state"); val view = c["view"] as? JsonObject
    if (state != "open") {
        val head = when (state) {
            "confirmed" -> "✓ 你确认了，就这样做"; "skipped" -> "你说不用问，按推荐的直接做"; "auto" -> "你没回，已按推荐的先做"
            "redraft" -> "在按你说的重画"; "replaced" -> "换成了下面的新草图"; else -> "任务结束了，不用再确认"
        }
        var open by rememberSaveable { mutableStateOf(false) }
        Panel(onClick = { open = !open }) {
            Dim(head + if (state == "redraft" && c.str("note").isNotBlank()) "：${c.str("note")}" else "")
            if (state == "auto") Dim("不对的话直接在下面说，它会改。")
            if (open) {
                if (view != null) Picture(m, view)
                if (c.str("understanding").isNotBlank()) Text(c.str("understanding"), fontSize = 14.sp, lineHeight = 20.sp)
                for (a in c.objects("answers")) Dim("${a.str("q")} ${a.str("a")}" + if (a.str("by") == "platform") " · 平台替你选的" else "")
            }
        }
        return
    }
    val qs = c.objects("questions")
    val picked = remember { mutableStateMapOf<Int, String>() }
    fun pick(i: Int) = qs[i].strings("options").let { o -> picked[i]?.takeIf { it in o } ?: o.getOrNull(qs[i].int("recommended") ?: 0) ?: o.firstOrNull().orEmpty() }
    var say by remember { mutableStateOf<Say?>(null) }
    Panel(edge = C.warn.copy(alpha = .5f)) {
        Head("开工前，先看一眼对不对")
        if (view != null) Picture(m, view)
        if (c.str("understanding").isNotBlank()) Text(c.str("understanding"), fontSize = 15.sp, lineHeight = 22.sp)
        c.strings("not_doing").takeIf { it.isNotEmpty() }?.let { Dim("这次不做：${it.joinToString("、")}") }
        qs.forEachIndexed { i, q ->
            Text(q.str("q") + if (q.bool("irreversible") == true) "（做了收不回）" else "", fontSize = 14.sp, color = if (q.bool("irreversible") == true) C.warn else C.text)
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                q.strings("options").forEachIndexed { n, o ->
                    FilterChip(pick(i) == o, { picked[i] = o }, { Text(o + if (n == q.int("recommended")) "（推荐）" else "") }, enabled = m.canAct && !m.busy)
                }
            }
        }
        if (m.canAct) {
            val s = say
            if (s != null) Sentence(s, m.busy, act) { say = null }
            else FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Primary("对，就这样做", enabled = !m.busy) { act("go", "", qs.indices.map(::pick)) }
                Plain("改一下", enabled = !m.busy) { say = Say("change", "哪里要改？说一句") }
                Plain("不用问，直接做", enabled = !m.busy) { act("skip", "", emptyList()) }
            }
            val until = instant(c.str("until"))?.atZone(ZoneId.systemDefault())?.format(DateTimeFormatter.ofPattern("HH:mm"))
            Dim(if (until != null) "$until 没回，就按推荐的先做，并标明哪些是替你选的。" else "这件事做了收不回，会一直等你。")
        }
    }
}

// ------------------------------------------------------------------ while it is being made
@OptIn(ExperimentalLayoutApi::class)
@Composable private fun PreviewCard(m: Model, c: JsonObject, act: Act) {
    val state = c.str("state")
    var say by remember { mutableStateOf<Say?>(null) }
    Panel {
        Head("第一版能看了，后面还在接着做", when (state) { "open" -> null; "ok" -> "没问题，继续"; "stopped" -> "已停下"; "fixing" -> "按你说的在改"; else -> "已经做完" },
            if (state == "stopped") C.warn else C.dim)
        (c["view"] as? JsonObject)?.let { Picture(m, it) }
        Part("已经有的", c.strings("ready")); Part("还在做", c.strings("doing")); Part("和你确认的不一样", c.strings("differs"), C.warn)
        val s = say
        if (!m.canAct || state != "open" && state != "stopped") return@Panel
        if (s != null) Sentence(s, m.busy, act) { say = null }
        else if (state == "open") FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Plain("没问题，继续", enabled = !m.busy) { act("ok", "", emptyList()) }
            Plain("方向不对，先停", enabled = !m.busy, color = C.warn) { act("stop", "", emptyList()) }
        } else Plain("说一句哪里不对，接着做", enabled = !m.busy) { say = Say("fix", "哪里不对？说一句就接着做") }
        Dim(if (state == "open") "不回也行，它会接着做。想改就直接说，任务不会停。" else "已经做的都还在。")
    }
}

@Composable private fun WordsCard(m: Model, c: JsonObject, act: Act) {
    val who = c.objects("items").map { it.str("agent_name") }.filter { it.isNotBlank() }.distinct().joinToString("、").ifEmpty { "Agent" }
    Column(Modifier.padding(horizontal = 4.dp)) {
        Dim(when (c.str("state")) {
            "waiting" -> "收到，会传给 $who，它做完手上这一步就看"; "sent" -> "$who 看到了，正在改"; "done" -> "✓ $who 改好了"
            "withdrawn" -> "没有传给任务，单独回答"; else -> "任务已经结束"
        })
        if (m.canAct && c.str("state") == "waiting") Quiet("不是说这个任务，单独回答我", !m.busy) { act("separate", "", emptyList()) }
    }
}

// ------------------------------------------------------------------ one makes, another checks
@OptIn(ExperimentalLayoutApi::class)
@Composable private fun RelayCard(m: Model, c: JsonObject, act: Act) {
    val state = c.str("state"); val running = state == "running"; val asks = state == "need_owner"
    val steps = c.objects("steps"); val now = steps.lastOrNull()
    Panel(edge = if (asks) C.warn.copy(alpha = .5f) else C.line) {
        Head(when {
            running && now != null && now.str("kind") == "check" -> "接力中：${now.str("agent_name")} 在做第 ${c.int("round") ?: 1} 次检查"
            running -> "接力中：${now?.str("agent_name").orEmpty()} 在做"
            state == "finished" -> "接力做完了"; asks -> "接力停下了，等你决定"; else -> "接力停下了"
        })
        var made = 0
        for (s in steps) {
            val again = s.str("kind") == "make" && made > 0
            if (s.str("kind") == "make") made++
            val color = when (s.str("state")) { "running" -> C.accent; "done" -> C.good; else -> C.crit }
            Text("${s.str("agent_name")} ${if (s.str("kind") == "check") "查" else if (again) "改" else "做"}", color = color, fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
            Dim(s.str("note").ifBlank { when (s.str("state")) { "running" -> "进行中"; "done" -> "做完了"; "stopped" -> "停下了"; else -> "没做成" } })
        }
        if (running) Dim(if (c.bool("merge") == true) "最后：测试和审核通过就合并" else "最后：做好只叫你一次")
        for (f in c.objects("findings")) Text("${when (f.str("state")) { "fixed" -> "已改"; "minor" -> "小问题，没改"; else -> "在改" }}：${f.str("summary")}",
            fontSize = 13.sp, lineHeight = 18.sp, color = if (f.str("state") == "open") C.warn else C.dim)
        if (c.str("note").isNotBlank()) Dim(c.str("note"))
        if (!m.canAct || !running && !asks) return@Panel
        LaunchedEffect(Unit) { m.loadAgents() }
        val others = m.agents.filter { it.enabled && "review" in it.capabilities && it.id != c.str("maker") && it.id != c.str("checker") }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (asks) Primary("再来几轮", enabled = !m.busy) { act("more", "", emptyList()) }
            Plain("现在就给我看", enabled = !m.busy) { act("show", "", emptyList()) }
            if (others.isNotEmpty()) Box {
                var open by remember { mutableStateOf(false) }
                Plain("换人来查", enabled = !m.busy) { open = true }
                DropdownMenu(open, { open = false }) {
                    for (a in others) DropdownMenuItem({ Text(a.name.ifBlank { a.id }) }, { open = false; act("switch", a.id, emptyList()) })
                }
            }
            Plain("停下", enabled = !m.busy, color = C.warn) { act("stop", "", emptyList()) }
        }
        if (running) Dim("最多来回 ${c.int("max") ?: 3} 轮，还不行就停下来问你。")
    }
}

// ------------------------------------------------------------------ done
@OptIn(ExperimentalLayoutApi::class)
@Composable private fun ResultCard(m: Model, c: JsonObject, act: Act) {
    val state = c.str("state"); val open = state == "open"
    var say by remember { mutableStateOf<Say?>(null) }
    Panel(edge = if (open) C.good.copy(alpha = .5f) else C.line) {
        Head("做好了，看看是不是你要的", when (state) { "open" -> null; "accepted" -> "你收下了"; "fixing" -> "按你说的在改"; "rejected" -> "在重新做"; else -> "有更新的了" })
        (c["agreed_view"] as? JsonObject)?.let { Dim("你确认的"); Picture(m, it) }
        (c["view"] as? JsonObject)?.let { Dim("做出来的"); Picture(m, it) }
        for (l in c.strings("lines")) Text(l, fontSize = 14.sp, lineHeight = 20.sp)
        if (c.str("warn").isNotBlank()) Text(c.str("warn"), color = C.warn, fontSize = 14.sp, lineHeight = 20.sp)
        if (!open || !m.canAct) return@Panel
        val s = say
        if (s != null) Sentence(s, m.busy, act) { say = null }
        else FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Primary("就是它", enabled = !m.busy) { act("accept", "", emptyList()) }
            Plain("差一点", enabled = !m.busy) { say = Say("almost", "差在哪里？说一句就接着改") }
            Plain("不对", enabled = !m.busy, color = C.crit) { say = Say("no", "哪里不对？说一句就重新做") }
        }
        Dim(if (c.bool("delivered") == true) "已经合并。" else "点「就是它」就去跑测试、审核、合并。")
    }
}

// ------------------------------------------------------------------ the picture
/** An agent's page is shown as a picture of a page: no script runs, nothing is loaded from anywhere. */
fun sealed(html: String) = """<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:"><meta name="viewport" content="width=device-width"><style>body{margin:12px;font-family:sans-serif}</style>$html"""

/** Small in the card; a tap shows it in full. */
@Composable private fun Picture(m: Model, v: JsonObject) {
    val token = v.str("token")
    var full by rememberSaveable { mutableStateOf(false) }
    val got by produceState<Result<ByteArray>?>(null, token) {
        value = try { Result.success(m.api!!.upload(token)) } catch (e: CancellationException) { throw e } catch (e: Exception) { Result.failure(e) }
    }
    val bytes = got?.getOrNull()
    if (bytes == null) { Dim(if (got == null) "图在打开…" else "图打不开了"); return }
    val shape = RoundedCornerShape(8.dp)
    Box(Modifier.fillMaxWidth().height(200.dp).clip(shape).border(1.dp, C.line, shape).clipToBounds()) {
        ViewBody(v.str("type"), bytes, small = true)
        Box(Modifier.fillMaxSize().clickable(onClickLabel = "放大看") { full = true }, Alignment.BottomEnd) {
            Text("放大看", Modifier.padding(6.dp).background(C.bg.copy(alpha = .8f), RoundedCornerShape(6.dp)).padding(horizontal = 8.dp, vertical = 3.dp), color = C.accent, fontSize = 13.sp)
        }
    }
    if (full) Dialog({ full = false }, DialogProperties(usePlatformDefaultWidth = false)) {
        Column(Modifier.fillMaxSize().background(C.bg).systemBarsPadding()) {
            Row(Modifier.padding(horizontal = 12.dp)) { Quiet("关闭") { full = false } }
            Box(Modifier.weight(1f).fillMaxWidth()) { ViewBody(v.str("type"), bytes, small = false) }
        }
    }
}

@Composable private fun ViewBody(type: String, bytes: ByteArray, small: Boolean) = when (type) {
    "image" -> {
        val bitmap = remember(bytes) { decode(bytes) }
        if (bitmap == null) Dim("图打不开了", Modifier.padding(8.dp))
        else Image(bitmap.asImageBitmap(), "图", Modifier.fillMaxSize(), contentScale = ContentScale.Fit)
    }
    "markdown" -> Box(Modifier.fillMaxSize().then(if (small) Modifier else Modifier.verticalScroll(rememberScrollState())).padding(10.dp)) { MarkdownText(bytes.decodeToString()) }
    else -> AndroidView({ ctx ->
        WebView(ctx).apply {
            settings.javaScriptEnabled = false
            settings.blockNetworkLoads = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.builtInZoomControls = !small
            settings.displayZoomControls = false
            // No link leads anywhere either.
            webViewClient = object : android.webkit.WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView, request: android.webkit.WebResourceRequest) = true
            }
            loadDataWithBaseURL(null, sealed(bytes.decodeToString()), "text/html", "utf-8", null)
        }
    }, Modifier.fillMaxSize(), onRelease = { it.destroy() })
}

/** A screenshot can be far larger than the phone's screen: read it no larger than needed. */
private fun decode(bytes: ByteArray) = BitmapFactory.Options().run {
    inJustDecodeBounds = true
    BitmapFactory.decodeByteArray(bytes, 0, bytes.size, this)
    inSampleSize = 1
    while (outWidth / inSampleSize > 2400 || outHeight / inSampleSize > 4800) inSampleSize *= 2
    inJustDecodeBounds = false
    BitmapFactory.decodeByteArray(bytes, 0, bytes.size, this)
}
