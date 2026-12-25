package com.gsm2computer.bridge.voicemail

import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.media.MediaMuxer
import android.os.Build
import android.util.Log
import java.io.File
import java.nio.ByteBuffer

/**
 * Compress a 16-bit mono WAV to Opus in Ogg when the device encoder exists
 * (Android 10+ / Moto g84). Falls back to AAC in M4A, then the original WAV.
 */
object VoicemailEncoder {
    private const val TAG = "VoicemailEncoder"
    private const val TIMEOUT_US = 10_000L

    fun compress(wav: File, destDir: File): File {
        destDir.mkdirs()
        if (Build.VERSION.SDK_INT >= 29) {
            val opus = File(destDir, "recording.opus")
            if (encodeOpus(wav, opus)) return opus
            opus.delete()
        }
        val m4a = File(destDir, "recording.m4a")
        if (encodeAac(wav, m4a)) return m4a
        m4a.delete()
        Log.w(TAG, "compressed encode unavailable; uploading WAV")
        val wavOut = File(destDir, "recording.wav")
        if (wav.absolutePath != wavOut.absolutePath) {
            wav.copyTo(wavOut, overwrite = true)
        }
        return wavOut
    }

    internal fun encodeOpus(wav: File, out: File): Boolean {
        if (Build.VERSION.SDK_INT < 29) return false
        return encode(
            wav = wav,
            out = out,
            mime = MediaFormat.MIMETYPE_AUDIO_OPUS,
            muxerFormat = MediaMuxer.OutputFormat.MUXER_OUTPUT_OGG,
            bitRate = 24_000,
        )
    }

    internal fun encodeAac(wav: File, out: File): Boolean =
        encode(
            wav = wav,
            out = out,
            mime = MediaFormat.MIMETYPE_AUDIO_AAC,
            muxerFormat = MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4,
            bitRate = 32_000,
            aacProfile = MediaCodecInfo.CodecProfileLevel.AACObjectLC,
        )

    private fun encode(
        wav: File,
        out: File,
        mime: String,
        muxerFormat: Int,
        bitRate: Int,
        aacProfile: Int? = null,
    ): Boolean {
        var codec: MediaCodec? = null
        var muxer: MediaMuxer? = null
        return try {
            val pcm = WavReader.readPcm(wav)
            if (pcm.pcm.isEmpty()) return false
            val format = MediaFormat.createAudioFormat(mime, pcm.sampleRate, 1)
            format.setInteger(MediaFormat.KEY_BIT_RATE, bitRate)
            format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16 * 1024)
            if (aacProfile != null) {
                format.setInteger(MediaFormat.KEY_AAC_PROFILE, aacProfile)
            }
            codec = MediaCodec.createEncoderByType(mime)
            codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
            codec.start()
            muxer = MediaMuxer(out.absolutePath, muxerFormat)
            mux(codec, muxer, pcm)
            out.isFile && out.length() > 0L
        } catch (e: Exception) {
            Log.w(TAG, "encode $mime failed: ${e.message}")
            false
        } finally {
            try {
                codec?.stop()
            } catch (_: Exception) {
            }
            try {
                codec?.release()
            } catch (_: Exception) {
            }
            try {
                muxer?.stop()
            } catch (_: Exception) {
            }
            try {
                muxer?.release()
            } catch (_: Exception) {
            }
        }
    }

    private fun mux(codec: MediaCodec, muxer: MediaMuxer, wav: WavPcm) {
        val info = MediaCodec.BufferInfo()
        var inputOffset = 0
        var inputDone = false
        var track = -1
        var muxerStarted = false
        var outputDone = false
        val pcm = wav.pcm
        val sampleRate = wav.sampleRate.coerceAtLeast(8000)
        var presentationUs = 0L
        while (!outputDone) {
            if (!inputDone) {
                val inIndex = codec.dequeueInputBuffer(TIMEOUT_US)
                if (inIndex >= 0) {
                    val buffer = codec.getInputBuffer(inIndex) ?: ByteBuffer.allocate(0)
                    buffer.clear()
                    val remaining = pcm.size - inputOffset
                    if (remaining <= 0) {
                        codec.queueInputBuffer(
                            inIndex,
                            0,
                            0,
                            presentationUs,
                            MediaCodec.BUFFER_FLAG_END_OF_STREAM,
                        )
                        inputDone = true
                    } else {
                        val chunk = minOf(buffer.capacity(), remaining)
                        buffer.put(pcm, inputOffset, chunk)
                        codec.queueInputBuffer(inIndex, 0, chunk, presentationUs, 0)
                        inputOffset += chunk
                        presentationUs += (chunk / 2) * 1_000_000L / sampleRate
                    }
                }
            }
            val outIndex = codec.dequeueOutputBuffer(info, TIMEOUT_US)
            when {
                outIndex == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                    if (muxerStarted) throw IllegalStateException("format changed twice")
                    track = muxer.addTrack(codec.outputFormat)
                    muxer.start()
                    muxerStarted = true
                }
                outIndex >= 0 -> {
                    val encoded = codec.getOutputBuffer(outIndex)
                    if (encoded != null && info.size > 0 && muxerStarted &&
                        info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG == 0
                    ) {
                        encoded.position(info.offset)
                        encoded.limit(info.offset + info.size)
                        muxer.writeSampleData(track, encoded, info)
                    }
                    codec.releaseOutputBuffer(outIndex, false)
                    if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) {
                        outputDone = true
                    }
                }
            }
        }
        if (!muxerStarted) throw IllegalStateException("muxer never started")
    }
}
