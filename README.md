# Grocery Run Optimizer

Personal tool that works out the cheapest way to buy your shopping list across nearby stores
(starting with Kenmore / Bothell / Lynnwood, WA). It counts item prices, coupons, gas for the drive,
optional delivery fees and optionally your time, then gives you the store route with a Google Maps link.

Everything runs locally; data is stored in `data/grocery.db`.

## Setup (Windows)

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env      # then fill in the keys you have (all optional)
.\run.ps1
```

The app opens at http://localhost:8501.

### Optional API keys (`.env`)

| Key | What it unlocks | Where |
|---|---|---|
| `KROGER_CLIENT_ID` / `KROGER_CLIENT_SECRET` | Finding QFC / Fred Meyer stores and pulling their live prices (incl. sale prices) | https://developer.kroger.com — create an app with the `product.compact` scope |
| `EIA_API_KEY` | One-click weekly Seattle gas price | https://www.eia.gov/opendata/register.php |

No key needed for: car MPG (EPA fueleconomy.gov), VIN decoding (NHTSA), address lookup
(US Census Bureau, Zippopotam, OpenStreetMap), store search (OpenStreetMap), and driving distances/routes (OSRM).

## Using it

1. **Car & gas** – pick your car by year/make/model or VIN; set gas price, max stores per trip,
   and (optionally) what your time is worth.
2. **Stores** – save your home address, then add stores: QFC/Fred Meyer via Kroger, others from the
   OpenStreetMap search, or by address. Turn on delivery for stores you'd consider having delivered and
   enter the fees. Under *Your discounts*, enter any percent off you get at a chain (employee, student…),
   with a separate percent for the store's own brand; mark brand or excluded items on the Prices tab.
3. **Shopping list** – include the size in the name (`milk 1 gal`), quantities are counts of that.
4. **Prices** – QFC / Fred Meyer prices are filled in by themselves, when you open the app, change your list or add a store,
   and once a day. Type the rest into the grid; they're saved as you go and remembered, so you only update what changed.
5. **Coupons** – per store: item coupons or whole-order deals ("$10 off $75"), in $ or %. You can import a
   CSV or JSON list of clipped coupons; it matches them to your list and you tick the ones to use.
   If a clipper bot saves `coupons/safeway.json` or `coupons/qfc.json` in the private data repo, its list shows up
   there too, and each plan reads the latest list and uses the plain item coupons that match, plus special
   prices ("$2.99 each") when they beat the regular price or there isn't one. Coupons with extra terms or for the whole order still need ticking. You can turn any of them off on the Plan tab.
6. **Plan** – click *Find the cheapest plan*.

## Using it on your phone

The app runs on your PC, and your phone opens it in its browser over your home Wi-Fi.

1. Start the app on the PC (`.\run.ps1`) and leave it running.
2. Open the sidebar (`»` at the top left) and scan the **Open on your phone** QR code, or type the
   address shown there (like `http://192.168.1.33:8501`) into your phone's browser.
3. If the phone can't connect, Windows Firewall is blocking it. Allow the app on private networks once,
   from an **administrator** PowerShell:

   ```powershell
   New-NetFirewallRule -DisplayName "GroceryBot (Streamlit)" -Direction Inbound -Protocol TCP -LocalPort 8501 -Action Allow -Profile Private
   ```

   Your Wi-Fi must be set to *Private* in Windows network settings. Anyone on your Wi-Fi can open the
   app too, so don't do this on public Wi-Fi.

Tip: in your phone's browser, use *Add to Home Screen* to get an app icon.

## Web app (use it on your phone without your PC)

The app can run for free on **Streamlit Community Cloud**, straight from this GitHub repo. Your data is
saved to a separate **private** GitHub repo, because the host wipes its own files whenever the app restarts.

**1. Make a token for the data repo** (GitHub → Settings → Developer settings → Personal access tokens →
*Fine-grained tokens* → *Generate new token*):
- Repository access: **Only select repositories** → `GroceryBot-data`
- Permissions → Repository → **Contents: Read and write** (nothing else)
- Copy the token (`github_pat_...`). Don't reuse an older token with wider access.

**2. Deploy:** go to **share.streamlit.io**, sign in with GitHub, *Create app* → deploy from GitHub:
repository `DriedBaguette/GroceryBot`, branch `main`, main file `app.py`. Before deploying, open
**Advanced settings** and paste into **Secrets**:

```toml
GROCERY_DATA_REPO = "DriedBaguette/GroceryBot-data"
GROCERY_DATA_TOKEN = "github_pat_..."
APP_PASSWORD = "pick-a-password"

# Optional, same as .env on your PC:
KROGER_CLIENT_ID = ""
KROGER_CLIENT_SECRET = ""
EIA_API_KEY = ""
```

**3. Make it private:** in the app, *Share* (top right) → **Only specific people can view this app** →
invite your own email. The free plan allows one private app. `APP_PASSWORD` is a second lock on top.

**4. On your phone:** open the `...streamlit.app` address and use *Add to Home Screen*.

Notes:
- After a while unused, the app sleeps; the first visit takes ~30 seconds to wake it.
- Changes are uploaded a few seconds after you make them (one commit per burst of edits).
- To share data with the PC copy, put the same `GROCERY_DATA_REPO` / `GROCERY_DATA_TOKEN` in your PC's
  `.env`. Each copy checks for newer data when you open it; if you edit on both at the same moment,
  the last save wins.
- If the app can't load your data (bad token, GitHub down) it stops and says so instead of saving over it.

## How the optimizer works

`grocery/optimizer.py` tries every combination of up to *max stores*, and for each store whether you
drive there or get delivery. Each item goes to the cheapest store in the combination; the driving loop
for each combination is solved exactly (Held-Karp). With ~a dozen stores this is instant and exact,
except that whole-order coupons are applied after items are assigned.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

## Roadmap

- Read prices and clipped coupons from logged-in store accounts (Safeway, Target, ...) using a browser
  window you sign in to yourself; sessions saved locally in `browser_sessions/` (git-ignored).
- Kroger digital coupons, receipt scanning for price history, chat/bot front end.
