package com.aiops.centre.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Badge
import androidx.compose.material3.BadgedBox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FloatingActionButton
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.IconButton
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.aiops.centre.Model
import com.aiops.centre.Page
import com.aiops.centre.R
import com.aiops.centre.Tab
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.filterNotNull

private fun icon(t: Tab) = when (t) {
    Tab.HOME -> R.drawable.ic_home; Tab.INBOX -> R.drawable.ic_inbox; Tab.CHATS -> R.drawable.ic_chat
    Tab.TASKS -> R.drawable.ic_tasks; Tab.ME -> R.drawable.ic_me
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable fun Root(m: Model) {
    val snack = remember { SnackbarHostState() }
    // Not keyed on the notice itself: clearing it would cancel the effect and take the line away at once.
    LaunchedEffect(m) {
        snapshotFlow { m.notice }.filterNotNull().collectLatest { text -> snack.showSnackbar(text); if (m.notice == text) m.notice = null }
    }
    if (m.api == null) {
        Scaffold(snackbarHost = { SnackbarHost(snack) }) { SignIn(m, Modifier.padding(it)) }
        return
    }
    val page = m.pages.lastOrNull()
    BackHandler(page != null) { m.back() }
    BackHandler(page == null && m.tab != Tab.HOME) { m.tab = Tab.HOME }
    val bar = TopAppBarDefaults.topAppBarColors(containerColor = C.bg, scrolledContainerColor = C.bg)
    Scaffold(
        snackbarHost = { SnackbarHost(snack) },
        topBar = {
            if (page != null) TopAppBar(colors = bar,
                navigationIcon = { IconButton({ m.back() }) { Icon(painterResource(R.drawable.ic_back), "返回") } },
                title = { Text(when (page) { is Page.OfTask -> "任务 #${page.id}"; is Page.OfChat -> m.chat?.title?.ifBlank { null } ?: if (page.id == null) "新对话" else "对话" },
                    maxLines = 1, overflow = TextOverflow.Ellipsis, fontSize = 17.sp, fontWeight = FontWeight.SemiBold) })
            else TopAppBar(colors = bar, title = { Text(m.tab.label, fontWeight = FontWeight.Bold) },
                actions = { Box(Modifier.padding(end = 14.dp)) { if (m.online) Chip("实时", C.good) else Chip("连接中", C.warn) } })
        },
        bottomBar = {
            if (page == null) NavigationBar(containerColor = C.card) {
                for (t in Tab.entries) NavigationBarItem(selected = m.tab == t, onClick = { m.tab = t }, colors = NavigationBarItemDefaults.colors(selectedTextColor = C.accent), label = { Text(t.label) }, icon = {
                    val n = if (t == Tab.INBOX) m.data?.toDecide ?: 0 else 0
                    BadgedBox({ if (n > 0) Badge(containerColor = C.crit, contentColor = C.bg) { Text("$n") } }) { Icon(painterResource(icon(t)), null) }
                })
            }
        },
        floatingActionButton = {
            if (page == null && m.canAct && (m.tab == Tab.HOME || m.tab == Tab.CHATS))
                FloatingActionButton({ m.openChat(null) }, containerColor = C.accent, contentColor = C.bg) { Icon(painterResource(R.drawable.ic_add), "新对话") }
        },
    ) { inner ->
        val space = Modifier.padding(inner).consumeWindowInsets(inner)
        val data = m.data
        when {
            page is Page.OfTask -> TaskPage(m, page.id, space)
            page is Page.OfChat -> ChatPage(m, page.id, space)
            m.tab == Tab.ME -> MePage(m, space)
            data == null -> Box(space.fillMaxSize(), Alignment.Center) {
                if (m.refreshing || m.online) CircularProgressIndicator() else Waiting(m)
            }
            else -> PullToRefreshBox(m.refreshing, { m.refresh() }, space.fillMaxSize()) {
                when (m.tab) {
                    Tab.HOME -> HomePage(m, data)
                    Tab.INBOX -> InboxPage(m, data)
                    Tab.CHATS -> ChatsPage(m, data)
                    else -> TasksPage(m, data)
                }
            }
        }
    }
}
