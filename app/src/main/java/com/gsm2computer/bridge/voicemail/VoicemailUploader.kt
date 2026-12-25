package com.gsm2computer.bridge.voicemail

import android.content.Context
import android.util.Log
import com.gsm2computer.bridge.BridgeConfig
import com.gsm2computer.bridge.HubEndpoint
import com.gsm2computer.bridge.HubEndpoints
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import java.security.MessageDigest
import java.time.Instant
import java.util.concurrent.TimeUnit

/**
 * POSTs one queued recording to `{hub}/voicemail`. Walks the configured
 * endpoints with the public entrance first. Does not use phonetunnel.
 */
object VoicemailUploader {
    private const val TAG = "VoicemailUploader"

    private val http = OkHttpClient.Builder()
        .connectTimeout(20, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .build()

    fun sha256(file: java.io.File): String {
        val digest = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { input ->
            val buf = ByteArray(16 * 1024)
            while (true) {
                val n = input.read(buf)
                if (n <= 0) break
                digest.update(buf, 0, n)
            }
        }
        return digest.digest().joinToString("") { "%02x".format(it) }
    }

    fun upload(context: Context, queue: VoicemailQueue, meta: VoicemailMeta): Boolean {
        val file = queue.recordingFile(meta)
        if (!file.isFile || file.length() <= 0L) {
            Log.w(TAG, "missing recording for ${meta.callId}")
            return false
        }
        val endpoints = orderedEndpoints(BridgeConfig.resolveEndpoints(BridgeConfig.openPrefs(context)))
        if (endpoints.isEmpty()) {
            Log.w(TAG, "no hub endpoints for voicemail upload")
            return false
        }
        val sha = meta.sha256.ifBlank { sha256(file) }
        val mime = mimeFor(file.name)
        for (endpoint in endpoints) {
            val origin = HubEndpoints.httpOrigin(endpoint.url)
            val url = HubEndpoints.voicemailUrl(origin)
            if (url.isEmpty()) continue
            val body = MultipartBody.Builder()
                .setType(MultipartBody.FORM)
                .addFormDataPart("call_id", meta.callId)
                .addFormDataPart("timestamp", Instant.ofEpochMilli(meta.startedAtMs).toString())
                .addFormDataPart("duration_sec", meta.durationSec.toString())
                .addFormDataPart("device_id", meta.deviceId)
                .addFormDataPart("sha256", sha)
                .addFormDataPart("number", meta.number)
                .addFormDataPart("file", file.name, file.asRequestBody(mime.toMediaType()))
                .build()
            val request = Request.Builder()
                .url(url)
                .post(body)
                .apply {
                    if (endpoint.deviceToken.isNotBlank()) {
                        header(HubEndpoints.DEVICE_TOKEN_HEADER, endpoint.deviceToken)
                    }
                }
                .build()
            try {
                http.newCall(request).execute().use { resp ->
                    if (resp.isSuccessful) {
                        Log.i(TAG, "uploaded ${meta.callId} via ${HubEndpoints.entranceKind(endpoint.url)}")
                        return true
                    }
                    Log.w(TAG, "upload ${meta.callId} HTTP ${resp.code} via ${HubEndpoints.entranceKind(endpoint.url)}")
                    if (resp.code == 401 || resp.code == 413) {
                        // A bad token or oversized body will not succeed on retry of this file
                        // against the same entrance; still try the next configured endpoint.
                    }
                }
            } catch (e: Exception) {
                Log.w(TAG, "upload ${meta.callId} failed: ${e.message}")
            }
        }
        return false
    }

    internal fun orderedEndpoints(endpoints: List<HubEndpoint>): List<HubEndpoint> {
        val publicFirst = endpoints.sortedBy { endpoint ->
            if (HubEndpoints.entranceKind(endpoint.url) == "public") 0 else 1
        }
        return publicFirst
    }

    internal fun mimeFor(name: String): String = when {
        name.endsWith(".opus") || name.endsWith(".ogg") -> "audio/ogg"
        name.endsWith(".wav") -> "audio/wav"
        name.endsWith(".mp3") -> "audio/mpeg"
        name.endsWith(".m4a") -> "audio/mp4"
        else -> "application/octet-stream"
    }
}
