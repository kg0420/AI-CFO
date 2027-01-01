# aiCFO UPI Companion (Kotlin Android App)

A minimal, **zero-third-party-dependency** Android app that forwards Indian bank SMS alerts and UPI app notifications (Google Pay, PhonePe, Paytm, BHIM, Amazon Pay, CRED, WhatsApp Pay, and major banks) directly to your own **aiCFO** server (`/api/upi/ingest`).

## Privacy & Security
- **On-device OTP filter:** Messages containing `OTP`, `verification code`, `CVV`, `PIN`, `MPIN`, or promotional keywords are dropped on your phone and **never** transmitted.
- **Strict allow-list:** `UpiNotificationListener` only reads notifications from UPI and banking packages—personal chats/emails are ignored (WhatsApp messages are skipped unless they contain `₹` or `Rs`).
- **Per-user API key:** Authenticates every request with `X-API-Key` (stored SHA-256 hashed in PostgreSQL). You can revoke/regenerate keys anytime from **aiCFO → Live UPI → Android App & Keys**.

## How to Build & Install (Android Studio)
1. Open **Android Studio** → **Open** → select this `android_companion/` folder.
2. Wait for Gradle Sync to finish (uses only standard AndroidX + Material libraries).
3. Connect your Android phone via USB (with **Developer Options → USB Debugging** enabled), or click **Build → Build Bundle(s) / APK(s) → Build APK(s)** and copy the APK to your phone to sideload.
4. *(Android 13+ note)* If Android blocks **Notification Access** for a sideloaded app as a "Restricted setting", open **Settings → Apps → aiCFO UPI Sync → ⋮ (top right) → Allow restricted settings**, then enable Notification Access.

## Configure the App
1. Start your aiCFO backend and make it reachable over HTTPS:
   - **Local testing:** run `cloudflared tunnel --url http://localhost:8000` (or `ngrok http 8000`).
   - **Deployed server:** use your production `https://...` URL.
2. In your browser, open **aiCFO → Live UPI → Android App & Keys**:
   - Click **Generate Key** and copy the secret token (`aicfo_upi_...`).
3. Inside **aiCFO UPI Sync** on your phone:
   - Paste **Webhook URL:** `https://<your-domain>/api/upi/ingest`
   - Paste **API Key:** `aicfo_upi_...`
   - Tap **Save Settings**
   - Tap **1. Grant SMS Permission**
   - Tap **2. Enable Notification Access** → turn on **aiCFO UPI Notification Listener**
   - Tap **3. Disable Battery Optimization** (keeps background sync reliable)
4. Tap **Send Test Payment to Dashboard** — you should see `₹199.00 → TEST CAFE` flash live on your `/upi` dashboard within a second!
