# LazyChat Outbound

A Sellbird-style outreach robot for finding new LazyChat merchants. It runs for free on GitHub Actions,
keeps every lead in a Google Sheet you can read and edit, writes with the Gemini free tier, and sends
from Mostofa's Gmail.

It follows Sellbird's design (discover → signals → email → write → check → send → handle replies),
but the code was written from scratch. No Sellbird (AGPL) code is included.

```
Daily research ────┐
OpenStreetMap ─────┴─► enrich (daily) ─► send (hourly, in office hours) ─► replies (every 3 h) ─► digest (8 pm Dhaka)
                        website check:      3 templates × 3 steps          opt-out → do-not-contact
                        email, Meta pixel,  rule-based pre-send check      bounce  → do-not-contact
                        Shopify/Woo, size   ramp 10 → 20 → 30 a day         reply   → sequence stops +
                        → template + AI                                              AI draft in Gmail Drafts
                          opening line
```

## How a lead flows

| Status | Meaning | What you can do |
|---|---|---|
| `new` | imported or discovered | nothing |
| `ready` | email found, template picked, opening line written | edit `personal_line` or `template` in the sheet if you like |
| `in_sequence` | step 1 (or 2) sent; next step at `next_send_at` | change status to `done` to stop |
| `replied` | they wrote back; the sequence stops; a draft answer is in Gmail Drafts | answer them yourself |
| `opted_out` / `bounced` | added to the DNC tab and never emailed again | nothing |
| `blocked` | the pre-send check stopped it (reason in `notes`) | fix it, then set the status back to `ready` |
| `no_email` / `skipped` / `error` | no public email, no matching signal, or website down | add an email by hand and set the status to `new` |

**Which template:**
- Service category (real estate, travel, education…) → `services`
- Any online store with 200+ products → `dashboard_crm`
- Any online store with fewer products, or a Meta Pixel / WhatsApp / Messenger link → `message_automation`
- If none of these is found, the words on the website decide (travel, property, course… or shop, fashion, beauty…)

"Online store" means more than Shopify and WooCommerce. Magento, BigCommerce, Wix Stores, Squarespace,
OpenCart, PrestaShop and Ecwid are detected too, and so are **custom-built shops**: a site counts as a
shop when it shows at least two shop signs ("add to cart", "buy now", "কার্টে যোগ করুন", a cart or
checkout link, product cards, or Product data in its code). Product counts come from the Shopify and
WooCommerce APIs, or from the site's sitemap for every other platform and for custom sites.

**Sequence:** step 1 has no price. Step 2 goes 3 days later and includes the price
(BDT 12,500 in BD, $99 elsewhere). Step 3 goes 7 days after that and is a short last note.
Follow-ups go in the same Gmail thread.

## Where the leads come from

1. **Daily research (main source).** Every morning at 5:37 (Dhaka) the "Find leads (Gemini)" workflow
   (`python -m outbound find`) looks for **15 new businesses** (5 Bangladesh, 5 USA, 3 Malaysia, 2 Qatar;
   about 10 product sellers and 5 service businesses) with the Gemini free tier + Google Search. Gemini only
   suggests businesses: the script itself opens each website and keeps a lead only when it finds a public
   email on that site (stored with the page in `email_seen_on`), skipping anything already in
   `leads/leads.csv`, `leads/exclude.txt`, or with a LazyChat widget. It commits the rows plus
   `leads/daily/<date>.md` and starts "Import + enrich". No Claude usage. (The older Claude scheduled task
   instructions are kept in `leads/RESEARCH_TASK.md`.) Run it by hand from the Actions tab; the optional
   `count` input fills only that many slots.
   **Needs the `TAVILY_API_KEY` secret** (free at tavily.com, 1,000 searches a month, no card): Gemini's free
   tier can't use Google Search, so Tavily supplies real search results and Gemini only picks from them.
   Without the key the scheduled run does nothing (a manual run still works, with weaker picks).
2. **OpenStreetMap (extra).** The weekly Discover workflow adds service businesses with a website.

At 6:17 the "Import + enrich" workflow copies new rows from `leads/leads.csv` into the Leads tab of the
sheet, re-checks each website (signals, product count, template), and marks them `ready`.

**`leads/exclude.txt`:** put every existing LazyChat merchant's domain or email here, one per line.
Neither the research task nor the sender will ever contact them.

`leads/leads.csv` columns: `added, country, city, niche, business, website, email, email_seen_on,
contact_person, instagram, facebook, whatsapp, platform, ad_proof, template, personal_line, why_fit`.
In the sheet, `contact_person`, socials and `why_fit` sit next to each lead so you can see why it was picked.

## One-time setup (about 30 minutes)

### 1. GitHub repo
Create a **private** repo (for example `lazychat-outbound`) and upload these files to it.

### 2. Google Sheet + service account (no billing needed)
1. Create an empty Google Sheet named "LazyChat Outbound". Copy its ID: the long part of the URL between `/d/` and `/edit`.
2. Go to console.cloud.google.com and create a project (for example "lazychat-outbound").
3. Open **APIs & Services → Library**, search for **Google Sheets API**, and click **Enable**.
4. Open **IAM & Admin → Service Accounts → Create service account**. The name can be "outbound". Skip the optional steps.
5. Open the new service account, go to **Keys → Add key → JSON**, and a `.json` file will download.
6. Share the Outbound sheet with the service account's email (`outbound@….iam.gserviceaccount.com`) as **Editor**.

### 3. Gemini API key (free)
Go to aistudio.google.com and click **Get API key → Create API key**. Make sure the model name in
`config.yaml → llm.gemini_model` is one that the free tier offers. If Gemini is down or out of quota,
the robot uses GitHub Models automatically. That needs no setup.

### 4. Gmail app password
1. In myaccount.google.com → Security, turn on **2-Step Verification** for mostofa.lazychat@gmail.com.
2. Go to myaccount.google.com/apppasswords and create one called "LazyChat Outbound". Copy the 16 letters.
3. In Gmail → Settings → **Forwarding and POP/IMAP**, make sure IMAP is enabled.

### 5. GitHub secrets and variables
In the repo, open **Settings → Secrets and variables → Actions**.

**Secrets:**
| Name | Value |
|---|---|
| `GOOGLE_SERVICE_ACCOUNT_JSON` | the whole contents of the downloaded `.json` file |
| `GEMINI_API_KEY` | the key from step 3 |
| `GMAIL_APP_PASSWORD` | the 16-letter app password |

**Variables:**
| Name | Value |
|---|---|
| `SHEET_ID` | the Outbound sheet ID |
| `GMAIL_ADDRESS` | `mostofa.lazychat@gmail.com` |
| `DRY_RUN` | `true` to start |
| `SENDING_ENABLED` | `false` to start |

### 6. Edit `config.yaml`
- `sender.postal_address`: LazyChat's real postal address. Sending stays blocked until you change it.
- `sending.start_date`: the day sending begins (week 1 of the ramp).
- `active_markets`: the countries that get emails.
- `discover.cities`: add or remove cities.

### 7. First run (nothing is sent yet)
In the **Actions** tab, run these by hand with **Run workflow**:
1. **Import + enrich**: then check the Leads tab. Read the `personal_line` and `template` columns.
2. **Discover (OpenStreetMap)**: optional; adds service businesses. Run "Import + enrich" again afterwards.
3. **Send**: with `DRY_RUN=true` the full emails are printed in the run log but not sent. Read a few.

### 8. Go live
Set `DRY_RUN` = `false` and `SENDING_ENABLED` = `true`. From now on everything runs on its own schedule.

## Kill switch
Set the `SENDING_ENABLED` variable to `false`. The next run sends nothing; replies and the digest keep working.
To stop one lead, set its status to `done` in the sheet. To never email a company, add its email or domain to the DNC tab.

## Schedule (all free; about 750 Actions minutes a month of the 2,000 free)
| Workflow | When (Dhaka time) |
|---|---|
| Daily research (Claude scheduled task) | every day 5:37 am |
| Import + enrich | right after the research task pushes new leads (backup run 6:17 am) |
| Discover | Mondays 7:23 am |
| Send | hourly, only when it is 9:30–12:00 on a workday for the recipient (BD/QA Sun–Thu, MY/US Mon–Fri) |
| Replies | every 3 hours |
| Daily digest | 8:13 pm |

## Safety rules built in
- Daily cap: 10 a day in week 1, 20 in week 2, then 30. Gmail's own limit is far higher, but a new cold-sending account gets flagged if it goes fast.
- Every email passes a rule-based check before sending: no unfilled placeholders, no links, at most 190 words, no banned phrases, the domain has a mail server, not on the DNC list, and the postal address is set.
- Only addresses published on the company's own website (or the lead sheet) are used. Addresses are never guessed.
- Replies are never answered automatically. The AI only writes a draft in Gmail Drafts.
- An opt-out adds the address (and the company domain) to the DNC list immediately.

## Change the emails
The emails are in `templates/<template>/step1.md`, `step2.md` and `step3.md`. Placeholders you can use:
`{greeting}`, `{company}`, `{company_s}` (Skyline Tours' / Rongdhonu's), `{personal_line}`, `{price_line}`.
The AI opening-line instructions are in `prompts/personal_line.md`.

## Run locally (optional)
```
pip install -r requirements.txt
python -m pytest -q
python -m outbound status            # without SHEET_ID it uses CSV files in ./data
python -m outbound preview <lead id>
```
