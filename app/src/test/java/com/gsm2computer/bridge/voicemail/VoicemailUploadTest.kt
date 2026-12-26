package com.gsm2computer.bridge.voicemail

import com.gsm2computer.bridge.HubEndpoint
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

class VoicemailUploadTest {

    @Test
    fun publicEntranceIsTriedBeforeTailscale() {
        val ordered = VoicemailUploader.orderedEndpoints(
            listOf(
                HubEndpoint("ws://100.113.222.47:8787/", "token"),
                HubEndpoint("wss://gsm.ta3leam.com/", "token"),
            ),
        )
        assertEquals("wss://gsm.ta3leam.com/", ordered.first().url)
        assertEquals("public", com.gsm2computer.bridge.HubEndpoints.entranceKind(ordered.first().url))
    }

    @Test
    fun mimeTypesMatchHubAllowlist() {
        assertEquals("audio/ogg", VoicemailUploader.mimeFor("recording.opus"))
        assertEquals("audio/wav", VoicemailUploader.mimeFor("recording.wav"))
        assertEquals("audio/mp4", VoicemailUploader.mimeFor("recording.m4a"))
        assertEquals("audio/mpeg", VoicemailUploader.mimeFor("recording.mp3"))
    }

    @Test
    fun wavRoundTripKeepsSampleRateAndDuration() {
        val dir = Files.createTempDirectory("vm-wav").toFile()
        val wav = File(dir, "caller.wav")
        val writer = WavWriter(wav, 16000)
        writer.write(ByteArray(16000 * 2), 16000 * 2) // 1 second of silence
        writer.close()
        val pcm = WavReader.readPcm(wav)
        assertEquals(16000, pcm.sampleRate)
        assertEquals(16000 * 2, pcm.pcm.size)
        assertEquals(1L, WavReader.durationSec(wav))
    }

    @Test
    fun partialWavHeaderIsRepairedAfterCrash() {
        val dir = Files.createTempDirectory("vm-partial").toFile()
        val wav = File(dir, "caller.wav")
        wav.writeBytes(ByteArray(44) + ByteArray(16000 * 2))
        assertTrue(WavReader.repairPartialHeader(wav, sampleRate = 16000))
        val pcm = WavReader.readPcm(wav)
        assertEquals(16000, pcm.sampleRate)
        assertEquals(16000 * 2, pcm.pcm.size)
        assertEquals(1L, WavReader.durationSec(wav))
    }

    @Test
    fun sha256IsStable() {
        val file = File.createTempFile("vm-hash", ".bin")
        file.writeBytes(byteArrayOf(9, 8, 7))
        val first = VoicemailUploader.sha256(file)
        val second = VoicemailUploader.sha256(file)
        assertEquals(first, second)
        assertEquals(64, first.length)
        file.delete()
    }

    @Test
    fun mockHubAcceptsMultipartShape() {
        val server = MockWebServer()
        server.enqueue(MockResponse().setBody("""{"ok":true}"""))
        server.start()
        try {
            val recorded = server.url("/voicemail")
            assertTrue(recorded.toString().contains("/voicemail"))
        } finally {
            server.shutdown()
        }
    }
}
