package com.aiops.centre

import android.app.Application
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.aiops.core.AgentInfo
import com.aiops.core.Api
import com.aiops.core.ApiException
import com.aiops.core.Approval
import com.aiops.core.Ask
import com.aiops.core.AttentionItem
import com.aiops.core.Conversation
import com.aiops.core.Dashboard
import com.aiops.core.Explain
import com.aiops.core.Project
import com.aiops.core.Release
import com.aiops.core.Server
import com.aiops.core.Target
import com.aiops.core.Task
import com.aiops.core.Waiting
import com.aiops.core.problem
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.FlowPreview
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.debounce
import kotlinx.coroutines.flow.receiveAsFlow
import kotlinx.coroutines.launch

enum class Tab(val label: String) { HOME("总览"), INBOX("待办"), CHATS("对话"), TASKS("任务"), ME("我的") }

/** A page opened over the tabs. */
sealed interface Page {
    data class OfTask(val id: Int) : Page
    /** null: a question that is not asked yet. */
    data class OfChat(val id: Int?) : Page
}

/** Everything the platform told us at one moment. */
data class Snapshot(
    val dashboard: Dashboard = Dashboard(),
    val attention: List<AttentionItem> = emptyList(),
    val approvals: List<Approval> = emptyList(),
    val waiting: List<Waiting> = emptyList(),
    val tasks: List<Task> = emptyList(),
    val chats: List<Conversation> = emptyList(),
    val projects: List<Project> = emptyList(),
) {
    /** What the owner has to decide; one an agent is deciding does not count (ADR-131). */
    val toDecide: Int get() = approvals.count { !it.delegated } + waiting.size
    fun project(id: Int?): String = projects.firstOrNull { it.id == id }?.name.orEmpty()
}

@OptIn(FlowPreview::class)
class Model(app: Application) : AndroidViewModel(app) {
    private val store = (app as App).store

    var api by mutableStateOf(store.server?.let { Api(it) }); private set
    var role by mutableStateOf("admin"); private set
    val canAct: Boolean get() = role != "observer"
    var data by mutableStateOf<Snapshot?>(null); private set
    var online by mutableStateOf(false); private set
    var refreshing by mutableStateOf(false); private set
    var busy by mutableStateOf(false); private set
    /** One line at the bottom of the screen; the screen clears it once shown. */
    var notice by mutableStateOf<String?>(null)

    var tab by mutableStateOf(Tab.HOME)
    val pages = mutableStateListOf<Page>()
    /** How often a notification led to the inbox: each time it shows its top. */
    var arrivals by mutableIntStateOf(0); private set

    var task by mutableStateOf<Task?>(null); private set
    var explain by mutableStateOf<Explain?>(null); private set
    var chat by mutableStateOf<Conversation?>(null); private set
    var draft by mutableStateOf("")
    var project by mutableStateOf(store.project)
        private set
    var update by mutableStateOf<Release?>(null); private set
    var downloading by mutableStateOf<Float?>(null); private set
    val lastUrl: String get() = store.lastUrl
    var watching by mutableStateOf(store.watching); private set

    private val changed = Channel<Unit>(Channel.CONFLATED)
    private var live: Job? = null
    private var chatJob: Job? = null

    init {
        viewModelScope.launch { changed.receiveAsFlow().debounce(400).collect { load() } }
    }

    // ------------------------------------------------------------------ signing in
    /** Tries the address and token before keeping them. */
    fun signIn(server: Server) = act {
        val next = Api(server)
        role = next.me().role
        store.server = server
        api = next; watching = store.watching
        data = null; pages.clear(); tab = Tab.HOME
        resume()
    }

    fun signOut() {
        WatchService.stop(getApplication())
        pause(); chatJob?.cancel()
        store.server = null
        api = null; data = null; chat = null; task = null; draft = ""; project = null; pages.clear()
    }

    // ------------------------------------------------------------------ live while the app is open
    fun resume() {
        val api = api ?: return
        if (live?.isActive == true) return
        WatchService.start(getApplication())
        live = viewModelScope.launch {
            launch { load() }
            launch { runCatching { role = api.me().role } }
            launch { runCatching { update = Updater.newer(api) } }
            while (true) {
                try {
                    api.events(api.eventCursor()).collect { ev ->
                        online = true
                        if (ev.type != "idle") changed.trySend(Unit)
                    }
                } catch (e: CancellationException) {
                    throw e
                } catch (e: ApiException) {
                    if (e.unauthorized) { expired(); return@launch }
                } catch (_: Exception) { /* offline: tried again below */ }
                online = false
                delay(3000)
            }
        }
    }

    /** In the background the watch service listens; two connections would only cost battery. */
    fun pause() { live?.cancel(); live = null; online = false }

    private fun expired() { notice = "登录已失效，请重新扫码"; signOut() }

    private suspend fun load() {
        val api = api ?: return
        try {
            data = coroutineScope {
                val dashboard = async { api.dashboard() }
                val attention = async { api.attention() }
                val approvals = async { api.approvals() }
                val waiting = async { api.waiting() }
                val tasks = async { api.tasks() }
                val chats = async { api.conversations() }
                val projects = async { api.projects() }
                Snapshot(dashboard.await(), attention.await(), approvals.await(), waiting.await(),
                    tasks.await().sortedByDescending { it.updatedAt }, chats.await(), projects.await())
            }
            (pages.lastOrNull() as? Page.OfTask)?.let { loadTask(it.id) }
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            if (e is ApiException && e.unauthorized) expired() else if (data == null || refreshing) notice = problem(e)
        }
    }

    fun refresh() = viewModelScope.launch { refreshing = true; try { load() } finally { refreshing = false } }

    // ------------------------------------------------------------------ moving around
    fun go(target: Target) = when (target) {
        Target.Inbox -> { pages.clear(); tab = Tab.INBOX; arrivals++ }
        is Target.OfTask -> openTask(target.id)
        is Target.OfChat -> openChat(target.id)
    }
    fun openTask(id: Int) {
        if (task?.id != id) { task = data?.tasks?.firstOrNull { it.id == id }; explain = null }
        push(Page.OfTask(id))
        viewModelScope.launch { runCatching { loadTask(id) }.onFailure { if (it !is CancellationException) notice = problem(it) } }
    }
    fun openChat(id: Int?) {
        if (chat?.id != id) chat = null
        push(Page.OfChat(id))
        follow(id)
    }
    private fun push(p: Page) { pages.remove(p); pages.add(p) }
    fun back() {
        pages.removeLastOrNull()
        val top = pages.lastOrNull()
        if (top !is Page.OfChat) chatJob?.cancel() else follow(top.id)
        if (top is Page.OfTask) openTask(top.id)
    }
    val place: Target? get() = when (val p = pages.lastOrNull()) {
        is Page.OfTask -> Target.OfTask(p.id)
        is Page.OfChat -> p.id?.let { Target.OfChat(it) }
        null -> if (tab == Tab.INBOX) Target.Inbox else null
    }

    private suspend fun loadTask(id: Int) {
        val api = api ?: return
        val t = api.task(id)
        val e = if (t.state in setOf("failed", "blocked", "cancelled", "paused")) runCatching { api.explain(id) }.getOrNull() else null
        if ((pages.lastOrNull() as? Page.OfTask)?.id == id) { task = t; explain = e }
    }

    private fun follow(id: Int?) {
        chatJob?.cancel()
        val api = api ?: return
        if (id == null) return
        chatJob = viewModelScope.launch {
            try { api.conversationStream(id).collect { chat = it } }
            catch (e: CancellationException) { throw e }
            catch (e: Exception) { notice = problem(e) }
        }
    }

    // ------------------------------------------------------------------ doing things
    /** One action at a time; what went wrong is said, and the lists are read again either way. */
    private fun act(done: String? = null, block: suspend () -> Unit) {
        if (busy) return
        busy = true
        viewModelScope.launch {
            try { block(); if (done != null) notice = done }
            catch (e: CancellationException) { throw e }
            catch (e: Exception) { notice = problem(e) }
            finally { busy = false; changed.trySend(Unit) }
        }
    }

    fun approve(a: Approval) = act("已批准") { api!!.approve(a) }
    fun reject(a: Approval, reason: String, rework: Boolean) =
        act(if (rework) "已退回修改" else "已拒绝") { api!!.reject(a, reason.trim(), rework) }
    fun answer(w: Waiting, allow: Boolean, always: Boolean = false) = act(if (allow) "已允许" else "已拒绝") {
        val ask = Ask.of(w.ask)
        when {
            w.kind == "chat" && ask != null && w.conversationId != null -> api!!.answerAsk(w.conversationId!!, w.messageId, ask, allow, always)
            w.kind == "terminal" && w.terminalId != null -> api!!.answerTerminal(w.terminalId!!, w.messageId, allow)
            else -> throw ApiException(0, "这个版本的应用还不能处理这一项，请在网页上操作")
        }
    }
    fun answer(message: Int, ask: Ask, allow: Boolean, always: Boolean = false) {
        val id = chat?.id ?: return
        act(if (allow) "已允许" else "已拒绝") { api!!.answerAsk(id, message, ask, allow, always) }
    }
    /** A button of a card; [message] names the card, so a tap can never reach another one. */
    fun card(message: Int, action: String, text: String = "", answers: List<String> = emptyList()) {
        val id = chat?.id ?: return
        act { val now = api!!.card(id, message, action, text.trim(), answers); if (chat?.id == id) chat = now }
    }
    var agents by mutableStateOf<List<AgentInfo>>(emptyList()); private set
    fun loadAgents() { if (agents.isEmpty()) viewModelScope.launch { runCatching { agents = api!!.agents() } } }

    fun taskAction(id: Int, action: String) = act { api!!.taskAction(id, action); loadTask(id) }
    fun continueTask(id: Int, text: String) = act("已经带着新条件继续") { api!!.continueTask(id, text.trim()); loadTask(id) }

    fun send() {
        val text = draft.trim()
        val open = pages.lastOrNull() as? Page.OfChat ?: return
        if (text.isEmpty()) return
        act {
            val conv = if (open.id == null) api!!.ask(text, project) else api!!.followUp(open.id, text)
            draft = ""   // only now: a question that did not arrive stays in the box
            chat = conv
            if (open.id == null) {
                pages.remove(open); pages.add(Page.OfChat(conv.id)); follow(conv.id)
            }
        }
    }
    fun stopAnswer() { val id = chat?.id ?: return; act { chat = api!!.stopAnswer(id) } }
    fun toTask() { val id = chat?.id ?: return; act("已建成任务并开始") { chat = api!!.toTask(id) } }

    fun chooseProject(id: Int?) { project = id; store.project = id }

    /** Text shared from another app: a new question, ready to be added to. */
    fun share(text: String) { if (api != null) { openChat(null); draft = text.take(20_000) } }

    fun watch(on: Boolean) {
        store.watching = on; watching = on
        if (on) WatchService.start(getApplication()) else WatchService.stop(getApplication())
    }

    fun checkUpdate() = act { update = Updater.newer(api!!); if (update == null) notice = "已经是最新版本" }
    fun installUpdate() {
        val r = update ?: return
        act {
            downloading = 0f
            try { Updater.install(getApplication(), api!!, r) { downloading = it } } finally { downloading = null }
        }
    }
}
