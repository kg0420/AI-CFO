package com.aicfo.companion

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat

class MainActivity : AppCompatActivity() {

    private lateinit var inputUrl: EditText
    private lateinit var inputApiKey: EditText
    private lateinit var chkSms: CheckBox
    private lateinit var chkNotif: CheckBox
    private lateinit var txtStatus: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        inputUrl = findViewById(R.id.inputUrl)
        inputApiKey = findViewById(R.id.inputApiKey)
        chkSms = findViewById(R.id.chkSms)
        chkNotif = findViewById(R.id.chkNotif)
        txtStatus = findViewById(R.id.txtStatus)

        inputUrl.setText(Prefs.getUrl(this))
        inputApiKey.setText(Prefs.getApiKey(this))
        chkSms.isChecked = Prefs.isSmsEnabled(this)
        chkNotif.isChecked = Prefs.isNotifEnabled(this)
        refreshStatus()

        findViewById<Button>(R.id.btnSave).setOnClickListener {
            saveCurrentPrefs()
            Toast.makeText(this, "Settings saved.", Toast.LENGTH_SHORT).show()
        }

        findViewById<Button>(R.id.btnSmsPerm).setOnClickListener {
            requestSmsPermissions()
        }

        findViewById<Button>(R.id.btnNotifAccess).setOnClickListener {
            startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS))
        }

        findViewById<Button>(R.id.btnBattery).setOnClickListener {
            openBatteryOptimizationSettings()
        }

        findViewById<Button>(R.id.btnTest).setOnClickListener {
            saveCurrentPrefs()
            val ref = (500000000000L + (Math.random() * 499999999999L).toLong()).toString()
            val sampleSms = "Sent Rs.199.00 from HDFC Bank A/C *1234 to TEST CAFE on 01-01-27. Ref $ref."
            txtStatus.text = "Sending test webhook..."
            WebhookSender.sendAsync(
                ctx = this,
                source = "android_sms",
                sender = "JD-HDFCBK",
                text = sampleSms,
                bypassFilter = true
            ) { _, summary ->
                runOnUiThread { txtStatus.text = summary }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        refreshStatus()
    }

    private fun saveCurrentPrefs() {
        Prefs.save(
            ctx = this,
            url = inputUrl.text.toString(),
            apiKey = inputApiKey.text.toString(),
            sms = chkSms.isChecked,
            notif = chkNotif.isChecked
        )
    }

    private fun requestSmsPermissions() {
        val perms = arrayOf(Manifest.permission.RECEIVE_SMS, Manifest.permission.READ_SMS)
        val needed = perms.filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (needed.isEmpty()) {
            Toast.makeText(this, "SMS permission already granted.", Toast.LENGTH_SHORT).show()
        } else {
            ActivityCompat.requestPermissions(this, needed.toTypedArray(), 101)
        }
    }

    @SuppressLint("BatteryLife")
    private fun openBatteryOptimizationSettings() {
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) {
            Toast.makeText(this, "Battery optimization already disabled.", Toast.LENGTH_SHORT).show()
            return
        }
        val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
            data = Uri.parse("package:$packageName")
        }
        startActivity(intent)
    }

    private fun refreshStatus() {
        val smsOk = ContextCompat.checkSelfPermission(
            this, Manifest.permission.RECEIVE_SMS
        ) == PackageManager.PERMISSION_GRANTED
        val last = Prefs.getLastStatus(this)
        txtStatus.text = "SMS Permission: ${if (smsOk) "GRANTED" else "NOT GRANTED"}\n$last"
    }
}
