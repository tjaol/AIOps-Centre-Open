package com.aiops.core

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull

/** The parts of the platform's answers the app shows. Fields it does not know are ignored, missing ones have a
 * default, so the app keeps working with a platform that is a little older or newer. */

@Serializable data class Me(val role: String = "admin")

@Serializable data class Project(val id: Int, val name: String)

@Serializable data class Task(
    val id: Int,
    @SerialName("project_id") val projectId: Int = 0,
    val title: String = "",
    val description: String = "",
    val state: String = "",
    @SerialName("state_reason") val reason: String = "",
    @SerialName("acceptance_criteria") val criteria: List<String> = emptyList(),
    @SerialName("review_cycle") val cycle: Int = 0,
    @SerialName("developer_agent_id") val developer: String? = null,
    @SerialName("reviewer_agent_id") val reviewer: String? = null,
    @SerialName("waiting_on") val waitingOn: String? = null,
    @SerialName("updated_at") val updatedAt: String = "",
)

@Serializable data class Explain(
    val headline: String = "",
    val cause: String = "",
    val fix: String = "",
    val actions: List<String> = emptyList(),
)

@Serializable data class Approval(
    val id: Int,
    @SerialName("task_id") val taskId: Int,
    val category: String = "",
    @SerialName("target_hash") val targetHash: String = "",
    val snapshot: JsonObject = JsonObject(emptyMap()),
    val status: String = "",
    @SerialName("created_at") val createdAt: String = "",
    @SerialName("task_title") val taskTitle: String? = null,
    val delegated: Boolean = false,
)

@Serializable data class Waiting(
    val key: String,
    val kind: String,
    val title: String = "",
    @SerialName("message_id") val messageId: Int = 0,
    @SerialName("conversation_id") val conversationId: Int? = null,
    @SerialName("terminal_id") val terminalId: Int? = null,
    val ask: JsonObject? = null,
    val command: String = "",
    val reason: String = "",
    val since: String = "",
)

@Serializable data class AttentionItem(
    val kind: String = "",
    val severity: String = "",
    @SerialName("task_id") val taskId: Int? = null,
    val title: String = "",
    val headline: String = "",
    val fix: String = "",
    @SerialName("stopped_at") val stoppedAt: String = "",
)

@Serializable data class AttentionList(val items: List<AttentionItem> = emptyList())

/** GET /agents: who may take over a check. */
@Serializable data class AgentInfo(
    val id: String,
    @SerialName("display_name") val name: String = "",
    val enabled: Boolean = true,
    val capabilities: List<String> = emptyList(),
)

@Serializable data class AgentState(
    val id: String,
    @SerialName("display_name") val name: String = "",
    val enabled: Boolean = true,
    val health: String = "",
    @SerialName("active_runs") val activeRuns: Int = 0,
    val backlog: Int = 0,
    @SerialName("limited_until") val limitedUntil: String? = null,
)

@Serializable data class Dashboard(
    @SerialName("task_states") val states: Map<String, Int> = emptyMap(),
    val delivering: Int = 0,
    @SerialName("pending_approvals") val pendingApprovals: Int = 0,
    @SerialName("running_runs") val runningRuns: Int = 0,
    val agents: List<AgentState> = emptyList(),
)

@Serializable data class Message(
    val id: Int,
    val author: String = "",
    @SerialName("agent_name") val agentName: String = "",
    val role: String = "",
    val kind: String = "",
    val text: String = "",
    val data: JsonObject = JsonObject(emptyMap()),
    @SerialName("task_id") val taskId: Int? = null,
    val status: String = "",
    @SerialName("created_at") val createdAt: String = "",
) {
    val writing: Boolean get() = status == "pending" || status == "running" || status == "machine"

    /** A card the platform put into the chat (ADR-265 to 267): {type, state, ...}. */
    val card: JsonObject? get() = if (kind == "card") data["card"] as? JsonObject else null

    /** What to show now: the finished text, or what the agent has written so far. */
    val shown: String get() = text.ifEmpty { (data["live"] as? JsonObject)?.str("text").orEmpty() }

    /** The step this agent stopped at until the owner says yes or no. */
    val ask: Ask? get() = if (status == "running") Ask.of((data["live"] as? JsonObject)?.get("ask")) else null
}

/** A risky step of a chat agent (ADR-224). */
data class Ask(val requestId: String, val tool: String, val what: String, val personOnly: String, val key: String) {
    companion object {
        fun of(e: JsonElement?): Ask? {
            val o = e as? JsonObject ?: return null
            val id = o.str("request_id").ifEmpty { return null }
            val input = o["input"]
            val what = when (input) {
                is JsonPrimitive -> input.contentOrNull.orEmpty()
                is JsonObject -> listOf("command", "file_path", "path", "url", "pattern")
                    .firstNotNullOfOrNull { k -> input.str(k).ifEmpty { null } } ?: input.toString()
                else -> input?.toString().orEmpty()
            }
            return Ask(id, o.str("tool"), what, o.str("person_only"), o.str("key"))
        }
    }
}

@Serializable data class ConversationTask(val id: Int, val title: String = "", val state: String = "")

@Serializable data class Conversation(
    val id: Int,
    @SerialName("project_id") val projectId: Int? = null,
    val title: String = "",
    @SerialName("developer_name") val developerName: String = "",
    @SerialName("updated_at") val updatedAt: String = "",
    val tasks: List<ConversationTask> = emptyList(),
    val thinking: Boolean = false,
    val last: String = "",
    val messages: List<Message> = emptyList(),
)

/** One line of the live feed: a task event, or "something changed" without one. */
@Serializable data class LiveEvent(
    @SerialName("event_id") val id: Long = 0,
    @SerialName("event_type") val type: String = "",
    @SerialName("task_id") val taskId: Int? = null,
    val timestamp: String? = null,
    val payload: JsonObject = JsonObject(emptyMap()),
    val parts: List<String> = emptyList(),
)

/** /app/version.json next to the APK on the owner's own platform. */
@Serializable data class Release(
    @SerialName("version_code") val code: Int,
    @SerialName("version_name") val name: String,
    val sha256: String,
    val notes: String = "",
)

fun JsonObject.str(key: String): String = (this[key] as? JsonPrimitive)?.contentOrNull.orEmpty()
fun JsonObject.bool(key: String): Boolean? = (this[key] as? JsonPrimitive)?.booleanOrNull
fun JsonObject.int(key: String): Int? = (this[key] as? JsonPrimitive)?.intOrNull
fun JsonObject.strings(key: String): List<String> =
    (this[key] as? JsonArray).orEmpty().mapNotNull { (it as? JsonPrimitive)?.contentOrNull }
fun JsonObject.objects(key: String): List<JsonObject> = (this[key] as? JsonArray).orEmpty().mapNotNull { it as? JsonObject }
