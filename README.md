# Outreach (Python)

An admin panel for you and your team. It finds contacts through the ContactOut API and sends email campaigns automatically through Gmail or Brevo.

It's built with Flask, SQLAlchemy and SQLite, and the pages are plain HTML.

## Start

```cmd
cd "D:\winner\email marketing\outreach_py"
venv\Scripts\activate
python app.py
```

Open **http://localhost:5000**. The first time, you create the admin account (the setup page asks for `ADMIN_PASSWORD` from `.env`). After that, everyone logs in with their own email and password. Admins add members on the Dashboard and send them an invite link.

Keep the window open. Fetching and sending run in the background only while the app is running. Press Ctrl+C to stop.

## Project layout

Each feature lives in its own folder (package). A package has its own tables (`models.py`), logic (`service.py`), background work (`worker.py`) and pages (`routes.py`).

```
app.py                 starts the site and both background workers
import_csv.py          import a CSV from the command line

core/                  shared by everything
  config.py            loads .env
  db.py                database connection, creates and upgrades tables
  web.py               small form helpers

contacts/              the people database
  models.py            Contact, Suppression (opt-out list)
  service.py           save, search, opt out, CSV parsing
  routes.py            /contacts pages

fetcher/               ContactOut
  contactout.py        ContactOut API client
  models.py            FetchJob, SearchRun
  worker.py            background fetch worker (one page per step)
  routes.py            Dashboard (/) and fetch controls

sender/                email
  models.py            Sender (From accounts), Campaign, EmailMessage
  service.py           compliance checks, email text, recipients, daily limits
  worker.py            background send worker (rate and daily limits)
  routes.py            /campaigns, /senders, public /unsubscribe

team/                  members
  models.py            User, Activity (who did what)
  auth.py              login sessions, admin-only pages, brute-force lockout
  service.py           activity log, per-member statistics
  chart.py             emails-per-day bar chart (plain SVG)
  routes.py            /login, /setup, /invite/<token>, Dashboard (/), /members/<id>
  providers/           how emails are actually sent
    gmail.py           Gmail / Google Workspace (SMTP + App Password)
    brevo.py           Brevo API
    log.py             test mode (prints instead of sending)

templates/<package>/   HTML pages for each package
static/                stylesheet
```

**How the packages depend on each other:** `contacts` uses no other package. `fetcher` and `sender` both use `contacts`, but they don't depend on each other's logic. The Dashboard reads some counts from `sender`.

**Adding things:**
- **A new email provider** (for example Amazon SES or Outlook): add a file in `sender/providers/` with a `send(email, sender)` function, and list it in `METHODS` in `sender/providers/__init__.py`.
- **A new contact source** (another API): add a new package next to `fetcher/` that calls `contacts.service.save_contacts()`.
- **A new feature** (for example reply tracking): add a new package with its own `models.py` and `routes.py`. Then register its blueprint in `app.py` and import its models in `core/db.py`'s `init_db()`.

## Pages

| Page | What it does |
|---|---|
| Dashboard (admins) | Team totals, emails sent per day, every member with their numbers, recent activity, **Add a member**. Click a member for their own chart, campaigns and full history. |
| Scraper | ContactOut credits, the **Start a fetch** form, fetch jobs with Pause/Resume/Stop. |
| Contacts (everyone) | Search, add by hand, import CSV (for example a ContactOut export), opt out and delete. Click an email to see the full profile. Filter by who added a contact and by private/shared. |
| Campaigns | Every address the team can still send to, and your campaigns. Open one, tick recipients, **Start sending**. |
| Senders | Your From accounts: Gmail (App Password) or Brevo, with Reply-To and a daily limit. **Test login** checks the password. |
| /unsubscribe/&lt;token&gt; | Public opt-out page linked from every email. |

## Private and shared contacts

- When a member imports a CSV or adds an address, they choose **Only me** or **Share with team**. The owner can switch it later on the contact's page.
- **Only me:** only that member sees the contact and can email it. Admins see it on the Contacts page and in the member's numbers, but it never appears in anyone else's recipient picker, admins included, so nobody uses up a member's leads by accident.
- **Shared:** everyone sees it and can email it.
- **Each address belongs to whoever added it first.** If anyone else imports or types it again, private or shared, it is skipped ("already added by another member"). Importing your own address again only refreshes its details.
- Only the owner or an admin can edit, delete or change a contact's visibility. Anyone who can see a contact can opt it out.
- Admins see per member on the Dashboard: contacts added (and how many are private), emails sent, campaigns and templates. Each member's page lists their campaigns with the subject and the template each one was started from.

## Sending

- **One email per address, team-wide:** once anyone queues or sends to an address, it disappears for everyone. Test-mode ("logged") emails don't count.

- **Test mode:** `MAIL_DRIVER=log` prints emails in the terminal. Set `MAIL_DRIVER=live` to really send.
- **Senders** are set up by each member on the Senders page: From name and email, App Password, Reply-To, postal address and daily limit. With `EMAIL_FOOTER=full`, each sender's postal address goes at the end of its emails (CAN-SPAM) and sending is blocked until it is filled in. Unsubscribe links need a public `APP_URL` (not needed with `UNSUBSCRIBE_BY=reply`).
- **Speed:** each sender address waits a random `SEND_GAP_MIN_SECONDS`–`SEND_GAP_MAX_SECONDS` after every email (with an occasional 5–15 minute break), and recipients go out in random order, so sending looks like a person rather than a bot. `SEND_RATE_PER_MINUTE` caps all senders together. Each sender's daily limit counts the last 24 hours. New addresses warm up (`WARMUP_START`, `WARMUP_STEP`), and each day's emails are spread over `SEND_SPREAD_HOURS` hours.
- **Deliverability** (Senders > Details & test email): SPF/DKIM/DMARC check of the sender's domain, test emails that report Inbox/Spam and the SPF/DKIM/DMARC result when sent to a team Gmail inbox, health numbers for the last 7 days and a delivery log with every SMTP error in full. Gmail errors are handled by type: a non-existent address is opted out, Gmail's daily limit pauses the address for 24 hours, a spam rejection pauses it until someone clicks Resume, and more than 5% bounces pauses it too. The app reads each sender's inbox read-only (`MAILBOX_CHECKS`) to pick up Gmail's bounce reports and "unsubscribe" replies. Nothing can guarantee the Inbox: Gmail decides that.
- **Opt-outs** (unsubscribed, bounced, no mail server) are kept automatically and never emailed again; admins can also opt a contact out on the Contacts page. Duplicates are checked by email address, so a deleted and re-imported contact is still never emailed twice.

## Opens and replies

- **Replies** are tracked for every campaign. The inbox reader checks each Gmail sender's inbox (read-only) and marks an email **replied** when an answer arrives, matched by the email's ID (`In-Reply-To` / `References`), or else by the sender's address. Out-of-office and other automatic answers don't count.
- **Opens** are tracked only for campaigns with **Track opens** ticked (off by default). Each email gets an invisible image at `APP_URL/o/<code>.gif`; plain-text campaigns are then also sent with a plain-looking HTML version. Needs a public `APP_URL` (https://go.jrati.tech).
- Opens are a rough guide: Apple Mail loads every image by itself, Outlook often blocks images. An image loaded within a minute of sending, or by a security scanner, counts as **automatic**, not as a real open. Tracking images can hurt deliverability for cold email, so leave it off for new sending addresses.
- Shown on the campaign page (per recipient and in total), in each member's history, and on the admin Dashboard.

## Notes

- **Network access:** with `HOST=127.0.0.1`, only this computer can open the site. Before opening it to others, set a strong `ADMIN_PASSWORD`, ideally behind HTTPS.
- **Database:** to move to PostgreSQL, set `DATABASE_URL` to a `postgresql+psycopg://...` URL and install `psycopg`.
