# Installation & Configuration Guide

Complete step-by-step guide to deploying JDG Ksiegowy on your own server.

---

## Table of Contents

1. [Requirements](#1-requirements)
2. [Server Setup](#2-server-setup)
3. [Install Ollama (local AI)](#3-install-ollama)
4. [Install OpenClaw](#4-install-openclaw)
5. [Install JDG Ksiegowy](#5-install-jdg-ksiegowy)
6. [Configure Business Data](#6-configure-business-data)
7. [Initialize Database](#7-initialize-database)
8. [Connect Messaging Channel](#8-connect-messaging-channel)
9. [Register Cron Jobs](#9-register-cron-jobs)
10. [Test Everything](#10-test-everything)
11. [KSeF: Test → Production](#11-ksef-test--production)
12. [Oracle Cloud Free Tier Setup](#12-oracle-cloud-free-tier)
13. [Backup & Maintenance](#13-backup--maintenance)
14. [Troubleshooting](#14-troubleshooting)

---

## 1. Requirements

| Component | Minimum | Recommended |
|-----------|---------|-------------|
| OS | Ubuntu 22.04+ / Debian 12+ | Ubuntu 24.04 ARM |
| RAM | 2 GB (Claude API only) | **8+ GB** (Ollama) |
| Disk | 10 GB | 30 GB |
| CPU | 1 vCPU | 4 ARM cores |
| Python | 3.12+ | 3.12+ |
| Node.js | 20+ | 24 LTS |
| Docker | 24+ | Latest |

**If RAM < 4 GB:** Skip Ollama, use Claude API as primary model (~$0.50/month for 3 invoices).

---

## 2. Server Setup

### Option A: Existing VPS

```bash
ssh root@your-server-ip
apt update && apt upgrade -y
apt install -y python3 python3-pip python3-venv nodejs npm docker.io docker-compose-v2 git
systemctl enable docker && systemctl start docker
```

### Option B: Oracle Cloud Always Free (recommended)

See [Section 12](#12-oracle-cloud-free-tier) for the Oracle Cloud specific guide.

### Option C: Local machine (development)

Works on Linux, macOS, and WSL2 on Windows. Same commands apply.

---

## 3. Install Ollama

> Skip this section if you're using Claude API only (< 4 GB RAM).

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

Pull a model matching your host RAM. Qwen3.5 is the default — native multimodal, strong Polish, strong tool-use / structured JSON. Pick the largest your RAM allows:

```bash
# Recommended for desktop / 32 GB+ RAM workstations (best quality on this project)
# MoE 35B total / 3B active per token — quality of ~30B dense at speed of a 3B model
ollama pull qwen3.5:35b            # ~24 GB

# Mid-tier — 16-32 GB RAM hosts
ollama pull qwen3.5:27b            # ~17 GB, dense

# Baseline — small VPS / Oracle Cloud Free Tier (24 GB RAM shared with everything else)
ollama pull qwen3.5:9b             # ~6.6 GB

# Low-RAM fallback (< 8 GB)
# ollama pull qwen3.5:4b           # ~3.4 GB — noticeably weaker at tool calling

# Polish-native alternative (if Qwen3.5 output quality is not enough for free-form Polish)
# ollama pull bielik:11b           # ~8 GB
```

Then set the chosen tag in `.env`:

```env
OPENCLAW_MODEL=qwen3.5:35b         # whatever you pulled above
```

Verify:

```bash
ollama run qwen3.5:35b "Ile wynosi VAT 23% od kwoty 10000 PLN netto?"
# Expected: ~2300 PLN
```

> **Note on tag choice for this project:** on a ryczalt JDG, the agent rarely needs long-form generation — most of its work is tool calls (invoice/ksef/jpk skills) with a short natural-language wrapper. That means **tool-calling reliability matters more than raw eloquence**. Qwen3.5 dense variants and the `35b-a3b` MoE are all strong tool-callers. Going bigger than `35b` buys marginal improvement for this workload — skip `122b` unless you have 90+ GB RAM free.

---

## 4. Install OpenClaw

```bash
npm install -g openclaw@latest
```

Verify:

```bash
openclaw --version
```

---

## 5. Install JDG Ksiegowy

```bash
cd /root  # or your preferred directory
git clone https://github.com/YOUR_USER/jdg-ksiegowy.git
cd jdg-ksiegowy
curl -LsSf https://astral.sh/uv/install.sh | sh   # if uv is missing
uv sync --frozen --no-dev
uv tool install --editable .    # `jdg` in PATH (CLI for skills + MCP server for agents)
```

Verify:

```bash
jdg --version
jdg tax calc --net 10500 --json   # VAT, ryczalt, ZUS and deadlines as JSON
```

Register the tools with OpenClaw (MCP over stdio, same commands as the CLI):

```bash
openclaw mcp add jdg --command jdg --arg mcp --arg serve
openclaw mcp probe jdg            # expected: jdg: 34 tools
```

Claude Code / Codex use the same plugin (skills + MCP server):

```bash
claude plugin marketplace add ./ && claude plugin install jdg-ksiegowy@jdg-ksiegowy
codex plugin marketplace add ./ && codex plugin add jdg-ksiegowy@jdg-ksiegowy
```

---

## 6. Configure Business Data

```bash
cp .env.example .env
nano .env
```

### Required fields

```env
# === Your business data ===
SELLER_NAME=Acme Jan Kowalski          # Full company name
SELLER_NIP=1234567890                       # Tax identification number
SELLER_ADDRESS=ul. Przykladowa 1, 00-001 Warszawa
SELLER_BANK_ACCOUNT=00 0000 0000 0000 0000 0000 0000
SELLER_BANK_NAME=Bank Example
SELLER_EMAIL=kontakt@example.pl

# === Tax settings ===
SELLER_TAX_FORM=ryczalt                     # ryczalt | zasady_ogolne | liniowy
SELLER_RYCZALT_RATE=12                      # Flat tax rate (%)
SELLER_VAT_RATE=23                          # VAT rate (%)

# === Personal data (required for JPK_V7M) ===
SELLER_FIRST_NAME=Jan
SELLER_LAST_NAME=Kowalski
SELLER_BIRTH_DATE=1985-03-15               # YYYY-MM-DD format
SELLER_TAX_OFFICE_CODE=1471                # Your tax office code
```

### Finding your tax office code

Your tax office code (*kod urzedu skarbowego*) can be found at:
- Your last PIT declaration (field "Kod urzedu skarbowego")
- https://www.podatki.gov.pl/mikrorachunek-podatkowy/ (after entering NIP)
- Common codes: 1471 (Warszawa-Ursynow), 0271 (Bialystok), 1061 (Krakow-Krowodrza)

### KSeF configuration

```env
KSEF_ENV=test                               # Start with test!
KSEF_TOKEN=your-token-here                  # From ksef.mf.gov.pl portal
```

**How to get a KSeF token:**

1. Go to https://ksef-test.mf.gov.pl (test) or https://ksef.mf.gov.pl (production)
2. Log in with Trusted Profile (*Profil Zaufany*) or qualified signature
3. Navigate to *Tokeny autoryzacyjne* → *Generuj token*
4. Choose scope: *Wystawianie faktur* + *Odczyt faktur*
5. Copy the generated token to `KSEF_TOKEN` in `.env`

### Reviewing a JPK submission

Use a separate `JDG_HOME` for each taxpayer. Changing `SELLER_NIP` in an existing
directory leaves invoices and filing history in that directory. Check the last
four digits of the NIP and the tax office code in each submission preview.

`jdg jpk validate` checks the bundled XSD offline. The submission preview also
compares the individual taxpayer's NIP with the active configuration. For EWP
it checks the date range, row count and total revenue against the XML rows.
Review any differences from registered invoices for the dates in `zakres`.
Obtain a new confirmation after the preview changes.

Preserve the original XML and resolve the filing scope before proceeding.
When a historical XML conflicts
with the current taxpayer or the stored period, verify the data directory
and restore evidence from a trusted copy if necessary.

### Building JPK_EWP(4) on request

Use the dates and tax office from the request. This example only builds a file.

```bash
jdg jpk build-ewp --year 2026 --on-request --date-from 2026-10-01 --date-to 2026-10-31
```

In MCP, pass `on_request=true`, `date_from`, `date_to` and `year` to
`jpk_build_ewp`. The app selects income dates inclusively within one year.
The [EWP(4) guide, page 6](https://www.podatki.gov.pl/media/0qmfysqh/broszura_informacyjna_dot_jpk_ewp-4.pdf#page=6)
specifies purpose 0 for this case. Check the preview for `na żądanie`, the
requested dates, the office and `DocumentType=JPKAH`. Compare the rows and
revenue with the request before approving the exact XML. Keep `--correction`
for annual corrections.

Use the optional `--request-id` on both calls to `jdg jpk submit` to distinguish
different requests that cover the same dates. In MCP, set `request_id` on
`jpk_submit`. Use a stable reference from the request and verify it in the
preview. The app normalizes case and spacing. The identifier appears in local
history, the audit log and status output. It is not sent to MF. Avoid personal
data in the identifier.

```bash
jdg jpk submit "${JPK_PATH:?choose the EWP XML}" --request-id "${REQUEST_ID:?check the request}"
# After approval of this exact preview
jdg jpk submit "$JPK_PATH" --request-id "$REQUEST_ID" --confirm "${TOKEN:?use the approved token}"
```

An open or accepted request blocks another submission for its identifier in
the same year and MF environment. A different known identifier requires its
own approval. If the preview shows `ten_sam_plik_w_innych_sprawach`, verify the
separate requests before approving. Never change an ID to retry an unresolved
submission. When either identifier is missing, an open request blocks further
requests for the year and an accepted request blocks the same dates. Annual
filings have separate history.

### Choosing the V7M correction scope

Use `jdg jpk build --year 2026 --month 10 --correction --scope records`
for a records-only correction. Use `--scope declaration` for the declaration
alone or `--scope full` for both sections. The default is `full`. The MCP
`jpk_build` tool accepts the same values through `scope`. See the
[MF guide, page 4](https://www.podatki.gov.pl/media/wgbkrejs/broszura-jpk_vat-z-deklaracj%C4%85-od-1-lutego-2026-r.pdf#page=4).

Before approving a records-only submission, compare the corrected rows with the
accepted records, the control totals and the declaration in `deklaracja_bez_zmian`.
The app requires local proof of both accepted sections. Changes in K field
totals block this mode. Review the impact on the declaration before selecting
another scope. Omit `--reason` for records-only corrections. Check the original
XML if the V7M status returns a null scope.

### Checking signed JPK receipts offline

The MF gateway status, local receipt file and signature check are reported separately.
To enable the last check, obtain the public signing certificate through an independently
verified channel for the target MF environment. Use a single currently valid X.509
certificate in PEM format. Keep the two environments separate. Never import trust from
the receipt itself. The certificate configured in `MF_CERT_PATH` serves JPK encryption.

```dotenv
MF_UPO_CERT_TEST=/etc/jdg/test-receipt-signer.pem
MF_UPO_CERT_PROD=/etc/jdg/prod-receipt-signer.pem
```

Configure only the environments for which you have independently verified the signer.
For Docker, mount the corresponding public file read-only into `jdg-mcp` at the
configured path. Restart the process after changing configuration. Inspect
`jdg jpk status --reference "$REFERENCE"` or the `jpk_status` MCP response.

| `upo_verification` | Interpretation |
|---|---|
| `missing` | No local receipt. Check the MF status and reference. |
| `not_configured` | No trusted signing certificate configured for this environment. |
| `certificate_error` | The certificate file cannot be used or is outside its validity interval today. |
| `signature_unverified` | The XML signature could not be verified with the configured key and supported document layout. |
| `signed_reference_unavailable` | The signature checked out, but a unique reference could not be compared. |
| `signed_reference_mismatch` | The signed reference differs from the stored reference. Preserve the file and reconcile it with MF. |
| `signed_reference_match` | The configured key verified the signed document and its reference matches the registry. |

The check supports one enveloped XML signature directly under the root and a
whole-document reference. It looks for a single signed `NumerReferencyjny` or
`ReferenceNumber` element. It does not validate the full XAdES profile, certificate
chain, historical revocation status, timestamp or submitted JPK digest. Retain the
originals and historical signing certificates through rotations. No live MF receipt
has been used for this interoperability test.

### Reconciling JPK duplicates

1. For MF code 407 or 411, inspect `jdg jpk status --year 2026 --month 10` with
   the affected period. Omit the month for JPK_EWP. The application preserves
   the duplicate response and stops polling that reference.
2. Check `duplicate_of` in the CLI or MCP output. It gives the local ID of a
   single accepted filing with code 200 and identical verified XML in the same
   environment, form, period and submission purpose. Verify both references
   against MF and check the receipt separately before approving a correction.
3. If the ID is missing, check the original XML copies and the accepted filing
   in this environment. Restore missing evidence from a verified backup.
   Escalate unresolved or shared references to the operator. Preserve the
   history and avoid retrying the submission or using `--confirmed-absent`.
4. Review the new correction and the pairs in `duplikaty`. Obtain fresh approval
   whenever the summary or the period's submission history changes. Discard
   outstanding JPK confirmation tokens issued before this upgrade.

### AI model (optional — for Claude API fallback)

```env
ANTHROPIC_API_KEY=sk-ant-...                # Optional, pay-as-you-go only
```

> **Warning:** Do NOT use Claude Pro/Max subscription keys with OpenClaw. Anthropic blocked subscription access for third-party agents on April 4, 2026. Use API keys only.

### Google Calendar (optional — tax deadline reminders)

Syncs tax deadlines (ryczałt, ZUS, VAT+JPK) and invoice reminders **with amounts** into a
dedicated "JDG Podatki" calendar. One-time OAuth setup:

1. [Google Cloud Console](https://console.cloud.google.com/) → create a project → enable
   **Google Calendar API** → **Credentials** → create **OAuth client ID** of type **Desktop app**
   → download the JSON.
2. In `.env`:
   ```env
   GCAL_ENABLED=true
   GCAL_CREDENTIALS_PATH=/absolute/path/credentials.json
   ```
3. Run the one-time consent (needs a browser):
   ```bash
   python3 -m jdg_ksiegowy.calendar.auth_setup
   ```
   This stores a refresh token in `data/gcal_token.json` — afterwards the sync runs headless.
4. Run `jdg calendar sync --dry-run`. If `calendar_missing` is true, the preview lists the
   events that the first sync would create in a new calendar. Inspect `conflicts`.
   Each entry lists the reminder key,
   the number of local reminders and the available Google event IDs. Duplicate reminders,
   duplicate events or missing event IDs block changes for that key. Resolve them manually
   and repeat the preview. Run `jdg calendar sync` to apply the unambiguous changes.
   The daily cron in `CRON.md` keeps it in sync.

An explicit `GCAL_CALENDAR_ID` takes precedence over the saved ID and the calendar name.
It leaves the saved ID unchanged. Without an explicit ID, JDG uses the saved binding, or
searches by name on first use. Multiple matching calendars, an unreadable binding or
loss of access to the saved calendar stop the sync with `CONFLICT`. Check the Google account
and permissions, then set the correct ID and run another preview.

Use the same `GCAL_STATE_PATH` for all writers on the host. The default is
`data/gcal_state.json` under the JDG home directory. The adjacent `.lock` file stays on
disk and the operating system releases the lock when the process exits. Leave the file
in place. Separate machines with independent state files still need one shared schedule.

---

## 7. Initialize Database

```bash
uv run python -c "from jdg_ksiegowy.registry.db import init_db; init_db()"
```

This creates `data/jdg_ksiegowy.db` (or migrates an existing one with Alembic) — invoices with
line items, expenses, contracts, tax payments, filings and the audit log. The same migration runs
automatically on first use, so this step is optional.

Verify:

```bash
uv run python -c "
from jdg_ksiegowy.registry.db import get_session, InvoiceRecord
with get_session() as s:
    print(f'Invoices: {s.query(InvoiceRecord).count()}')
"
# Expected: Invoices: 0
```

---

## 8. Connect Messaging Channel

Run the OpenClaw onboarding wizard:

```bash
openclaw onboard
```

The wizard will ask:

1. **AI Provider** → Choose `ollama`
2. **Model** → Type the tag you pulled in §3 (e.g. `qwen3.5:35b`)
3. **Channel** → Choose `whatsapp` or `telegram`

### If you skipped `openclaw onboard` (Docker-compose setup)

When running via `docker compose up`, onboarding isn't interactive — OpenClaw starts with its default agent model (`openai/gpt-5.4`) and ignores `OPENCLAW_PROVIDER` / `OPENCLAW_MODEL` env vars. You need to write the config explicitly once; a named Docker volume keeps it across recreates.

```bash
# 1. Tell OpenClaw which model to use as default
docker exec jdg-ksiegowy openclaw config set agents.defaults.model "ollama/qwen3.5:35b"

# 2. Register the Ollama provider pointing to the host (NOT localhost — localhost inside
#    the container is the container itself; use host.docker.internal on Docker Desktop
#    or the host's LAN IP on Linux without Docker Desktop)
docker exec jdg-ksiegowy sh -c 'cat > /tmp/ollama-provider.json << "EOF"
[
  {
    "path": "models.providers.ollama",
    "value": {
      "baseUrl": "http://host.docker.internal:11434",
      "models": [
        { "id": "qwen3.5:35b", "name": "Qwen3.5 35B (MoE A3B)", "api": "ollama", "input": ["text", "image"] },
        { "id": "pixtral:12b", "name": "Pixtral 12B", "api": "ollama", "input": ["text", "image"] }
      ]
    }
  }
]
EOF
openclaw config set --batch-file /tmp/ollama-provider.json'

# 3. Restart to apply
docker compose restart

# 4. Verify — this line should show ollama/qwen3.5:35b, not openai/gpt-5.4
docker logs jdg-ksiegowy 2>&1 | grep "agent model"
```

Config persists in the `openclaw-state` named volume (defined in [docker-compose.yml](../docker-compose.yml)), so you only need to do this once. `docker compose down && up -d` keeps the config; `docker volume rm openclaw-state` wipes it.

### WhatsApp setup

When prompted:
1. Open WhatsApp on your phone
2. Go to *Settings → Linked Devices → Link a Device*
3. Scan the QR code displayed in terminal

### Telegram setup

1. Message [@BotFather](https://t.me/BotFather) on Telegram
2. Send `/newbot`, follow instructions to create a bot
3. Copy the bot token
4. Paste into OpenClaw when prompted

### Verify connection

Send a message to your bot:

```
Hi
```

The agent should respond (using SOUL.md persona).

### Alternative: Web Dashboard (Control UI)

Besides WhatsApp/Telegram, you can talk to the agent through the built-in web UI served by the gateway on port `18789`. Useful for local development and when you don't want to link a messaging account.

**Get the tokenized URL:**

```bash
# If running via docker compose:
docker exec jdg-ksiegowy openclaw dashboard

# If running openclaw directly on host:
openclaw dashboard
```

Output looks like:

```
Dashboard URL: http://127.0.0.1:18789/#token=37b07683b26e7b...
```

Open that URL in your browser — the `#token=...` fragment auto-fills the Control UI auth form, so **Connect** works without manual paste.

**Reusing the same token after restart** — the default token is regenerated on each gateway start. To pin it (so you can bookmark the URL), set in `.env`:

```env
OPENCLAW_GATEWAY_TOKEN=your-long-random-secret
```

Then `docker compose restart`. The token you put here is the value after `#token=` in the URL.

**Accessing from another machine** — the gateway binds to localhost only. Tunnel over SSH:

```bash
ssh -N -L 18789:127.0.0.1:18789 user@your-server
# then open http://localhost:18789/#token=... on your laptop
```

---

## 9. Register Cron Jobs

```bash
# Tax reminders
openclaw cron add "0 9 17 * *" \
  "Oblicz i przypomnij o ryczalcie i ZUS za poprzedni miesiac. Uzyj skill tax-calculator."

openclaw cron add "0 8 20 * *" \
  "DZIS termin ryczaltu i ZUS! Podaj kwoty i mikrorachunek."

# JPK + VAT
openclaw cron add "0 9 22 * *" \
  "Wygeneruj JPK_V7M uzywajac skill jpk-generator. Przypomnij o VAT za 3 dni."

openclaw cron add "0 8 25 * *" \
  "DZIS termin VAT JPK_V7M! Podaj kwote i przypomnij o e-Deklaracje."

# Monthly invoices
openclaw cron add "0 9 28 * *" \
  "Wygeneruj faktury za miesiac uzywajac skill invoice-generator, wyslij do KSeF uzywajac skill ksef-submit."
```

Verify:

```bash
openclaw cron list
```

---

## 10. Test Everything

### Test 1: Tax calculation

Send via WhatsApp/Telegram:

```
Oblicz podatki od faktury 10500 netto
```

Expected: VAT 2415.00, brutto 12915.00, ryczalt 1260.00, ZUS 498.35 or 830.58

### Test 2: Invoice generation

```
Wystaw fakture dla Test Sp. z o.o., NIP 1234567890, 5000 netto za konsultacje
```

Expected: DOCX + XML generated in `data/faktury/`

### Test 3: KSeF submission (test environment)

```
Wyslij ostatnia fakture do KSeF
```

Expected: reference number from KSeF test environment

### Test 4: CLI without the agent

```bash
jdg tax calc --net 10500
jdg invoice issue --buyer-nip 5260250274 --buyer-name "Test Sp. z o.o." \
  --buyer-address "ul. Testowa 1, 00-001 Warszawa" --description "Test" --net 5000
jdg jpk build --year 2026 --month 4
```

---

## 11. KSeF: Test → Production

After successful tests:

1. Get a **production** KSeF token from https://ksef.mf.gov.pl
2. Update `.env`:

```env
KSEF_ENV=prod
KSEF_TOKEN=your-production-token
```

3. Restart OpenClaw:

```bash
openclaw restart
```

> **Important:** KSeF penalties start January 1, 2027. Until then, there's a grace period — no sanctions for errors. Use 2026 to test and refine your setup.

---

## 12. Oracle Cloud Free Tier

The recommended free hosting option. 4 ARM CPUs, 24 GB RAM, 200 GB disk — forever free.

### Step-by-step

1. **Create account** at https://www.oracle.com/cloud/free/
   - Credit card required for verification (never charged for Always Free resources)
   - Choose a home region close to you (e.g., Frankfurt for EU)

2. **Create a VM instance**
   - Shape: `VM.Standard.A1.Flex` (ARM)
   - OCPUs: 4, RAM: 24 GB
   - Image: Ubuntu 24.04
   - Add your SSH key

3. **Open firewall ports**
   - In OCI Console → Networking → Security Lists
   - Add ingress rule: TCP port 443 (HTTPS for webhooks)

4. **Connect and install**

```bash
ssh ubuntu@<your-oracle-cloud-ip>
sudo apt update && sudo apt install -y python3 python3-pip nodejs npm docker.io git
sudo usermod -aG docker ubuntu
# Log out and back in for Docker group

git clone https://github.com/YOUR_USER/jdg-ksiegowy.git
cd jdg-ksiegowy
./setup.sh
```

### Prevent idle reclamation

Oracle may reclaim instances with zero CPU usage for 7+ days. Since OpenClaw and cron jobs run periodically, this shouldn't happen. As extra safety:

```bash
# Add a minimal keepalive cron (system cron, not OpenClaw)
crontab -e
# Add: */30 * * * * uptime > /dev/null 2>&1
```

---

## 13. Backup & Maintenance

### Back up before updates and on a regular schedule

Set `BACKUP_KEY` as described in `.env.example`. Keep a separate copy of the key in
a password manager. Copy the encrypted archives off the host. A live SQLite
database may have committed transactions in its WAL file. Use the snapshot
command even when the main database file passes an integrity check.

```bash
cd /root/jdg-ksiegowy
jdg backup
```

The command checks a trial extraction, SQLite integrity, file hashes and document
references before publishing the archive and applying retention. Keep the output
directory outside the data tree. For scanned receipts or other files outside the
standard data directories, set `BACKUP_DOCUMENTS_DIR` to a dedicated directory.
Only files referenced by the database are included from that directory.
Resolve missing files and checksum errors before retrying. Back up configuration,
OAuth credentials and tokens separately.

### Test a restore

Use the same application version and key. Choose a new, private destination.
The final `data` directory must not exist yet.

```bash
uv run python -m jdg_ksiegowy.backup /path/to/backup.tar.gz.fernet /srv/jdg-restore/data
```

The restore command checks the manifest and rewrites document paths in the restored
database. External documents are placed under `data/attachments`. Verify counts,
the latest transactions, submitted XML files and receipts offline. For recovery,
stop writers, reconcile operations since the snapshot and set `JDG_HOME` to the
parent of the restored directory. Check that `DB_URL` does not override the new
database location. Restore settings separately before starting services.

Archives without a version 1 manifest require manual recovery. Decrypt and extract
them in an isolated directory, check SQLite integrity and document hashes, and
remap stored paths before using the recovered database. Keep the old archive intact.

### Upgrading from schema 0006

Stop writers, create a verified backup and restore it to a new directory as described
above. Perform the following checks on the restored copy using the updated software.
Keep credentials for live services disabled. Set `JDG_HOME` to the restore root and
remove any `DB_URL` override from the shell and the restored configuration.

```bash
export JDG_HOME=/srv/jdg-restore
unset DB_URL
DB="$JDG_HOME/data/jdg_ksiegowy.db"
uv run python -m jdg_ksiegowy.registry.review "$DB"
```

The report opens the supplied SQLite file read-only. It lists duplicate payments in
grosze and imported expenses whose original KSeF environment is unknown. The first
database operation using the new registry runs pending migrations through 0008.
Duplicate payments for one type, year and month stop 0007 before schema changes.
Version 0008 adds a nullable local request ID and a unique index for active and
accepted EWP requests. It leaves historical IDs unset. If upgrading from 0007,
test the migration on a restored copy and verify that the report shows 0008
before switching. A downgrade would lose assigned IDs and is blocked once
they have been recorded.

Check each group against the bank records. Use the command below **only when one
existing row represents the complete confirmed payment and the remaining rows are
duplicates**. Verify the amount, payment status, payment date and period. If the
entries represent separate transfers, or none is correct, leave the group unresolved
and reconcile the actual payments separately. The application cannot represent
multiple payment dates for one monthly total.

Set `KEEP_ID` to the confirmed row's `id` and `GROUP_TOKEN` to its `group_token` from
the current report for this exact database. The command keeps that row unchanged,
archives the original group in the `tax.reconcile_duplicates` audit entry and
removes the other rows in that group from active payments in one transaction.
Preserve the verified backup. Repeat the review after any change or restore.

```bash
uv run python -m jdg_ksiegowy.registry.review "$DB" --keep-payment \
  "${KEEP_ID:?choose the confirmed row}" "${GROUP_TOKEN:?use the current group token}"
uv run python -m jdg_ksiegowy.registry.review "$DB"
```

Once payments are reconciled, initialize the updated schema on the copy.

```bash
uv run jdg tax payments
```

For each historical purchase, verify the original KSeF environment against the
source records. Supply the exact database ID and KSeF number from the report.
The example assumes you confirmed a test purchase. Assignment is logged and
only works while the environment is unknown.

```bash
uv run python -m jdg_ksiegowy.registry.review "$DB" --assign "EXPENSE_ID" "KSEF_NUMBER" test
uv run python -m jdg_ksiegowy.registry.review "$DB" --check
```

The final read-only `--check` returns exit code 0 for schema 0007 or 0008 with no duplicate
payment groups or unknown purchase origins, 1 for an outstanding migration or
unresolved records and 2 for an error. This check covers those two classes of
record conflicts only. It cannot confirm bank receipts or document contents.

Use `test`, `demo` or `prod` for the confirmed origin. An unresolved purchase blocks
calculations that load it. Compare counts, monthly totals and original documents
before deploying. Keep test and production in separate home directories and databases.
Manual entries, OCR purchases and sales still share a database when you switch settings.
The bank import history starts at 0007. Review earlier exports before reimporting.

### Update

```bash
cd /root/jdg-ksiegowy
git pull
uv sync --frozen --no-dev
uv tool install --editable . --force   # refresh `jdg` in PATH
openclaw restart
```

### Logs

```bash
openclaw logs          # OpenClaw gateway logs
openclaw cron list     # Scheduled jobs status
```

---

## 14. Troubleshooting

### "SELLER_NAME required" on startup

You haven't filled in `.env`. Run `nano .env` and set all required `SELLER_*` fields.

### "ksef2 not installed" / `jdg: command not found`

```bash
uv sync --frozen --no-dev && uv tool install --editable . --force
```

### "Ollama connection refused"

```bash
# Check if Ollama is running
systemctl status ollama

# Start it
systemctl start ollama

# Or run manually
ollama serve &
```

### "KSeF token expired"

KSeF tokens have an expiration date. Generate a new one at:
- Test: https://ksef-test.mf.gov.pl
- Production: https://ksef.mf.gov.pl

### OpenClaw doesn't see skills

Skills must be in the `skills/` directory of the OpenClaw workspace. Check:

```bash
openclaw skills list
```

If empty, ensure the workspace path is correct:

```bash
ls ~/.openclaw/workspace/skills/
```

### "ValueError: SELLER_FIRST_NAME required for JPK"

JPK_V7M generation requires personal data. Add to `.env`:

```env
SELLER_FIRST_NAME=Jan
SELLER_LAST_NAME=Kowalski
SELLER_BIRTH_DATE=1990-01-01
SELLER_TAX_OFFICE_CODE=1471
```

### WhatsApp QR code expired

```bash
openclaw channels login whatsapp
```

Scan the new QR code.

### Control UI: "unauthorized: gateway token missing"

You opened `http://127.0.0.1:18789/` without the `#token=...` fragment, so the UI has nothing to authenticate with. Fix:

```bash
docker exec jdg-ksiegowy openclaw dashboard
```

Open the full URL that command prints (it includes `#token=...`). If the token keeps changing on restart, pin it via `OPENCLAW_GATEWAY_TOKEN` in `.env` — see [Section 8 → Alternative: Web Dashboard](#alternative-web-dashboard-control-ui).

---

## Next Steps

After installation:

1. **Add your first contract** — tell the agent: *"Dodaj kontrakt: Firma XYZ, NIP 1234567890, 10500 netto miesiecznie za konsultacje AI"*
2. **Test invoice generation** — *"Wystaw fakture testowa"*
3. **Switch KSeF to production** when ready (see [Section 11](#11-ksef-test--production))
4. **Set up backup** — see [Section 13](#13-backup--maintenance)
