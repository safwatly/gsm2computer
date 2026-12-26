package com.gsm2computer.bridge.voicemail

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

class VoicemailQueueTest {

    @Test
    fun enqueueKeepsPendingUntilUploaded() {
        val root = Files.createTempDirectory("vm-queue").toFile()
        val queue = VoicemailQueue(root, retentionDays = 30, clock = { 1_000L })
        queue.prepare("call-1", startedAtMs = 1_000L, number = "+1555", deviceId = "moto-g84")
        val recording = File(queue.callDir("call-1"), "recording.opus")
        recording.writeBytes(byteArrayOf(1, 2, 3, 4))
        val meta = queue.enqueue("call-1", recording, durationSec = 7, sha256 = "abc")
        assertEquals(VoicemailMeta.STATUS_PENDING, meta.status)
        assertEquals(1, queue.listDue(1_000L).size)
        queue.markAttempt("call-1", success = true, nowMs = 2_000L)
        assertTrue(queue.listDue(2_000L).isEmpty())
        assertEquals(VoicemailMeta.STATUS_UPLOADED, queue.listAll().single().status)
    }

    @Test
    fun failedUploadStaysUntilRetentionExpires() {
        var now = 10_000L
        val root = Files.createTempDirectory("vm-retain").toFile()
        val queue = VoicemailQueue(root, retentionDays = 30, clock = { now })
        queue.prepare("keep-me", startedAtMs = now, number = "", deviceId = "moto")
        val recording = File(queue.callDir("keep-me"), "recording.wav")
        recording.writeBytes(ByteArray(8))
        queue.enqueue("keep-me", recording, durationSec = 1, sha256 = "ff")
        queue.markAttempt("keep-me", success = false, nowMs = now)
        assertEquals(VoicemailMeta.STATUS_FAILED, queue.listAll().single().status)
        assertTrue(queue.cleanup(now).isEmpty())
        assertTrue(queue.callDir("keep-me").isDirectory)

        now += 31L * 24L * 60L * 60L * 1000L
        val removed = queue.cleanup(now)
        assertEquals(listOf("keep-me"), removed)
        assertFalse(queue.callDir("keep-me").exists())
    }

    @Test
    fun uploadedRecordingOlderThanThirtyDaysIsRemoved() {
        val created = 1_000L
        val root = Files.createTempDirectory("vm-old").toFile()
        val queue = VoicemailQueue(root, retentionDays = 30, clock = { created })
        queue.prepare("old", startedAtMs = created, number = "", deviceId = "moto")
        val recording = File(queue.callDir("old"), "recording.ogg")
        recording.writeBytes(ByteArray(4))
        queue.enqueue("old", recording, durationSec = 2, sha256 = "aa")
        queue.markUploaded("old")
        val later = created + 31L * 24L * 60L * 60L * 1000L
        assertEquals(listOf("old"), queue.cleanup(later))
    }

    @Test
    fun leftoverRecordingBecomesPendingOnStartup() {
        val root = Files.createTempDirectory("vm-leftover").toFile()
        val queue = VoicemailQueue(root, retentionDays = 30, clock = { 5_000L })
        queue.prepare("killed-call", startedAtMs = 5_000L, number = "+1555", deviceId = "moto")
        val wav = File(queue.callDir("killed-call"), VoicemailQueue.WAV_NAME)
        wav.writeBytes(ByteArray(44) + ByteArray(3200))
        VoicemailQueue.endRecording("killed-call")

        assertTrue(queue.listDue(5_000L).isEmpty())
        val recovered = queue.recoverInterruptedRecordings()
        assertEquals(listOf("killed-call"), recovered)
        val meta = queue.listAll().single()
        assertEquals(VoicemailMeta.STATUS_PENDING, meta.status)
        assertEquals(1, queue.listDue(5_000L).size)
        val header = ByteArray(4)
        wav.inputStream().use { input -> input.read(header) }
        assertEquals("RIFF", String(header))
    }

    @Test
    fun activeRecordingIsNotRecoveredOrUploaded() {
        val root = Files.createTempDirectory("vm-active").toFile()
        val queue = VoicemailQueue(root, retentionDays = 30, clock = { 6_000L })
        queue.prepare("live-call", startedAtMs = 6_000L, number = "", deviceId = "moto")
        val wav = File(queue.callDir("live-call"), VoicemailQueue.WAV_NAME)
        wav.writeBytes(ByteArray(64))

        val recovered = queue.recoverInterruptedRecordings()
        assertTrue(recovered.isEmpty())
        assertEquals(VoicemailMeta.STATUS_RECORDING, queue.listAll().single().status)
        assertTrue(queue.listDue(6_000L).isEmpty())
        VoicemailQueue.endRecording("live-call")
    }

    @Test
    fun callIdsAreUniqueWithinTheSameSecond() {
        val started = 1_704_067_200_000L
        val first = VoicemailQueue.newCallId(started, nonce = "00aa")
        val second = VoicemailQueue.newCallId(started, nonce = "00bb")
        assertTrue(first.matches(Regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")))
        assertTrue(second.matches(Regex("^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")))
        assertFalse(first == second)
        assertTrue(first.startsWith("vm-"))
    }

    @Test
    fun backoffGrowsAndCaps() {
        assertEquals(0L, VoicemailRetry.delayMs(0))
        assertEquals(2_000L, VoicemailRetry.delayMs(1))
        assertEquals(4_000L, VoicemailRetry.delayMs(2))
        assertEquals(8_000L, VoicemailRetry.delayMs(3))
        assertEquals(VoicemailRetry.MAX_DELAY_MS, VoicemailRetry.delayMs(20))
        assertTrue(VoicemailRetry.due(100, 100))
        assertFalse(VoicemailRetry.due(99, 100))
    }
}
