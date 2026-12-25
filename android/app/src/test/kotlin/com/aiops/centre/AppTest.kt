package com.aiops.centre

import android.app.Notification
import android.app.NotificationManager
import android.content.Intent
import android.graphics.Bitmap
import android.os.Looper
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.test.ComposeTimeoutException
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onFirst
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.printToString
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import com.aiops.core.Server
import com.aiops.core.Target
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import java.io.File
import java.util.concurrent.CopyOnWriteArrayList

/** The JVM has no phone key store. */
class TestApp : App() {
    override val store by lazy {
        Store(this, object : Vault {
            override fun seal(text: String) = text.reversed()
            override fun open(sealed: String) = sealed.reversed()
        })
    }
}

/** The whole app on a simulated phone, talking to a small stand-in for the platform.
 * With AIOPS_SHOTS=<folder> it also saves what the screens look like. */
@RunWith(RobolectricTestRunner::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(application = TestApp::class, sdk = [36], qualifiers = "zh-rCN-w390dp-h844dp-xxhdpi")
class AppTest {
    @get:Rule val ui = createEmptyComposeRule()
    private val web = MockWebServer()
    private val app: App get() = ApplicationProvider.getApplicationContext()
    private val sent = CopyOnWriteArrayList<Pair<String, String>>()
    @Volatile private var socket: WebSocket? = null
    private val answers = java.util.concurrent.ConcurrentHashMap(mapOf(
        "/me" to """{"role":"admin"}""",
        "/dashboard" to """{"task_states":{"running":1,"failed":1},"agents":[{"id":"claude-01","display_name":"Claude A","active_runs":1}]}""",
        "/attention" to """{"items":[{"kind":"task_failed","task_id":7,"title":"导出报表","headline":"测试没过","fix":"点重试","stopped_at":"2026-12-24T09:00:00Z"}]}""",
        "/approvals" to """[{"id":4,"task_id":9,"category":"final","target_hash":"h9","status":"pending","task_title":"登录页","created_at":"2026-12-24T09:00:00Z","snapshot":{"tests_passed":true,"diff_stat":" 2 files changed, 19 insertions(+)","unverified":[{"file":"README.md","text":"没有连过真的数据库"}]}}]""",
        "/waiting" to """[{"key":"chat:5","kind":"chat","title":"改 README","message_id":5,"conversation_id":3,"since":"2026-12-24T09:00:00Z","ask":{"request_id":"r1","tool":"Bash","input":{"command":"npm test"},"key":"Bash:npm test","person_only":""}}]""",
        "/tasks" to """[{"id":9,"project_id":1,"title":"登录页","state":"awaiting_approval","waiting_on":"approval","updated_at":"2026-12-24T09:00:00Z"},{"id":7,"project_id":1,"title":"导出报表","state":"failed","updated_at":"2026-12-24T08:00:00Z"}]""",
        "/tasks/7" to """{"id":7,"project_id":1,"title":"导出报表","state":"failed"}""",
        "/tasks/7/explain" to """{"headline":"测试没过","cause":"编码不对","fix":"点重试","actions":["retry"]}""",
        "/projects" to """[{"id":1,"name":"商城"}]""",
        "/conversations" to """[{"id":3,"project_id":1,"title":"改 README","thinking":true,"updated_at":"2026-12-24T09:00:00Z"}]""",
        "/conversations/3/stream" to "data: {\"id\":3,\"project_id\":1,\"title\":\"改 README\",\"messages\":[{\"id\":1,\"author\":\"owner\",\"text\":\"改一下\",\"status\":\"done\"},{\"id\":2,\"author\":\"agent\",\"agent_name\":\"Claude A\",\"text\":\"改好了，见 `README.md`\",\"status\":\"done\"}]}\n\n",
        "/events/cursor" to """{"latest_id":10}""",
        "/settings" to """{"editable":{"push_quiet_hours":{"value":""},"digest_timezone":{"value":"UTC"}}}""",
    ))

    @Before fun up() {
        web.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.url.encodedPath.removePrefix("/api/v1")
                if (path == "/ws/all") return MockResponse.Builder().webSocketUpgrade(object : WebSocketListener() {
                    override fun onOpen(webSocket: WebSocket, response: Response) { socket = webSocket }
                }).build()
                if (request.url.encodedPath.startsWith("/app/")) return MockResponse(code = 404)
                if (request.headers["Authorization"] != "Bearer good") return MockResponse(code = 401, body = "{}")
                if (request.method == "POST") { sent += path to request.body!!.utf8(); return MockResponse(body = answers[path] ?: "{}") }
                return answers[path]?.let { MockResponse(body = it) } ?: MockResponse(code = 404, body = "{}")
            }
        }
        web.start()
        shadowOf(app).grantPermissions(android.Manifest.permission.POST_NOTIFICATIONS)
    }
    @After fun down() = web.close()

    private val url get() = web.url("/").toString().trimEnd('/')
    private fun signedIn() { app.store.server = Server(url, "good") }
    private fun see(text: String) = try {
        ui.waitUntil(15_000) { ui.onAllNodesWithText(text, substring = true).fetchSemanticsNodes().isNotEmpty() }
    } catch (e: ComposeTimeoutException) {
        throw AssertionError("\"$text\" is not on the screen:\n${ui.onRoot().printToString()}", e)
    }
    private fun tap(text: String) { see(text); ui.onAllNodesWithText(text).onFirst().performClick() }
    private fun shot(name: String) {
        val dir = System.getenv("AIOPS_SHOTS") ?: return
        ui.waitForIdle()
        File(dir, "$name.png").outputStream().use { ui.onRoot().captureToImage().asAndroidBitmap().compress(Bitmap.CompressFormat.PNG, 100, it) }
    }

    @Test fun `a wrong token does not sign in, the right one does`() {
        ActivityScenario.launch(MainActivity::class.java).use {
            see("扫码登录"); shot("sign-in")
            tap("手动输入地址和口令")
            ui.onAllNodes(hasSetTextAction())[0].performScrollTo().performTextInput(url)
            ui.onAllNodes(hasSetTextAction())[1].performScrollTo().performTextInput("bad")
            ui.onNodeWithText("登录").performScrollTo().performClick()
            see("口令不对")
            assertNull(app.store.server)
            ui.onAllNodes(hasSetTextAction())[1].performTextInput("x")   // the box keeps what was typed
            it.onActivity { a -> androidx.lifecycle.ViewModelProvider(a)[Model::class.java].signIn(Server(url, "good")) }
            see("需要注意")
            assertEquals(Server(url, "good"), app.store.server)
        }
    }

    @Test fun `an approval shows its risk and is approved with what was shown`() {
        signedIn()
        ActivityScenario.launch(MainActivity::class.java).use {
            see("测试没过"); shot("home")
            tap("待办")
            see("没有真正跑过：README.md"); see("改了 2 个文件，+19 −0"); see("npm test"); shot("inbox")
            tap("批准")
            ui.waitUntil(10_000) { sent.any { it.first == "/approvals/4/approve" } }
            assertEquals("""{"target_hash":"h9"}""", sent.first { it.first == "/approvals/4/approve" }.second)
            ui.waitUntil(10_000) { ui.onAllNodesWithText("已批准").fetchSemanticsNodes().isNotEmpty() }
            tap("允许")
            ui.waitUntil(10_000) { sent.any { it.first == "/conversations/3/permission" } }
            assertEquals("""{"msg_id":5,"request_id":"r1","allow":true,"always":false}""", sent.last().second)
        }
    }

    @Test fun `rejecting asks first`() {
        signedIn()
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("待办"); see("登录页")
            ui.onAllNodesWithText("要求返工").onFirst().performClick()
            see("确定退回"); assertTrue(sent.isEmpty()); shot("reject")
            ui.onNode(hasSetTextAction()).performTextInput("按钮太小")
            tap("确定退回")
            ui.waitUntil(10_000) { sent.isNotEmpty() }
            assertEquals("""{"reason":"按钮太小","rework":true}""", sent.single().second)
        }
    }

    @Test fun `a notification shows the new card, not the place the list was left at`() {
        signedIn()
        fun cards(ids: IntProgression) = ids.joinToString(",", "[", "]") { """{"id":$it,"task_id":$it,"category":"final","target_hash":"h","status":"pending","task_title":"第${it}件","created_at":"2026-12-24T09:00:00Z"}""" }
        answers["/waiting"] = "[]"; answers["/approvals"] = cards(9 downTo 1)
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("待办"); see("第9件")
            answers["/approvals"] = cards(10 downTo 1)
            it.onActivity { a -> androidx.lifecycle.ViewModelProvider(a)[Model::class.java].run { go(Target.Inbox); refresh() } }
            ui.waitUntil(10_000) { ui.onAllNodesWithText("第10件", substring = true).fetchSemanticsNodes().isNotEmpty() }
            ui.onNodeWithText("第10件", substring = true).assertIsDisplayed()
        }
    }

    @Test fun `an observer sees everything and can change nothing`() {
        signedIn(); answers["/me"] = """{"role":"observer"}"""
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("待办"); see("登录页"); ui.waitForIdle()
            ui.waitUntil(10_000) { ui.onAllNodesWithText("批准").fetchSemanticsNodes().isEmpty() }
            assertTrue(ui.onAllNodesWithText("允许").fetchSemanticsNodes().isEmpty())
        }
    }

    @Test fun `a notification opens its task, back leads home`() {
        signedIn()
        val open = Intent(app, MainActivity::class.java).putExtra(Notifier.EXTRA, Target.OfTask(7).encode())
        ActivityScenario.launch<MainActivity>(open).use {
            see("编码不对"); see("加条件继续做"); shot("task")
            ui.onNodeWithContentDescription("返回").performClick()
            see("需要注意")
        }
    }

    @Test @Config(qualifiers = "w360dp-h740dp-xxhdpi") fun `the last tab holds notifications and signing out`() {
        signedIn()
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("我的"); see("有事通知我"); see("手机睡着时可能收不到"); shot("me")
            tap("退出登录"); ui.waitForIdle()
            assertEquals(Server(url, "good"), app.store.server)   // asks first
        }
    }

    @Test fun `cancelling a task asks first`() {
        signedIn()
        val open = Intent(app, MainActivity::class.java).putExtra(Notifier.EXTRA, Target.OfTask(7).encode())
        ActivityScenario.launch<MainActivity>(open).use {
            tap("取消任务"); see("取消这个任务？"); assertTrue(sent.isEmpty())
            tap("返回"); ui.waitForIdle(); assertTrue(sent.isEmpty())
        }
    }

    @Test fun `shared text waits in the box, a question that fails stays there`() {
        signedIn()
        val share = Intent(Intent.ACTION_SEND).setClass(app, MainActivity::class.java).setType("text/plain").putExtra(Intent.EXTRA_TEXT, "看看这个链接")
        ActivityScenario.launch<MainActivity>(share).use {
            see("看看这个链接"); see("商城"); assertTrue(sent.isEmpty()); shot("new-chat")
            ui.onNodeWithContentDescription("发送").performClick()   // the stand-in answers "[...]": not a conversation
            ui.waitUntil(10_000) { sent.isNotEmpty() }
            see("看看这个链接")
        }
    }

    @Test fun `a conversation is read as it comes`() {
        signedIn()
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("对话"); tap("改 README"); see("改好了"); shot("chat")
            ui.onNode(hasSetTextAction()).performTextInput("再改短一点")
            ui.onNodeWithContentDescription("发送").performClick()
            ui.waitUntil(10_000) { sent.any { it.first == "/conversations/3/messages" } }
        }
    }

    private fun chatOf(card: String) {
        answers["/conversations/3/stream"] = "data: {\"id\":3,\"title\":\"改 README\",\"messages\":[{\"id\":8,\"author\":\"platform\",\"kind\":\"card\",\"text\":\"一张卡片\",\"status\":\"done\",\"data\":{\"card\":$card}}]}\n\n"
        answers["/conversations/3/cards/8"] = """{"id":3,"title":"改 README","messages":[]}"""
    }

    @Test fun `before the work the owner picks and says go`() {
        signedIn()
        chatOf("""{"type":"align","state":"open","understanding":"把登录页改成两栏","not_doing":["不动后台"],"questions":[{"q":"按钮放哪边？","options":["左边","右边"],"recommended":0},{"q":"旧数据怎么办？","options":["留着","删掉"],"recommended":0,"irreversible":true}],"until":null,"view":{"type":"html","token":"abc.html","name":"草图"}}""")
        answers["/conversations/uploads/abc.html"] = "<h1>登录</h1>"
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("对话"); tap("改 README"); see("开工前，先看一眼对不对"); see("放大看"); see("左边（推荐）")
            tap("右边"); shot("align")
            ui.onNodeWithText("对，就这样做").performScrollTo().performClick()
            ui.waitUntil(10_000) { sent.isNotEmpty() }
            assertEquals("/conversations/3/cards/8" to """{"action":"go","text":"","answers":["右边","留着"]}""", sent.single())
        }
    }

    @Test fun `a result that is almost right needs a sentence`() {
        signedIn()
        chatOf("""{"type":"result","state":"open","lines":["测试通过","改了 3 个文件"],"warn":"没有在手机上看过","delivered":false}""")
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("对话"); tap("改 README"); tap("差一点"); assertTrue(sent.isEmpty())
            see("差在哪里"); ui.onAllNodes(hasSetTextAction())[0].performTextInput("字再大一点"); shot("result"); tap("发送")
            ui.waitUntil(10_000) { sent.isNotEmpty() }
            assertEquals("""{"action":"almost","text":"字再大一点","answers":[]}""", sent.single().second)
        }
    }

    @Test fun `a relay shows who did what and can change the checker`() {
        signedIn()
        answers["/agents"] = """[{"id":"claude-01","display_name":"Claude A","enabled":true,"capabilities":["develop"]},{"id":"codex-01","display_name":"Codex","enabled":true,"capabilities":["review"]},{"id":"claude-02","display_name":"Claude B","enabled":true,"capabilities":["review"]}]"""
        chatOf("""{"type":"relay","state":"need_owner","maker":"claude-01","checker":"codex-01","round":3,"max":3,"note":"来回 3 轮还没通过","steps":[{"kind":"make","agent_name":"Claude A","state":"done","note":""},{"kind":"check","agent_name":"Codex","state":"done","note":"发现 1 个问题"}],"findings":[{"severity":"major","file":"a.py","summary":"空列表会报错","state":"open","round":1}]}""")
        ActivityScenario.launch(MainActivity::class.java).use {
            tap("对话"); tap("改 README"); see("接力停下了，等你决定"); see("空列表会报错"); see("再来几轮"); shot("relay")
            tap("换人来查"); tap("Claude B")
            ui.waitUntil(10_000) { sent.isNotEmpty() }
            assertEquals("""{"action":"switch","text":"claude-02","answers":[]}""", sent.single().second)
        }
    }

    @Test fun `a card of a later version is not hidden`() {
        signedIn(); chatOf("""{"type":"vote","state":"open"}""")
        ActivityScenario.launch(MainActivity::class.java).use { tap("对话"); tap("改 README"); see("一张卡片"); see("在网页上处理这张卡片") }
    }

    // ------------------------------------------------------------------ the background watch
    private fun notes(): Map<String?, Notification> {
        val m = app.getSystemService(NotificationManager::class.java)
        return m.activeNotifications.filter { it.tag != null }.associate { it.tag to it.notification }
    }
    private fun until(what: String, ok: () -> Boolean) {
        val end = System.currentTimeMillis() + 15_000
        while (!ok()) { check(System.currentTimeMillis() < end) { "waited in vain for: $what" }; Thread.sleep(50); shadowOf(Looper.getMainLooper()).idle() }
    }

    @Test fun `the watch rings for news only, and takes back what is settled`() {
        signedIn()
        val service = Robolectric.buildService(WatchService::class.java, Intent(app, WatchService::class.java)).create().startCommand(0, 1)
        until("first look") { app.store.known != null }
        assertTrue("what was waiting at sign-in is not news: ${notes().keys}", notes().isEmpty())
        answers["/approvals"] = answers["/approvals"]!!.replace("\"id\":4", "\"id\":5")
        answers["/conversations"] = answers["/conversations"]!!.replace("true", "false")
        socket!!.send("""{"event_id":11,"event_type":"approval.requested","task_id":9,"payload":{}}""")
        until("the new approval") { "approval:5" in notes() }
        until("the finished answer") { "answer:3" in notes() }
        assertEquals("DECIDE", notes()["approval:5"]!!.channelId)
        assertEquals(11, app.store.cursor)
        answers["/approvals"] = "[]"
        answers["/settings"] = answers["/settings"]!!.replace("\"value\":\"\"", "\"value\":\"00:00-23:59\"")
        socket!!.send("""{"event_id":11,"event_type":"data.changed","parts":["work"]}""")
        until("settled elsewhere") { "approval:5" !in notes() }
        service.destroy()
        assertFalse(WatchService.state.value)
    }

    @Test fun `without a sign-in the watch stops at once`() {
        val service = Robolectric.buildService(WatchService::class.java, Intent(app, WatchService::class.java)).create().startCommand(0, 1)
        assertTrue(shadowOf(service.get()).isStoppedBySelf)
        assertEquals(0, web.requestCount)
    }
}
