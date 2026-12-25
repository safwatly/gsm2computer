package com.gsm2computer.bridge.voicemail

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.util.Log
import com.gsm2computer.bridge.gsm.GsmCallManager
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Records the caller side of a GSM call to a 16-bit mono WAV.
 *
 * Uses the device profile capture source (VOICE_CALL on the Moto g84).
 * Mixer setup stays with [GsmCallManager]; this class only opens AudioRecord.
 */
class VoicemailRecorder(
    private val wavFile: File,
) {
    private val running = AtomicBoolean(false)
    private var thread: Thread? = null
    @Volatile private var writer: WavWriter? = null
    @Volatile var sampleRate: Int = 16000
        private set
    @Volatile var error: String? = null
        private set

    fun start() {
        if (!running.compareAndSet(false, true)) return
        thread = Thread({ captureLoop() }, "Voicemail-Record").also { it.start() }
    }

    fun stop(): File {
        running.set(false)
        try {
            thread?.join(3_000)
        } catch (_: InterruptedException) {
        }
        thread = null
        return wavFile
    }

    private fun captureLoop() {
        val profile = GsmCallManager.profile
        val source = profile.routing.captureSource
        var record: AudioRecord? = null
        try {
            record = openRecord(source)
            if (record == null) {
                error = "AudioRecord failed"
                return
            }
            sampleRate = record.sampleRate
            val wav = WavWriter(wavFile, sampleRate)
            writer = wav
            record.startRecording()
            Log.i(TAG, "voicemail capture start source=$source rate=$sampleRate file=${wavFile.name}")
            val frame = ByteArray((sampleRate / 50).coerceAtLeast(160) * 2)
            val gain = profile.audio.captureGain.coerceAtLeast(1)
            while (running.get()) {
                val read = record.read(frame, 0, frame.size)
                if (read > 0) {
                    if (gain > 1) applyGain(frame, read, gain)
                    wav.write(frame, read)
                } else if (read < 0) {
                    try {
                        Thread.sleep(20)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
        } catch (e: Exception) {
            error = e.message
            Log.e(TAG, "voicemail capture failed: ${e.message}")
        } finally {
            try {
                record?.stop()
            } catch (_: Exception) {
            }
            try {
                record?.release()
            } catch (_: Exception) {
            }
            try {
                writer?.close()
            } catch (_: Exception) {
            }
            writer = null
            running.set(false)
        }
    }

    @SuppressLint("MissingPermission")
    private fun openRecord(source: Int): AudioRecord? {
        val rates = intArrayOf(16000, 8000, 48000)
        val deadline = System.currentTimeMillis() + 30_000L
        while (System.currentTimeMillis() < deadline && running.get()) {
            for (rate in rates) {
                try {
                    val minBuf = AudioRecord.getMinBufferSize(
                        rate,
                        AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT,
                    )
                    if (minBuf <= 0) continue
                    val rec = AudioRecord(
                        source,
                        rate,
                        AudioFormat.CHANNEL_IN_MONO,
                        AudioFormat.ENCODING_PCM_16BIT,
                        minBuf.coerceAtLeast(rate / 50 * 4),
                    )
                    if (rec.state == AudioRecord.STATE_INITIALIZED) return rec
                    rec.release()
                } catch (e: Exception) {
                    Log.w(TAG, "AudioRecord $source@$rate: ${e.message}")
                }
            }
            try {
                Thread.sleep(500)
            } catch (_: InterruptedException) {
                return null
            }
        }
        // Last resort for devices that refuse the profile source in this process.
        return try {
            val rate = 8000
            val minBuf = AudioRecord.getMinBufferSize(
                rate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            if (minBuf <= 0) return null
            val rec = AudioRecord(
                MediaRecorder.AudioSource.VOICE_CALL,
                rate,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                minBuf,
            )
            if (rec.state == AudioRecord.STATE_INITIALIZED) rec else {
                rec.release()
                null
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun applyGain(pcm: ByteArray, nbytes: Int, gain: Int) {
        var i = 0
        while (i + 1 < nbytes) {
            val sample = (pcm[i].toInt() and 0xFF) or (pcm[i + 1].toInt() shl 8)
            var value = sample.toShort().toInt() * gain
            if (value > 32767) value = 32767
            if (value < -32768) value = -32768
            pcm[i] = (value and 0xFF).toByte()
            pcm[i + 1] = ((value shr 8) and 0xFF).toByte()
            i += 2
        }
    }

    companion object {
        private const val TAG = "VoicemailRecorder"

        fun queueRoot(context: Context): File {
            val base = context.getExternalFilesDir(null) ?: context.filesDir
            return File(File(base, "call-taps"), VoicemailQueue.DIR_NAME)
        }
    }
}
