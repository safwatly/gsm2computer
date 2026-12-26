package com.gsm2computer.bridge.voicemail

import java.io.File
import java.util.Properties

/** Sidecar next to a recording. Properties keep JVM unit tests off android.org.json. */
data class VoicemailMeta(
    val callId: String,
    val startedAtMs: Long,
    val durationSec: Long,
    val number: String,
    val deviceId: String,
    val status: String,
    val attempts: Int,
    val nextAttemptAtMs: Long,
    val fileName: String,
    val sha256: String,
    val createdAtMs: Long,
) {
    val pending: Boolean get() = status == STATUS_PENDING || status == STATUS_FAILED

    fun toProperties(): Properties = Properties().apply {
        setProperty("call_id", callId)
        setProperty("started_at_ms", startedAtMs.toString())
        setProperty("duration_sec", durationSec.toString())
        setProperty("number", number)
        setProperty("device_id", deviceId)
        setProperty("status", status)
        setProperty("attempts", attempts.toString())
        setProperty("next_attempt_at_ms", nextAttemptAtMs.toString())
        setProperty("file_name", fileName)
        setProperty("sha256", sha256)
        setProperty("created_at_ms", createdAtMs.toString())
    }

    fun write(file: File) {
        file.outputStream().use { toProperties().store(it, "gsm2computer voicemail") }
    }

    companion object {
        const val STATUS_RECORDING = "recording"
        const val STATUS_PENDING = "pending"
        const val STATUS_UPLOADED = "uploaded"
        const val STATUS_FAILED = "failed"
        const val META_NAME = "meta.properties"

        fun read(file: File): VoicemailMeta? {
            if (!file.isFile) return null
            val props = Properties()
            file.inputStream().use { props.load(it) }
            val callId = props.getProperty("call_id")?.trim().orEmpty()
            if (callId.isEmpty()) return null
            return VoicemailMeta(
                callId = callId,
                startedAtMs = props.getProperty("started_at_ms")?.toLongOrNull() ?: 0L,
                durationSec = props.getProperty("duration_sec")?.toLongOrNull() ?: 0L,
                number = props.getProperty("number").orEmpty(),
                deviceId = props.getProperty("device_id").orEmpty(),
                status = props.getProperty("status") ?: STATUS_PENDING,
                attempts = props.getProperty("attempts")?.toIntOrNull() ?: 0,
                nextAttemptAtMs = props.getProperty("next_attempt_at_ms")?.toLongOrNull() ?: 0L,
                fileName = props.getProperty("file_name").orEmpty(),
                sha256 = props.getProperty("sha256").orEmpty(),
                createdAtMs = props.getProperty("created_at_ms")?.toLongOrNull() ?: 0L,
            )
        }
    }
}
