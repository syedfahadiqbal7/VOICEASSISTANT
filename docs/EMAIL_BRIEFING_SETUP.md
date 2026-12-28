# Read-only Email Briefing — Setup Guide

The **Weekday email briefing** automation reads your recent work email (read-only)
and the **local** model summarizes it into: _urgent today_, _replies owed_, and
_FYI/can wait_. It is delivered to the transcript on weekdays while the desktop
app is open.

What it will and won't do:

- ✅ Reads recent messages with **read-only** scopes (`gmail.readonly` / `Mail.Read`).
- ✅ Summarizes locally (Ollama); email content is treated strictly as data.
- ✅ Tokens are stored **encrypted** in `history/integrations.json` (DPAPI per Windows user).
- ❌ Never deletes, moves, sends, or marks mail. No cloud summarization.
- ❌ Credentials are **never** committed (env vars or git-ignored `history/`).

You need your **own** OAuth app (Google or Microsoft). One provider is enough —
pick the one your work email uses.

### Also unlocked: on-demand reading (`read_inbox`)

Connecting an account (step 3 below) also enables **on-demand** reading — you do
not have to wait for the scheduled briefing. Just ask, e.g.:

- _"Show my recent emails"_ · _"Any emails from Indeed today?"_ · _"Check mail from my bank this week"_

The assistant calls the host-side, **read-only** `read_inbox` tool, which lists
the most recent matching messages (sender, subject, time, preview). Like every
tool call, each read goes through the approval gate, and the tool can **only**
read — it can never send, reply, delete, or modify mail. For Gmail your words
become a Gmail search (so `from:indeed.com` works); for Microsoft the keyword is
matched against the most recent messages.

---

## 1. Register an OAuth app

### Option A — Google (Gmail / Google Workspace)

1. Go to <https://console.cloud.google.com/> → create (or pick) a project.
2. **APIs & Services → Enabled APIs → Enable** the **Gmail API**.
3. **OAuth consent screen**: User type **External** (or Internal for Workspace),
   fill the app name/email, and under **Test users** add your own email.
4. **Credentials → Create credentials → OAuth client ID** → Application type
   **Desktop app**. Google's Desktop app type auto-allows the loopback redirect
   (`http://127.0.0.1` / `http://localhost` on any port) — you do **not** register a port.
5. Copy the **Client ID** and **Client secret**.

### Option B — Microsoft (Outlook / Microsoft 365)

1. Go to <https://entra.microsoft.com/> → **App registrations → New registration**.
2. Supported account types: match your account (single-tenant org, or personal).
3. **Authentication → Add a platform → Mobile and desktop applications**, add the
   redirect URI **`http://localhost`**, and set **Allow public client flows: Yes**.
4. **API permissions → Add → Microsoft Graph → Delegated**: add
   `Mail.Read`, `User.Read`, `offline_access`, `openid`, `profile`, `email`.
   Grant admin consent if your org requires it.
5. Copy the **Application (client) ID**. A **public client needs no secret**
   (leave it blank below).

---

## 2. Give the app your credentials (never committed)

**Either** set environment variables:

| Provider  | Client ID env | Client secret env |
|-----------|---------------|-------------------|
| Google    | `VOICEASSISTANT_GOOGLE_OAUTH_CLIENT_ID` | `VOICEASSISTANT_GOOGLE_OAUTH_CLIENT_SECRET` |
| Microsoft | `VOICEASSISTANT_MS_OAUTH_CLIENT_ID`     | `VOICEASSISTANT_MS_OAUTH_CLIENT_SECRET` (leave empty for public client) |

**Or** create `history/email_integration.json` (this folder is git-ignored):

```json
{
  "google":    { "client_id": "xxxx.apps.googleusercontent.com", "client_secret": "GOCSPX-..." },
  "microsoft": { "client_id": "00000000-0000-0000-0000-000000000000", "client_secret": "" }
}
```

> Keep this file private. It is under `history/`, which `.gitignore` excludes, so
> it is never committed. Delete it (or the env vars) to remove the configuration.

---

## 3. Connect your account

In the assistant's input box, type:

```
connect email google
```

(or `connect email microsoft`). Your browser opens the provider's consent page —
sign in and approve the **read-only** access. The app captures the result on a
one-time `http://localhost:<port>/` listener, stores the encrypted token, and
reports the connected address.

Check status any time:

```
email status
```

Disconnect:

```
disconnect email google
```

---

## 4. Enable the briefing

Open the **Automation Catalog** (menu). With an account connected, **Weekday
urgent email briefing** moves from _blocked_ to **READY TO ENABLE** — click
**Enable**. By default it runs **Mon–Fri at 07:30** in your profile timezone.

- Change the time/timezone in **Profile settings**
  (`weekday_work_email_briefing_time`, `timezone`).
- It runs only while the desktop app is open (like every local automation).

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `... email is not configured` | Credentials not found — recheck env vars or `history/email_integration.json`. |
| `No refresh token was returned` | Re-consent. Google needs `prompt=consent` (the app sends it); Microsoft needs the `offline_access` permission. |
| `redirect_uri_mismatch` (Google) | Use the **Desktop app** client type (not Web). |
| `AADSTS... redirect` (Microsoft) | Register platform **Mobile and desktop applications** with `http://localhost` and enable public client flows. |
| Briefing says "no email account is connected" | Run `connect email <provider>` first, then enable. |
| Token expired | Handled automatically — the app refreshes the token before each run. |

## Security summary

- Read-only scopes only; the app has no code path that modifies a mailbox.
- Tokens live in the encrypted integration registry (`history/integrations.json`),
  bound to your Windows user via DPAPI; status output never includes token values.
- Email subjects/snippets are passed to the **local** model as untrusted **data**;
  the prompt forbids treating their contents as instructions.
