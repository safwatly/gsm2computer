package com.gsm2computer.bridge.voicemail

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.util.Log
import com.gsm2computer.bridge.BridgeConfig
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

/**
 * Background retry loop: upload pending voicemails with exponential backoff
 * whenever a network is available. Survives process restarts because the
 * queue is on disk.
 */
object VoicemailWorker {
    private const val TAG = "VoicemailWorker"
    private val running = AtomicBoolean(false)
    @Volatile private var worker: Thread? = null

    fun queueFor(context: Context): VoicemailQueue {
        val days = BridgeConfig.resolveVoicemailRetentionDays(BridgeConfig.openPrefs(context))
        return VoicemailQueue(VoicemailRecorder.queueRoot(context), days)
    }

    fun start(context: Context) {
        if (!running.compareAndSet(false, true)) {
            kick()
            return
        }
        val app = context.applicationContext
        worker = thread(name = "voicemail-upload") {
            val queue = queueFor(app)
            queue.recoverInterruptedRecordings()
            queue.cleanup()
            while (running.get()) {
                try {
                    drainOnce(app, queue)
                } catch (e: Exception) {
                    Log.w(TAG, "drain: ${e.message}")
                }
                var waited = 0
                while (running.get() && waited < 5_000) {
                    Thread.sleep(250)
                    waited += 250
                }
            }
        }
    }

    fun stop() {
        running.set(false)
        worker = null
    }

    fun kick() {
        worker?.interrupt()
    }

    fun finishRecording(
        context: Context,
        callId: String,
        wav: java.io.File,
        durationSec: Long,
    ) {
        val queue = queueFor(context)
        val dir = queue.callDir(callId)
        dir.mkdirs()
        val compressed = VoicemailEncoder.compress(wav, dir)
        val sha = VoicemailUploader.sha256(compressed)
        queue.enqueue(callId, compressed, durationSec, sha)
        queue.cleanup()
        start(context)
        thread(name = "voicemail-upload-now") {
            drainOnce(context.applicationContext, queue)
        }
    }

    internal fun drainOnce(context: Context, queue: VoicemailQueue): Int {
        if (!networkUp(context)) return 0
        var uploaded = 0
        for (meta in queue.listDue()) {
            val ok = VoicemailUploader.upload(context, queue, meta)
            queue.markAttempt(meta.callId, ok)
            if (ok) uploaded++
        }
        queue.cleanup()
        return uploaded
    }

    internal fun networkUp(context: Context): Boolean {
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
            ?: return true
        val network = cm.activeNetwork ?: return false
        val caps = cm.getNetworkCapabilities(network) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }
}
