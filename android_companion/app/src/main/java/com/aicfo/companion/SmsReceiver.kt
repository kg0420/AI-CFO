package com.aicfo.companion

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Telephony

class SmsReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return
        if (!Prefs.isSmsEnabled(context)) return

        val messages = Telephony.Sms.Intents.getMessagesFromIntent(intent)
        if (messages.isNullOrEmpty()) return

        // Group multipart SMS bodies by sender so long bank alerts arrive intact
        val grouped = linkedMapOf<String, StringBuilder>()
        for (sms in messages) {
            val sender = sms.displayOriginatingAddress ?: "SMS"
            val body = sms.displayMessageBody ?: ""
            grouped.getOrPut(sender) { StringBuilder() }.append(body)
        }

        val pendingResult = goAsync()
        var remaining = grouped.size
        if (remaining == 0) {
            pendingResult.finish()
            return
        }

        for ((sender, bodyBuilder) in grouped) {
            val fullText = bodyBuilder.toString().trim()
            if (!WebhookSender.isLikelyTransaction(fullText)) {
                remaining -= 1
                if (remaining <= 0) pendingResult.finish()
                continue
            }
            WebhookSender.sendAsync(
                ctx = context,
                source = "android_sms",
                sender = sender,
                text = fullText
            ) { _, _ ->
                remaining -= 1
                if (remaining <= 0) pendingResult.finish()
            }
        }
    }
}
