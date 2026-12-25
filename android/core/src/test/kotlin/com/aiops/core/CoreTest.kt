package com.aiops.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import java.time.Instant
import java.time.ZoneId
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

class LoginTest {
    @Test fun `the QR code of the phone page signs in`() {
        assertEquals(Server("https://pc.tail1.ts.net", "a+b/c=="), Login.fromQr("https://pc.tail1.ts.net/phone#login=a%2Bb%2Fc%3D%3D"))
        assertEquals("a+b", Login.fromQr("https://pc.tail1.ts.net/phone#login=a+b")?.token)
        assertNull(Login.fromQr("https://pc.tail1.ts.net/phone"))
        assertNull(Login.fromQr("https://pc.tail1.ts.net/phone#login="))
        assertNull(Login.fromQr("随便一个二维码"))
    }

    @Test fun `the token only goes to an encrypted address`() {
        assertEquals("https://pc.tail1.ts.net", Login.address(" PC.tail1.ts.net/phone "))
        assertEquals("https://pc.tail1.ts.net:8443", Login.address("https://pc.tail1.ts.net:8443/x"))
        assertNull(Login.address("http://pc.tail1.ts.net"))
        assertNull(Login.fromQr("http://evil.example/phone#login=x"))
        assertNull(Login.address("https://pc.ts.net@evil.example"))
        assertEquals("http://10.0.2.2:8080", Login.address("http://10.0.2.2:8080", allowHttp = true))
    }

    @Test fun `the token is not printed`() = assertFalse("geheim" in Server("https://a", "geheim").toString())
}

class NotesTest {
    private fun approval(id: Int, task: Int, delegated: Boolean = false) = Approval(id, task, "final", taskTitle = "登录页", delegated = delegated)
    private fun stopped(task: Int, at: String = "t1") = AttentionItem("task_failed", taskId = task, title = "登录页", headline = "测试没过", stoppedAt = at)

    @Test fun `what waits for the owner is one note each`() {
        val notes = Notes.open(listOf(approval(1, 10), approval(2, 11, delegated = true)),
            listOf(Waiting("chat:5", "chat", "改 README", conversationId = 3)),
            listOf(stopped(10), stopped(12), AttentionItem("agent_unhealthy")))
        assertEquals(listOf("approval:1", "wait:chat:5", "task:12:t1"), notes.map { it.key })
    }

    @Test fun `rings once, goes away when settled, rings again when it stops again`() {
        val first = Notes.change(emptySet(), Notes.open(listOf(approval(1, 10)), emptyList(), listOf(stopped(12))))
        assertEquals(2, first.ring.size)
        val same = Notes.change(first.known, Notes.open(listOf(approval(1, 10)), emptyList(), listOf(stopped(12))))
        assertTrue(same.ring.isEmpty() && same.clear.isEmpty())
        val later = Notes.change(same.known, Notes.open(emptyList(), emptyList(), listOf(stopped(12, "t2"))))
        assertEquals(setOf("approval:1", "task:12:t1"), later.clear)
        assertEquals(listOf("task:12:t2"), later.ring.map { it.key })
    }

    @Test fun `a merged task is news for half a day`() {
        val ev = LiveEvent(9, "task.state_changed", 7, "2026-12-24T10:00:00+00:00", Json.parseToJsonElement("""{"to":"completed"}""").jsonObject)
        assertNotNull(Notes.done(ev, { "登录页" }, Instant.parse("2026-12-24T11:00:00Z")))
        assertNull(Notes.done(ev, { "登录页" }, Instant.parse("2026-12-25T11:00:00Z")))
        assertNull(Notes.done(ev.copy(payload = Json.parseToJsonElement("""{"to":"running"}""").jsonObject), { null }, Instant.parse("2026-12-24T11:00:00Z")))
    }

    @Test fun `an answer that is finished is news only if it was being written`() {
        val now = listOf(Conversation(1, title = "a", last = "好了"), Conversation(2, thinking = true), Conversation(3))
        assertEquals(listOf("answer:1"), Notes.answered(setOf(1, 2), now).map { it.key })
    }

    @Test fun `quiet hours pass midnight, in the platform's time zone`() {
        val q = assertNotNull(QuietHours.parse("22:00-08:00", "Asia/Shanghai"))
        assertTrue(q.covers(Instant.parse("2026-12-24T15:00:00Z")))    // 23:00
        assertTrue(q.covers(Instant.parse("2026-12-24T23:59:00Z")))    // 07:59
        assertFalse(q.covers(Instant.parse("2026-12-24T00:00:00Z")))   // 08:00
        assertEquals(q, QuietHours.decode(q.encode()))
        assertNull(QuietHours.parse("", "Asia/Shanghai"))
        assertNull(QuietHours.parse("08:00-08:00", "Asia/Shanghai"))
    }

    @Test fun `a notification opens its place`() {
        for (t in listOf(Target.Inbox, Target.OfTask(4), Target.OfChat(5))) assertEquals(t, Target.decode(t.encode()))
        assertNull(Target.decode("task:x")); assertNull(Target.decode(null))
    }
}

class WordsTest {
    @Test fun `codes become Chinese, unknown ones stay visible`() {
        assertEquals("等本机 CI", Words.state(Task(1, state = "awaiting_approval", waitingOn = "local_ci")))
        assertEquals("brand_new", Words.state("brand_new"))
        assertEquals("claude-01 要求修改（第 2 轮）", Words.reason("claude-01 requested changes (cycle 2)"))
        assertEquals("自己写的原因", Words.reason("自己写的原因"))
        assertEquals("改了 2 个文件，+19 −0", Words.diff(" a | 3 +\n 2 files changed, 19 insertions(+)"))
        assertNull(Words.diff(""))
    }

    @Test fun `times are short`() {
        val now = Instant.parse("2026-12-24T10:00:00Z")
        assertEquals("刚刚", Words.ago("2026-12-24T09:59:30+00:00", now))
        assertEquals("5 分钟前", Words.ago("2026-12-24T09:55:00Z", now))
        assertEquals("12月20日 18:00", Words.ago("2026-12-20T10:00:00Z", now, ZoneId.of("Asia/Shanghai")))
        assertEquals("", Words.ago("?", now))
    }
}

class MarkdownTest {
    @Test fun `an answer is cut into blocks`() {
        val b = Markdown.parse("## 结论\n可以**合并**，见 `a.py`。\n\n1. 先跑测试\n  - 再合并\n\n```sh\nls\n```\n|项|值|\n|---|:-:|\n|a|1|\n---")
        assertEquals(listOf("Heading", "Text", "Item", "Item", "Code", "Table", "Rule"), b.map { it::class.simpleName })
        assertEquals(listOf(Span("可以"), Span("合并", bold = true), Span("，见 "), Span("a.py", code = true), Span("。")), (b[1] as Block.Text).spans)
        assertEquals(1, (b[3] as Block.Item).depth)
        assertEquals(2, (b[5] as Block.Table).rows.size)
    }

    @Test fun `half-written code and links do not break`() {
        assertEquals(listOf<Block>(Block.Code("a\nb")), Markdown.parse("```\na\nb"))
        assertEquals("https://x.y/z", Markdown.inline("看 https://x.y/z。").first { it.link != null }.link)
        assertEquals(listOf(Span("**没写完")), Markdown.inline("**没写完"))
    }

    @Test fun `a new kind of waiting still rings, in general words`() {
        val n = Notes.open(emptyList(), listOf(Waiting("align:8", "align", title = "登录页", conversationId = 3, reason = "开工前确认")), emptyList()).single()
        assertEquals("有件事等你决定", n.title); assertTrue("开工前确认" in n.body); assertEquals(Target.OfChat(3), n.target)
    }
}
