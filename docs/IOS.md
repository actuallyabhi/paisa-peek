# Paisapeek on iPhone

On iPhone, Paisapeek is the **web app installed to your Home Screen**. It opens full screen from its own icon and can send push reminders. There is no App Store or native iOS app.

iOS doesn't let any app read your SMS. Instead, a **Shortcuts automation** posts each new bank SMS to your server, and a Mac can **catch up** on anything it missed.

Your data lives on the server, so moving from Android needs no export or import.

## Before you start

- Paisapeek running on a server with an **`https://` address** ([DEPLOY.md](../DEPLOY.md)). Without a public domain, use Tailscale (setup B) and keep Tailscale connected on the iPhone.
- iOS 16.4 or later for push reminders.

## 1. Install the app

1. Open your `https://…` address in **Safari**.
2. Tap **Share** (on some layouts it's under the **⋯** page menu) → **Add to Home Screen**. If it isn't listed, add it from **Edit Actions**.
3. Keep **Open as Web App** on, if shown, and tap **Add**.
4. Open Paisapeek **from the new icon** and log in. It doesn't share Safari's login.
5. For reminders: **More → Notifications → Enable on this device → Send a test**.

## 2. Capture bank SMS automatically

First, in the Paisapeek app, open **More → SMS auto-capture** and copy the URL (`https://<host>/api/ingest/sms?token=<token>`). The token lets anyone add and review transactions, so don't share it.

### Create the automation

Menu names differ between iOS versions.

**iOS 27**
1. **Shortcuts → Library → Automation → +**. If it opens on *Describe a shortcut*, tap **Edit**.
2. Tap **Automation → Message**.
3. Change **Sender** to **Message** (the "message contains" condition) and type `debited`.
4. Tap the arrow beside the trigger and turn **Confirm Before Run** off.
5. Tap **ⓘ → Privacy** and turn **Allow Running When Locked** on.

**iOS 26**
1. **Shortcuts → Automation → + → Message**.
2. Tap **Message Contains**, type `debited`, tap **Done**.
3. Choose **Run Immediately**, turn **Notify When Run** off, tap **Next**, then create a new shortcut.

### Add the upload action

1. Add **Get Contents of URL** and paste your URL.
2. Expand it (**›**) and set **Method** to `POST` and **Request Body** to `JSON`.
3. Add two **Text** fields:

   | Key | Value |
   |---|---|
   | `sender` | **Shortcut Input**, then tap it and pick **Sender** |
   | `text` | **Shortcut Input**, then tap it and pick **Content** (or **Message**) |

4. Save.

### Repeat for each keyword

To get all your messages, make **four automations** that differ only in the keyword:

| Keyword | Typically catches |
|---|---|
| `debited` | account debits, including SBI texts with no `Rs` |
| `credited` | money in |
| `Rs` | `Sent Rs.…`, `Spent Rs.…`, card and UPI alerts |
| `INR` | Axis, ICICI card and similar alerts |

- **Overlap is safe.** A text matching two keywords is sent twice, and the server merges the two.
- **Don't use the Sender filter.** It only offers contacts, so bank IDs like `VM-HDFCBK` can't be picked.
- **Check your own bank texts** for one that has none of these words, and add its keyword.
- **Personal texts can match too** (`Rs` especially). They go to your server: ones with an amount may show in the Inbox (tap **Ignore**), and the rest are dropped but written, with their text, to the server log. To send less, use narrower keywords such as `Rs.`, and check nothing gets missed.

### Test it

From a computer, check the URL works. This adds one pending ₹1 entry, which you can ignore.

```bash
curl -X POST 'https://<host>/api/ingest/sms?token=<token>' -H 'Content-Type: application/json' -d '{"sender":"VM-TEST","text":"Rs.1.00 debited to TEST"}'
```

A reply with `"status": "created"` means the server side is fine. Then ask someone to text you that same sentence with a different amount. It should appear in **Inbox** within a few seconds, with their number as the sender. If it doesn't:

| Symptom | Check |
|---|---|
| Nothing runs | The automation is on, and set to run without confirmation |
| Runs only when unlocked | **Allow Running When Locked**. After a restart, unlock once |
| Shortcut shows an error | The URL and token, and that the phone can reach the server (Tailscale on?) |
| `"status": "skipped"` | OTPs, offers and due reminders are dropped on purpose |
| In Inbox with ₹0 or no merchant | Add a [template](SMS_TEMPLATES.md) for that bank |

## 3. Get the messages that were missed

The automation only sees **new** texts, and it does **not retry**: if the phone is offline or the server is down, that text is not sent.

### With a Mac (every message, including history)

1. iPhone: **Settings → your name → iCloud → Messages in iCloud** on.
2. Mac: sign in to **Messages** with the same account and turn on **Messages in iCloud** in its settings. Wait for the history to sync.
3. **System Settings → Privacy & Security → Full Disk Access**: allow your terminal, then reopen it. This access covers far more than Messages, so turn it off again if you prefer.
4. From the project folder, preview what would be sent:

   ```bash
   python3 tools/mac_sms_backfill.py --dry-run --days 30
   ```

5. Send it:

   ```bash
   python3 tools/mac_sms_backfill.py 'https://<host>/api/ingest/sms?token=<token>' --days 30
   ```

Later, run it without `--days` to send only what's new, for example once a week.

- Only texts from alphanumeric senders (`VM-HDFCBK`) are sent, as in the Android app. Personal numbers and email addresses never leave the Mac.
- Texts already captured by the iPhone are merged.
- `--days` re-sends older texts, so an entry you **deleted** comes back. Ignored entries stay ignored.

### Without a Mac

- **Screenshot:** in **Inbox**, upload a screenshot of the payment.
- **CSV:** convert your bank statement to the columns in [Import CSV](FEATURES.md#import-csv). Rows you already have are flagged.

## Compared with a native app

| | Home Screen app (this guide) | Native iOS app (not built) |
|---|---|---|
| Reads SMS by itself | No | No, iOS forbids it |
| Cost to install | Free | Free Apple ID: reinstall every 7 days. Paid developer account (US$99/year): yearly |
| Push reminders | Yes | Would need to be rebuilt |
| Share a screenshot straight into it | No, upload from Inbox | Possible |
| Retry SMS when offline | No, use the Mac catch-up | Possible, as a Shortcuts action with a queue |
