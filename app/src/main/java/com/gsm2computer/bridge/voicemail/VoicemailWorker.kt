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
 *
 * [kick] interrupts the worker so a new recording does not wait out the idle
 * sleep. That interrupt must stay inside this thread: an uncaught
 * [InterruptedException] on `voicemail-upload` kills the whole bridge process.
 */
object VoicemailWorker {
    private const val TAG = "VoicemailWorker"
    internal const val IDLE_WAIT_MS = 5_000L
    internal const val IDLE_SLICE_MS = 250L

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
        val thread = Thread({ runLoop(app) }, "voicemail-upload")
        worker = thread
        thread.start()
    }

    fun stop() {
        running.set(false)
        val current = worker
        worker = null
        current?.interrupt()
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
            try {
                drainOnce(context.applicationContext, queue)
            } catch (e: Exception) {
                Log.w(TAG, "immediate drain: ${e.message}")
            }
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

    /**
     * Sleep until [IDLE_WAIT_MS], [stop], or [kick]. An interrupt is a wakeup,
     * not a crash: the caller re-checks [running] and drains again.
     */
    internal fun waitForNextDrain(
        isRunning: () -> Boolean = { running.get() },
        totalMs: Long = IDLE_WAIT_MS,
        sliceMs: Long = IDLE_SLICE_MS,
        sleeper: (Long) -> Unit = { delay -> Thread.sleep(delay) },
    ) {
        var waited = 0L
        while (isRunning() && waited < totalMs) {
            try {
                sleeper(sliceMs)
            } catch (_: InterruptedException) {
                return
            }
            waited += sliceMs
        }
    }

    private fun runLoop(app: Context) {
        val self = Thread.currentThread()
        try {
            val queue = queueFor(app)
            try {
                queue.recoverInterruptedRecordings()
                queue.cleanup()
            } catch (e: Exception) {
                Log.w(TAG, "startup recover: ${e.message}")
            }
            while (running.get() && worker === self) {
                try {
                    drainOnce(app, queue)
                } catch (e: Exception) {
                    Log.w(TAG, "drain: ${e.message}")
                }
                if (!running.get() || worker !== self) break
                waitForNextDrain()
            }
        } catch (e: Exception) {
            Log.w(TAG, "worker: ${e.message}")
        } finally {
            if (worker === self) {
                running.set(false)
                worker = null
            }
        }
    }
}
