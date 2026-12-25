package com.aiops.core

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.callbackFlow
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.flowOn
import kotlinx.coroutines.isActive
import kotlinx.coroutines.job
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import kotlinx.serialization.KSerializer
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonObjectBuilder
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import kotlinx.serialization.serializer
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.io.File
import java.io.IOException
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/** The platform answered, but not with a yes. */
class ApiException(val status: Int, message: String, val code: String? = null) : IOException(message) {
    val unauthorized: Boolean get() = status == 401
}

class Api(val server: Server, base: OkHttpClient = OkHttpClient()) {
    val json = Json { ignoreUnknownKeys = true; coerceInputValues = true }
    // A redirect would carry the token to wherever it points.
    private val client = base.newBuilder().followRedirects(false).followSslRedirects(false)
        .connectTimeout(10, TimeUnit.SECONDS).readTimeout(30, TimeUnit.SECONDS).build()
    private val streaming = client.newBuilder().readTimeout(60, TimeUnit.SECONDS).build()   // a comment line every 15 s

    // ------------------------------------------------------------------ reading
    suspend fun me(): Me = get("/me")
    suspend fun dashboard(): Dashboard = get("/dashboard")
    suspend fun attention(): List<AttentionItem> = get<AttentionList>("/attention").items
    suspend fun approvals(): List<Approval> = get("/approvals?status=pending")
    suspend fun waiting(): List<Waiting> = get("/waiting")
    suspend fun projects(): List<Project> = get("/projects")
    suspend fun tasks(limit: Int = 200): List<Task> = get("/tasks?limit=$limit")
    suspend fun task(id: Int): Task = get("/tasks/$id")
    suspend fun explain(id: Int): Explain? = getOrNull("/tasks/$id/explain")
    suspend fun conversations(limit: Int = 30): List<Conversation> = get("/conversations?limit=$limit&archived=false")
    suspend fun conversation(id: Int): Conversation = get("/conversations/$id")
    suspend fun eventCursor(): Long =
        get<JsonObject>("/events/cursor")["latest_id"]?.jsonPrimitive?.longOrNull ?: 0

    /** The hours the owner does not want to be woken, and the time zone they are in (Settings page). */
    suspend fun quietHours(): QuietHours? {
        val editable = get<JsonObject>("/settings")["editable"] as? JsonObject ?: return null
        fun value(key: String) = (editable[key] as? JsonObject)?.str("value").orEmpty()
        return QuietHours.parse(value("push_quiet_hours"), value("digest_timezone"))
    }

    // ------------------------------------------------------------------ deciding and doing
    suspend fun approve(a: Approval) { send("/approvals/${a.id}/approve") { put("target_hash", a.targetHash) } }
    suspend fun reject(a: Approval, reason: String, rework: Boolean) {
        send("/approvals/${a.id}/reject") { put("reason", reason); put("rework", rework) }
    }
    suspend fun answerAsk(conversation: Int, message: Int, ask: Ask, allow: Boolean, always: Boolean = false) {
        send("/conversations/$conversation/permission") {
            put("msg_id", message); put("request_id", ask.requestId); put("allow", allow); put("always", always)
        }
    }
    suspend fun answerTerminal(terminal: Int, step: Int, allow: Boolean) {
        send("/terminals/$terminal/steps/$step/${if (allow) "allow" else "deny"}")
    }
    /** start, pause, resume, retry or cancel. */
    suspend fun taskAction(id: Int, action: String) { send("/tasks/$id/$action") }
    suspend fun continueTask(id: Int, text: String) { send("/tasks/$id/continue") { put("text", text) } }
    suspend fun ask(text: String, project: Int?): Conversation = decode(send("/conversations") {
        put("text", text); if (project != null) put("project_id", project)
    })
    suspend fun followUp(id: Int, text: String): Conversation = decode(send("/conversations/$id/messages") { put("text", text) })
    suspend fun stopAnswer(id: Int): Conversation = decode(send("/conversations/$id/stop"))
    suspend fun toTask(id: Int): Conversation = decode(send("/conversations/$id/to-task"))

    /** A button of a card in the chat. */
    suspend fun card(conversation: Int, message: Int, action: String, text: String = "", answers: List<String> = emptyList()): Conversation =
        decode(send("/conversations/$conversation/cards/$message") {
            put("action", action); put("text", text); put("answers", JsonArray(answers.map(::JsonPrimitive)))
        })
    suspend fun agents(): List<AgentInfo> = get("/agents")

    /** A picture or page an agent put into a card. */
    suspend fun upload(token: String): ByteArray = withContext(Dispatchers.IO) {
        require(token.matches(Regex("[\\w.-]+"))) { "bad token" }
        client.newCall(request("/conversations/uploads/$token").build()).await().use { res ->
            check(res)
            val source = res.body.source()
            if (source.request(MAX_UPLOAD + 1)) throw IOException("图太大，请在网页上看")
            source.readByteArray()
        }
    }

    // ------------------------------------------------------------------ live
    /** The conversation, again each time it changes, for as long as someone collects it. */
    fun conversationStream(id: Int): Flow<Conversation> = flow {
        while (currentCoroutineContext().isActive) {
            val call = streaming.newCall(request("/conversations/$id/stream").build())
            val stop = currentCoroutineContext().job.invokeOnCompletion { call.cancel() }
            try {
                call.await().use { res ->
                    check(res)
                    val source = res.body.source()
                    while (true) {
                        val line = source.readUtf8Line() ?: break
                        if (line == "event: gone") throw ApiException(404, "这个对话已经不在了")
                        if (line.startsWith("data: ")) emit(json.decodeFromString<Conversation>(line.substring(6)))
                    }
                }
            } catch (e: ApiException) {
                throw e
            } catch (e: IOException) {
                currentCoroutineContext().job.let { if (!it.isActive) throw CancellationException("closed") }
                delay(2000)
            } finally {
                stop.dispose()
            }
        }
    }.flowOn(Dispatchers.IO)

    /** The live feed after event [after]. It ends with an error when the connection is lost: the caller reconnects. */
    fun events(after: Long, pingSeconds: Long = 25): Flow<LiveEvent> = callbackFlow {
        val url = server.url.replaceFirst("http", "ws") + "/api/v1/ws/all?after_id=$after"
        val wsClient = client.newBuilder().readTimeout(0, TimeUnit.SECONDS).pingInterval(pingSeconds, TimeUnit.SECONDS).build()
        val ws = wsClient.newWebSocket(Request.Builder().url(url).build(), object : WebSocketListener() {
            // The token goes in the first message, never in the address: addresses are written to logs (ADR-058).
            override fun onOpen(webSocket: WebSocket, response: Response) {
                webSocket.send(buildJsonObject { put("token", server.token) }.toString())
                trySend(LiveEvent(type = OPENED))
            }
            override fun onMessage(webSocket: WebSocket, text: String) {
                runCatching { json.decodeFromString<LiveEvent>(text) }.onSuccess { trySend(it) }
            }
            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
                close(if (code == 4401) ApiException(401, "登录已失效") else IOException("closed $code"))
            }
            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) { close(IOException(t)) }
        })
        awaitClose { ws.cancel() }
    }

    // ------------------------------------------------------------------ updates of the app itself
    /** The version on offer, or null when this platform has none (its page answers with the web page then). */
    suspend fun release(): Release? = withContext(Dispatchers.IO) {
        client.newCall(Request.Builder().url("${server.url}/app/version.json").build()).await().use { res ->
            if (!res.isSuccessful) null
            else runCatching { json.decodeFromString<Release>(res.body.string()) }.getOrNull()
        }
    }

    /** Downloads the APK and keeps it only if it is exactly the file version.json describes. */
    suspend fun downloadApk(release: Release, to: File, progress: (Float) -> Unit = {}) = withContext(Dispatchers.IO) {
        val part = File(to.path + ".part")
        val hash = MessageDigest.getInstance("SHA-256")
        client.newCall(Request.Builder().url("${server.url}/app/aiops.apk").build()).await().use { res ->
            check(res)
            val total = res.body.contentLength()
            var done = 0L
            part.outputStream().use { out ->
                val input = res.body.byteStream()
                val buf = ByteArray(64 * 1024)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    currentCoroutineContext().job.let { if (!it.isActive) throw CancellationException("stopped") }
                    out.write(buf, 0, n); hash.update(buf, 0, n); done += n
                    if (total > 0) progress(done.toFloat() / total)
                }
            }
        }
        val got = hash.digest().joinToString("") { "%02x".format(it) }
        if (!got.equals(release.sha256, ignoreCase = true)) {
            part.delete()
            throw IOException("下载的安装包不完整，请重试")
        }
        if (!part.renameTo(to)) { part.copyTo(to, overwrite = true); part.delete() }
    }

    // ------------------------------------------------------------------ plumbing
    private fun request(path: String) = Request.Builder().url("${server.url}/api/v1$path")
        .header("Authorization", "Bearer ${server.token}")

    private suspend inline fun <reified T> get(path: String): T = decode(text(request(path).build()))
    private suspend inline fun <reified T : Any> getOrNull(path: String): T? =
        text(request(path).build()).let { if (it.isBlank() || it == "null") null else decode<T>(it) }

    private inline fun <reified T> decode(text: String): T {
        val how: KSerializer<T> = serializer()
        return json.decodeFromString(how, text)
    }

    /** Every change carries an Idempotency-Key (ADR-029): the one retry after a lost connection cannot do it twice. */
    private suspend fun send(path: String, body: JsonObjectBuilder.() -> Unit = {}): String {
        val req = request(path).header("Idempotency-Key", UUID.randomUUID().toString())
            .post(buildJsonObject(body).toString().toRequestBody(JSON)).build()
        return try {
            text(req)
        } catch (e: ApiException) {
            throw e
        } catch (e: IOException) {
            delay(1000)
            text(req)
        }
    }

    private suspend fun text(req: Request): String = withContext(Dispatchers.IO) {
        client.newCall(req).await().use { check(it); it.body.string() }
    }

    private fun check(res: Response) {
        if (res.isSuccessful) return
        val body = runCatching { res.body.string() }.getOrDefault("")
        val data = runCatching { json.parseToJsonElement(body).jsonObject }.getOrNull()
        val detail = (data?.get("detail") as? JsonPrimitive)?.contentOrNull ?: data?.get("detail")?.toString()
        throw ApiException(res.code, detail ?: "HTTP ${res.code}", data?.str("code"))
    }

    companion object {
        private const val MAX_UPLOAD = 20L * 1024 * 1024
        /** Not from the platform: the feed is connected. */
        const val OPENED = "app.opened"
        private val JSON = "application/json; charset=utf-8".toMediaType()
    }
}

/** What went wrong, in words the owner can act on. */
fun problem(e: Throwable): String = when {
    e is ApiException && e.unauthorized -> "口令不对或已失效，请重新扫码登录"
    e is ApiException && e.status == 403 -> "这个账号只能看，不能操作"
    e is ApiException && e.status == 429 -> "请求太多被暂时限制，过几分钟再试"
    e is ApiException && e.status in 502..504 -> "平台正在启动或重建，稍等一会儿"
    e is ApiException -> e.message ?: "出错了（${e.status}）"
    e is IOException -> "连不上电脑上的平台。看看 Tailscale 是否已连接、电脑是否开着"
    else -> "出错了：${e.message ?: e.javaClass.simpleName}"
}

private suspend fun Call.await(): Response = suspendCancellableCoroutine { c ->
    c.invokeOnCancellation { cancel() }
    enqueue(object : Callback {
        override fun onFailure(call: Call, e: IOException) { if (!c.isCompleted) c.resumeWithException(e) }
        override fun onResponse(call: Call, response: Response) {
            if (c.isActive) c.resume(response) { _, r, _ -> r.close() } else response.close()
        }
    })
}
