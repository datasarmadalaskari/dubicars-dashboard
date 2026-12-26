import hmac
import io
import json
import os
import re
import smtplib
import ssl
from email.message import EmailMessage

import pandas as pd
import plotly.express as px
import streamlit as st

try:
    from streamlit_plotly_events import plotly_events
except ImportError:
    plotly_events = None

st.set_page_config(page_title="Car Market Dashboard", page_icon="🚗", layout="wide",
                   initial_sidebar_state="expanded")

HERE = os.path.dirname(os.path.abspath(__file__))
DATASETS = {
    "Chinese-spec cars (UAE)": dict(secret="drive_link", file="chinese_cars_combined.xlsx",
                                    kind="dubicars", currencies=["AED", "USD"],
                                    title="🚗 Chinese-spec cars — UAE market (DubiCars + Dubizzle)"),
    "Luxury cars (Canada & UAE)": dict(secret="drive_link_luxury", file="luxury_cars.xlsx",
                                       kind="luxury", currencies=["USD", "CAD", "AED"],
                                       title="Luxury cars — Canada & UAE"),
}
TOP_N = 10
KM_CUT = 150                  # mileage filter on the Chinese-spec tab: under / over this
PEG = 3.67                    # 1 USD = 3.67 AED (UAE fixed peg)
UP, DOWN, FLAT = "#d1495b", "#2a9d8f", "#8d99ae"   # price up = red, down = green

st.markdown("""<style>
.block-container {padding-top: 3rem; padding-bottom: 1rem;}
[data-baseweb="tab"] p {font-size: 1.05rem; font-weight: 600;}
[data-testid="stMetricValue"] {font-size: 2rem;}
</style>""", unsafe_allow_html=True)


def secret(name):
    try:
        return st.secrets.get(name, "")
    except Exception:
        return ""


def send_favorite_email(recipient, car, currency):
    """Send a confirmation when a user adds a car to Favorites."""
    cfg = st.secrets["email"]
    sender = str(cfg["sender"]).strip()
    app_password = str(cfg["app_password"]).replace(" ", "").strip()
    if not sender or not app_password:
        raise RuntimeError("Email sender or Gmail App Password is missing from Streamlit Secrets.")

    price = car.get("price")
    price_text = f"{price:,.0f} {currency}" if pd.notna(price) and float(price) > 0 else "Price on request"
    car_name = str(car.get("car", "Saved car"))
    url = str(car.get("url", "") or "")
    status = str(car.get("ad_status", "") or "Unknown")

    msg = EmailMessage()
    msg["Subject"] = f"Added to your car favorites: {car_name}"
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(
        f"Hi,\n\nYou successfully added this car to your Favorites.\n\n"
        f"Car: {car_name}\nPrice: {price_text}\nAd status: {status}\n"
        + (f"Ad link: {url}\n" if url else "")
        + "\nYou will receive updates when this favorite's price or ad status changes.\n"
    )

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=20) as smtp:
        smtp.login(sender, app_password)
        smtp.send_message(msg)


# ------------------------------------------------------------------ password
def password_ok():
    pw = secret("password")
    if not pw or st.session_state.get("auth"):
        return True
    with st.form("login"):
        st.subheader("🔒 Car market dashboard")
        typed = st.text_input("Password", type="password")
        if st.form_submit_button("Open"):
            if hmac.compare_digest(typed, pw):
                st.session_state["auth"] = True
                st.rerun()
            st.error("Wrong password")
    return False


if not password_ok():
    st.stop()

if st.session_state.get("fav_email_notice"):
    st.info(st.session_state.pop("fav_email_notice"))


# ------------------------------------------------------------------ exchange rate
@st.cache_data(ttl=6 * 3600, show_spinner=False)
def live_rate(symbol):
    """today's market rate: 1 USD = ? <symbol>  (None if the lookup fails)"""
    import requests
    for url, pick in [("https://open.er-api.com/v6/latest/USD",
                       lambda j: (j["rates"][symbol], j.get("time_last_update_utc", "")[:16])),
                      (f"https://api.frankfurter.dev/v1/latest?base=USD&symbols={symbol}",
                       lambda j: (j["rates"][symbol], j.get("date", "")))]:
        try:
            r = requests.get(url, timeout=10)
            r.raise_for_status()
            rate, when = pick(r.json())
            return float(rate), when, url.split("/")[2]
        except Exception:
            continue
    return None


# ------------------------------------------------------------------ data
@st.cache_data(show_spinner="Getting the latest data...", ttl=900)
def fetch_drive(link):
    """download the Drive file (shared as 'Anyone with the link')"""
    import requests
    m = re.search(r"/d/([\w-]{20,})", link) or re.search(r"id=([\w-]{20,})", link)
    fid = m.group(1) if m else link.strip()
    s = requests.Session()
    r = s.get("https://drive.google.com/uc", params={"export": "download", "id": fid},
              timeout=120)
    if r.content[:2] != b"PK":                         # Drive's "can't scan" page
        tok = re.search(r'name="confirm" value="([^"]+)"', r.text)
        uuid = re.search(r'name="uuid" value="([^"]+)"', r.text)
        r = s.get("https://drive.usercontent.google.com/download",
                  params={"id": fid, "export": "download", "confirm": tok.group(1) if tok else "t",
                          **({"uuid": uuid.group(1)} if uuid else {})}, timeout=120)
    if r.status_code != 200 or r.content[:2] != b"PK":
        raise RuntimeError("Drive did not return the Excel file - is it shared as "
                           "'Anyone with the link'?")
    when = r.headers.get("Last-Modified") or r.headers.get("Date")
    return r.content, when


@st.cache_data(show_spinner="Loading live data from the cars API...", ttl=900)
def load_api_dataset(api_base, api_key, kind):
    """Fetch all pages from the read-only cars API and adapt them to the dashboard schema."""
    from concurrent.futures import ThreadPoolExecutor
    import requests

    dataset = "chinese" if kind == "dubicars" else "luxury"
    headers = {"x-api-key": api_key}
    base = api_base.rstrip("/")

    def fetch_pages(endpoint, page_size):
        def get_page(page):
            response = requests.get(
                f"{base}/{endpoint}",
                params={"dataset": dataset, "page": page, "page_size": page_size},
                headers=headers,
                timeout=(10, 90),
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload.get("items"), list):
                raise RuntimeError(f"Unexpected {endpoint} API response")
            return payload

        first = get_page(1)
        total_pages = int(first.get("total_pages", 1) or 1)
        if total_pages <= 1:
            return first.get("items", [])

        # Keep the request fan-out bounded; the API remains read-only.
        with ThreadPoolExecutor(max_workers=8) as pool:
            remaining = list(pool.map(get_page, range(2, total_pages + 1)))
        rows = list(first.get("items", []))
        for page_data in remaining:
            rows.extend(page_data.get("items", []))
        return rows

    listing_rows = fetch_pages("listings", 100)
    history_rows = fetch_pages("history", 5000)
    if not listing_rows:
        raise RuntimeError(f"The {dataset} API returned no listings")

    df = pd.DataFrame(listing_rows)
    hist = pd.DataFrame(history_rows)

    if kind == "dubicars":
        df["_key"] = df["source"].astype(str) + "|" + df["listing_id"].astype(str)
        df["_legacy_key"] = df["listing_id"].astype(str).where(
            df["source"].astype(str) == "dubicars_ae", ""
        )
        site_map = {"dubicars_ae": "DubiCars", "dubizzle_ae": "Dubizzle"}
        df["site"] = df["source"].map(site_map).fillna(df["source"])
        df["market"] = "UAE"
        aed = _num(df["price_aed"]) if "price_aed" in df else pd.Series(index=df.index, dtype=float)
        usd = _num(df["price_usd"]) if "price_usd" in df else pd.Series(index=df.index, dtype=float)
        df["price"] = usd.where(usd > 0, aed / PEG)
        if "_key" not in hist:
            hist["_key"] = hist["source"].astype(str) + "|" + hist["listing_id"].astype(str)
        hist_dates = pd.to_datetime(hist["checked_at"], errors="coerce")
        hist_usd = _num(hist["price_usd"]) if "price_usd" in hist else pd.Series(index=hist.index, dtype=float)
        hist_aed = _num(hist["price_aed"]) if "price_aed" in hist else pd.Series(index=hist.index, dtype=float)
        hist_price = hist_usd.where(hist_usd > 0, hist_aed / PEG)
        rates = {"USD": 1.0, "AED": PEG}
        source_names = sorted(df["site"].dropna().astype(str).unique())
        source = " + ".join(source_names)
    else:
        df["_key"] = df["source"].astype(str) + "|" + df["listing_id"].astype(str)
        usd = _num(df["price_usd"]) if "price_usd" in df else pd.Series(index=df.index, dtype=float)
        df["price"] = usd
        df["ad_status"] = df.get("status", pd.Series("", index=df.index)).fillna("Active").astype(str).str.strip()
        df["market"] = df.get("country", pd.Series("", index=df.index)).map(
            {"CA": "Canada", "AE": "UAE"}
        ).fillna(df.get("country", pd.Series("", index=df.index)))
        df["site"] = df["source"].map(
            {"autotrader_ca": "Autotrader", "dubizzle_ae": "Dubizzle"}
        ).fillna(df["source"])
        rates = {
            "USD": 1.0,
            "AED": PEG,
            "CAD": _ratio(_num(df["price_cad"]), usd) or 1.39,
        }
        if "_key" not in hist:
            hid = hist["car_listing_id"] if "car_listing_id" in hist else hist["listing_id"]
            hist["_key"] = hist["source"].astype(str) + "|" + hid.astype(str)
        hist_dates = pd.to_datetime(hist["recorded_at"], errors="coerce")
        cur = hist["currency"].fillna("USD").astype(str).str.upper().map(rates).fillna(1.0)
        hist_price = _num(hist["price"]) / cur
        source = " + ".join(sorted({
            {"autotrader_ca": "Autotrader.ca", "dubizzle_ae": "Dubizzle"}.get(x, x)
            for x in df["source"].dropna().unique()
        }))

    status_values = df["ad_status"] if "ad_status" in df else df.get(
        "status", pd.Series("", index=df.index)
    )
    df["ad_status"] = status_values.fillna("").astype(str).str.strip().replace("", "Active")
    for col in ("first_seen_at", "last_seen_at"):
        df[col] = pd.to_datetime(
            df[col] if col in df else pd.Series(pd.NaT, index=df.index), errors="coerce"
        )
    df["year"] = _num(df["year"]) if "year" in df else pd.Series(index=df.index, dtype=float)
    df["seller_name"] = (
        df["seller_name"].fillna("").astype(str).str.strip()
        if "seller_name" in df else ""
    )
    df = _apply_clean_vehicle_names(df)
    df["car"] = (
        df["make"].fillna("").astype(str) + " " +
        df["model"].fillna("").astype(str) + " " +
        df["year"].astype("Int64").astype(str)
    ).str.replace(r"\\s+", " ", regex=True).str.strip()

    h = pd.DataFrame({
        "_key": hist["_key"].astype(str),
        "checked_at": hist_dates,
        "price": hist_price,
    })
    h = h.dropna(subset=["checked_at", "price"])
    h = h[h["price"] > 0]

    # Match the existing workbook pipeline: one price per ad per day, then carry
    # the last known price forward through the ad's last-seen date.
    h = h.assign(day=h["checked_at"].dt.normalize()).sort_values("checked_at")
    h = h.groupby(["_key", "day"])["price"].last().reset_index()
    idx = df.set_index("_key")
    end = idx["last_seen_at"].dt.normalize().where(idx["price"].notna())
    end = end[~end.index.duplicated()]
    span = h.groupby("_key")["day"].agg(["min", "max"])
    span["end"] = pd.concat(
        [span["max"], end.reindex(span.index)], axis=1
    ).max(axis=1)
    n = ((span["end"] - span["min"]).dt.days + 1).clip(lower=1).astype(int)
    grid = pd.DataFrame({
        "_key": span.index.repeat(n),
        "day": span["min"].repeat(n).values,
    })
    grid["day"] = grid["day"] + pd.to_timedelta(
        grid.groupby("_key").cumcount(), unit="D"
    )
    daily = grid.merge(h, how="left")
    daily["price"] = daily.groupby("_key")["price"].ffill()
    daily = daily.merge(
        df[["_key", "car", "make", "model", "seller_name"]], on="_key"
    )
    return df, daily, rates, source


def read_sheet(xl, name, cols=None):
    """read one sheet fast (calamine when installed), optionally only some columns"""
    kw = {"usecols": (lambda c: c in cols)} if cols else {}
    return pd.read_excel(xl, name, **kw)


def open_book(src):
    data = io.BytesIO(src) if isinstance(src, bytes) else src
    try:
        return pd.ExcelFile(data, engine="calamine")
    except Exception:
        if hasattr(data, "seek"):
            data.seek(0)
        return pd.ExcelFile(data)


def _header_key(value):
    """Normalize a spreadsheet header so naming variants can be recognized."""
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _looks_like_clean_name_header(value):
    key = _header_key(value)
    has_clean_marker = any(tag in key for tag in (
        "clean", "normalized", "standardized", "canonical", "final", "std"
    ))
    has_vehicle_name = any(name in key for name in ("make", "model"))
    return has_clean_marker and has_vehicle_name


def _find_clean_name_column(frame, field):
    """Find a cleaned Make/Model column, allowing common header variants."""
    aliases = {
        "make": (
            "makeclean", "cleanmake", "makecleaned", "cleanedmake",
            "makenormalized", "normalizedmake", "makestandardized",
            "standardizedmake", "makecanonical", "canonicalmake",
            "makefinal", "finalmake", "makestd", "stdmake"
        ),
        "model": (
            "modelclean", "cleanmodel", "modelcleaned", "cleanedmodel",
            "modelnormalized", "normalizedmodel", "modelstandardized",
            "standardizedmodel", "modelcanonical", "canonicalmodel",
            "modelfinal", "finalmodel", "modelstd", "stdmodel"
        ),
    }
    normalized = {_header_key(col): col for col in frame.columns}
    for alias in aliases[field]:
        if alias in normalized:
            return normalized[alias]
    for col in frame.columns:
        key = _header_key(col)
        if field in key and any(tag in key for tag in (
            "clean", "normalized", "standardized", "canonical", "final", "std"
        )):
            return col
    return None


def _apply_clean_vehicle_names(frame):
    """Use the workbook's cleaned Make/Model fields when present."""
    for field in ("make", "model"):
        raw = frame[field] if field in frame.columns else pd.Series("", index=frame.index)
        raw = raw.fillna("").astype(str).str.strip()
        clean_col = _find_clean_name_column(frame, field)
        if clean_col:
            clean_values = frame[clean_col]
            # Avoid displaying numeric model names as e.g. 5.0.
            def clean_value(value):
                if pd.isna(value):
                    return ""
                if isinstance(value, (int, float)) and float(value).is_integer():
                    return str(int(value))
                return str(value).strip()
            clean = clean_values.map(clean_value)
            valid = ~clean.str.lower().isin(("", "nan", "none", "null"))
            frame[f"{field}_raw"] = raw
            frame[field] = clean.where(valid, raw)
        else:
            # This workbook currently has Clean_Model but no Clean_Make.
            frame[field] = raw.str.title()

    # DubiCars workbook uses the header "Trim" (capital T); the dashboard
    # expects the normalized lowercase name "trim" for its table and details.
    if "trim" not in frame.columns:
        trim_col = next((c for c in frame.columns if _header_key(c) == "trim"), None)
        if trim_col:
            frame["trim"] = frame[trim_col]
    return frame


LUX_COLS = {"source", "listing_id", "url", "make", "model", "year", "seller_name", "country",
            "price_usd", "price_aed", "price_cad", "status", "first_seen_at", "last_seen_at",
            "removed_at", "description", "trim", "mileage_km", "image_1"}
LUX_HIST_COLS = {"source", "listing_id", "car_listing_id", "price", "recorded_at", "currency"}


def _num(s):
    return pd.to_numeric(s, errors="coerce")


def _ratio(a, b):
    ok = (a > 0) & (b > 0)
    return float((a[ok] / b[ok]).median()) if ok.any() else None


def read_dubicars(xl):
    """Read the unified UAE Chinese-spec workbook, while remaining compatible
    with the older DubiCars-only workbook during the transition."""
    df = pd.read_excel(xl, "listings")

    if "price_history" in xl.sheet_names:
        hist = pd.read_excel(xl, "price_history")
    else:
        hist = pd.DataFrame(
            columns=["source", "listing_id", "checked_at", "price_aed"]
        )

    col = lambda c, d=None: df[c] if c in df.columns else pd.Series(d, index=df.index)
    aed, usd = _num(col("price_aed")), _num(col("price_usd"))
    aed_rate = PEG
    df["price"] = usd.where(usd > 0, aed / aed_rate)  # base = USD

    # The combined workbook uses source + listing_id as its unique ad key.
    # Preserve the old DubiCars listing_id as a legacy key so saved favourites
    # from the previous dashboard continue to work.
    if "source" in df.columns and "listing_id" in df.columns:
        df["_key"] = df["source"].astype(str) + "|" + df["listing_id"].astype(str)
        df["_legacy_key"] = df["listing_id"].astype(str).where(
            df["source"].astype(str) == "dubicars_ae", ""
        )
        site_map = {"dubicars_ae": "DubiCars", "dubizzle_ae": "Dubizzle"}
        df["site"] = df["source"].map(site_map).fillna(df["source"])
        source_names = sorted(df["site"].dropna().astype(str).unique())
        source = " + ".join(source_names)

        if {"source", "listing_id"}.issubset(hist.columns):
            hist_key = hist["source"].astype(str) + "|" + hist["listing_id"].astype(str)
        elif "listing_id" in hist.columns:
            hist_key = hist["listing_id"].astype(str)
        elif "car_id" in hist.columns:
            hist_key = hist["car_id"].astype(str)
        else:
            hist_key = pd.Series(dtype="object")
    else:
        # Backward compatibility for the original DubiCars workbook.
        key = "listing_id" if "listing_id" in df.columns and "listing_id" in hist.columns else "car_id"
        df["_key"] = df[key].astype(str)
        df["_legacy_key"] = df[key].astype(str)
        df["site"] = "DubiCars"
        source = "DubiCars"
        hist_key_col = key if key in hist.columns else (
            "listing_id" if "listing_id" in hist.columns else "car_id"
        )
        hist_key = hist[hist_key_col].astype(str) if hist_key_col in hist.columns else pd.Series(dtype="object")

    # Old DubiCars exports label status as ad_status; the combined workbook
    # retains the source database's status column.
    status_values = col("ad_status") if "ad_status" in df.columns else col("status", "")
    df["ad_status"] = status_values.fillna("").astype(str).str.strip().replace("", "Active")
    df["market"] = "UAE"

    hist_dates = pd.to_datetime(hist["checked_at"], errors="coerce") if "checked_at" in hist.columns else pd.Series(dtype="datetime64[ns]")
    hist_prices = _num(hist["price_aed"]) if "price_aed" in hist.columns else pd.Series(dtype="float64")
    h = pd.DataFrame({
        "_key": hist_key,
        "checked_at": hist_dates,
        "price": hist_prices / aed_rate,
    })
    return df, h, {"USD": 1.0, "AED": aed_rate}, source


def read_luxury(xl):
    # Read the standard dashboard fields plus any Make/Model clean columns found in the sheet.
    listing_headers = pd.read_excel(xl, "listings", nrows=0).columns
    clean_name_cols = {c for c in listing_headers if _looks_like_clean_name_header(c)}
    df = read_sheet(xl, "listings", LUX_COLS | clean_name_cols)
    hist = read_sheet(xl, "price_history", LUX_HIST_COLS)
    df["_key"] = df["source"].astype(str) + "|" + df["listing_id"].astype(str)
    usd = _num(df["price_usd"])
    rates = {"USD": 1.0, "AED": PEG,
             "CAD": _ratio(_num(df["price_cad"]), usd) or 1.39}
    df["price"] = usd
    df["ad_status"] = df["status"].fillna("Active").astype(str).str.strip()
    df["market"] = df["country"].map({"CA": "Canada", "AE": "UAE"}).fillna(df["country"])
    df["site"] = df["source"].map({"autotrader_ca": "Autotrader", "dubizzle_ae": "Dubizzle"})\
        .fillna(df["source"])
    cur = hist["currency"].fillna("USD").str.upper().map(rates).fillna(1.0)
    # car_listing_id = the car's current ad, so a re-posted car keeps one price line
    hid = hist["car_listing_id"] if "car_listing_id" in hist.columns else hist["listing_id"]
    h = pd.DataFrame({"_key": hist["source"].astype(str) + "|" + hid.astype(str),
                      "checked_at": pd.to_datetime(hist["recorded_at"], errors="coerce"),
                      "price": _num(hist["price"]) / cur})
    src = " + ".join(sorted({"autotrader_ca": "Autotrader.ca", "dubizzle_ae": "Dubizzle"}
                            .get(x, x) for x in df["source"].dropna().unique()))
    return df, h, rates, src


CACHE_VERSION = 6      # fixed AED peg and weekly grouping by make/model


@st.cache_data(show_spinner="Loading...")
def load(src, stamp, kind, version=CACHE_VERSION):   # stamp in the key -> reloads when the file changes
    xl = open_book(src)
    df, hist, rates, source = (read_luxury if kind == "luxury" else read_dubicars)(xl)
    col = lambda c, d=None: df[c] if c in df.columns else pd.Series(d, index=df.index)
    for c in ["first_seen_at", "last_seen_at"]:
        df[c] = pd.to_datetime(col(c), errors="coerce")
    df["year"] = _num(col("year"))
    df["seller_name"] = col("seller_name", "").fillna("").astype(str).str.strip()
    df = _apply_clean_vehicle_names(df)
    df["car"] = (df["make"] + " " + df["model"] + " "
                 + df["year"].astype("Int64").astype(str)).str.replace(r"\s+", " ", regex=True).str.strip()
    hist = hist.dropna(subset=["checked_at", "price"])
    hist = hist[hist["price"] > 0]

    # one price per ad per day, carried forward until the ad was last seen
    # (price_history only keeps a row when the price moves)
    h = hist.assign(day=hist["checked_at"].dt.normalize()).sort_values("checked_at")
    h = h.groupby(["_key", "day"])["price"].last().reset_index()
    # an ad that is now "price on request" stops at its last real price
    idx = df.set_index("_key")
    end = idx["last_seen_at"].dt.normalize().where(idx["price"].notna())
    end = end[~end.index.duplicated()]
    span = h.groupby("_key")["day"].agg(["min", "max"])
    span["end"] = pd.concat([span["max"], end.reindex(span.index)], axis=1).max(axis=1)
    n = ((span["end"] - span["min"]).dt.days + 1).clip(lower=1).astype(int)
    grid = pd.DataFrame({"_key": span.index.repeat(n), "day": span["min"].repeat(n).values})
    grid["day"] = grid["day"] + pd.to_timedelta(grid.groupby("_key").cumcount(), unit="D")
    daily = grid.merge(h, how="left")
    daily["price"] = daily.groupby("_key")["price"].ffill()
    daily = daily.merge(df[["_key", "car", "make", "model", "seller_name"]], on="_key")
    return df, daily, rates, source


# ------------------------------------------------------------------ favourites (shared Google Sheet)
FAV_USERS = [
    "sarmad@sarmadalaskari.com",
    "itsleito@gmail.com",
    "ahmed@sarmadalaskari.com",
    "data@sarmadalaskari.com",
]
FAV_SPREADSHEET_ID = "18eZecUvA3VdPOESzRlVCQ0Rh7msp4mbrA4zUXQzgtC8"
FAV_WORKSHEET = "Favorites"
FAV_HEADERS = ["user", "dataset", "listing_key", "car", "note", "added_at", "url"]


def fav_worksheet():
    """Connect to the shared Google Sheet using a Streamlit service account."""
    import gspread
    from google.oauth2.service_account import Credentials

    info = dict(st.secrets["favorites_gcp_service_account"])
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    credentials = Credentials.from_service_account_info(info, scopes=scopes)
    client = gspread.authorize(credentials)
    spreadsheet = client.open_by_key(FAV_SPREADSHEET_ID)
    try:
        ws = spreadsheet.worksheet(FAV_WORKSHEET)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=FAV_WORKSHEET, rows=1000, cols=len(FAV_HEADERS))
    if not ws.get_all_values():
        ws.append_row(FAV_HEADERS)
    return ws


@st.cache_data(ttl=20, show_spinner=False)
def load_favs(user, kind):
    """Return the listing keys saved by this user in this dataset."""
    ws = fav_worksheet()
    rows = ws.get_all_records()
    return {
        str(row.get("listing_key", "")).strip()
        for row in rows
        if str(row.get("user", "")).strip().lower() == user.lower()
        and str(row.get("dataset", "")).strip() == kind
        and str(row.get("listing_key", "")).strip()
    }


def favourite_mask(frame, favs):
    """Match new composite keys and legacy DubiCars listing_id favourites."""
    mask = frame["_key"].astype(str).isin(favs)
    if "_legacy_key" in frame.columns:
        legacy = frame["_legacy_key"].fillna("").astype(str)
        mask = mask | legacy.isin(favs)
    return mask


def save_fav(user, kind, car, add=True):
    """Add or remove one user's favourite from the shared Google Sheet."""
    ws = fav_worksheet()
    values = ws.get_all_values()
    if not values:
        ws.append_row(FAV_HEADERS)
        values = [FAV_HEADERS]
    headers = values[0]
    col = {name: headers.index(name) for name in FAV_HEADERS if name in headers}
    if len(col) != len(FAV_HEADERS):
        raise RuntimeError("Favorites tab headers do not match the required columns.")

    key = str(car.get("_key", ""))
    possible_keys = {key}
    legacy_key = str(car.get("_legacy_key", "") or "").strip()
    if legacy_key:
        possible_keys.add(legacy_key)

    matches = []
    for row_number, row in enumerate(values[1:], start=2):
        cell = lambda name: row[col[name]] if len(row) > col[name] else ""
        if (cell("user").strip().lower() == user.lower()
                and cell("dataset").strip() == kind
                and cell("listing_key").strip() in possible_keys):
            matches.append(row_number)

    if add:
        if not matches:
            ws.append_row([
                user, kind, key, str(car.get("car", "")),
                str(car.get("note", "") or ""),
                pd.Timestamp.now(tz="Asia/Amman").isoformat(),
                str(car.get("url", "") or ""),
            ], value_input_option="USER_ENTERED")
    else:
        for row_number in reversed(matches):
            ws.delete_rows(row_number)

    load_favs.clear()


def render_model_comparison(df, daily, dataset_kind, currency):
    """
    Model-level comparison. Uses the cleaned Make/Model values already applied
    by _apply_clean_vehicle_names(), and compares market aggregates rather than
    requiring users to open individual listings.
    """
    st.divider()
    with st.expander("Model & Market Comparison", expanded=False):
        st.markdown(
            "Compare clean Make/Model combinations, or compare the same model "
            "across listing websites. No need to select individual cars."
        )
        st.caption(
            "Only Clean Make + Clean Model combinations listed on every website "
            "in this dataset are included. The comparison is independent of the "
            "main sidebar filters."
        )

        if "site" not in df.columns:
            st.warning("Website information is not available in this dataset.")
            return
        all_sites = sorted(x for x in df["site"].dropna().astype(str).unique() if x)
        if len(all_sites) < 2:
            st.warning("This dataset does not contain at least two websites to compare.")
            return

        # Keep only Clean Make + Clean Model pairs that exist on every website.
        pair_sites = (
            df.dropna(subset=["make", "model"])
            .assign(
                make=lambda x: x["make"].astype(str).str.strip(),
                model=lambda x: x["model"].astype(str).str.strip(),
                site=lambda x: x["site"].astype(str).str.strip(),
            )
            .groupby(["make", "model"])["site"].nunique()
        )
        common_pairs = set(pair_sites[pair_sites == len(all_sites)].index)
        if not common_pairs:
            st.info("No Clean Make + Clean Model combinations are currently listed on both websites.")
            return

        df = df[
            df.apply(lambda row: (str(row["make"]).strip(), str(row["model"]).strip()) in common_pairs, axis=1)
        ].copy()

        available_makes = sorted(
            x for x in df["make"].dropna().astype(str).str.strip().unique() if x
        )
        if not available_makes:
            st.info("No Make values are available in the current filtered data.")
            return

        c1, c2 = st.columns([1, 2])
        with c1:
            comparison_type = st.radio(
                "Comparison type",
                ["Compare different models", "Compare one model across websites"],
                key=f"{dataset_kind}_model_compare_type",
            )
        with c2:
            selected_makes = st.multiselect(
                "Clean Make",
                available_makes,
                default=available_makes[:1],
                key=f"{dataset_kind}_compare_makes",
            )

        scoped = df[df["make"].astype(str).isin(selected_makes)].copy()
        if scoped.empty:
            st.info("Choose at least one Make to see available models.")
            return

        model_options = sorted(
            x for x in scoped["model"].dropna().astype(str).str.strip().unique() if x
        )
        selected_models = st.multiselect(
            "Clean Model",
            model_options,
            default=model_options[:1] if comparison_type == "Compare one model across websites" else [],
            key=f"{dataset_kind}_compare_models",
            help="These are the cleaned Model values used by the dashboard.",
        )
        if not selected_models:
            st.info("Select one or more Clean Models to build the comparison.")
            return

        scoped = scoped[scoped["model"].astype(str).isin(selected_models)].copy()

        # Optional dimensions let the user narrow the comparison without forcing
        # a single listing selection.
        f1, f2, f3 = st.columns(3)
        year_options = sorted(
            int(x) for x in pd.to_numeric(scoped["year"], errors="coerce").dropna().unique()
        )
        with f1:
            selected_years = st.multiselect(
                "Year (optional)", year_options,
                key=f"{dataset_kind}_compare_years",
            )
        with f2:
            market_options = sorted(x for x in scoped["market"].dropna().astype(str).unique() if x)
            selected_markets = st.multiselect(
                "Markets (optional)", market_options,
                key=f"{dataset_kind}_compare_markets",
            )
        mileage_values = pd.to_numeric(scoped.get("mileage_km"), errors="coerce") if "mileage_km" in scoped.columns else pd.Series(dtype=float)
        mileage_values = mileage_values.dropna()
        mileage_range = None
        with f3:
            if not mileage_values.empty:
                mileage_min = int(mileage_values.min())
                mileage_max = int(mileage_values.max())
                if mileage_min < mileage_max:
                    mileage_range = st.slider(
                        "Mileage (km)", min_value=mileage_min, max_value=mileage_max,
                        value=(mileage_min, mileage_max), step=max(1, int((mileage_max - mileage_min) / 2000)),
                        key=f"{dataset_kind}_compare_mileage",
                    )
                else:
                    st.caption(f"Mileage: {mileage_min:,} km")
            else:
                st.caption("Mileage data unavailable")

        if selected_years:
            scoped = scoped[pd.to_numeric(scoped["year"], errors="coerce").isin(selected_years)]
        if selected_markets:
            scoped = scoped[scoped["market"].astype(str).isin(selected_markets)]
        if mileage_range is not None:
            mileage_numeric = pd.to_numeric(scoped["mileage_km"], errors="coerce")
            scoped = scoped[mileage_numeric.between(mileage_range[0], mileage_range[1])]

        # Latest record per ad: repeated historical snapshots must not inflate
        # listing counts or distort current market medians.
        current = scoped.sort_values("last_seen_at").drop_duplicates("_key", keep="last")
        current = current[current["price"].notna() & (current["price"] > 0)].copy()

        # If a year is selected, require each Make/Model/Year combination to
        # exist on every website too (not merely somewhere in the model history).
        required_group = ["make", "model"] + (["year"] if selected_years else [])
        current["_year_key"] = pd.to_numeric(current["year"], errors="coerce")
        if selected_years:
            site_counts = current.groupby(required_group)["site"].nunique()
            complete_groups = set(site_counts[site_counts == len(all_sites)].index)
            if complete_groups:
                idx = pd.MultiIndex.from_frame(current[required_group])
                current = current[idx.isin(complete_groups)].copy()
            else:
                current = current.iloc[0:0].copy()
        else:
            site_counts = current.groupby(["make", "model"])["site"].nunique()
            complete_pairs = set(site_counts[site_counts == len(all_sites)].index)
            current = current[
                current.apply(lambda row: (row["make"], row["model"]) in complete_pairs, axis=1)
            ].copy()

        if current.empty:
            st.info("No priced Make/Model combinations have listings on every website for the selected filters.")
            return

        current["model_label"] = (
            current["make"].fillna("").astype(str) + " " +
            current["model"].fillna("").astype(str) + " " +
            pd.to_numeric(current["year"], errors="coerce").fillna(0).astype(int).replace(0, "").astype(str)
        ).str.replace(r"\s+", " ", regex=True).str.strip()

        st.caption(
            f"Showing {len(current):,} unique priced listings across {len(all_sites)} websites "
            f"({', '.join(all_sites)}). Only models present on every website are included; "
            "each ad is counted once using its latest listing record."
        )

        if comparison_type == "Compare one model across websites":
            if len(selected_models) != 1 or len(selected_makes) != 1:
                st.warning("For this view, select exactly one Clean Make and one Clean Model.")
                return
            if "site" not in current.columns:
                st.warning("Website information is not available in this dataset.")
                return
            group_field = "site"
            chart_title = "Same model — median price by website"
            st.markdown(f"**Selected model:** {selected_makes[0]} {selected_models[0]}")
        else:
            group_field = "model_label"
            chart_title = "Model comparison — median asking price"
            if current["model_label"].nunique() < 2:
                st.info("Select at least two model/year combinations to compare different models.")

        summary = current.groupby(group_field).agg(
            listings=("_key", "nunique"),
            median_price=("price", "median"),
            average_price=("price", "mean"),
            min_price=("price", "min"),
            max_price=("price", "max"),
            median_mileage=("mileage_km", "median") if "mileage_km" in current.columns else ("price", "size"),
        ).reset_index()

        if "mileage_km" not in current.columns:
            summary = summary.drop(columns=["median_mileage"])
            summary["median_mileage"] = pd.NA

        summary = summary.sort_values("median_price", ascending=True)
        chart_view = st.radio(
            "Chart view",
            ["Median price + listing count", "Box plot — price distribution"],
            horizontal=True,
            key=f"{dataset_kind}_comparison_chart_view",
        )

        left, right = st.columns([3, 2], gap="large")
        with left:
            st.subheader(chart_title)
            if chart_view == "Box plot — price distribution":
                # Show every priced listing so users can inspect spread,
                # quartiles, median, whiskers and individual outlier points.
                box_hover = [
                    c for c in ["year", "make", "model", "trim", "mileage_km",
                                "site", "seller_name", "price"]
                    if c in current.columns
                ]
                # Keep the statistical boxes based on the FULL dataset, but draw only a
                # representative sample of listing dots. Rendering thousands of SVG
                # markers plus click-event payloads was making Streamlit sluggish.
                fig = px.box(
                    current,
                    x=group_field,
                    y="price",
                    color=group_field,
                    points=False,
                    color_discrete_sequence=["#55A6D9", "#E6A15A", "#65B89A", "#A78BDA", "#D97991"],
                )
                box_trace_count = len(fig.data)
                max_dots_per_group = 350
                sampled_groups = []
                for _, listing_group in current.groupby(group_field, dropna=False, sort=False):
                    priced_group = listing_group[pd.to_numeric(listing_group["price"], errors="coerce").notna()]
                    if len(priced_group) > max_dots_per_group:
                        priced_group = priced_group.sample(n=max_dots_per_group, random_state=42)
                    sampled_groups.append(priced_group)
                sampled_listings = (
                    pd.concat(sampled_groups, ignore_index=True)
                    if sampled_groups else current.iloc[0:0].copy()
                )
                if not sampled_listings.empty:
                    dot_hover = [c for c in ["year", "make", "model", "trim", "site", "price"]
                                 if c in sampled_listings.columns]
                    hover_lines = [f"{c}: %{{customdata[{i+1}]}}" for i, c in enumerate(dot_hover)]
                    fig.add_scattergl(
                        x=sampled_listings[group_field].astype(str),
                        y=pd.to_numeric(sampled_listings["price"], errors="coerce"),
                        mode="markers",
                        name="Sample listings",
                        customdata=sampled_listings[["_key"] + dot_hover].astype(str).values,
                        marker=dict(size=5, color="#B8C7D9", opacity=0.48),
                        hovertemplate="<b>Car listing</b><br>" + "<br>".join(hover_lines) + "<extra></extra>",
                    )
                # Match the dashboard's dark theme and give the distribution
                # chart a cleaner, less crowded appearance.
                fig.update_layout(
                    template="plotly_dark",
                    height=500,
                    showlegend=False,
                    margin=dict(l=18, r=18, t=18, b=28),
                    paper_bgcolor="rgba(0,0,0,0)",
                    plot_bgcolor="rgba(0,0,0,0)",
                    font=dict(color="#E8E8E8", size=12),
                    xaxis_title=None,
                    yaxis_title=f"Price ({currency})",
                    hoverlabel=dict(bgcolor="#252525", bordercolor="#555555", font_color="#FFFFFF"),
                    xaxis=dict(showgrid=False, zeroline=False, tickfont=dict(size=12)),
                    yaxis=dict(showgrid=True, gridcolor="rgba(180,180,180,0.16)",
                               zeroline=False, tickformat=",.0f", title_standoff=12),
                )
                fig.update_traces(
                    boxmean=True,
                    line=dict(width=2),
                    fillcolor="rgba(90,150,190,0.28)",
                    selector=dict(type="box"),
                )

                # Add clear visual markers for Q1, median and Q3. Streamlit's
                # native Plotly chart does not reliably return ordinary click
                # events, so the interactive selectors are placed directly below.
                quartile_rows = []
                for category, group in current.groupby(group_field, dropna=False):
                    prices = pd.to_numeric(group["price"], errors="coerce").dropna()
                    if prices.empty:
                        continue
                    quartile_rows.extend([
                        (str(category), float(prices.quantile(0.25)), "Q1"),
                        (str(category), float(prices.quantile(0.50)), "Median"),
                        (str(category), float(prices.quantile(0.75)), "Q3"),
                    ])
                if quartile_rows:
                    quartile_points = pd.DataFrame(
                        quartile_rows, columns=["category", "price_point", "stat_label"]
                    )
                    # Keep the plot uncluttered: labels used to overlap when
                    # quartiles were close together. Distinct marker shapes plus
                    # hover labels make each statistic easier to identify.
                    quartile_symbols = quartile_points["stat_label"].map({
                        "Q1": "triangle-down",
                        "Median": "diamond",
                        "Q3": "triangle-up",
                    }).tolist()
                    fig.add_scatter(
                        x=quartile_points["category"],
                        y=quartile_points["price_point"],
                        mode="markers",
                        name="Quartiles",
                        customdata=quartile_points[["category", "stat_label"]].values,
                        marker=dict(
                            size=14, color="#FFD166", symbol=quartile_symbols,
                            line=dict(color="#242424", width=1.5),
                        ),
                        hovertemplate="<b>%{customdata[1]}</b><br>Price: %{y:,.0f}<br>Click to view matching cars<extra></extra>",
                    )

                # `st.plotly_chart(on_select=...)` only reports selection gestures,
                # not an ordinary single click. Use the click-event component so
                # clicking a dot or quartile marker is captured as an actual click.
                fig.update_layout(clickmode="event+select", dragmode="pan")
                clicked_listing_key = None
                clicked_category = None
                clicked_segment = None
                if plotly_events is not None:
                    click_events = plotly_events(
                        fig,
                        click_event=True,
                        select_event=False,
                        hover_event=False,
                        override_height=470,
                        key=f"{dataset_kind}_comparison_boxplot_clicks",
                    )
                    if click_events:
                        event = click_events[-1]
                        curve_number = event.get("curveNumber")
                        point_number = event.get("pointNumber", event.get("pointIndex"))
                        event_x = event.get("x")
                        event_y = event.get("y")
                        if event_x is not None:
                            clicked_category = str(event_x)

                        # The quartile markers are appended as the final trace.
                        quartile_trace_index = len(fig.data) - 1 if quartile_rows else -1
                        dots_trace_index = box_trace_count if not sampled_listings.empty else -1
                        if curve_number == quartile_trace_index and point_number is not None:
                            try:
                                marker_row = quartile_points.iloc[int(point_number)]
                                clicked_category = str(marker_row["category"])
                                clicked_segment = {
                                    "Q1": "Q1 — lowest 25%",
                                    "Median": "Middle 50% (Q1–Q3)",
                                    "Q3": "Q3 — highest 25%",
                                }.get(str(marker_row["stat_label"]), "All cars")
                            except (IndexError, ValueError, TypeError):
                                pass
                        elif curve_number == dots_trace_index and point_number is not None:
                            # The dot's customdata maps directly to a real listing.
                            try:
                                clicked_listing_key = str(sampled_listings.iloc[int(point_number)]["_key"])
                            except (IndexError, ValueError, TypeError):
                                clicked_listing_key = None
                else:
                    st.plotly_chart(fig, use_container_width=True,
                                    key=f"{dataset_kind}_comparison_boxplot_fallback")
                    st.info(
                        "لتمكين النقر المباشر على النقاط، أضيفي streamlit-plotly-events "
                        "إلى requirements.txt ثم أعيدي نشر التطبيق."
                    )

                if clicked_listing_key:
                    st.session_state[f"{dataset_kind}_clicked_boxplot_car"] = clicked_listing_key
                    st.session_state[f"{dataset_kind}_open_boxplot_car_dialog"] = True
                elif clicked_category:
                    st.session_state[f"{dataset_kind}_boxplot_dialog_category"] = clicked_category
                    st.session_state[f"{dataset_kind}_boxplot_dialog_segment"] = clicked_segment or "All cars"
                    st.session_state[f"{dataset_kind}_open_boxplot_dialog"] = True

                st.caption(
                    "Quartile markers: ▼ Q1 (lowest 25%)   ◆ Median   ▲ Q3 (highest 25%). "
                    "Hover over a marker to see its value; click it to open the matching car list. "
                    "Click an individual dot to open that car's details."
                )
                control_left, control_middle, control_right = st.columns([2, 2, 1])
                category_options = sorted(current[group_field].dropna().astype(str).unique().tolist())
                with control_left:
                    chosen_category = st.selectbox(
                        "Model / Website",
                        category_options,
                        key=f"{dataset_kind}_box_category_choice",
                    )
                with control_middle:
                    chosen_segment = st.selectbox(
                        "Price segment",
                        ["All cars", "Q1 — lowest 25%", "Middle 50% (Q1–Q3)", "Q3 — highest 25%"],
                        key=f"{dataset_kind}_box_segment_choice",
                    )
                with control_right:
                    st.write("")
                    st.write("")
                    open_list = st.button(
                        "Show cars",
                        key=f"{dataset_kind}_show_box_cars",
                        use_container_width=True,
                    )
                if open_list:
                    st.session_state[f"{dataset_kind}_boxplot_dialog_category"] = chosen_category
                    st.session_state[f"{dataset_kind}_boxplot_dialog_segment"] = chosen_segment
                    st.session_state[f"{dataset_kind}_open_boxplot_dialog"] = True
            else:
                # Combo chart: median asking price as bars + listing count as a line.
                # A secondary y-axis keeps USD prices and listing counts readable together.
                fig = px.bar(
                    summary,
                    x=group_field,
                    y="median_price",
                    color=group_field,
                    text_auto=",.0f",
                    hover_data=["listings", "min_price", "max_price"],
                )
                fig.add_scatter(
                    x=summary[group_field],
                    y=summary["listings"],
                    name="Number of listings",
                    mode="lines+markers+text",
                    text=summary["listings"].map(lambda value: f"{value:,}"),
                    textposition="top center",
                    line=dict(width=3, color="#f4a261"),
                    marker=dict(size=10, color="#f4a261"),
                    yaxis="y2",
                    hovertemplate=(
                        "Website / Model: %{x}<br>"
                        "Number of listings: %{y:,}<extra></extra>"
                    ),
                )
                fig.update_layout(
                    height=390,
                    showlegend=True,
                    legend=dict(orientation="h", y=1.12, x=0),
                    margin=dict(l=0, r=45, t=45, b=0),
                    xaxis_title=None,
                    yaxis=dict(title=f"Median price ({currency})"),
                    yaxis2=dict(
                        title="Number of listings",
                        overlaying="y",
                        side="right",
                        showgrid=False,
                        rangemode="tozero",
                    ),
                )
                st.plotly_chart(fig, use_container_width=True)
        with right:
            st.subheader("Market snapshot")
            display_summary = summary.rename(columns={
                group_field: "Model / Website",
                "listings": "Listings",
                "median_price": "Median price",
                "average_price": "Average price",
                "min_price": "Lowest price",
                "max_price": "Highest price",
                "median_mileage": "Median mileage (km)",
            })
            st.dataframe(
                display_summary,
                hide_index=True,
                use_container_width=True,
                column_config={
                    "Median price": st.column_config.NumberColumn(format="%,.0f"),
                    "Average price": st.column_config.NumberColumn(format="%,.0f"),
                    "Lowest price": st.column_config.NumberColumn(format="%,.0f"),
                    "Highest price": st.column_config.NumberColumn(format="%,.0f"),
                    "Median mileage (km)": st.column_config.NumberColumn(format="%,.0f"),
                },
            )

        # A single listing dot opens the same key facts used in the main car details.
        if chart_view == "Box plot — price distribution" and st.session_state.get(
            f"{dataset_kind}_open_boxplot_car_dialog", False
        ):
            clicked_key = st.session_state.get(f"{dataset_kind}_clicked_boxplot_car")
            clicked_rows = current[current["_key"].astype(str) == str(clicked_key)]
            if not clicked_rows.empty:
                clicked_car = clicked_rows.iloc[0]

                @st.dialog("Car details", width="large")
                def show_boxplot_car_details(car):
                    # Match the main dashboard's car-details layout: key metrics,
                    # vehicle title, photo, ad link, then the listing facts.
                    def clean_value(field, fallback=""):
                        value = car.get(field, fallback)
                        if pd.isna(value) if not isinstance(value, (list, dict)) else False:
                            return fallback
                        value = str(value).strip()
                        return fallback if value.lower() in ("", "nan", "none", "nat") else value

                    price_value = pd.to_numeric(pd.Series([car.get("price")]), errors="coerce").iloc[0]
                    mileage_value = pd.to_numeric(pd.Series([car.get("mileage_km")]), errors="coerce").iloc[0]
                    first_seen = pd.to_datetime(car.get("first_seen_at"), errors="coerce")
                    days_online = (pd.Timestamp.now().normalize() - first_seen.normalize()).days if pd.notna(first_seen) else 0

                    metric_price = f"{price_value:,.0f}" if pd.notna(price_value) and price_value > 0 else "—"
                    metric_mileage = f"{mileage_value:,.0f} km" if pd.notna(mileage_value) else "—"
                    metric_days = f"{max(days_online, 0):,}"
                    m1, m2, m3 = st.columns(3)
                    m1.metric(f"Price ({currency})", metric_price)
                    m2.metric("Mileage", metric_mileage)
                    m3.metric("Days online", metric_days)
                    st.divider()

                    title_parts = [clean_value(c) for c in ("make", "model", "trim", "year")]
                    car_title = " ".join(part for part in title_parts if part)
                    st.subheader(car_title or clean_value("car", "Car listing"))
                    status = clean_value("ad_status", "Active")
                    price_line = f"{metric_price} {currency}" if metric_price != "—" else "Price on request"
                    st.markdown(f"**{price_line} · {status}**")

                    photo = clean_value("image_1")
                    if photo.startswith("http"):
                        st.image(photo, width=460)
                    ad_url = clean_value("url")
                    if ad_url.startswith("http"):
                        st.link_button("Open the ad ↗", ad_url, use_container_width=True)

                    detail_fields = [
                        ("Make", "make"), ("Model", "model"), ("Year", "year"),
                        ("Trim", "trim"), ("Condition", "condition"),
                        ("km", "mileage_km"), ("Specs", "regional_specs"),
                        ("Body", "body_type"), ("Fuel", "fuel_type"),
                        ("Transmission", "transmission"), ("Website", "site"),
                        ("Dealer", "seller_name"), ("City", "city"),
                    ]
                    for label, field in detail_fields:
                        value = clean_value(field)
                        if value:
                            st.markdown(f"- **{label}:** {value}")
                    description = clean_value("description")
                    if description:
                        with st.expander("Ad description"):
                            st.write(description)

                show_boxplot_car_details(clicked_car)
            st.session_state[f"{dataset_kind}_open_boxplot_car_dialog"] = False

        # Show the selected model/website and price segment in a dialog.
        if chart_view == "Box plot — price distribution" and st.session_state.get(
            f"{dataset_kind}_open_boxplot_dialog", False
        ):
            dialog_category = st.session_state.get(f"{dataset_kind}_boxplot_dialog_category")
            dialog_segment = st.session_state.get(f"{dataset_kind}_boxplot_dialog_segment", "All cars")
            dialog_source = current[
                current[group_field].astype(str).str.strip() == str(dialog_category).strip()
            ].copy()

            @st.dialog("Cars in selected box", width="large")
            def show_selected_box_cars(detail_df, segment):
                st.caption(f"Selected: {dialog_category} · {len(detail_df):,} cars before segment filter")
                if not detail_df.empty and segment != "All cars":
                    numeric_prices = pd.to_numeric(detail_df["price"], errors="coerce")
                    valid = numeric_prices.notna()
                    q1 = numeric_prices[valid].quantile(0.25)
                    q3 = numeric_prices[valid].quantile(0.75)
                    if segment == "Q1 — lowest 25%":
                        detail_df = detail_df[valid & (numeric_prices <= q1)]
                    elif segment == "Middle 50% (Q1–Q3)":
                        detail_df = detail_df[valid & numeric_prices.between(q1, q3)]
                    elif segment == "Q3 — highest 25%":
                        detail_df = detail_df[valid & (numeric_prices >= q3)]

                st.caption(f"{len(detail_df):,} cars shown · {segment}")
                detail_columns = [
                    c for c in [
                        "year", "make", "model", "trim", "site", "price",
                        "mileage_km", "seller_name", "url"
                    ] if c in detail_df.columns
                ]
                detail_labels = {
                    "site": "Website", "price": f"Price ({currency})",
                    "mileage_km": "Mileage (km)", "seller_name": "Dealer", "url": "Ad",
                }
                detail_display = detail_df[detail_columns].rename(columns=detail_labels)
                st.dataframe(
                    detail_display, hide_index=True, use_container_width=True, height=560,
                    column_config={
                        f"Price ({currency})": st.column_config.NumberColumn(format="%,.0f"),
                        "Mileage (km)": st.column_config.NumberColumn(format="%,.0f"),
                        "Ad": st.column_config.LinkColumn(display_text="Open ad"),
                    },
                )

            show_selected_box_cars(dialog_source, dialog_segment)
            st.session_state[f"{dataset_kind}_open_boxplot_dialog"] = False

        # Price trend is calculated from monthly per-listing observations, then
        # aggregated so repeated snapshots do not count as separate cars.
        if comparison_type == "Compare one model across websites":
            keys = set(current["_key"].astype(str))
            trend_base = daily[daily["_key"].astype(str).isin(keys)].copy()
            if not trend_base.empty:
                # `daily` is a price-history table and intentionally contains
                # car/make/model but not site. Bring the website label from the
                # current listings table using the stable composite listing key.
                site_lookup = current[["_key", "site"]].drop_duplicates("_key")
                trend_base = trend_base.merge(site_lookup, on="_key", how="left")
                trend_base["month"] = trend_base["day"].dt.to_period("M").dt.start_time

                # Last observed price for each listing in each month, then
                # median across unique listings. This avoids snapshot inflation.
                monthly_listing = (
                    trend_base.sort_values("day")
                    .groupby(["_key", "month"], as_index=False)
                    .tail(1)
                )
                trend = (
                    monthly_listing.groupby(["month", "site"], as_index=False)["price"]
                    .median()
                )
                if not trend.empty and trend["month"].nunique() > 1:
                    st.subheader("Monthly median price trend by website")
                    trend_fig = px.line(
                        trend, x="month", y="price", color="site", markers=True
                    )
                    trend_fig.update_layout(
                        height=350, margin=dict(l=0, r=0, t=20, b=0),
                        yaxis_title=f"Median price ({currency})",
                        xaxis_title=None,
                    )
                    st.plotly_chart(trend_fig, use_container_width=True)

        else:
            st.caption(
                "Tip: choose multiple Clean Models to compare different models. "
                "Use the Websites and Markets filters to focus the comparison."
            )



# ------------------------------------------------------------------ one tab per dataset
def render(DS):
    # ------------------------------------------------------------------ dataset
    try:
        api_url = secret("cars_api_url")
        api_key = secret("cars_api_key")
        if api_url and api_key:
            df, daily, RATES, SOURCE = load_api_dataset(api_url, api_key, DS["kind"])
            updated = None
        else:
            link = secret(DS["secret"])
            if link:
                content, when = fetch_drive(link)
                df, daily, RATES, SOURCE = load(content, len(content), DS["kind"])
                updated = pd.to_datetime(when, errors="coerce", utc=True)
            else:
                path = next((p for p in [os.path.join(HERE, DS["file"]),
                                         os.path.join(HERE, "output", DS["file"]),
                                         os.path.join(HERE, "..", "output", DS["file"])]
                             if os.path.exists(p)), None)
                if not path:
                    st.error(
                        "Configure cars_api_url and cars_api_key in Streamlit Secrets "
                        "to load live data from the Hetzner API."
                    )
                    return
                df, daily, RATES, SOURCE = load(path, os.path.getmtime(path), DS["kind"])
                updated = pd.Timestamp(os.path.getmtime(path), unit="s", tz="UTC")
    except Exception as e:
        st.error(f"Couldn't load the data: {e}")
        return
    updated = updated.tz_convert("Asia/Amman") if pd.notna(updated) else None
    if "site" not in df.columns:                 # data cached by an older version of the app
        df = df.assign(site=df["source"].map({"autotrader_ca": "Autotrader",
                                              "dubizzle_ae": "Dubizzle"}).fillna(df["source"])
                       if "source" in df.columns else "DubiCars")
    last_scrape = df["last_seen_at"].max()

    # ------------------------------------------------------------------ header
    st.title(DS["title"])
    st.caption(f"{SOURCE} · last scrape {last_scrape:%d %b %Y, %H:%M} · data since "
               f"{df['first_seen_at'].min():%d %b %Y}"
               + (f" · file from {updated:%d %b %H:%M}" if updated is not None else ""))

    # ------------------------------------------------------------------ filters (side panel)
    sb = st.sidebar
    K = DS["kind"]
    sb.markdown("### Filters")
    df["model_t"] = df["model"].fillna("").astype(str).str.strip()
    markets = sorted(m for m in df["market"].dropna().unique() if m)
    sites = sorted(x for x in df["site"].dropna().unique() if x)
    statuses = sorted(df["ad_status"].dropna().unique(),
                      key=lambda x: (x != "Active", x != "Removed", x))
    filter_keys = [f"{K}_{n}" for n in ("site", "market", "make", "model", "year", "status", "km", "noprice", "changed")]
    if sb.button("✕ Clear filters", key=f"{K}_clear", width="stretch"):
        for fk in filter_keys:
            st.session_state.pop(fk, None)
        st.rerun()

    # status: starts on Active only (the cars for sale now)
    pick_status = sb.multiselect("Status", statuses,
                                 default=["Active"] if "Active" in statuses else None,
                                 key=f"{K}_status", placeholder="All statuses",
                                 help="Starts on Active = cars for sale now. Add Removed to see "
                                      "sold / taken-down ads too, or clear it for all.")
    # NEW: hide ads with no price ("price on request")
    hide_no_price = sb.checkbox("Hide cars without a price", key=f"{K}_noprice",
                                help="Leaves out ads that show 'price on request'.")
    only_changed = sb.checkbox("Only cars whose price changed", key=f"{K}_changed",
                               help="Shows only ads whose price moved (up or down) since the first scrape.")
    pick_site = sb.multiselect("Site", sites, key=f"{K}_site", placeholder="All sites",
                               help="Autotrader = Canada (autotrader.ca), Dubizzle = UAE") \
        if len(sites) > 1 else []
    pick_market = sb.multiselect("Market", markets, key=f"{K}_market", placeholder="All markets") \
        if len(markets) > 1 and len(sites) < 2 else []
    # Make -> Model: both filters use the cleaned vehicle names when available.
    sub = df[df["site"].isin(pick_site)] if pick_site else df
    sub = sub[sub["market"].isin(pick_market)] if pick_market else sub
    makes = sorted(m for m in sub["make"].dropna().unique() if str(m).strip())
    pick = sb.multiselect("Make", makes, key=f"{K}_make", placeholder="All makes",
                          help="Uses the cleaned Make name from the listings file when available.")
    if pick:
        sub = sub[sub["make"].isin(pick)]
    models = sorted(m for m in sub["model_t"].dropna().unique() if str(m).strip())
    pick_model = sb.multiselect("Model", models, key=f"{K}_model", placeholder="All models",
                                help="Models are narrowed to the selected Make above.")
    if pick_model:
        sub = sub[sub["model_t"].isin(pick_model)]
    years = sorted(int(y) for y in sub["year"].dropna().unique())
    pick_year = sb.multiselect("Year", years, key=f"{K}_year", placeholder="All years")
    # mileage: All / under 150 km / 150 km+  (Chinese-spec only)
    km_opts = ["All", f"Under {KM_CUT} km", f"{KM_CUT} km+"]
    pick_km = "All"
    if K == "dubicars" and "mileage_km" in df.columns:
        pick_km = sb.radio("Mileage", km_opts, key=f"{K}_km",
                           help=f"Under {KM_CUT} km = new or almost new cars. "
                                "Ads that show no km appear only under All.")

    sb.divider()
    CUR = sb.radio("Currency", DS["currencies"], horizontal=True, key=f"{K}_cur")
    if sb.button("↻ Refresh data", help="Reload the latest data from the configured API or fallback file",
                 key=f"{K}_refresh", width="stretch"):
        st.cache_data.clear()
        st.rerun()

    # ------------------------------------------------------------------ favourites (sidebar)
    fav_user = st.session_state["fav_user"]
    fav_error = None
    try:
        favs = load_favs(fav_user, K)
    except Exception as e:
        # Keep the market dashboard usable even when the optional Favorites
        # connection has not been configured yet.
        favs = set()
        fav_error = str(e)
    fav_df = df[favourite_mask(df, favs)].copy()
    sb.divider()
    sb.markdown(f"### ⭐ Favourites for {fav_user} ({len(fav_df)})")
    if fav_error:
        sb.warning("Favorites are temporarily unavailable. The car dashboard is still working. Check the favorites_gcp_service_account settings and Google Sheet sharing permissions.")
    elif fav_df.empty:
        sb.caption("No favourites saved for this user in this dataset yet. Add a car using the ⭐ button in its details.")
    else:
        sb.caption("Use the ⭐ Favorites only option above the Cars table to filter your saved cars.")

    # prices are stored in USD -> show in the chosen currency
    FX = RATES.get(CUR, 1.0)
    df = df.assign(price=df["price"] * FX)
    daily = daily.assign(price=daily["price"] * FX)
    # Keep an unfiltered copy for cross-website comparison. The comparison
    # must not accidentally hide one website because of the main sidebar.
    comparison_df = df.copy()
    comparison_daily = daily.copy()
    # each ad's first vs last price over its whole history (before any filter)
    span_px = daily.dropna(subset=["price"]).sort_values("day").groupby("_key")["price"].agg(["first", "last"])
    diff_px = span_px["last"] - span_px["first"]
    changed_keys = set(diff_px[diff_px.abs() > 0.5].index)
    flag_map = pd.Series("", index=diff_px.index)
    flag_map[diff_px < -0.5] = "⬇️ cheaper"
    flag_map[diff_px > 0.5] = "⬆️ pricier"
    df["price_flag"] = df["_key"].map(flag_map).fillna("")
    if pick_site:
        df = df[df["site"].isin(pick_site)]
    if pick_market:
        df = df[df["market"].isin(pick_market)]
    if pick:
        df = df[df["make"].isin(pick)]
    if pick_model:
        df = df[df["model_t"].isin(pick_model)]
    if pick_year:
        df = df[df["year"].isin(pick_year)]
    if pick_km != "All":
        km = _num(df["mileage_km"])
        df = df[(km < KM_CUT) if pick_km == km_opts[1] else (km >= KM_CUT)]
    if pick_status:
        df = df[df["ad_status"].isin(pick_status)]
    # NEW: drop ads without a real price (blank, NaN or 0)
    if hide_no_price:
        df = df[df["price"].notna() & (df["price"] > 0)]
    if only_changed:
        df = df[df["_key"].isin(changed_keys)]
    daily = daily[daily["_key"].isin(df["_key"])]
    if df.empty:
        st.warning("No cars match these filters.")
        return

    live = df                        # the cars in the chosen status(es) - Active by default
    status_txt = ("for sale now" if pick_status == ["Active"]
                  else "· " + " + ".join(pick_status) if pick_status else "· all statuses")
    grain = "M"                      # monthly view
    grain_txt = "month" if grain == "M" else "week"
    daily["period"] = daily["day"].dt.to_period(grain).dt.start_time

    # per ad: price in each period = its last price in that period
    per = daily.sort_values("day").groupby(["_key", "period"]).last().reset_index()
    periods = sorted(per["period"].unique())
    cur_p = periods[-1] if periods else None
    prev_p = periods[-2] if len(periods) > 1 else None


    def compare(by):
        """median price per group this period vs last period, only ads online in BOTH."""
        if prev_p is None:
            return pd.DataFrame()
        two = per[per["period"].isin([prev_p, cur_p])]
        both = two.groupby("_key")["period"].nunique()
        two = two[two["_key"].isin(both[both == 2].index)]
        t = two.pivot_table(index=by, columns="period", values="price", aggfunc="median")
        t.columns = ["before", "now"]
        t["change_pct"] = (t["now"] / t["before"] - 1) * 100
        return t.reset_index()


    ads_cmp = compare("_key")
    cut = int((ads_cmp["change_pct"] < -0.5).sum()) if len(ads_cmp) else 0
    rise = int((ads_cmp["change_pct"] > 0.5).sum()) if len(ads_cmp) else 0
    # typos like 1 -> 166,000 would wreck an average, so each ad's change is capped at ±50%
    avg_chg = ads_cmp["change_pct"].clip(-50, 50).mean() if len(ads_cmp) else None

    # ------------------------------------------------------------------ KPIs
    def money(v):
        if pd.isna(v):
            return "—"
        return f"{v / 1e6:,.2f}M {CUR}" if v >= 1e6 else f"{v / 1e3:,.1f}K {CUR}"


    k = st.columns(5)
    k[0].metric(f"Cars {status_txt}", f"{len(live):,}")
    med = live["price"].median()
    k[1].metric("Median price", money(med),
                help="The middle price: half the cars cost less, half cost more.")
    if avg_chg is None:
        k[2].metric(f"Prices vs last {grain_txt}", "—")
    else:
        word = "Up" if avg_chg > 0.05 else "Down" if avg_chg < -0.05 else "Flat"
        k[2].metric(f"Prices vs last {grain_txt}", word, f"{avg_chg:+.1f}%",
                    delta_color="inverse" if word != "Flat" else "off")
    k[3].metric("Cars that got cheaper", f"{cut:,}", f"{rise:,} got more expensive",
                delta_color="off")

    # ads online per week, by make, make + model, or individual car
    wk_by = st.radio(
        "Show weekly ads by",
        ["Make", "Make + Model"],
        index=1,
        horizontal=True,
        key=f"{K}_wk_by_v2"
    )
    wdf = daily.assign(week=daily["day"].dt.to_period("W").dt.start_time)

    # Keep Make and Model as separate columns so identical model names
    # from different manufacturers are never combined.
    group_cols = {
        "Make": ["make"],
        "Make + Model": ["make", "model"],
    }[wk_by]

    pv = wdf.groupby(group_cols + ["week"])["_key"].nunique().unstack("week", fill_value=0)
    if len(pv.columns):
        pv = pv.sort_values(pv.columns[-1], ascending=False)
        weeks = list(pv.columns)
        pv.columns = [f"{c:%d %b}" for c in weeks]
        if len(weeks) >= 2:
            pv["change"] = pv.iloc[:, -1] - pv.iloc[:, -2]
        pv = pv.reset_index()
        st.subheader(f"📅 Ads online per week — {wk_by}")
        st.dataframe(
            pv,
            hide_index=True,
            width="stretch",
            height=420,
            column_config={
                "make": "Make",
                "model": "Model",
                "car": "Car",
                "change": st.column_config.NumberColumn(
                    "Change (last vs previous week)", format="%+d"
                )
            }
        )
        st.caption("The latest week is up to today, so its count can still change.")

    rate_cur = CUR if CUR != "USD" else next(c for c in DS["currencies"] if c != "USD")
    pegged = rate_cur == "AED"
    if pegged:
        # The dashboard uses the agreed fixed conversion for AED everywhere.
        file_rate = PEG
        k[4].metric(
            "1 USD =", f"{PEG:.2f} AED", "UAE fixed peg",
            delta_color="off",
            help="Fixed AED conversion used throughout this dashboard: 1 USD = 3.67 AED."
        )
    else:
        file_rate = RATES.get(rate_cur, 1.0)
        lr = live_rate(rate_cur)
        if lr:
            rate, when, src = lr
            diff = (file_rate / rate - 1) * 100
            k[4].metric(
                "1 USD =", f"{file_rate:.4f}".rstrip("0").rstrip(".") + f" {rate_cur}",
                f"today {rate:.4f} ({diff:+.2f}%)", delta_color="off",
                help=f"Rate used in our data: {file_rate:.4f} {rate_cur}. "
                     + f"Market rate today from {src} ({when})."
            )
        else:
            k[4].metric(
                "1 USD =", f"{file_rate:.4f}".rstrip("0").rstrip(".") + f" {rate_cur}",
                "rate used in our data", delta_color="off",
                help="Today's market rate couldn't be loaded right now."
            )

    # ------------------------------------------------------------------ description search
    q = st.text_input("🔎 Search in the ad descriptions",
                      placeholder="e.g. warranty, full option, accident free, sunroof ...",
                      key=f"{DS['kind']}_search",
                      help='Finds cars whose description has ALL the words you type (any order, '
                           'not case-sensitive). Put words in "quotes" for an exact phrase, e.g. '
                           '"5 years". The filters above narrow it further.')
    if q.strip():
        desc = df["description"].fillna("").astype(str) if "description" in df.columns \
            else pd.Series("", index=df.index)
        if not desc.str.strip().any():
            st.info("This file has no ad descriptions yet - they come with the next daily scrape.")
        else:
            # words in any order; "quoted words" = that exact phrase
            words = [(a or b).lower() for a, b in re.findall(r'"([^"]+)"|(\S+)', q.strip())]
            words = [w for w in words if w]
            low = desc.str.lower()
            hit = pd.Series(True, index=df.index)
            for w in words:
                hit &= low.str.contains(w, regex=False)
            res = df[hit].copy()

            def snippet(text):
                t = str(text)
                i = t.lower().find(max(words, key=len))
                a, b = max(0, i - 90), min(len(t), i + 160)
                return ("…" if a else "") + t[a:b].replace("\n", " ") + ("…" if b < len(t) else "")
            res["found"] = desc[hit].map(snippet)
            res = res.sort_values(["ad_status", "last_seen_at"], ascending=[True, False])
            n_live = int((res["ad_status"] == "Active").sum())
            st.caption(f"**{len(res):,}** car(s) mention “{q.strip()}” · {n_live:,} still for sale")
            cols = [c for c in ["image_1", "site", "make", "model", "year", "trim", "seller_name", "price", "mileage_km",
                                "ad_status", "found", "url"] if c in res.columns
                    and not (c == "site" and len(sites) < 2)]
            st.dataframe(res[cols].head(500), hide_index=True, width="stretch", height=380,
                         column_config={
                             "image_1": st.column_config.ImageColumn("Photo", width="small"),
                             "site": "Site",
                             "car": "Car", "trim": "Trim", "seller_name": "Dealer",
                             "price": st.column_config.NumberColumn(f"Price ({CUR})", format="%d"),
                             "mileage_km": st.column_config.NumberColumn("km", format="%d"),
                             "ad_status": "Status",
                             "found": st.column_config.TextColumn("Description", width="large"),
                             "url": st.column_config.LinkColumn("Ad", display_text="open")})
            if len(res) > 500:
                st.caption("Showing the first 500 - add more words or filters to narrow it.")

    st.divider()

    # ------------------------------------------------------------------ price over time
    top_cars = live["car"].value_counts().head(TOP_N).index.tolist()
    c1, c2 = st.columns([3, 2], gap="large")
    with c1:
        st.subheader(f"Price per {grain_txt} — most listed cars")
        chosen = st.multiselect("Cars", sorted(df["car"].unique()), default=top_cars[:5],
                                key=f"{DS['kind']}_cars_{'|'.join(pick + pick_model + [str(y) for y in pick_year] + pick_market + pick_site + [pick_km] + pick_status)}",
                                label_visibility="collapsed")
        line = per[per["car"].isin(chosen)].groupby(["period", "car"])["price"]\
            .median().reset_index()
        if line.empty:
            st.info("Pick a car above.")
        else:
            fig = px.line(line, x="period", y="price", color="car", markers=True)
            fig.update_layout(height=420, margin=dict(l=0, r=0, t=10, b=0), legend_title=None,
                              legend=dict(orientation="h", y=-0.15), hovermode="x unified")
            fig.update_xaxes(title=None, tickformat="%d %b" if grain == "W" else "%b %Y",
                             dtick=None if grain == "W" else "M1")
            fig.update_yaxes(title=CUR, tickformat=",.0f")
            st.plotly_chart(fig, width="stretch")
        st.caption(f"Each point = the car's median price that month in {CUR} (each ad's last "
                   "price in the month). The current month is month-to-date.")

    with c2:
        st.subheader(f"Top {TOP_N} cars: median price before vs now ({CUR})")
        t = compare("car")
        t = t[t["car"].isin(top_cars)] if len(t) else t
        if t.empty:
            st.info(f"Needs 2 {grain_txt}s of data.")
        else:
            t["ads"] = t["car"].map(live["car"].value_counts())
            t = t.sort_values("ads", ascending=False)
            t[" "] = t["change_pct"].map(lambda x: "⬆️" if x > 0.5 else "⬇️" if x < -0.5 else "➖")
            bl = f"{prev_p:%b}" if grain == "M" else f"wk {prev_p:%d %b}"
            nl = f"{cur_p:%b}" if grain == "M" else f"wk {cur_p:%d %b}"
            st.dataframe(t[["car", "ads", "before", "now", "change_pct", " "]],
                         hide_index=True, width="stretch", height=420,
                         column_config={
                             "car": "Car", "ads": "Ads",
                             "before": st.column_config.NumberColumn(bl, format="%d"),
                             "now": st.column_config.NumberColumn(nl, format="%d"),
                             "change_pct": st.column_config.NumberColumn("Change", format="%+.1f%%")})

    st.divider()

    # ------------------------------------------------------------------ most listed
    c3, c4 = st.columns(2, gap="large")
    with c3:
        st.subheader("Most listed cars")
        m = live["car"].value_counts().head(TOP_N).rename_axis("car").reset_index(name="ads")
        fig = px.bar(m, x="ads", y="car", orientation="h", text="ads")
        fig.update_layout(height=380, margin=dict(l=0, r=0, t=10, b=0))
        fig.update_yaxes(categoryorder="total ascending", title=None)
        fig.update_xaxes(title=None, showticklabels=False)
        st.plotly_chart(fig, width="stretch")
    with c4:
        st.subheader("Top dealers")
        d = live[live["seller_name"] != ""]["seller_name"].value_counts().head(TOP_N)\
            .rename_axis("dealer").reset_index(name="ads")
        fig = px.bar(d, x="ads", y="dealer", orientation="h", text="ads",
                     color_discrete_sequence=["#5b6c8f"])
        fig.update_layout(height=380, margin=dict(l=0, r=0, t=10, b=0))
        fig.update_yaxes(categoryorder="total ascending", title=None)
        fig.update_xaxes(title=None, showticklabels=False)
        st.plotly_chart(fig, width="stretch")

    # ------------------------------------------------------------------ car list + details
    st.divider()
    st.subheader("🚘 Cars — click a row to see its details")
    table_view = st.radio(
        "Show in this table",
        ["All cars", "⭐ Favorites only"],
        horizontal=True,
        key=f"{K}_{fav_user}_cars_table_view",
    )
    cars = df.sort_values(["last_seen_at", "first_seen_at"], ascending=False).copy()
    if table_view == "⭐ Favorites only":
        cars = cars[favourite_mask(cars, favs)].copy()
        if cars.empty:
            st.info("No saved favourites match the current filters. Change the filters above or add a car using the ⭐ button.")
    if "days_online" not in cars.columns:
        cars["days_online"] = (cars["last_seen_at"] - cars["first_seen_at"]).dt.days
    MAX_ROWS = 3000
    list_cols = [c for c in ["image_1", "site", "make", "model", "year", "trim", "Variant", "mileage_km", "price", "seller_name",
                             "city", "market", "ad_status", "price_flag", "first_seen_at", "days_online", "url"]
                 if c in cars.columns and not (c in ("market", "site") and len(sites) < 2)]
    table_cfg = {
        "image_1": st.column_config.ImageColumn("Photo", width="small"),
        "make": "Make", "model": "Model",
        "year": st.column_config.NumberColumn("Year", format="%d"),
        "trim": "Trim", "Variant": "Variant", "seller_name": "Dealer", "city": "City",
        "market": "Market", "ad_status": "Status", "site": "Site",
        "price_flag": "Price change",
        "mileage_km": st.column_config.NumberColumn("km", format="%d"),
        "price": st.column_config.NumberColumn(f"Price ({CUR})", format="%d"),
        "first_seen_at": st.column_config.DateColumn("First seen", format="DD MMM YYYY"),
        "days_online": st.column_config.NumberColumn("Days online"),
        "url": st.column_config.LinkColumn("Ad", display_text="open")}
    shown = cars.head(MAX_ROWS).reset_index(drop=True)
    try:
        ev = st.dataframe(shown[list_cols], hide_index=True, width="stretch", height=420,
                          column_config=table_cfg, on_select="rerun",
                          selection_mode="single-row", key=f"{DS['kind']}_cars_table")
        sel = ev.selection.rows if ev is not None else []
    except TypeError:                                   # older Streamlit: no row clicks
        st.dataframe(shown[list_cols], hide_index=True, width="stretch", height=420,
                     column_config=table_cfg)
        sel = []
    st.caption(f"{len(cars):,} car(s) with the filters above"
               + (f" - showing the latest {MAX_ROWS:,}" if len(cars) > MAX_ROWS else "")
               + ". Click the box at the start of a row to open the car.")

    if sel:
        car = shown.iloc[sel[0]]
        with st.container(border=True):
            imgs = [car.get(c) for c in ("image_1", "image_2", "image_3")]
            imgs = [u for u in imgs if isinstance(u, str) and u.startswith("http")]
            t1, t2 = st.columns([1.2, 2], gap="large")
            with t1:
                if imgs:
                    st.image(imgs[0], width="stretch")
                    if len(imgs) > 1:
                        for col, u in zip(st.columns(len(imgs) - 1), imgs[1:]):
                            col.image(u, width="stretch")
                else:
                    st.info("No photo for this ad.")
                if isinstance(car.get("url"), str):
                    st.link_button("Open the ad on the site ↗", car["url"], width="stretch")
            with t2:
                is_fav = (car["_key"] in favs or str(car.get("_legacy_key", "") or "") in favs)
                if st.button("⭐ Remove from favourites" if is_fav else "⭐ Add to favourites",
                             key=f"{K}_{fav_user}_togfav"):
                    try:
                        save_fav(fav_user, K, car, add=not is_fav)
                        if not is_fav:
                            try:
                                send_favorite_email(fav_user, car, CUR)
                                st.session_state["fav_email_notice"] = f"Confirmation email sent to {fav_user}."
                            except Exception as email_error:
                                st.session_state["fav_email_notice"] = (
                                    f"Car saved, but the confirmation email could not be sent: {email_error}"
                                )
                        else:
                            st.session_state["fav_email_notice"] = "Car removed from Favorites."
                        st.rerun()
                    except Exception as e:
                        st.error(f"Couldn't update favourite ({type(e).__name__}): {e!r}")
                        st.exception(e)
                st.markdown(f"### {car['car']}" + (f" · {car['trim']}" if isinstance(car.get('trim'), str)
                                                    and car['trim'] else ""))
                p = car.get("price")
                st.markdown(f"**{money(p) if pd.notna(p) else 'Price on request'}** · "
                            f"{car.get('ad_status', '')}")
                facts = [("Make", "make"), ("Model", "model"), ("Year", "year"),
                         ("Condition", "condition"), ("km", "mileage_km"),
                         ("Specs", "regional_specs"), ("Body", "body_type"), ("Fuel", "fuel_type"),
                         ("Gearbox", "transmission"), ("Drive", "drivetrain"),
                         ("Engine", "engine_band"), ("Cylinders", "cylinders"),
                         ("Horsepower", "horsepower"), ("Doors", "doors"), ("Seats", "seats"),
                         ("Colour", "exterior_colour"), ("Interior", "interior_colour"),
                         ("Dealer", "seller_name"), ("Seller type", "seller_type"),
                         ("City", "city"), ("Site", "site"), ("Market", "market"),
                         ("First seen", "first_seen_at"), ("Last seen", "last_seen_at"),
                         ("Days online", "days_online"), ("Removed on", "removed_at"),
                         ("Price changes", "price_change_count"), ("Note", "note")]
                def fmt(v):
                    if isinstance(v, pd.Timestamp):
                        return f"{v:%d %b %Y}"
                    if isinstance(v, float) and v.is_integer():
                        return f"{int(v):,}"
                    return str(v)
                rows = [(lab, str(int(car[c])) if c == "year" else fmt(car[c])) for lab, c in facts
                        if c in car.index and pd.notna(car[c]) and str(car[c]).strip() not in ("", "nan")]
                half = (len(rows) + 1) // 2
                for col, part in zip(st.columns(2), (rows[:half], rows[half:])):
                    col.markdown("\n".join(f"- **{a}:** {b}" for a, b in part))
            hp = daily[daily["_key"] == car["_key"]].dropna(subset=["price"])
            if hp["price"].nunique() > 1:
                fig = px.line(hp, x="day", y="price", markers=False)
                fig.update_layout(height=220, margin=dict(l=0, r=0, t=30, b=0),
                                  title=f"Price history ({CUR})")
                fig.update_xaxes(title=None)
                fig.update_yaxes(title=None, tickformat=",.0f")
                st.plotly_chart(fig, width="stretch")
            elif len(hp):
                st.caption(f"Price has not changed since {hp['day'].min():%d %b %Y}.")
            desc = car.get("description")
            if isinstance(desc, str) and desc.strip():
                with st.expander("Description", expanded=True):
                    st.write(desc)
            else:
                st.caption("No description for this ad yet.")

    # Favourites are shown through the All cars / Favorites only selector
    # above the main Cars table, so the dashboard keeps a single listings table.

    # ------------------------------------------------------------------ price changes per ad
    def last_changes(daily, df):
        """per ad: its last price change - old price, since when, changed on, days at each price"""
        d = daily.dropna(subset=["price"]).sort_values(["_key", "day"])[["_key", "day", "price"]]
        if d.empty:
            return pd.DataFrame()
        prev = d.groupby("_key")["price"].shift()
        d["new_run"] = prev.isna() | ((d["price"] - prev).abs() > 0.5)
        d["run"] = d.groupby("_key")["new_run"].cumsum()
        runs = d.groupby(["_key", "run"]).agg(price=("price", "first"),
                                              start=("day", "min"), end=("day", "max")).reset_index()
        n = runs.groupby("_key")["run"].transform("max")
        runs = runs[n >= 2]
        if runs.empty:
            return pd.DataFrame()
        last = runs.groupby("_key").tail(2)
        old = last.groupby("_key").head(1).set_index("_key")
        new = last.groupby("_key").tail(1).set_index("_key")
        first_seen = df.set_index("_key")["first_seen_at"].dt.normalize()
        out = pd.DataFrame({
            "old_price": old["price"],
            "since": pd.concat([old["start"], first_seen.reindex(old.index)], axis=1).min(axis=1)
                     .where(old["run"] == 1, old["start"]),
            "changed_on": new["start"],
            "new_price": new["price"],
            "last_seen": new["end"],
            "changes": runs.groupby("_key")["run"].max() - 1,
        })
        out["days_at_old_price"] = (out["changed_on"] - out["since"]).dt.days
        out["days_at_new_price"] = (out["last_seen"] - out["changed_on"]).dt.days
        out["change_pct"] = (out["new_price"] / out["old_price"] - 1) * 100
        return out.reset_index()


    with st.expander("Price changes per ad: old price, since when, when it changed", expanded=False):
        lc = last_changes(daily, df)
        if lc.empty:
            st.info("No ad has changed its price yet.")
        else:
            vehicle_cols = [
                c for c in ["year", "make", "model", "trim"]
                if c in df.columns
            ]
            cols = ["_key"] + vehicle_cols + ["site", "seller_name"] + (["url"] if "url" in df.columns else [])
            lc = lc.merge(df[cols], on="_key")
            o1, o2 = st.columns([2, 1])
            order = o1.radio("Sort by", ["Most recent change", "Biggest change %", "Longest at old price"],
                             key=f"{DS['kind']}_sort",
                             horizontal=True)
            direction = o2.radio("Show", ["All", "⬇️ cheaper", "⬆️ pricier"], horizontal=True,
                                 key=f"{DS['kind']}_show")
            if direction == "⬇️ cheaper":
                lc = lc[lc["change_pct"] < 0]
            elif direction == "⬆️ pricier":
                lc = lc[lc["change_pct"] > 0]
            if order == "Most recent change":
                lc = lc.sort_values("changed_on", ascending=False)
            elif order == "Biggest change %":
                lc = lc.reindex(lc["change_pct"].abs().sort_values(ascending=False).index)
            else:
                lc = lc.sort_values("days_at_old_price", ascending=False)
            show = [c for c in ["year", "make", "model", "trim"] if c in lc.columns]
            show += (["site"] if len(sites) > 1 else []) + [
                "seller_name", "old_price", "since", "changed_on", "days_at_old_price",
                "new_price", "days_at_new_price", "change_pct", "changes"
            ] + (["url"] if "url" in lc.columns else [])
            st.caption(f"{len(lc):,} ads changed price. Dates are scrape dates: 'changed on' is the first "
                       "scrape that saw the new price. Days at new price = until the ad was last seen.")
            st.dataframe(lc[show], hide_index=True, width="stretch", height=420,
                         column_config={
                             "year": st.column_config.NumberColumn("Year", format="%d"),
                             "make": "Make", "model": "Model", "trim": "Trim",
                             "site": "Site", "seller_name": "Dealer",
                             "old_price": st.column_config.NumberColumn(f"Old price ({CUR})", format="%d"),
                             "since": st.column_config.DateColumn("Since", format="DD MMM YYYY"),
                             "changed_on": st.column_config.DateColumn("Changed on", format="DD MMM YYYY"),
                             "days_at_old_price": st.column_config.NumberColumn("Days at old price"),
                             "new_price": st.column_config.NumberColumn(f"New price ({CUR})", format="%d"),
                             "days_at_new_price": st.column_config.NumberColumn("Days at new price"),
                             "change_pct": st.column_config.NumberColumn("Change", format="%+.1f%%"),
                             "changes": st.column_config.NumberColumn("Changes", help="How many times this ad changed price"),
                             "url": st.column_config.LinkColumn("Ad", display_text="open")})

    # ------------------------------------------------------------------ model-level comparison (kept at the bottom of the dashboard)
    render_model_comparison(comparison_df, comparison_daily, K, CUR)


# which dataset: picked at the top of the side panel (its filters show under it)
choice = st.sidebar.radio("Dashboard", list(DATASETS), key="dataset")
st.sidebar.divider()
st.sidebar.markdown("### 👤 Favourite user")
st.sidebar.selectbox("Choose your email", FAV_USERS, key="fav_user")
st.sidebar.divider()
render(DATASETS[choice])
