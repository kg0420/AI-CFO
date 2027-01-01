package com.aicfo.companion

import android.app.Notification
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification

class UpiNotificationListener : NotificationListenerService() {

    // Allow-list strictly to UPI & Indian banking apps
    private val allowedPackages = setOf(
        "com.google.android.apps.nbu.paisa.user", // Google Pay
        "com.phonepe.app",                        // PhonePe
        "net.one97.paytm",                        // Paytm
        "in.org.npci.upiapp",                     // BHIM
        "in.amazon.mShop.android.shopping",       // Amazon Pay
        "com.dreamplug.androidapp",               // CRED
        "com.whatsapp",                           // WhatsApp Pay
        "com.snapwork.hdfc",                      // HDFC Bank
        "com.sbi.lotusintouch",                   // SBI YONO
        "com.csam.icici.bank.imobile",            // ICICI iMobile
        "com.axis.mobile",                        // Axis Mobile
        "com.msf.kbank.mobile"                    // Kotak 811
    )

    private val friendlyNames = mapOf(
        "com.google.android.apps.nbu.paisa.user" to "Google Pay",
        "com.phonepe.app" to "PhonePe",
        "net.one97.paytm" to "Paytm",
        "in.org.npci.upiapp" to "BHIM",
        "in.amazon.mShop.android.shopping" to "Amazon Pay",
        "com.dreamplug.androidapp" to "CRED",
        "com.whatsapp" to "WhatsApp Pay"
    )

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        if (sbn == null) return
        if (!Prefs.isNotifEnabled(this)) return

        val pkg = sbn.packageName ?: return
        if (pkg !in allowedPackages) return

        val extras = sbn.notification?.extras ?: return
        val title = extras.getCharSequence(Notification.EXTRA_TITLE)?.toString()?.trim().orEmpty()
        val bigText = extras.getCharSequence(Notification.EXTRA_BIG_TEXT)?.toString()?.trim().orEmpty()
        val text = extras.getCharSequence(Notification.EXTRA_TEXT)?.toString()?.trim().orEmpty()

        val body = if (bigText.length >= text.length) bigText else text
        val combined = listOf(title, body).filter { it.isNotBlank() }.joinToString(" — ")
        if (combined.isBlank()) return

        // For WhatsApp, require UPI/currency signal so normal chats are ignored
        if (pkg == "com.whatsapp" && !combined.contains("₹") && !combined.contains("Rs", ignoreCase = true)) {
            return
        }

        val sender = friendlyNames[pkg] ?: pkg
        WebhookSender.sendAsync(
            ctx = this,
            source = "android_notification",
            sender = sender,
            text = combined
        )
    }
}
