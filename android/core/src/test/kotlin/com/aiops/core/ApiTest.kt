package com.aiops.core

import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.take
import kotlinx.coroutines.flow.toList
import kotlinx.coroutines.runBlocking
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.SocketEffect
import java.io.File
import java.io.IOException
import java.security.MessageDigest
import kotlin.test.AfterTest
import kotlin.test.BeforeTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class ApiTest {
    private val web = MockWebServer()
    private lateinit var api: Api

    @BeforeTest fun up() { web.start(); api = Api(Server(web.url("/").toString().trimEnd('/'), "tok")) }
    @AfterTest fun down() = web.close()

    private fun answer(body: String, code: Int = 200) = web.enqueue(MockResponse(code = code, body = body))

    @Test fun `an approval carries what was shown and is sent once`() = runBlocking {
        web.enqueue(MockResponse.Builder().onResponseStart(SocketEffect.ShutdownConnection).build())
        answer("{}")
        api.approve(Approval(4, 2, targetHash = "h1"))
        val a = web.takeRequest(); val b = web.takeRequest()
        assertEquals("/api/v1/approvals/4/approve", b.url.encodedPath)
        assertEquals("Bearer tok", b.headers["Authorization"])
        assertEquals("""{"target_hash":"h1"}""", b.body?.utf8())
        assertEquals(a.headers["Idempotency-Key"], b.headers["Idempotency-Key"])
    }

    @Test fun `errors say what the platform said`() = runBlocking {
        answer("""{"detail":"任务已经变了","code":"stale"}""", 409)
        val e = assertFailsWith<ApiException> { api.me() }
        assertEquals("任务已经变了", problem(e)); assertEquals("stale", e.code)
        answer("<html>", 502)
        assertTrue("重建" in problem(assertFailsWith<ApiException> { api.me() }))
        answer("{}", 401)
        assertTrue(assertFailsWith<ApiException> { api.me() }.unauthorized)
    }

    @Test fun `the token does not follow a redirect`() = runBlocking {
        web.enqueue(MockResponse.Builder().code(302).addHeader("Location", web.url("/elsewhere")).build())
        assertEquals(302, assertFailsWith<ApiException> { api.me() }.status)
        assertEquals(1, web.requestCount)
    }

    @Test fun `unknown and missing fields are fine`() = runBlocking {
        answer("""[{"id":1,"brand_new":{"x":1}},{"id":2,"title":null}]""")
        assertEquals(listOf(1, 2), api.tasks().map { it.id })
        answer("null")
        assertNull(api.explain(1))
    }

    @Test fun `a conversation arrives as it is written`() = runBlocking {
        web.enqueue(MockResponse.Builder().addHeader("Content-Type", "text/event-stream").body(
            "data: {\"id\":3,\"thinking\":true,\"messages\":[{\"id\":1,\"status\":\"running\",\"data\":{\"live\":{\"text\":\"写到一半\"}}}]}\n\n: keep-alive\n\ndata: {\"id\":3,\"messages\":[]}\n\n").build())
        val seen = api.conversationStream(3).take(2).toList()
        assertEquals("写到一半", seen[0].messages[0].shown)
        assertFalse(seen[1].thinking)
    }

    @Test fun `no app on offer is not an error`() = runBlocking {
        answer("<!doctype html>")
        assertNull(api.release())
    }

    @Test fun `a damaged download is thrown away`() = runBlocking {
        val to = File.createTempFile("aiops", ".apk").apply { delete() }
        val sha = MessageDigest.getInstance("SHA-256").digest("apk".toByteArray()).joinToString("") { "%02x".format(it) }
        answer("apX")
        assertFailsWith<IOException> { api.downloadApk(Release(2, "1.1", sha), to) }
        assertFalse(to.exists())
        answer("apk")
        api.downloadApk(Release(2, "1.1", sha), to)
        assertEquals("apk", to.readText()); to.delete(); Unit
    }

    /** Against a real platform, when one is given: every answer the app reads must really have this shape. */
    @Test fun `reads a real platform`() = runBlocking {
        val url = System.getenv("AIOPS_URL") ?: return@runBlocking
        val real = Api(Server(url, System.getenv("AIOPS_TOKEN")))
        assertEquals("admin", real.me().role)
        assertTrue(real.dashboard().agents.isNotEmpty())
        val tasks = real.tasks()
        assertTrue(tasks.isNotEmpty() && real.projects().isNotEmpty())
        tasks.take(20).forEach { real.task(it.id); real.explain(it.id) }
        real.approvals(); real.waiting(); real.attention(); real.quietHours()
        assertEquals(Api.OPENED, real.events(real.eventCursor()).first().type)
        val chat = real.ask("现在有几个任务？", null)
        assertEquals(chat.id, real.conversationStream(chat.id).first().id)
        assertTrue(real.conversations().any { it.id == chat.id })
        assertTrue(assertFailsWith<ApiException> { Api(Server(url, "wrong")).me() }.unauthorized)
        assertTrue(assertFailsWith<ApiException> { Api(Server(url, "wrong")).events(0).toList() }.unauthorized)
    }
}
