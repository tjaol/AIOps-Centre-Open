package com.aiops.core

import java.net.URI
import java.net.URLDecoder

/** Where the platform is and who is asking. toString leaves the token out, so it cannot end up in a log. */
data class Server(val url: String, val token: String) {
    override fun toString() = "Server($url)"
}

object Login {
    /** The sign-in QR code of the platform's "手机访问" page: https://<pc>.<tailnet>.ts.net/phone#login=<token>. */
    fun fromQr(text: String, allowHttp: Boolean = false): Server? {
        val at = text.indexOf("#login=")
        if (at < 0) return null
        val token = runCatching { URLDecoder.decode(text.substring(at + 7).replace("+", "%2B"), "UTF-8") }.getOrNull()?.trim()
        val url = address(text.substring(0, at), allowHttp) ?: return null
        return if (token.isNullOrEmpty()) null else Server(url, token)
    }

    /** "my-gamer-pc.tail1234.ts.net/phone" -> "https://my-gamer-pc.tail1234.ts.net". Null when it is not an address
     * the token may be sent to: always encrypted, except in a debug build. */
    fun address(typed: String, allowHttp: Boolean = false): String? {
        val text = typed.trim().let { if ("://" in it) it else "https://$it" }
        val uri = runCatching { URI(text) }.getOrNull() ?: return null
        val scheme = uri.scheme?.lowercase()
        val host = uri.host?.lowercase() ?: return null
        if (uri.userInfo != null || !(scheme == "https" || (allowHttp && scheme == "http"))) return null
        return "$scheme://$host" + if (uri.port > 0) ":${uri.port}" else ""
    }
}
