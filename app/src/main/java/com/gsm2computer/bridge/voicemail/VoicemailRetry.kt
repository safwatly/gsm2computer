package com.gsm2computer.bridge.voicemail

/**
 * Exponential backoff for voicemail uploads when the public entrance is down.
 * Attempt 0 is the first try (no wait). Later attempts wait 2s, 4s, … capped.
 */
object VoicemailRetry {
    const val INITIAL_DELAY_MS = 2_000L
    const val MAX_DELAY_MS = 15 * 60_000L

    fun delayMs(attempts: Int): Long {
        if (attempts <= 0) return 0L
        var delay = INITIAL_DELAY_MS
        repeat((attempts - 1).coerceAtMost(16)) {
            delay = (delay * 2).coerceAtMost(MAX_DELAY_MS)
        }
        return delay.coerceAtMost(MAX_DELAY_MS)
    }

    fun due(nowMs: Long, nextAttemptAtMs: Long): Boolean = nowMs >= nextAttemptAtMs
}
