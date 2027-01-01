package com.aicfo.companion

import android.content.Context

object Prefs {
    private const val FILE_NAME = "aicfo_upi_prefs"
    private const val KEY_URL = "webhook_url"
    private const val KEY_API = "api_key"
    private const val KEY_SMS = "sms_enabled"
    private const val KEY_NOTIF = "notif_enabled"
    private const val KEY_STATUS = "last_status"

    private fun sp(ctx: Context) = ctx.getSharedPreferences(FILE_NAME, Context.MODE_PRIVATE)

    fun getUrl(ctx: Context): String = sp(ctx).getString(KEY_URL, "") ?: ""
    fun getApiKey(ctx: Context): String = sp(ctx).getString(KEY_API, "") ?: ""
    fun isSmsEnabled(ctx: Context): Boolean = sp(ctx).getBoolean(KEY_SMS, true)
    fun isNotifEnabled(ctx: Context): Boolean = sp(ctx).getBoolean(KEY_NOTIF, true)
    fun getLastStatus(ctx: Context): String = sp(ctx).getString(KEY_STATUS, "Ready.") ?: "Ready."

    fun save(ctx: Context, url: String, apiKey: String, sms: Boolean, notif: Boolean) {
        sp(ctx).edit()
            .putString(KEY_URL, url.trim())
            .putString(KEY_API, apiKey.trim())
            .putBoolean(KEY_SMS, sms)
            .putBoolean(KEY_NOTIF, notif)
            .apply()
    }

    fun setLastStatus(ctx: Context, status: String) {
        sp(ctx).edit().putString(KEY_STATUS, status).apply()
    }
}
