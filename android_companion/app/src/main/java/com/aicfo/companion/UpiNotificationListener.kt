package com.aicfo.companion

import android.app.Notification
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification

class UpiNotificationListener : NotificationListenerService() {

    // Allow-list strictly to UPI & Indian banking apps (personal + business)
    private val allowedPackages = setOf(
        "com.google.android.apps.nbu.paisa.user",     // Google Pay
        "com.google.android.apps.nbu.paisa.merchant", // Google Pay for Business
        "com.phonepe.app",                            // PhonePe
        "com.phonepe.app.business",                   // PhonePe Business
        "net.one97.paytm",                            // Paytm
        "com.paytm.business",                         // Paytm for Business
        "in.org.npci.upiapp",                         // BHIM
        "in.amazon.mShop.android.shopping",           // Amazon Pay
        "com.dreamplug.androidapp",                   // CRED
        "com.whatsapp",                               // WhatsApp Pay
        "com.snapwork.hdfc",                          // HDFC Bank
        "com.sbi.lotusintouch",                       // SBI YONO
        "com.csam.icici.bank.imobile",                // ICICI iMobile
        "com.axis.mobile",                            // Axis Mobile
        "com.msf.kbank.mobile"                        // Kotak 811
    )

    private val friendlyNames = mapOf(
        "com.google.android.apps.nbu.paisa.user" to "Google Pay",
        "com.google.android.apps.nbu.paisa.merchant" to "Google Pay Business",
        "com.phonepe.app" to "PhonePe",
        "com.phonepe.app.business" to "PhonePe Business",
        "net.one97.paytm" to "Paytm",
        "com.paytm.business" to "Paytm Business",
        "in.org.npci.upiapp" to "BHIM",
        "in.amazon.mShop.android.shopping" to "Amazon Pay",
        "com.dreamplug.androidapp" to "CRED",
        "com.whatsapp" to "WhatsApp Pay"
    )

    private val currencyRegex = Regex("""(₹|rs\.?|inr)\s*[\d,]+""", RegexOption.IGNORE_CASE)

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        if (sbn == null) return
        if (!Prefs.isNotifEnabled(this)) return

        val pkg = sbn.packageName ?: return
        if (pkg !in allowedPackages) return

        val notification = sbn.notification ?: return
        val extras = notification.extras ?: return

        val titleBig = extras.getCharSequence(Notification.EXTRA_TITLE_BIG)?.toString()?.trim().orEmpty()
        val title = extras.getCharSequence(Notification.EXTRA_TITLE)?.toString()?.trim().orEmpty()
        val bigText = extras.getCharSequence(Notification.EXTRA_BIG_TEXT)?.toString()?.trim().orEmpty()
        val text = extras.getCharSequence(Notification.EXTRA_TEXT)?.toString()?.trim().orEmpty()
        val lines = extras.getCharSequenceArray(Notification.EXTRA_TEXT_LINES)
            ?.mapNotNull { it?.toString()?.trim() }
            ?.filter { it.isNotBlank() }
            .orEmpty()

        val bestTitle = if (titleBig.length >= title.length) titleBig else title
        val bestBody = when {
            bigText.isNotBlank() && bigText.length >= text.length -> bigText
            text.isNotBlank() -> text
            lines.isNotEmpty() -> lines.joinToString(" | ")
            else -> ""
        }

        // Skip empty Android group summaries (e.g. "2 new messages") with no currency amount
        val isGroupSummary = (notification.flags and Notification.FLAG_GROUP_SUMMARY) != 0
        val combined = listOf(bestTitle, bestBody).filter { it.isNotBlank() }.joinToString(" — ")
        if (combined.isBlank()) return
        if (isGroupSummary && !currencyRegex.containsMatchIn(combined)) return

        // For WhatsApp, strictly require currency amount so regular chats never leave the phone
        val hasCurrency = currencyRegex.containsMatchIn(combined)
        if (pkg == "com.whatsapp" && !hasCurrency) return

        val sender = friendlyNames[pkg] ?: pkg
        // Any allow-listed non-WhatsApp UPI notification containing a currency amount is forwarded
        // (OTP filter still runs inside WebhookSender!)
        val allowCurrencyBypass = pkg != "com.whatsapp" && hasCurrency

        WebhookSender.sendAsync(
            ctx = this,
            source = "android_notification",
            sender = sender,
            text = combined,
            allowCurrencyMatch = allowCurrencyBypass
        )
    }
}
