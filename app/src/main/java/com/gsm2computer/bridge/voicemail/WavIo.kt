package com.gsm2computer.bridge.voicemail

import java.io.File
import java.io.RandomAccessFile
import java.nio.ByteBuffer
import java.nio.ByteOrder

/** 16-bit mono PCM WAV writer used while a voicemail call is in progress. */
class WavWriter(path: File, private val rate: Int) {
    private val raf = RandomAccessFile(path, "rw")
    private var dataBytes = 0

    init {
        raf.setLength(0)
        raf.write(ByteArray(44))
    }

    @Synchronized
    fun write(pcm: ByteArray, nbytes: Int) {
        if (nbytes <= 0) return
        raf.write(pcm, 0, nbytes)
        dataBytes += nbytes
    }

    fun dataBytes(): Int = dataBytes

    fun close() {
        val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
        header.put("RIFF".toByteArray())
        header.putInt(36 + dataBytes)
        header.put("WAVE".toByteArray())
        header.put("fmt ".toByteArray())
        header.putInt(16)
        header.putShort(1)
        header.putShort(1)
        header.putInt(rate)
        header.putInt(rate * 2)
        header.putShort(2)
        header.putShort(16)
        header.put("data".toByteArray())
        header.putInt(dataBytes)
        raf.seek(0)
        raf.write(header.array())
        raf.close()
    }
}

data class WavPcm(val sampleRate: Int, val pcm: ByteArray)

object WavReader {
    fun readPcm(file: File): WavPcm {
        val bytes = file.readBytes()
        require(bytes.size >= 44) { "wav too small" }
        val buf = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
        val riff = ByteArray(4).also { buf.get(it) }
        require(String(riff) == "RIFF") { "not a RIFF wav" }
        buf.int
        val wave = ByteArray(4).also { buf.get(it) }
        require(String(wave) == "WAVE") { "not a WAVE file" }
        var sampleRate = 8000
        var dataOffset = 44
        var dataSize = bytes.size - 44
        var offset = 12
        while (offset + 8 <= bytes.size) {
            val chunkId = String(bytes, offset, 4)
            val chunkSize = ByteBuffer.wrap(bytes, offset + 4, 4).order(ByteOrder.LITTLE_ENDIAN).int
            val payload = offset + 8
            if (chunkId == "fmt " && payload + 16 <= bytes.size) {
                sampleRate = ByteBuffer.wrap(bytes, payload + 4, 4).order(ByteOrder.LITTLE_ENDIAN).int
            }
            if (chunkId == "data") {
                dataOffset = payload
                dataSize = chunkSize.coerceAtMost(bytes.size - payload)
                break
            }
            offset = payload + chunkSize + (chunkSize and 1)
        }
        val pcm = bytes.copyOfRange(dataOffset, (dataOffset + dataSize).coerceAtMost(bytes.size))
        return WavPcm(sampleRate, pcm)
    }

    /**
     * A killed recorder leaves a 44-byte zero header in front of PCM.
     * Rewrite a 16 kHz mono header so the partial clip can be uploaded.
     */
    fun repairPartialHeader(file: File, sampleRate: Int = 16000): Boolean {
        if (!file.isFile || file.length() <= 44L) return false
        val header = ByteArray(4)
        file.inputStream().use { input ->
            if (input.read(header) < 4) return false
        }
        if (String(header) == "RIFF") return true
        val dataBytes = (file.length() - 44L).toInt()
        if (dataBytes <= 0) return false
        val raf = RandomAccessFile(file, "rw")
        try {
            val buf = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
            buf.put("RIFF".toByteArray())
            buf.putInt(36 + dataBytes)
            buf.put("WAVE".toByteArray())
            buf.put("fmt ".toByteArray())
            buf.putInt(16)
            buf.putShort(1)
            buf.putShort(1)
            buf.putInt(sampleRate)
            buf.putInt(sampleRate * 2)
            buf.putShort(2)
            buf.putShort(16)
            buf.put("data".toByteArray())
            buf.putInt(dataBytes)
            raf.seek(0)
            raf.write(buf.array())
        } finally {
            raf.close()
        }
        return true
    }

    fun durationSec(file: File): Long {
        if (!file.isFile || file.length() < 44L) return 0L
        return try {
            val wav = readPcm(file)
            val bytesPerSec = wav.sampleRate * 2
            if (bytesPerSec <= 0) 0L else wav.pcm.size.toLong() / bytesPerSec
        } catch (_: Exception) {
            ((file.length() - 44L).coerceAtLeast(0L) / 16000L)
        }
    }
}
