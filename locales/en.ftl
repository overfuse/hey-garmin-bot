# Bot copy, English. Every message here must also exist in ru.ftl with the
# same variables (tests/test_i18n.py enforces it). Syntax: projectfluent.org.

## Command menu (☰ button), registered on boot

cmd-start = Log in to Garmin Connect
cmd-settings = Workout settings
cmd-language = Change language
cmd-stats = Usage stats
cmd-mcp = Connect Claude, Grok and other AI apps
cmd-logout = Log out

## /start, login

start-already-logged-in =
    You are already logged in! Send me a workout plan to import.
    Use /logout first if you want to switch accounts.
start-welcome = Welcome! To get started, please enter your Garmin Connect username.
ask-password = Great! Now please enter your Garmin Connect password.
login-session-expired = Session expired or invalid. Please use /start to log in again.
login-in-progress = Logging in to Garmin Connect...
login-success = Successfully logged in! Send me any workout plan (text) to import into your Garmin Connect account.
login-bad-credentials =
    ❌ Incorrect Garmin email or password.
    Please use /start and try again.
login-rate-limited = Garmin is temporarily rate limiting logins. Please wait a few minutes and try /start again.
# $error is the exception class and message, untranslated.
login-failed = Login failed: { $error }. Use /start to try again.
not-logged-in = Please use /start to log in first.

## /logout

logout-done =
    You have been logged out — I deleted your stored Garmin credentials.

    Note: this doesn't invalidate the session on Garmin's side. If you want to be certain it can never be used again, change your Garmin password.
logout-not-logged-in = You are not logged in. Use /start to log in.

## /settings, /language

settings-unavailable = Settings are not available on this deployment yet.
settings-prompt = Configure how your workouts are structured — warmup, cooldown, and how they end:
settings-button = ⚙️ Workout settings
language-prompt = Choose the bot's language:
language-saved = Language set to English.

## /stats

stats-unavailable = Usage stats are unavailable right now. Try again shortly.
stats =
    📊 **Your API Usage:**

    ⏱ **Hourly:** { $hourly_used }/{ $hourly_limit }
    📅 **Daily:** { $daily_used }/{ $daily_limit }
    📆 **Monthly:** { $monthly_used }/{ $monthly_limit }

## /mcp — key for MCP connectors (Grok Bot, Claude)

# $key is shown verbatim; keep it inside the `code` spans (tap to copy).
mcp-key =
    🔑 Your MCP key — shown only once, keep it secret:
    `{ $key }`

    In Grok Bot, Claude or another MCP client, add a custom connector with the header:
    `Authorization: Bearer { $key }`

    /mcp again replaces the key; /mcp revoke turns it off. /logout revokes it too.
mcp-url = Connector URL: `{ $url }`
mcp-revoked = Your MCP key is revoked. Connectors using it stop working right away.
mcp-no-key = You have no MCP key. Send /mcp key to create one.

# Browser sign-in (MCP_OAUTH_ENABLED). $app is the name the app gave itself.
mcp-connect =
    🔌 **Connect Claude, Grok Bot or another agent**

    Add a custom connector (MCP server) with this URL:
    `{ $url }`

    Your browser opens, you sign in with Telegram and tap Allow. There is no key to copy.

    If your agent can't sign in through the browser, /mcp key creates a key for it.
mcp-apps = **Connected apps.** Tap one to disconnect it:
mcp-disconnect-button = ✖️ { $app } ({ $date })
mcp-disconnected = Disconnected

## Browser sign-in pages (mcp_oauth.py). Plain text: no markdown.

oauth-ask-title = Allow { $app } to use your Hey Garmin account?
oauth-ask-can = It will be able to:
oauth-ask-create = create workouts in your Garmin Connect account
oauth-ask-read = see your workout settings, your usage and your Telegram ID
oauth-ask-cannot = It won't see your Garmin password.
oauth-ask-account = Signed in with Telegram as
oauth-ask-destination = Access goes to
oauth-this-computer = an app on this computer
oauth-allow = Allow
oauth-deny = Cancel
oauth-ask-note = Only allow this if you just started connecting it yourself. You can disconnect it any time by sending /mcp to the bot.
oauth-no-garmin-title = Log in to Garmin first
oauth-no-garmin-text = Your Telegram account has no Garmin login yet. Open the bot, send /start and log in, then reload this page.
oauth-open-bot = Open @HeyGarminBot
oauth-expired-title = This sign-in has expired
oauth-expired-text = Go back to your agent and connect again. A sign-in lasts 10 minutes and must be finished in the browser that started it.
oauth-telegram-failed-title = Telegram sign-in didn't work
oauth-telegram-failed-text = Go back to your agent and connect again. If it keeps failing, try later.

## Workout upload

processing = Uploading your workout to Garmin Connect...
# Appended to `processing` when a message arrives mid-flight.
busy-suffix =
    {""}

    ⚠️ I can only process one workout at a time. I'm ignoring new messages until this one finishes — resend them after.
session-refreshed = Session refreshed, retrying upload...
upload-success =
    Workout successfully imported! 🎉
    { $url }
# Appended to upload-success when prefs["show_processing_time"] is on.
# $ms is milliseconds, pre-formatted English-style ("12,345") in every language.
processing-time =
    {""}

    ⚡ Processed in { $ms } ms

## Workout failures (one per workout_service.FailureCode)

# $scope is hourly | daily | monthly; $wait is in minutes, hours or days to match.
fail-rate-limited = ⚠️ { $scope ->
    [hourly] Hourly limit reached ({ $cap } per hour). Try again in { $wait } { $wait ->
        [one] minute
       *[other] minutes
    }.
    [daily] Daily limit reached ({ $cap } per day). Try again in { $wait } { $wait ->
        [one] hour
       *[other] hours
    }.
   *[monthly] Monthly limit reached ({ $cap } per month). Try again in { $wait } { $wait ->
        [one] day
       *[other] days
    }.
}
fail-limiter-down = Can't process workouts right now — usage tracking is unavailable. Please try again in a few minutes.
fail-llm-busy = I'm handling a lot of workouts right now. Send that again in a moment.
fail-config-error = Something's broken on my side. Please try again later.
fail-provider-quota = ⛔ I've run out of AI credits, so I can't parse workouts right now. Your workout text is fine — this attempt wasn't counted against your quota. Please try again later.
fail-parse-timeout = Parsing timed out. Please try again.
fail-parse-failed = I couldn't turn that into a workout. Try describing the intervals with distances and paces, e.g. '2km warmup, 10x400m @ 3:45, 2km cooldown'.
fail-not-a-workout = Not a workout, ignored. Wrong? /settings
fail-token-unreadable = Your stored Garmin session is unreadable. Use /logout then /start to log in again.
fail-auth-expired = Session expired and refresh failed. Use /logout then /start to re-login.
fail-upload-failed = Failed to import workout into Garmin. Please try again.
