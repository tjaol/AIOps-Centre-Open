package com.aiops.centre

import android.content.Context
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import com.aiops.core.QuietHours
import com.aiops.core.Server
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** What the phone remembers. The token is encrypted with a key that never leaves the phone's key store. */
class Store(context: Context, private val vault: Vault = KeystoreVault()) {
    private val prefs: SharedPreferences = context.getSharedPreferences("aiops", Context.MODE_PRIVATE)

    var server: Server?
        get() {
            val url = prefs.getString("url", null) ?: return null
            val token = prefs.getString("token", null)?.let { runCatching { vault.open(it) }.getOrNull() } ?: return null
            return Server(url, token)
        }
        set(value) {
            val url = value?.url ?: lastUrl
            prefs.edit().clear().putString("last_url", url).apply()   // another platform's events and notes mean nothing here
            if (value != null) prefs.edit().putString("url", value.url).putString("token", vault.seal(value.token)).apply()
        }

    /** Kept after the sign-in is gone, so the address need not be typed again. */
    val lastUrl: String get() = prefs.getString("last_url", "").orEmpty()

    var watching: Boolean
        get() = prefs.getBoolean("watching", true)
        set(value) = prefs.edit().putBoolean("watching", value).apply()

    var project: Int?
        get() = prefs.getInt("project", 0).takeIf { it > 0 }
        set(value) = prefs.edit().putInt("project", value ?: 0).apply()

    // The background watch (WatchService): where it is in the feed and what it already rang for.
    var cursor: Long
        get() = prefs.getLong("cursor", -1)
        set(value) = prefs.edit().putLong("cursor", value).apply()
    /** Null until the first look: what was already waiting when the owner signed in is on the screen, not news. */
    var known: Set<String>?
        get() = prefs.getStringSet("known", null)?.toSet()
        set(value) = prefs.edit().putStringSet("known", value).apply()
    var thinking: Set<Int>
        get() = prefs.getStringSet("thinking", null).orEmpty().mapNotNull { it.toIntOrNull() }.toSet()
        set(value) = prefs.edit().putStringSet("thinking", value.map { it.toString() }.toSet()).apply()
    var quiet: QuietHours?
        get() = QuietHours.decode(prefs.getString("quiet", null))
        set(value) = prefs.edit().putString("quiet", value?.encode()).apply()
}

/** Encrypts the token before it is stored. */
interface Vault {
    fun seal(text: String): String
    fun open(sealed: String): String
}

class KeystoreVault : Vault {
    private fun key(): SecretKey {
        val ks = KeyStore.getInstance(STORE).apply { load(null) }
        (ks.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        return KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, STORE).apply {
            init(KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build())
        }.generateKey()
    }
    override fun seal(text: String): String {
        val c = Cipher.getInstance(CIPHER).apply { init(Cipher.ENCRYPT_MODE, key()) }
        return Base64.encodeToString(c.iv + c.doFinal(text.toByteArray()), Base64.NO_WRAP)
    }
    override fun open(sealed: String): String {
        val raw = Base64.decode(sealed, Base64.NO_WRAP)
        val c = Cipher.getInstance(CIPHER).apply { init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, raw, 0, 12)) }
        return String(c.doFinal(raw, 12, raw.size - 12))
    }

    private companion object {
        const val STORE = "AndroidKeyStore"
        const val ALIAS = "aiops-token"
        const val CIPHER = "AES/GCM/NoPadding"
    }
}
