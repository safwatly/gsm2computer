package com.gsm2computer.bridge.voicemail

import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

class VoicemailWorkerTest {

    @Test
    fun interruptDuringIdleWaitDoesNotEscapeTheWorker() {
        val running = AtomicBoolean(true)
        val escaped = AtomicReference<Throwable>(null)
        val started = AtomicBoolean(false)
        val thread = Thread({
            try {
                started.set(true)
                VoicemailWorker.waitForNextDrain(
                    isRunning = { running.get() },
                    totalMs = 5_000L,
                    sliceMs = 250L,
                )
            } catch (t: Throwable) {
                escaped.set(t)
            }
        }, "voicemail-upload")
        thread.setUncaughtExceptionHandler { _, error -> escaped.set(error) }
        thread.start()
        val readyDeadline = System.currentTimeMillis() + 1_000L
        while (!started.get() && System.currentTimeMillis() < readyDeadline) {
            Thread.sleep(10)
        }
        Thread.sleep(50)
        thread.interrupt()
        thread.join(1_000)
        assertFalse("wait loop stayed blocked after interrupt", thread.isAlive)
        assertNull("interrupt escaped the worker: ${escaped.get()}", escaped.get())
    }

    @Test
    fun kickWakeupLetsTheLoopContinueWhileStillRunning() {
        val running = AtomicBoolean(true)
        val finishedWait = AtomicBoolean(false)
        val thread = Thread({
            VoicemailWorker.waitForNextDrain(
                isRunning = { running.get() },
                totalMs = 5_000L,
                sliceMs = 250L,
            )
            finishedWait.set(true)
        }, "voicemail-upload")
        thread.start()
        Thread.sleep(50)
        thread.interrupt()
        thread.join(1_000)
        assertTrue(finishedWait.get())
        assertTrue("kick is a wakeup; the worker stays marked running", running.get())
        assertFalse(thread.isAlive)
    }

    @Test
    fun stopEndsTheIdleWaitWithoutThrowing() {
        val running = AtomicBoolean(true)
        val escaped = AtomicReference<Throwable>(null)
        val thread = Thread({
            try {
                VoicemailWorker.waitForNextDrain(
                    isRunning = { running.get() },
                    totalMs = 5_000L,
                    sliceMs = 50L,
                )
            } catch (t: Throwable) {
                escaped.set(t)
            }
        }, "voicemail-upload")
        thread.start()
        Thread.sleep(30)
        running.set(false)
        thread.interrupt()
        thread.join(1_000)
        assertFalse(thread.isAlive)
        assertNull(escaped.get())
    }

    @Test
    fun gatewayStartsTheUploadWorkerWithoutCheckingVoicemailMode() {
        val source = java.io.File("src/main/java/com/gsm2computer/bridge/service/GatewayService.kt")
            .readText()
        assertTrue(source.contains("VoicemailWorker.start(this)"))
        assertFalse(
            "worker start is unconditional so leftover clips still upload after the checkbox is off",
            source.contains("voicemailMode"),
        )
    }
}
