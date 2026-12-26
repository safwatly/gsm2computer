package com.gsm2computer.bridge.voicemail

import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ThreadLocalRandom

/**
 * On-disk voicemail queue under `call-taps/voicemail`.
 *
 * Retention deletes a recording only when it is older than [retentionDays].
 * Pending or failed uploads stay until they are delivered or that window expires.
 */
class VoicemailQueue(
    private val root: File,
    private val retentionDays: Int = 30,
    private val clock: () -> Long = { System.currentTimeMillis() },
) {
    fun rootDir(): File {
        root.mkdirs()
        return root
    }

    fun callDir(callId: String): File = File(rootDir(), sanitize(callId))

    fun prepare(callId: String, startedAtMs: Long, number: String, deviceId: String): File {
        beginRecording(callId)
        val dir = callDir(callId)
        dir.mkdirs()
        val meta = VoicemailMeta(
            callId = sanitize(callId),
            startedAtMs = startedAtMs,
            durationSec = 0,
            number = number,
            deviceId = deviceId,
            status = VoicemailMeta.STATUS_RECORDING,
            attempts = 0,
            nextAttemptAtMs = 0L,
            fileName = WAV_NAME,
            sha256 = "",
            createdAtMs = clock(),
        )
        meta.write(File(dir, VoicemailMeta.META_NAME))
        return dir
    }

    fun enqueue(
        callId: String,
        recording: File,
        durationSec: Long,
        sha256: String,
    ): VoicemailMeta {
        val dir = callDir(callId)
        dir.mkdirs()
        val previous = VoicemailMeta.read(File(dir, VoicemailMeta.META_NAME))
        val dest = File(dir, recording.name)
        if (recording.absolutePath != dest.absolutePath) {
            recording.copyTo(dest, overwrite = true)
        }
        val meta = VoicemailMeta(
            callId = sanitize(callId),
            startedAtMs = previous?.startedAtMs ?: clock(),
            durationSec = durationSec,
            number = previous?.number.orEmpty(),
            deviceId = previous?.deviceId.orEmpty(),
            status = VoicemailMeta.STATUS_PENDING,
            attempts = 0,
            nextAttemptAtMs = clock(),
            fileName = dest.name,
            sha256 = sha256,
            createdAtMs = previous?.createdAtMs ?: clock(),
        )
        meta.write(File(dir, VoicemailMeta.META_NAME))
        endRecording(callId)
        return meta
    }

    /**
     * After a process death the in-progress sidecar stays `recording`.
     * Turn those leftovers into pending uploads, skipping a call this
     * process is still writing.
     */
    fun recoverInterruptedRecordings(
        activeCallIds: Set<String> = activeRecordings.toSet(),
    ): List<String> {
        val recovered = mutableListOf<String>()
        for (meta in listAll()) {
            if (meta.status != VoicemailMeta.STATUS_RECORDING) continue
            if (meta.callId in activeCallIds || isActivelyRecording(meta.callId)) continue
            val audio = interruptedAudio(meta) ?: continue
            if (audio.extension.equals("wav", ignoreCase = true)) {
                WavReader.repairPartialHeader(audio)
            }
            if (!audio.isFile || audio.length() <= 0L) continue
            val duration = if (audio.extension.equals("wav", ignoreCase = true)) {
                WavReader.durationSec(audio)
            } else {
                meta.durationSec
            }
            enqueue(meta.callId, audio, duration, meta.sha256)
            recovered += meta.callId
        }
        return recovered
    }

    fun listAll(): List<VoicemailMeta> {
        val dirs = rootDir().listFiles()?.filter { it.isDirectory } ?: return emptyList()
        return dirs.mapNotNull { VoicemailMeta.read(File(it, VoicemailMeta.META_NAME)) }
            .sortedBy { it.createdAtMs }
    }

    fun listDue(nowMs: Long = clock()): List<VoicemailMeta> =
        listAll().filter { it.pending && VoicemailRetry.due(nowMs, it.nextAttemptAtMs) }

    fun recordingFile(meta: VoicemailMeta): File = File(callDir(meta.callId), meta.fileName)

    fun markUploaded(callId: String) {
        update(callId) { it.copy(status = VoicemailMeta.STATUS_UPLOADED) }
    }

    fun markAttempt(callId: String, success: Boolean, nowMs: Long = clock()) {
        update(callId) { current ->
            if (success) {
                current.copy(status = VoicemailMeta.STATUS_UPLOADED, nextAttemptAtMs = 0L)
            } else {
                val attempts = current.attempts + 1
                current.copy(
                    status = VoicemailMeta.STATUS_FAILED,
                    attempts = attempts,
                    nextAttemptAtMs = nowMs + VoicemailRetry.delayMs(attempts),
                )
            }
        }
    }

    fun cleanup(nowMs: Long = clock()): List<String> {
        val cutoff = nowMs - retentionDays.coerceAtLeast(1) * 24L * 60L * 60L * 1000L
        val removed = mutableListOf<String>()
        for (meta in listAll()) {
            val stamp = if (meta.createdAtMs > 0L) meta.createdAtMs else meta.startedAtMs
            if (stamp <= 0L || stamp > cutoff) continue
            val dir = callDir(meta.callId)
            dir.listFiles()?.forEach { it.delete() }
            dir.delete()
            removed += meta.callId
        }
        return removed
    }

    private fun interruptedAudio(meta: VoicemailMeta): File? {
        val dir = callDir(meta.callId)
        val named = File(dir, meta.fileName)
        val candidates = listOf(
            File(dir, "recording.opus"),
            File(dir, "recording.m4a"),
            File(dir, "recording.wav"),
            named,
            File(dir, WAV_NAME),
        )
        return candidates.firstOrNull { it.isFile && it.length() > 0L }
    }

    private fun update(callId: String, transform: (VoicemailMeta) -> VoicemailMeta) {
        val file = File(callDir(callId), VoicemailMeta.META_NAME)
        val current = VoicemailMeta.read(file) ?: return
        transform(current).write(file)
    }

    companion object {
        const val WAV_NAME = "caller.wav"
        const val DIR_NAME = "voicemail"
        private val activeRecordings = ConcurrentHashMap.newKeySet<String>()
        private val CALL_ID_STAMP = object : ThreadLocal<SimpleDateFormat>() {
            override fun initialValue(): SimpleDateFormat =
                SimpleDateFormat("yyyyMMdd'T'HHmmssSSS'Z'", Locale.US).apply {
                    timeZone = TimeZone.getTimeZone("UTC")
                }
        }

        fun sanitize(callId: String): String {
            val cleaned = callId.trim().replace(Regex("[^A-Za-z0-9._-]"), "_")
            return cleaned.ifBlank { "call" }.take(80)
        }

        fun newCallId(
            startedAtMs: Long,
            nonce: String = "%04x".format(ThreadLocalRandom.current().nextInt(0x10000)),
        ): String {
            val stamp = CALL_ID_STAMP.get()!!.format(Date(startedAtMs))
            val suffix = nonce.trim().ifBlank { "0" }
            return sanitize("vm-$stamp-$suffix")
        }

        fun beginRecording(callId: String) {
            activeRecordings.add(sanitize(callId))
        }

        fun endRecording(callId: String) {
            activeRecordings.remove(sanitize(callId))
        }

        fun isActivelyRecording(callId: String): Boolean = sanitize(callId) in activeRecordings
    }
}
