package com.aicfo.companion

import android.content.Context
import android.util.Log
import org.json.JSONObject
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.time.Instant
import java.util.concurrent.Executors

object WebhookSender {
    private const val TAG = "AiCfoWebhook"
    private val executor = Executors.newSingleThreadExecutor()

    // On-device privacy filter: OTPs / PINs / promos NEVER leave the phone
    private val NOISE_REGEX = Regex(
        """\b(otp|one[\s-]?time[\s-]?password|verification\s+code|login\s+code|cvv|atm\s+pin|upi\s+pin|mpin|secret\s+code|passcode|do\s+not\s+share|never\s+share|pre[\s-]?approved|cashback\s+offer|discount\s+code)\b""",
        RegexOption.IGNORE_CASE
    )

    private val TXN_REGEX = Regex(
        """\b(debited|credited|sent|paid|received|deposited|withdrawn|got|spent|transferred|refund(?:ed)?|added|payment\s+of|you\s+paid|paid\s+you|sent\s+you|to\s+you|money\s+received|cashback\s+received)\b""",
        RegexOption.IGNORE_CASE
    )

    fun isLikelyTransaction(text: String, allowCurrencyMatch: Boolean = false): Boolean {
        val cleaned = text.trim()
        if (cleaned.length < 6) return false
        if (NOISE_REGEX.containsMatchIn(cleaned)) return false
        if (TXN_REGEX.containsMatchIn(cleaned)) return true
        return allowCurrencyMatch && Regex("""(₹|rs\.?|inr)\s*[\d,]+""", RegexOption.IGNORE_CASE).containsMatchIn(cleaned)
    }

    fun sendAsync(
        ctx: Context,
        source: String,
        sender: String,
        text: String,
        bypassFilter: Boolean = false,
        allowCurrencyMatch: Boolean = false,
        onResult: ((Boolean, String) -> Unit)? = null
    ) {
        if (!bypassFilter && !isLikelyTransaction(text, allowCurrencyMatch)) {
            Log.d(TAG, "Skipped non-transaction / OTP message from $sender: $text")
            return
        }

        val urlStr = Prefs.getUrl(ctx)
        val apiKey = Prefs.getApiKey(ctx)
        if (urlStr.isBlank() || apiKey.isBlank()) {
            val msg = "Missing Webhook URL or API Key in app settings."
            Prefs.setLastStatus(ctx, msg)
            onResult?.invoke(false, msg)
            return
        }

        val appCtx = ctx.applicationContext
        val timestamp = Instant.now().toString()

        executor.execute {
            try {
                val payload = JSONObject().apply {
                    put("source", source)
                    put("sender", sender)
                    put("text", text)
                    put("received_at", timestamp)
                }

                val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                    requestMethod = "POST"
                    connectTimeout = 10000
                    readTimeout = 25000
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json; charset=UTF-8")
                    setRequestProperty("X-API-Key", apiKey)
                }

                OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { writer ->
                    writer.write(payload.toString())
                    writer.flush()
                }

                val code = conn.responseCode
                val body = try {
                    val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                    stream?.bufferedReader()?.readText() ?: ""
                } catch (_: Exception) {
                    ""
                }
                conn.disconnect()

                val ok = code in 200..299
                val summary = if (ok) {
                    "HTTP $code · Synced ($source) at ${timestamp.take(19)}\n$body"
                } else {
                    "HTTP $code · Error ($source)\n$body"
                }
                Prefs.setLastStatus(appCtx, summary)
                Log.i(TAG, summary)
                onResult?.invoke(ok, summary)
            } catch (e: Exception) {
                val err = "Network error: ${e.message ?: e.javaClass.simpleName}"
                Prefs.setLastStatus(appCtx, err)
                Log.e(TAG, err, e)
                onResult?.invoke(false, err)
            }
        }
    }
}
