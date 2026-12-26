package com.gsm2computer.bridge

import android.content.Context
import android.content.SharedPreferences
import com.gsm2computer.bridge.diag.HubLinkGrace

/**
 * Hub stream settings: where bridged call audio is sent (WebSocket transport)
 * and where SMS / health / token live ([KEY_HUB_CONTROL_URL]).
 */
object BridgeConfig {

    const val PREFS_NAME = "gsm2computer"

    const val KEY_AUTOCONNECT = "autoconnect"
    const val KEY_STREAM_ENABLED = "stream_enabled"
    const val KEY_HUB_CONTROL_URL = "hub_control_url"
    const val KEY_HUB_ENDPOINTS = "hub_endpoints"
    const val KEY_DEVICE_TOKEN = "device_token"

    /** Last hub URL consumed from [com.gsm2computer.bridge.HubControlUrl.DROP_FILE]. */
    const val KEY_HUB_URL_DROP = "hub_control_url_drop"
    const val KEY_STREAM_TOKEN_URL = "stream_token_url"
    const val KEY_STREAM_MODEL = "stream_model"
    const val KEY_STREAM_VOICE = "stream_voice"
    const val KEY_HUB_OWNED_SESSION = "hub_owned_session"
    const val KEY_HUB_LINK_GRACE_MS = "hub_link_grace_ms"
    const val KEY_VOICEMAIL_MODE = "voicemail_mode"
    const val KEY_VOICEMAIL_RETENTION_DAYS = "voicemail_retention_days"

    const val DEFAULT_AUTOCONNECT = true
    const val DEFAULT_VOICEMAIL_MODE = false
    const val DEFAULT_VOICEMAIL_RETENTION_DAYS = 30
    val defaultStreamEnabled: Boolean get() = BuildConfig.DEFAULT_STREAM_ENABLED
    val defaultHubControlUrl: String get() = BuildConfig.DEFAULT_HUB_CONTROL_URL
    val defaultStreamTokenUrl: String get() = BuildConfig.DEFAULT_STREAM_TOKEN_URL
    val defaultStreamModel: String get() = BuildConfig.DEFAULT_STREAM_MODEL
    val defaultStreamVoice: String get() = BuildConfig.DEFAULT_STREAM_VOICE

    fun openPrefs(context: Context): SharedPreferences =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun resolveAutoconnect(prefs: SharedPreferences): Boolean =
        if (prefs.contains(KEY_AUTOCONNECT)) {
            prefs.getBoolean(KEY_AUTOCONNECT, DEFAULT_AUTOCONNECT)
        } else {
            DEFAULT_AUTOCONNECT
        }

    fun resolveEndpointUrls(prefs: SharedPreferences): List<String> {
        val explicit = if (prefs.contains(KEY_HUB_ENDPOINTS)) {
            prefs.getString(KEY_HUB_ENDPOINTS, "")
        } else {
            null
        }
        return HubEndpoints.resolveEndpointUrls(explicit, BuildConfig.DEFAULT_HUB_ENDPOINTS)
    }

    fun resolveDeviceToken(prefs: SharedPreferences): String {
        val stored = prefs.getString(KEY_DEVICE_TOKEN, null)?.trim().orEmpty()
        if (stored.isNotEmpty()) return stored
        return BuildConfig.DEFAULT_DEVICE_TOKEN.trim()
    }

    fun resolveEndpoints(prefs: SharedPreferences): List<HubEndpoint> {
        val token = resolveDeviceToken(prefs)
        return resolveEndpointUrls(prefs).map { HubEndpoint(it, token) }
    }

    fun resolveHubControlUrl(prefs: SharedPreferences): String {
        if (prefs.contains(KEY_HUB_CONTROL_URL)) {
            return prefs.getString(KEY_HUB_CONTROL_URL, "")?.trim().orEmpty()
        }
        return defaultHubControlUrl
    }

    fun resolveStreamTokenUrl(prefs: SharedPreferences): String {
        val stored = prefs.getString(KEY_STREAM_TOKEN_URL, null)?.takeIf { it.isNotBlank() }
        if (stored != null) return stored
        if (defaultStreamTokenUrl.isNotBlank()) return defaultStreamTokenUrl
        return HubEndpoints.tokenUrl(resolveHubControlUrl(prefs), "")
    }

    fun resolveStreamEnabled(prefs: SharedPreferences): Boolean {
        val on = if (prefs.contains(KEY_STREAM_ENABLED)) {
            prefs.getBoolean(KEY_STREAM_ENABLED, defaultStreamEnabled)
        } else {
            defaultStreamEnabled
        }
        if (!on) return false
        return resolveStreamTokenUrl(prefs).isNotBlank() ||
            resolveEndpointUrls(prefs).isNotEmpty() ||
            resolveHubControlUrl(prefs).isNotBlank()
    }

    fun resolveStreamModel(prefs: SharedPreferences): String =
        prefs.getString(KEY_STREAM_MODEL, null)?.takeIf { it.isNotBlank() }
            ?: defaultStreamModel

    fun resolveStreamVoice(prefs: SharedPreferences): String =
        prefs.getString(KEY_STREAM_VOICE, null)?.takeIf { it.isNotBlank() }
            ?: defaultStreamVoice

    /**
     * How long to keep the GSM call while the hub websocket is retried.
     * `0` disables the hold and tears the call down on the first failure.
     */
    fun resolveHubLinkGraceMs(prefs: SharedPreferences): Long {
        if (!prefs.contains(KEY_HUB_LINK_GRACE_MS)) return HubLinkGrace.DEFAULT_GRACE_MS
        return prefs.getLong(KEY_HUB_LINK_GRACE_MS, HubLinkGrace.DEFAULT_GRACE_MS)
            .coerceIn(0L, 180_000L)
    }

    fun resolveVoicemailMode(prefs: SharedPreferences): Boolean =
        if (prefs.contains(KEY_VOICEMAIL_MODE)) {
            prefs.getBoolean(KEY_VOICEMAIL_MODE, DEFAULT_VOICEMAIL_MODE)
        } else {
            DEFAULT_VOICEMAIL_MODE
        }

    fun resolveVoicemailRetentionDays(prefs: SharedPreferences): Int {
        val stored = if (prefs.contains(KEY_VOICEMAIL_RETENTION_DAYS)) {
            prefs.getInt(KEY_VOICEMAIL_RETENTION_DAYS, DEFAULT_VOICEMAIL_RETENTION_DAYS)
        } else {
            DEFAULT_VOICEMAIL_RETENTION_DAYS
        }
        return stored.coerceIn(1, 365)
    }

    fun resolveHubOwnedSession(prefs: SharedPreferences): Boolean {
        val stored = if (prefs.contains(KEY_HUB_OWNED_SESSION)) {
            prefs.getBoolean(KEY_HUB_OWNED_SESSION, true)
        } else {
            null
        }
        val hub = resolveEndpointUrls(prefs).firstOrNull() ?: resolveHubControlUrl(prefs)
        return HubEndpoints.hubOwnedSession(hub, stored)
    }

    fun isConfigured(prefs: SharedPreferences): Boolean =
        resolveStreamEnabled(prefs)

    data class Resolved(
        val autoconnect: Boolean,
        val streamEnabled: Boolean,
        val hubControlUrl: String,
        val endpoints: List<HubEndpoint>,
        val streamTokenUrl: String,
        val streamModel: String,
        val streamVoice: String,
        val hubOwnedSession: Boolean,
        val hubLinkGraceMs: Long,
        val voicemailMode: Boolean,
        val voicemailRetentionDays: Int,
    )

    fun resolve(prefs: SharedPreferences): Resolved = Resolved(
        autoconnect = resolveAutoconnect(prefs),
        streamEnabled = resolveStreamEnabled(prefs),
        hubControlUrl = resolveHubControlUrl(prefs),
        endpoints = resolveEndpoints(prefs),
        streamTokenUrl = resolveStreamTokenUrl(prefs),
        streamModel = resolveStreamModel(prefs),
        streamVoice = resolveStreamVoice(prefs),
        hubOwnedSession = resolveHubOwnedSession(prefs),
        hubLinkGraceMs = resolveHubLinkGraceMs(prefs),
        voicemailMode = resolveVoicemailMode(prefs),
        voicemailRetentionDays = resolveVoicemailRetentionDays(prefs),
    )
}
