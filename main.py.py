import os
import asyncio
import uuid
import sqlite3
import urllib.parse
import json
import hmac
import hashlib
import io
import time
import copy
import re
from threading import Thread
from flask import Flask, request
import httpx

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# =========================================================
# ASHRAF X STORE — Render-ready Telegram Store Bot
# =========================================================
# IMPORTANT:
# - Put secrets in Render Environment Variables.
# - This version NEVER creates a fake key when the API fails.
# - Razorpay Dynamic UPI QR + payment.captured webhook + fast QR polling + safety-net reconciliation are included.
# - A real VTX key is generated only after payment is verified.
# =========================================================

app = Flask("health")

# Set by post_init/main thread so the Flask webhook can safely hand off
# fulfillment to the Telegram bot event loop.
TELEGRAM_APPLICATION = None
TELEGRAM_LOOP = None
RAZORPAY_FULFILLMENT_LOCKS = {}

@app.route("/")
def home():
    return "ASHRAF X STORE bot is running."

@app.route("/razorpay/webhook", methods=["POST"])
def razorpay_webhook():
    raw_body = request.get_data()
    signature = request.headers.get("X-Razorpay-Signature", "")

    if not RAZORPAY_WEBHOOK_SECRET:
        return "Webhook secret not configured", 503

    expected = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode(),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        return "Invalid signature", 400

    try:
        payload = request.get_json(force=True)
        event = str(payload.get("event", "")).lower()

        # Razorpay can notify QR payments through qr_code.credited. Some
        # accounts also expose payment.captured. Support both paths; the
        # fulfillment function still re-checks Razorpay server-side for the
        # exact QR + exact amount before issuing a key.
        entity = (
            payload.get("payload", {})
            .get("qr_code", {})
            .get("entity", {})
        )
        qr_id = str(entity.get("id", "")).strip()

        if TELEGRAM_APPLICATION and TELEGRAM_LOOP:
            if event == "qr_code.credited" and qr_id:
                # Start immediately, then retry automatically because Razorpay
                # may expose the captured payment in the QR-payments endpoint
                # a moment after the webhook itself arrives.
                asyncio.run_coroutine_threadsafe(
                    handle_razorpay_qr_credited(qr_id),
                    TELEGRAM_LOOP,
                )
                asyncio.run_coroutine_threadsafe(
                    automatic_razorpay_qr_retry(qr_id),
                    TELEGRAM_LOOP,
                )
            elif event == "payment.captured":
                # Payment.captured is a global trigger in this integration;
                # reconciliation independently verifies each pending QR.
                asyncio.run_coroutine_threadsafe(
                    reconcile_all_razorpay_payments(),
                    TELEGRAM_LOOP,
                )

        return "OK", 200
    except Exception as exc:
        print(f"[RAZORPAY WEBHOOK ERROR] {exc}", flush=True)
        return "Bad Request", 400

def run_flask():
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, use_reloader=False)

def keep_alive():
    t = Thread(target=run_flask, daemon=True)
    t.start()


# ---------------- CONFIG ----------------

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API_TOKEN = os.getenv("API_TOKEN", "").strip()
BASE_URL = os.getenv(
    "BASE_URL",
    "https://worker-production-d004.up.railway.app/api/v1"
).rstrip("/")

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ADMIN_DM_USERNAME = os.getenv("ADMIN_DM_USERNAME", "ashraf078").lstrip("@")
DATABASE_FILE = os.getenv("DATABASE_FILE", "store_database.db")
DEFAULT_UPI_ID = os.getenv("UPI_ID", "").strip()

# ---------------- UI / BRANDING ----------------
FILES_SETUP_URL = "https://t.me/ashrafcreator00"
SHARE_URL = "https://t.me/share/url?url=https%3A%2F%2Ft.me%2Fashrafcreator&text=Check%20out%20ASHRAF%20X%20STORE"
KEY_ICON = "🔑"
SHOP_ICON = "🛒"
WALLET_ICON = "💰"
ORDERS_ICON = "📋"
PROFILE_ICON = "👤"
HELP_ICON = "💬"
BACK_ICON = "‹"
FAMGATEWAY_API_KEY = os.getenv("FAMGATEWAY_API_KEY", "").strip()
FAMGATEWAY_BASE_URL = "https://famgateway.in"

# ---------------- RAZORPAY DYNAMIC UPI QR ----------------
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
RAZORPAY_BASE_URL = "https://api.razorpay.com/v1"

# Only products/variants confirmed in the supplied VTX JSON are loaded in this build.
# Selling prices use a 100% markup over the supplied reseller cost (Cost × 2).
# The admin panel can edit individual plan prices when needed.
# INR prices are rounded to the nearest rupee for customer-facing UPI amounts.
STORE_PRODUCTS = {'Drip Client - Non Root': {'product_id': 1, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 1, 'cost_usd': 0.13, 'usd': 0.26, 'inr': 26, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 2, 'cost_usd': 0.33, 'usd': 0.66, 'inr': 66, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 3, 'cost_usd': 0.72, 'usd': 1.44, 'inr': 144, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '15d', 'duration': '15 Days', 'variant_id': 4, 'cost_usd': 1.25, 'usd': 2.5, 'inr': 250, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 5, 'cost_usd': 1.48, 'usd': 2.96, 'inr': 296, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Drip Client - Root': {'product_id': 2, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 6, 'cost_usd': 0.14, 'usd': 0.28, 'inr': 28, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 7, 'cost_usd': 0.72, 'usd': 1.44, 'inr': 144, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 8, 'cost_usd': 1.4, 'usd': 2.8, 'inr': 280, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, '[ iOS ] Gbox Esign Certificate': {'product_id': 5, 'plans': [{'code': '365d30dwarranty', 'duration': '365 Days [30 Day Warranty]', 'variant_id': 15, 'cost_usd': 3.51, 'usd': 7.02, 'inr': 702, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, '[ iOS ] Gbox Official Certificate': {'product_id': 13, 'plans': [{'code': '365d', 'duration': '365 Days', 'variant_id': 40, 'cost_usd': 6.5, 'usd': 13.0, 'inr': 1300, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Prime Hook - Non Root': {'product_id': 16, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 47, 'cost_usd': 0.2, 'usd': 0.4, 'inr': 40, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 48, 'cost_usd': 0.38, 'usd': 0.76, 'inr': 76, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 49, 'cost_usd': 0.78, 'usd': 1.56, 'inr': 156, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '10d', 'duration': '10 Days', 'variant_id': 50, 'cost_usd': 1.15, 'usd': 2.3, 'inr': 230, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Proxy Drip Client - Non Root': {'product_id': 36, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 110, 'cost_usd': 0.15, 'usd': 0.3, 'inr': 30, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 111, 'cost_usd': 0.35, 'usd': 0.7, 'inr': 70, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 112, 'cost_usd': 0.8, 'usd': 1.6, 'inr': 160, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 113, 'cost_usd': 1.31, 'usd': 2.62, 'inr': 262, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Pubg Zulo ApkMod [Non Root]': {'product_id': 44, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 141, 'cost_usd': 0.5, 'usd': 1.0, 'inr': 100, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 142, 'cost_usd': 1.52, 'usd': 3.04, 'inr': 304, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 143, 'cost_usd': 3.1, 'usd': 6.2, 'inr': 620, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Moba Legends Fluorite iOS': {'product_id': 46, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 146, 'cost_usd': 2.2, 'usd': 4.4, 'inr': 440, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 147, 'cost_usd': 6.5, 'usd': 13.0, 'inr': 1300, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 148, 'cost_usd': 12.0, 'usd': 24.0, 'inr': 2400, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Cloud Call Of Duty iOS': {'product_id': 49, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 155, 'cost_usd': 1.12, 'usd': 2.24, 'inr': 224, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 156, 'cost_usd': 4.45, 'usd': 8.9, 'inr': 890, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 157, 'cost_usd': 10.0, 'usd': 20.0, 'inr': 2000, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Silent Cheats Root - Safe': {'product_id': 52, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 164, 'cost_usd': 0.28, 'usd': 0.56, 'inr': 56, 'markup_pct': 100, 'stock': 391, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 165, 'cost_usd': 0.72, 'usd': 1.44, 'inr': 144, 'markup_pct': 100, 'stock': 239, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 166, 'cost_usd': 1.44, 'usd': 2.88, 'inr': 288, 'markup_pct': 100, 'stock': 204, 'vtx_managed': True}, {'code': '14d', 'duration': '14 Days', 'variant_id': 167, 'cost_usd': 2.89, 'usd': 5.78, 'inr': 578, 'markup_pct': 100, 'stock': 182, 'vtx_managed': True}, {'code': '28d', 'duration': '28 Days', 'variant_id': 168, 'cost_usd': 5.77, 'usd': 11.54, 'inr': 1154, 'markup_pct': 100, 'stock': 86, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Silent Cheats Root - Brutal': {'product_id': 53, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 169, 'cost_usd': 0.26, 'usd': 0.52, 'inr': 52, 'markup_pct': 100, 'stock': 202, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 170, 'cost_usd': 0.7, 'usd': 1.4, 'inr': 140, 'markup_pct': 100, 'stock': 79, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 171, 'cost_usd': 1.4, 'usd': 2.8, 'inr': 280, 'markup_pct': 100, 'stock': 27, 'vtx_managed': True}, {'code': '14d', 'duration': '14 Days', 'variant_id': 172, 'cost_usd': 2.88, 'usd': 5.76, 'inr': 576, 'markup_pct': 100, 'stock': 48, 'vtx_managed': True}, {'code': '28d', 'duration': '28 Days', 'variant_id': 173, 'cost_usd': 5.77, 'usd': 11.54, 'inr': 1154, 'markup_pct': 100, 'stock': 49, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Silent Cheats ApkMod [Non Root] #54': {'product_id': 54, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 174, 'cost_usd': 0.27, 'usd': 0.54, 'inr': 54, 'markup_pct': 100, 'stock': 18, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 175, 'cost_usd': 1.38, 'usd': 2.76, 'inr': 276, 'markup_pct': 100, 'stock': 13, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Rapid Core - Root': {'product_id': 57, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 190, 'cost_usd': 0.1, 'usd': 0.2, 'inr': 20, 'markup_pct': 100, 'stock': 248, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 191, 'cost_usd': 0.3, 'usd': 0.6, 'inr': 60, 'markup_pct': 100, 'stock': 277, 'vtx_managed': True}, {'code': '14d', 'duration': '14 Days', 'variant_id': 192, 'cost_usd': 0.6, 'usd': 1.2, 'inr': 120, 'markup_pct': 100, 'stock': 178, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 193, 'cost_usd': 1.0, 'usd': 2.0, 'inr': 200, 'markup_pct': 100, 'stock': 188, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Silent Cheats ApkMod [Non Root]': {'product_id': 58, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 194, 'cost_usd': 0.27, 'usd': 0.54, 'inr': 54, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 195, 'cost_usd': 0.68, 'usd': 1.36, 'inr': 136, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 196, 'cost_usd': 1.38, 'usd': 2.76, 'inr': 276, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '15d', 'duration': '15 Days', 'variant_id': 197, 'cost_usd': 2.89, 'usd': 5.78, 'inr': 578, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 198, 'cost_usd': 4.6, 'usd': 9.2, 'inr': 920, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Rapid Core Streamer - Root': {'product_id': 61, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 202, 'cost_usd': 0.1, 'usd': 0.2, 'inr': 20, 'markup_pct': 100, 'stock': 17, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 203, 'cost_usd': 0.3, 'usd': 0.6, 'inr': 60, 'markup_pct': 100, 'stock': 40, 'vtx_managed': True}, {'code': '14d', 'duration': '14 Days', 'variant_id': 204, 'cost_usd': 0.6, 'usd': 1.2, 'inr': 120, 'markup_pct': 100, 'stock': 43, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 205, 'cost_usd': 0.8, 'usd': 1.6, 'inr': 160, 'markup_pct': 100, 'stock': 18, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'BalaMod Android [Non Root]': {'product_id': 68, 'plans': [{'code': '1h', 'duration': '1 Hours', 'variant_id': 223, 'cost_usd': 0.15, 'usd': 0.3, 'inr': 30, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3h', 'duration': '3 Hours', 'variant_id': 224, 'cost_usd': 0.26, 'usd': 0.52, 'inr': 52, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '6h', 'duration': '6 Hours', 'variant_id': 225, 'cost_usd': 0.6, 'usd': 1.2, 'inr': 120, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '12h', 'duration': '12 Hours', 'variant_id': 226, 'cost_usd': 1.06, 'usd': 2.12, 'inr': 212, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Days', 'variant_id': 227, 'cost_usd': 2.0, 'usd': 4.0, 'inr': 400, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '2d', 'duration': '2 Days', 'variant_id': 228, 'cost_usd': 3.3, 'usd': 6.6, 'inr': 660, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 229, 'cost_usd': 7.2, 'usd': 14.4, 'inr': 1440, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 230, 'cost_usd': 18.0, 'usd': 36.0, 'inr': 3600, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'description': 'How To Buy guide is available in the store setup/tutorial flow.', 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'ABCD Panel ApkMod [Non Root]': {'product_id': 69, 'plans': [{'code': '12h', 'duration': '12 Hours', 'variant_id': 231, 'cost_usd': 0.06, 'usd': 0.12, 'inr': 12, 'markup_pct': 100, 'stock': 418, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 232, 'cost_usd': 0.15, 'usd': 0.3, 'inr': 30, 'markup_pct': 100, 'stock': 353, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 233, 'cost_usd': 0.38, 'usd': 0.76, 'inr': 76, 'markup_pct': 100, 'stock': 234, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 234, 'cost_usd': 0.6, 'usd': 1.2, 'inr': 120, 'markup_pct': 100, 'stock': 108, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Unseen Mods - Root': {'product_id': 71, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 238, 'cost_usd': 0.25, 'usd': 0.5, 'inr': 50, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 239, 'cost_usd': 0.75, 'usd': 1.5, 'inr': 150, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 240, 'cost_usd': 1.5, 'usd': 3.0, 'inr': 300, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Proxy Silent cheats [Non Root]': {'product_id': 76, 'plans': [{'code': '1h', 'duration': '1 Hour', 'variant_id': 255, 'cost_usd': 0.6, 'usd': 1.2, 'inr': 120, 'markup_pct': 100, 'stock': 286, 'vtx_managed': True}, {'code': '3h', 'duration': '3 Hours', 'variant_id': 256, 'cost_usd': 0.13, 'usd': 0.26, 'inr': 26, 'markup_pct': 100, 'stock': 213, 'vtx_managed': True}, {'code': '6h', 'duration': '6 Hours', 'variant_id': 257, 'cost_usd': 0.23, 'usd': 0.46, 'inr': 46, 'markup_pct': 100, 'stock': 186, 'vtx_managed': True}, {'code': '12h', 'duration': '12 Hours', 'variant_id': 258, 'cost_usd': 0.5, 'usd': 1.0, 'inr': 100, 'markup_pct': 100, 'stock': 193, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 259, 'cost_usd': 0.8, 'usd': 1.6, 'inr': 160, 'markup_pct': 100, 'stock': 198, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Hex Blade - Root': {'product_id': 77, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 260, 'cost_usd': 0.25, 'usd': 0.5, 'inr': 50, 'markup_pct': 100, 'stock': 77, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 261, 'cost_usd': 0.5, 'usd': 1.0, 'inr': 100, 'markup_pct': 100, 'stock': 35, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 262, 'cost_usd': 0.89, 'usd': 1.78, 'inr': 178, 'markup_pct': 100, 'stock': 17, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Crack Master - Root': {'product_id': 79, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 268, 'cost_usd': 0.25, 'usd': 0.5, 'inr': 50, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 269, 'cost_usd': 0.59, 'usd': 1.18, 'inr': 118, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 270, 'cost_usd': 1.0, 'usd': 2.0, 'inr': 200, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 271, 'cost_usd': 2.0, 'usd': 4.0, 'inr': 400, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Drip Wire [Non Root] + iOS': {'product_id': 80, 'plans': [{'code': '6h', 'duration': '6 Hours', 'variant_id': 272, 'cost_usd': 0.13, 'usd': 0.26, 'inr': 26, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '12h', 'duration': '12 Hours', 'variant_id': 273, 'cost_usd': 0.19, 'usd': 0.38, 'inr': 38, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 274, 'cost_usd': 0.3, 'usd': 0.6, 'inr': 60, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 275, 'cost_usd': 1.0, 'usd': 2.0, 'inr': 200, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'ABCD Wire [Non Root]': {'product_id': 82, 'plans': [{'code': '12h', 'duration': '12 Hours', 'variant_id': 280, 'cost_usd': 0.06, 'usd': 0.12, 'inr': 12, 'markup_pct': 100, 'stock': 79, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 281, 'cost_usd': 0.15, 'usd': 0.3, 'inr': 30, 'markup_pct': 100, 'stock': 173, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 282, 'cost_usd': 0.3, 'usd': 0.6, 'inr': 60, 'markup_pct': 100, 'stock': 89, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 283, 'cost_usd': 0.5, 'usd': 1.0, 'inr': 100, 'markup_pct': 100, 'stock': 38, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Z-REX ApkMod [Non Root]': {'product_id': 83, 'plans': [{'code': '1d', 'duration': '1 Days', 'variant_id': 284, 'cost_usd': 0.08, 'usd': 0.16, 'inr': 16, 'markup_pct': 100, 'stock': 23, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 285, 'cost_usd': 0.15, 'usd': 0.3, 'inr': 30, 'markup_pct': 100, 'stock': 76, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 286, 'cost_usd': 0.4, 'usd': 0.8, 'inr': 80, 'markup_pct': 100, 'stock': 187, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Xyz Cheats [Non Root]': {'product_id': 84, 'plans': [{'code': '1h', 'duration': '1 hours', 'variant_id': 287, 'cost_usd': 0.08, 'usd': 0.16, 'inr': 16, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '2h', 'duration': '2 Hours', 'variant_id': 288, 'cost_usd': 0.16, 'usd': 0.32, 'inr': 32, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '4h', 'duration': '4 Hours', 'variant_id': 289, 'cost_usd': 0.25, 'usd': 0.5, 'inr': 50, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '6h', 'duration': '6 Hours', 'variant_id': 290, 'cost_usd': 0.48, 'usd': 0.96, 'inr': 96, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '12h', 'duration': '12 Hours', 'variant_id': 291, 'cost_usd': 0.8, 'usd': 1.6, 'inr': 160, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 292, 'cost_usd': 1.3, 'usd': 2.6, 'inr': 260, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 293, 'cost_usd': 2.0, 'usd': 4.0, 'inr': 400, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Delta Proxy iOS': {'product_id': 87, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 297, 'cost_usd': 0.17, 'usd': 0.34, 'inr': 34, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 298, 'cost_usd': 0.8, 'usd': 1.6, 'inr': 160, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 299, 'cost_usd': 1.6, 'usd': 3.2, 'inr': 320, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'TrollModz [Non Root] + iOS': {'product_id': 88, 'plans': [{'code': '12h', 'duration': '12 Hours', 'variant_id': 309, 'cost_usd': 0.35, 'usd': 0.7, 'inr': 70, 'markup_pct': 100, 'stock': 53, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 310, 'cost_usd': 0.7, 'usd': 1.4, 'inr': 140, 'markup_pct': 100, 'stock': 59, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 311, 'cost_usd': 1.6, 'usd': 3.2, 'inr': 320, 'markup_pct': 100, 'stock': 5, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}, 'Br Mode Silent Aim - PC': {'product_id': 11, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 34, 'cost_usd': 0.3, 'usd': 0.6, 'inr': 60, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '10d', 'duration': '10 Days', 'variant_id': 35, 'cost_usd': 0.99, 'usd': 1.98, 'inr': 198, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 36, 'cost_usd': 1.7, 'usd': 3.4, 'inr': 340, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Fluoride 8BP iOS': {'product_id': 33, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 101, 'cost_usd': 8.5, 'usd': 17.0, 'inr': 1700, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 102, 'cost_usd': 4.2, 'usd': 8.4, 'inr': 840, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '31d', 'duration': '31 Days', 'variant_id': 103, 'cost_usd': 8.0, 'usd': 16.0, 'inr': 1600, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], 'vtx_managed': True, 'vtx_unavailable': False, '_vtx_retired_plans': []}, 'Migul - Monite Pro iOS India': {'product_id': 90, 'plans': [{'code': '1d', 'duration': '1 Days', 'variant_id': 314, 'cost_usd': 0.55, 'usd': 1.1, 'inr': 110, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 315, 'cost_usd': 1.95, 'usd': 3.9, 'inr': 390, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 316, 'cost_usd': 3.9, 'usd': 7.8, 'inr': 780, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}, 'SilenT X [Non Root] + iOS': {'product_id': 91, 'plans': [{'code': '3h', 'duration': '3 Hours', 'variant_id': 317, 'cost_usd': 0.18, 'usd': 0.36, 'inr': 36, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '1h', 'duration': '1 Hour', 'variant_id': 318, 'cost_usd': 0.1, 'usd': 0.2, 'inr': 20, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '6h', 'duration': '6 Hours', 'variant_id': 319, 'cost_usd': 0.32, 'usd': 0.64, 'inr': 64, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '12h', 'duration': '12 Hours', 'variant_id': 320, 'cost_usd': 0.48, 'usd': 0.96, 'inr': 96, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 321, 'cost_usd': 0.7, 'usd': 1.4, 'inr': 140, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 322, 'cost_usd': 2.1, 'usd': 4.2, 'inr': 420, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 323, 'cost_usd': 4.0, 'usd': 8.0, 'inr': 800, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}, 'AimHack [Non Root] + iOS [VTX 92]': {'product_id': 92, 'plans': [{'code': '1h', 'duration': '1 Hours', 'variant_id': 324, 'cost_usd': 0.08, 'usd': 0.16, 'inr': 16, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3h', 'duration': '3 Hours', 'variant_id': 325, 'cost_usd': 0.13, 'usd': 0.26, 'inr': 26, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '6h', 'duration': '6 Hours', 'variant_id': 326, 'cost_usd': 0.26, 'usd': 0.52, 'inr': 52, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '12h', 'duration': '12 Hours', 'variant_id': 327, 'cost_usd': 0.46, 'usd': 0.92, 'inr': 92, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 328, 'cost_usd': 0.9, 'usd': 1.8, 'inr': 180, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 329, 'cost_usd': 1.8, 'usd': 3.6, 'inr': 360, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 330, 'cost_usd': 2.4, 'usd': 4.8, 'inr': 480, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 331, 'cost_usd': 7.8, 'usd': 15.6, 'inr': 1560, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}, 'Dustu AimKill PC': {'product_id': 94, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 336, 'cost_usd': 0.5, 'usd': 1.0, 'inr': 100, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 337, 'cost_usd': 1.6, 'usd': 3.2, 'inr': 320, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '15d', 'duration': '15 Days', 'variant_id': 338, 'cost_usd': 2.5, 'usd': 5.0, 'inr': 500, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 339, 'cost_usd': 4.8, 'usd': 9.6, 'inr': 960, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}, 'Hg Cheat ApkMod': {'product_id': 95, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 340, 'cost_usd': 0.26, 'usd': 0.52, 'inr': 52, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 341, 'cost_usd': 0.55, 'usd': 1.1, 'inr': 110, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '10d', 'duration': '10 Days', 'variant_id': 342, 'cost_usd': 0.76, 'usd': 1.52, 'inr': 152, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 343, 'cost_usd': 1.3, 'usd': 2.6, 'inr': 260, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}, 'Xreg [Non Root] + IOS': {'product_id': 96, 'plans': [{'code': '1h', 'duration': '1 Hour', 'variant_id': 344, 'cost_usd': 0.08, 'usd': 0.16, 'inr': 16, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3h', 'duration': '3 Hours', 'variant_id': 345, 'cost_usd': 0.26, 'usd': 0.52, 'inr': 52, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '6h', 'duration': '6 Hours', 'variant_id': 346, 'cost_usd': 0.32, 'usd': 0.64, 'inr': 64, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '12h', 'duration': '12 Hours', 'variant_id': 347, 'cost_usd': 0.45, 'usd': 0.9, 'inr': 90, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '1d', 'duration': '1 Day', 'variant_id': 348, 'cost_usd': 0.82, 'usd': 1.64, 'inr': 164, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '3d', 'duration': '3 Days', 'variant_id': 349, 'cost_usd': 1.7, 'usd': 3.4, 'inr': 340, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 350, 'cost_usd': 1.8, 'usd': 3.6, 'inr': 360, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 351, 'cost_usd': 5.86, 'usd': 11.72, 'inr': 1172, 'markup_pct': 100, 'stock': -1, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}, 'Angry Mod Root': {'product_id': 97, 'plans': [{'code': '1d', 'duration': '1 Day', 'variant_id': 352, 'cost_usd': 0.25, 'usd': 0.5, 'inr': 50, 'markup_pct': 100, 'stock': 99, 'vtx_managed': True}, {'code': '7d', 'duration': '7 Days', 'variant_id': 353, 'cost_usd': 0.55, 'usd': 1.1, 'inr': 110, 'markup_pct': 100, 'stock': 49, 'vtx_managed': True}, {'code': '15d', 'duration': '15 Days', 'variant_id': 354, 'cost_usd': 1.0, 'usd': 2.0, 'inr': 200, 'markup_pct': 100, 'stock': 30, 'vtx_managed': True}, {'code': '30d', 'duration': '30 Days', 'variant_id': 355, 'cost_usd': 1.66, 'usd': 3.32, 'inr': 332, 'markup_pct': 100, 'stock': 30, 'vtx_managed': True}], '_vtx_retired_plans': [], 'vtx_managed': True, 'vtx_unavailable': False}}
# All built-in products with numeric provider IDs are provider-managed. Live sync may hide removed IDs.
for _product in STORE_PRODUCTS.values():
    if isinstance(_product, dict) and str(_product.get("product_id", "")).isdigit():
        _product.setdefault("vtx_managed", True)


API_TIMEOUT = httpx.Timeout(15.0, connect=10.0)

# Reuse HTTP connections across Razorpay/VTX calls. Creating a fresh
# AsyncClient for every request forces avoidable connection/TLS setup.
_HTTP_CLIENT = None

async def _get_http_client():
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=API_TIMEOUT,
            follow_redirects=True,
            limits=httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=30.0,
            ),
        )
    return _HTTP_CLIENT

async def _close_http_client():
    global _HTTP_CLIENT
    if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
        await _HTTP_CLIENT.aclose()
    _HTTP_CLIENT = None

_variant_cache = {}
_variant_cache_time = 0.0
_variant_lock = asyncio.Lock()


# ---------------- DATABASE ----------------

def db():
    conn = sqlite3.connect(DATABASE_FILE, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn

def init_db():
    conn = db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance REAL NOT NULL DEFAULT 0.0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            product_name TEXT NOT NULL,
            plan_code TEXT,
            key_code TEXT,
            amount REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'completed',
            date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS payment_orders (
            order_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            product_index INTEGER NOT NULL,
            plan_index INTEGER NOT NULL,
            product_name TEXT NOT NULL,
            plan_code TEXT NOT NULL,
            amount_inr REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            transaction_id TEXT,
            utr TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS wallet_deposits (
            deposit_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount_inr REAL NOT NULL,
            amount_usd REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            transaction_id TEXT,
            utr TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Payment fulfillment state is persisted so webhook retries/restarts do not
    # accidentally create or deliver a second key.
    existing_columns = {row[1] for row in cur.execute("PRAGMA table_info(payment_orders)").fetchall()}
    if "key_code" not in existing_columns:
        cur.execute("ALTER TABLE payment_orders ADD COLUMN key_code TEXT")
    if "internal_order_id" not in existing_columns:
        cur.execute("ALTER TABLE payment_orders ADD COLUMN internal_order_id TEXT")
    if "delivery_status" not in existing_columns:
        cur.execute("ALTER TABLE payment_orders ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'pending'")

    user_columns = {row[1] for row in cur.execute("PRAGMA table_info(users)").fetchall()}
    if "joined_at" not in user_columns:
        cur.execute("ALTER TABLE users ADD COLUMN joined_at TIMESTAMP")
        cur.execute("UPDATE users SET joined_at=CURRENT_TIMESTAMP WHERE joined_at IS NULL")

    cur.execute(
        "INSERT OR IGNORE INTO settings(key,value) VALUES('upi_id',?)",
        (DEFAULT_UPI_ID,),
    )
    cur.execute(
        "INSERT OR IGNORE INTO settings(key,value) VALUES('binance_id','123456789')"
    )
    cur.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('maintenance_mode','0')")
    cur.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('tutorial_video_url','')")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS referrals (
            referred_user_id INTEGER PRIMARY KEY,
            referrer_user_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lucky_spins (
            user_id INTEGER PRIMARY KEY,
            last_spin TIMESTAMP,
            last_prize TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS resellers (
            user_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'active',
            activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    deposit_columns = {row[1] for row in cur.execute("PRAGMA table_info(wallet_deposits)").fetchall()}
    if "purpose" not in deposit_columns:
        cur.execute("ALTER TABLE wallet_deposits ADD COLUMN purpose TEXT NOT NULL DEFAULT 'wallet'")
    cur.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('reseller_discount_pct','20')")
    conn.commit()
    conn.close()

init_db()

# Customer pricing: reseller dashboard cost × 2 (100% markup).
# INR is calculated from the customer USD price at this configurable business rate.
USD_TO_INR_RATE = 100.0
CATALOG_VERSION = "37_PRODUCTS_100_MARKUP_V2"

# ---------------- RESELLER PRICING ----------------
RESELLER_DISCOUNT_PCT = 20.0
USD_TO_INR_RATE = 100.0  # Business wallet conversion: $1 = ₹100

def is_reseller(user_id):
    conn = db()
    row = conn.execute("SELECT 1 FROM resellers WHERE user_id=? AND status='active'", (int(user_id),)).fetchone()
    conn.close()
    return row is not None

def reseller_price_inr(plan):
    retail = max(0.0, float(plan.get("inr", 0) or 0))
    return round(retail * (100.0 - RESELLER_DISCOUNT_PCT) / 100.0, 2)

def effective_plan_inr(plan, user_id):
    return reseller_price_inr(plan) if is_reseller(user_id) else round(float(plan.get("inr", 0) or 0), 2)

def inr_to_wallet_usd(amount_inr):
    return round(float(amount_inr) / USD_TO_INR_RATE, 2)

def wallet_price_usd(plan, user_id):
    return inr_to_wallet_usd(effective_plan_inr(plan, user_id)) if is_reseller(user_id) else round(float(plan.get("usd", 0) or 0), 2)

# ---------------- ADMIN CATALOG / SETTINGS ----------------
# The code ships with the full supplied catalog. Once an admin edits it,
# the complete catalog is persisted in SQLite so changes survive Render restarts.

def _catalog_json():
    return json.dumps(STORE_PRODUCTS, ensure_ascii=False, separators=(",", ":"))

def load_saved_catalog():
    """Merge saved admin edits into the shipped catalog without dropping new VTX plans."""
    saved_version = get_setting("catalog_version")
    if saved_version != CATALOG_VERSION:
        # Keep the old saved catalog JSON; migration is handled by the ID-based merge below.
        update_setting("catalog_version", CATALOG_VERSION)
    raw = get_setting("store_products_json")
    if not raw:
        return
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not data:
            return
        built_in = dict(STORE_PRODUCTS)
        merged = dict(built_in)
        built_by_pid = {}
        for built_name, built_product in built_in.items():
            try: built_by_pid[int(built_product.get("product_id"))] = built_name
            except (TypeError, ValueError): pass

        for saved_name, saved_product in data.items():
            if not isinstance(saved_product, dict):
                continue
            try: saved_pid = int(saved_product.get("product_id"))
            except (TypeError, ValueError): saved_pid = None
            target_name = saved_name if saved_name in built_in else built_by_pid.get(saved_pid)
            if target_name is None:
                # Preserve genuinely admin-created products not present in this build.
                merged[saved_name] = saved_product
                continue

            base = dict(built_in[target_name])
            # Saved product settings/admin flags are retained, but provider identity stays from built-in.
            for key, value in saved_product.items():
                if key not in ("plans", "product_id", "_vtx_retired_plans"):
                    base[key] = value
            base["product_id"] = built_in[target_name].get("product_id", saved_product.get("product_id"))
            base["vtx_managed"] = built_in[target_name].get("vtx_managed", saved_product.get("vtx_managed", False))
            base_plans = list(built_in[target_name].get("plans", []))
            saved_plans = list(saved_product.get("plans", []))
            saved_by_vid = {}
            for plan in saved_plans:
                try: saved_by_vid[int(plan.get("variant_id"))] = plan
                except (TypeError, ValueError): continue
            merged_plans = []
            built_vids = set()
            for plan in base_plans:
                try: vid = int(plan.get("variant_id"))
                except (TypeError, ValueError):
                    merged_plans.append(plan); continue
                built_vids.add(vid)
                saved_plan = saved_by_vid.get(vid)
                if saved_plan:
                    # Keep saved display/admin flags and explicit manual price overrides.
                    # Otherwise the supplier-based 100% markup from this build wins.
                    combined = dict(plan)
                    for key, value in saved_plan.items():
                        if key not in ("usd", "inr", "markup_pct", "cost_usd", "stock", "variant_id"):
                            combined[key] = value
                    combined["variant_id"] = vid
                    for field in ("cost_usd", "stock"):
                        if field in plan:
                            combined[field] = plan[field]
                    if saved_plan.get("price_override"):
                        combined["usd"] = saved_plan.get("usd", plan.get("usd", 0))
                        combined["inr"] = saved_plan.get("inr", plan.get("inr", 0))
                        combined["markup_pct"] = saved_plan.get("markup_pct", plan.get("markup_pct", 100))
                        combined["price_override"] = True
                    merged_plans.append(combined)
                else:
                    merged_plans.append(plan)
            # Keep custom plans for non-provider products. Provider-managed stale variants are archived, not sold.
            retired = list(built_in[target_name].get("_vtx_retired_plans", []))
            for plan in saved_plans:
                try: vid = int(plan.get("variant_id"))
                except (TypeError, ValueError): vid = None
                if vid not in built_vids:
                    if not base.get("vtx_managed"):
                        merged_plans.append(plan)
                    elif vid is not None and not any(str(x.get("variant_id")) == str(vid) for x in retired if isinstance(x, dict)):
                        retired.append(dict(plan))
            base["plans"] = merged_plans
            for plan in saved_product.get("_vtx_retired_plans", []):
                try: vid = int(plan.get("variant_id"))
                except (TypeError, ValueError): vid = None
                if vid is not None and not any(str(x.get("variant_id")) == str(vid) for x in retired if isinstance(x, dict)):
                    retired.append(plan)
            if retired: base["_vtx_retired_plans"] = retired
            merged[target_name] = base
        STORE_PRODUCTS.clear()
        STORE_PRODUCTS.update(merged)
    except Exception as exc:
        print(f"[ADMIN] saved catalog merge skipped safely: {exc}", flush=True)

def save_catalog():
    update_setting("store_products_json", _catalog_json())


# ---------------- VTX AUTOMATIC CATALOG SYNC ----------------
VTX_CATALOG_SYNC_SECONDS = max(300, int(os.getenv("VTX_CATALOG_SYNC_SECONDS", "300")))

def _vtx_plan_code(label):
    return _norm(label) or "plan"

def _vtx_price_days(label, api_days):
    # API's `days` field is sometimes zero or hour-count based; preserve the
    # provider's customer-facing label and only use days when it is sensible.
    try:
        value = int(api_days)
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    return 0

async def sync_vtx_catalog_once(application=None):
    """Reconcile the live VTX catalog by stable product_id/variant_id.

    Keeps existing retail prices and admin settings, imports new products/plans,
    follows provider plan order, archives retired plans (not shown in the shop),
    updates supplier cost/stock, and hides provider-managed products missing from
    a successful complete products response. A failed API request never changes catalog.
    """
    data = await fetch_products()
    if isinstance(data, dict):
        for key in ("products", "data", "items", "results"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list) or not data:
        raise RuntimeError("VTX /products response is not a non-empty product list; catalog left unchanged")

    by_product_id = {}
    for name, product in STORE_PRODUCTS.items():
        try:
            by_product_id.setdefault(int(product.get("product_id")), (name, product))
        except (TypeError, ValueError):
            continue

    added_products, added_plans, changed_costs, changed_stock, retired_count = [], [], 0, 0, 0
    availability_changes = 0
    seen_product_ids, seen_variant_ids = set(), set()
    for remote in data:
        if not isinstance(remote, dict):
            continue
        try:
            pid = int(remote.get("product_id", remote.get("id")))
        except (TypeError, ValueError):
            continue
        remote_name = str(remote.get("name") or remote.get("title") or f"VTX Product {pid}").strip()
        variants = remote.get("variants") or remote.get("plans") or remote.get("options") or []
        if not isinstance(variants, list):
            continue
        seen_product_ids.add(pid)
        if pid in by_product_id:
            local_name, product = by_product_id[pid]
        else:
            # New provider products are imported by stable Product ID. Existing
            # products are never renamed or replaced; this only creates a new entry.
            local_name = remote_name
            if local_name in STORE_PRODUCTS:
                local_name = f"{remote_name} [VTX {pid}]"
            product = {
                "product_id": pid,
                "icon": str(remote.get("icon") or "🔑"),
                "description": str(remote.get("description") or "."),
                "plans": [],
                "vtx_managed": True,
                "vtx_unavailable": False,
                "_vtx_retired_plans": [],
            }
            STORE_PRODUCTS[local_name] = product
            by_product_id[pid] = (local_name, product)
            added_products.append(f"{local_name} (product {pid})")

        old_plans = list(product.get("plans", []))
        old_by_vid = {}
        for plan in old_plans:
            try: old_by_vid[int(plan.get("variant_id"))] = plan
            except (TypeError, ValueError): continue
        retired = product.setdefault("_vtx_retired_plans", [])
        retired_ids = {int(x["variant_id"]) for x in retired if isinstance(x, dict) and str(x.get("variant_id", "")).isdigit()}
        new_plans, current_ids = [], set()
        for rv in variants:
            if not isinstance(rv, dict):
                continue
            try: vid = int(rv.get("variant_id", rv.get("variantId", rv.get("id"))))
            except (TypeError, ValueError): continue
            label = str(rv.get("label") or rv.get("name") or rv.get("title") or rv.get("duration") or f"Plan {vid}").strip()
            try: cost = round(float(rv.get("price_usd", rv.get("price", 0)) or 0), 4)
            except (TypeError, ValueError): cost = 0.0
            try: stock = int(rv.get("stock", -1))
            except (TypeError, ValueError): stock = -1
            seen_variant_ids.add(vid); current_ids.add(vid)
            if vid in old_by_vid:
                plan = dict(old_by_vid[vid])
                if float(plan.get("cost_usd", 0) or 0) != cost: changed_costs += 1
                if plan.get("stock") != stock: changed_stock += 1
                plan.update({"variant_id": vid, "cost_usd": cost, "stock": stock})
                if not plan.get("price_override"):
                    retail = round(max(0.01, cost * 2), 2)
                    plan["usd"] = retail
                    plan["inr"] = max(1, int(round(retail * USD_TO_INR_RATE)))
                    plan["markup_pct"] = 100
                if not plan.get("duration"): plan["duration"] = label
            else:
                # Restore an archived plan if a provider variant reappears; otherwise apply current markup rule.
                archived = next((x for x in retired if isinstance(x, dict) and str(x.get("variant_id")) == str(vid)), None)
                if archived:
                    plan = dict(archived); retired.remove(archived)
                    plan.update({"variant_id": vid, "cost_usd": cost, "stock": stock})
                else:
                    retail = round(max(0.01, cost * 2), 2)
                    plan = {"code": _vtx_plan_code(label), "duration": label, "variant_id": vid,
                            "cost_usd": cost, "usd": retail, "inr": max(1, int(round(retail * USD_TO_INR_RATE))),
                            "markup_pct": 100, "stock": stock}
                    added_plans.append(f"{local_name} — {label} (variant {vid})")
            new_plans.append(plan)
        # Keep only live variants in the customer-facing plans list; archive missing ones for possible restoration.
        for plan in old_plans:
            try: vid = int(plan.get("variant_id"))
            except (TypeError, ValueError): continue
            if vid not in current_ids and vid not in retired_ids:
                retired.append(dict(plan)); retired_count += 1
        product["product_id"] = pid
        product["plans"] = new_plans
        product["vtx_managed"] = True
        if product.get("vtx_unavailable"):
            availability_changes += 1
        product["vtx_unavailable"] = False

    # A non-empty but malformed provider payload must never hide the whole catalog.
    # Require at least one recognizable product ID before applying omission-based hiding.
    if not seen_product_ids:
        raise RuntimeError("VTX /products response contained no recognizable product IDs; catalog left unchanged")

    # Only hide previously provider-managed products when a non-empty successful response omitted them.
    for name, product in STORE_PRODUCTS.items():
        try: pid = int(product.get("product_id"))
        except (TypeError, ValueError): continue
        if product.get("vtx_managed") and pid not in seen_product_ids:
            if not product.get("vtx_unavailable"):
                product["vtx_unavailable"] = True
                availability_changes += 1

    if added_products or added_plans or changed_costs or changed_stock or retired_count or availability_changes:
        save_catalog()
        summary = ("🔄 <b>VTX catalog sync complete</b>\n"
                   f"New products: {len(added_products)}\n"
                   f"New plans: {len(added_plans)}\n"
                   f"Retired plans hidden: {retired_count}\n"
                   f"Supplier price changes: {changed_costs}\n"
                   f"Stock changes: {changed_stock}\n"
                   f"Product availability changes: {availability_changes}\n"
                   "Existing retail prices/admin edits were preserved.")
        print("[VTX SYNC] " + re.sub(r"<[^>]+>", "", summary).replace("\n", " | "), flush=True)
        if application is not None and ADMIN_ID:
            try: await application.bot.send_message(chat_id=ADMIN_ID, text=summary, parse_mode="HTML")
            except Exception as exc: print(f"[VTX SYNC] Admin notification failed: {exc}", flush=True)
    else:
        print(f"[VTX SYNC] No catalog changes; checked {len(seen_product_ids)} products / {len(seen_variant_ids)} variants.", flush=True)

async def vtx_catalog_sync_loop(application):
    # First sync shortly after startup, then every 5 minutes.
    await asyncio.sleep(5)
    while True:
        try:
            await sync_vtx_catalog_once(application)
        except Exception as exc:
            print(f"[VTX SYNC ERROR] {exc}", flush=True)
        await asyncio.sleep(VTX_CATALOG_SYNC_SECONDS)


def catalog_products():
    return list(STORE_PRODUCTS.items())

def product_enabled(product):
    # Provider-removed products are hidden from the shop; historical orders remain intact.
    return (not bool(product.get("disabled", False))
            and not bool(product.get("removed", False))
            and not bool(product.get("vtx_unavailable", False)))

def active_catalog_products():
    return [(n, p) for n, p in STORE_PRODUCTS.items() if product_enabled(p)]

def plan_stock_label(plan):
    """Show stock honestly; -1 is provider-managed/unlimited, 0 is unavailable."""
    try:
        stock = int(plan.get("stock", -1))
    except (TypeError, ValueError):
        stock = -1
    if stock == 0:
        return "❌ Out of Stock"
    if stock < 0:
        return "♾️ Unlimited / Provider-Managed"
    return f"{stock} available"

def plan_can_be_selected(plan):
    try:
        return int(plan.get("stock", -1)) != 0
    except (TypeError, ValueError):
        return True

def admin_product_name(index):
    items = catalog_products()
    if 0 <= index < len(items):
        return items[index][0]
    return None

def admin_get_plan(product_index, plan_index):
    name = admin_product_name(product_index)
    if name is None:
        return None, None, None
    product = STORE_PRODUCTS[name]
    plans = product.get("plans", [])
    if not (0 <= plan_index < len(plans)):
        return name, product, None
    return name, product, plans[plan_index]

def format_admin_product(name, product):
    status = "ON" if product_enabled(product) else "OFF"
    return f"{name}  ·  ID {product.get('product_id','-')}  ·  {status}"

def count_all_orders():
    conn = db()
    n = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    conn.close()
    return n

def count_today_sales():
    conn = db()
    n = conn.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE date(date)=date('now') AND status='completed'").fetchone()[0]
    conn.close()
    return float(n or 0)

def count_pending_payments():
    conn = db()
    n = conn.execute("SELECT COUNT(*) FROM payment_orders WHERE status IN ('pending','processing')").fetchone()[0]
    conn.close()
    return n

def find_users(term):
    conn = db()
    clean = str(term or "").strip().lstrip("@")
    like = f"%{clean}%"
    rows = conn.execute("SELECT user_id, username, balance FROM users WHERE CAST(user_id AS TEXT)=? OR username LIKE ? ORDER BY user_id DESC LIMIT 20", (clean, like)).fetchall()
    conn.close()
    return rows

def find_user_exact(term):
    """Resolve one registered user by exact Telegram ID or exact username."""
    clean = str(term or "").strip().lstrip("@")
    if not clean:
        return None
    conn = db()
    if clean.isdigit():
        row = conn.execute("SELECT user_id, username, balance FROM users WHERE user_id=? LIMIT 1", (int(clean),)).fetchone()
    else:
        row = conn.execute("SELECT user_id, username, balance FROM users WHERE LOWER(username)=LOWER(?) LIMIT 1", (clean,)).fetchone()
    conn.close()
    return row

def user_orders_admin(user_id):
    conn = db()
    rows = conn.execute("SELECT order_id,product_name,plan_code,amount,status,date FROM orders WHERE user_id=? ORDER BY date DESC LIMIT 10", (user_id,)).fetchall()
    conn.close()
    return rows

def all_user_ids():
    conn = db()
    rows = [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]
    conn.close()
    return rows

def get_setting(key):
    conn = db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row[0] if row else ""

def update_setting(key, value):
    conn = db()
    conn.execute(
        "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, value)
    )
    conn.commit()
    conn.close()

# Runtime-editable public settings. Defaults preserve the original design/links.
def files_setup_url():
    return get_setting("files_setup_url") or FILES_SETUP_URL

def product_files_setup_url(product_name):
    """Return a product-specific Telegram files/channel URL, falling back globally."""
    product = STORE_PRODUCTS.get(product_name, {})
    value = str(product.get("setup_url", "") or "").strip()
    return value or files_setup_url()

def valid_telegram_or_https_url(value):
    value = str(value or "").strip()
    return bool(re.match(r"^https://(?:t\.me|telegram\.me)/[A-Za-z0-9_+/=?#.-]+$", value) or
                re.match(r"^https://[^\s]+$", value))

def support_username():
    return (get_setting("support_username") or ADMIN_DM_USERNAME).lstrip("@")

def maintenance_mode():
    return get_setting("maintenance_mode") == "1"

def tutorial_video_url():
    return get_setting("tutorial_video_url")

def product_status_emoji(product):
    return str(product.get("status_emoji") or ("🟢" if product_enabled(product) else "❌"))

load_saved_catalog()
print(f"[STARTUP] Catalog loaded: {len(STORE_PRODUCTS)} products / {sum(len(p.get('plans', [])) for p in STORE_PRODUCTS.values())} plans", flush=True)

def is_admin(user):
    if not user:
        return False
    return user.id == ADMIN_ID or (
        user.username and user.username.lower() == ADMIN_DM_USERNAME.lower()
    )

def get_user_data(user_id, username=None):
    conn = db()
    row = conn.execute(
        "SELECT user_id, username, balance FROM users WHERE user_id=?", (user_id,)
    ).fetchone()
    if not row:
        conn.execute(
            "INSERT INTO users(user_id,username,balance,joined_at) VALUES(?,?,0,CURRENT_TIMESTAMP)",
            (user_id, username or "NoUsername"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT user_id, username, balance FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
    elif username and username != row[1]:
        conn.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
        conn.commit()
        row = (row[0], username, row[2])
    conn.close()
    return row

def update_balance(user_id, amount):
    conn = db()
    conn.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount, user_id))
    conn.commit()
    conn.close()

def deduct_balance_if_possible(user_id, amount):
    """Atomic wallet deduction. Returns True only when enough balance exists."""
    conn = db()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET balance=balance-? WHERE user_id=? AND balance>=?",
        (amount, user_id, amount),
    )
    ok = cur.rowcount == 1
    conn.commit()
    conn.close()
    return ok

def save_order(order_id, user_id, product_name, plan_code, key_code, amount):
    conn = db()
    conn.execute(
        """INSERT OR IGNORE INTO orders
           (order_id,user_id,product_name,plan_code,key_code,amount,status)
           VALUES(?,?,?,?,?,?,?)""",
        (order_id, user_id, product_name, plan_code, key_code, amount, "completed"),
    )
    conn.commit()
    conn.close()

def get_user_orders(user_id):
    conn = db()
    rows = conn.execute(
        """SELECT product_name,plan_code,key_code,amount,date
           FROM orders WHERE user_id=? ORDER BY date DESC""",
        (user_id,),
    ).fetchall()
    conn.close()
    return rows

def get_total_users_count():
    conn = db()
    n = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    conn.close()
    return n

def get_user_stats():
    conn=db()
    total=conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    today=conn.execute("SELECT COUNT(*) FROM users WHERE date(joined_at)=date('now')").fetchone()[0]
    month=conn.execute("SELECT COUNT(*) FROM users WHERE strftime('%Y-%m',joined_at)=strftime('%Y-%m','now')").fetchone()[0]
    conn.close()
    return int(total),int(today),int(month)

def get_user_admin_summary(user_id):
    conn=db()
    total_paid=conn.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE user_id=? AND status='completed'",(user_id,)).fetchone()[0]
    last=conn.execute("SELECT product_name,plan_code,amount,date FROM orders WHERE user_id=? ORDER BY date DESC LIMIT 1",(user_id,)).fetchone()
    payments=conn.execute("SELECT order_id,status,transaction_id,utr,delivery_status,created_at FROM payment_orders WHERE user_id=? ORDER BY created_at DESC LIMIT 5",(user_id,)).fetchall()
    conn.close()
    return float(total_paid or 0),last,payments

def register_referral(referred_user_id, referrer_user_id):
    if not referrer_user_id or referred_user_id == referrer_user_id:
        return False
    conn = db()
    try:
        cur = conn.cursor()
        exists = cur.execute(
            "SELECT 1 FROM referrals WHERE referred_user_id=?",
            (referred_user_id,),
        ).fetchone()
        if exists:
            return False
        referrer_exists = cur.execute(
            "SELECT 1 FROM users WHERE user_id=?", (referrer_user_id,)
        ).fetchone()
        if not referrer_exists:
            return False
        cur.execute(
            "INSERT INTO referrals(referred_user_id,referrer_user_id) VALUES(?,?)",
            (referred_user_id, referrer_user_id),
        )
        conn.commit()
        return True
    finally:
        conn.close()

def get_referral_count(user_id):
    conn = db()
    n = conn.execute(
        "SELECT COUNT(*) FROM referrals WHERE referrer_user_id=?", (user_id,)
    ).fetchone()[0]
    conn.close()
    return n

def get_referrer_id(user_id):
    conn = db()
    row = conn.execute(
        "SELECT referrer_user_id FROM referrals WHERE referred_user_id=?", (user_id,)
    ).fetchone()
    conn.close()
    return row[0] if row else None

def get_lucky_spin(user_id):
    conn = db()
    row = conn.execute(
        "SELECT last_spin,last_prize FROM lucky_spins WHERE user_id=?", (user_id,)
    ).fetchone()
    conn.close()
    return row if row else (None, None)

def save_lucky_spin(user_id, prize):
    conn = db()
    conn.execute(
        "INSERT OR REPLACE INTO lucky_spins(user_id,last_spin,last_prize) VALUES(?,CURRENT_TIMESTAMP,?)",
        (user_id, prize),
    )
    conn.commit()
    conn.close()

def can_lucky_spin(user_id):
    row = get_lucky_spin(user_id)
    if not row[0]:
        return True
    conn = db()
    fresh = conn.execute(
        "SELECT last_spin >= datetime('now','-1 day') FROM lucky_spins WHERE user_id=?",
        (user_id,),
    ).fetchone()
    conn.close()
    return not bool(fresh and fresh[0])


# ---------------- VTX API ----------------

def _walk_objects(value):
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from _walk_objects(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk_objects(v)

def _norm(text):
    if text is None:
        return ""
    return "".join(ch.lower() for ch in str(text) if ch.isalnum())

def _duration_aliases(duration):
    n = _norm(duration)
    aliases = {n}
    if n in {"1day", "1days"}:
        aliases |= {"1d", "day1"}
    elif n in {"3days", "3day"}:
        aliases |= {"3d", "day3"}
    elif n in {"7days", "7day"}:
        aliases |= {"7d", "day7"}
    elif n in {"15days", "15day"}:
        aliases |= {"15d", "day15"}
    elif n in {"30days", "30day"}:
        aliases |= {"30d", "day30"}
    elif n in {"31days", "31day"}:
        aliases |= {"31d", "day31"}
    elif n in {"1hour", "1hours"}:
        aliases |= {"1h", "hour1"}
    elif n in {"3hours", "3hour"}:
        aliases |= {"3h", "hour3"}
    elif n in {"6hours", "6hour"}:
        aliases |= {"6h", "hour6"}
    elif n in {"12hours", "12hour"}:
        aliases |= {"12h", "hour12"}
    elif n in {"6hours", "6hour"}:
        aliases |= {"6h", "hour6"}
    return aliases

async def fetch_products():
    if not API_TOKEN:
        raise RuntimeError("API_TOKEN is missing in Render Environment Variables.")
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    client = await _get_http_client()
    r = await client.get(f"{BASE_URL}/products", headers=headers)
    if r.status_code != 200:
        raise RuntimeError(f"/products returned HTTP {r.status_code}: {r.text[:500]}")
    return r.json()

async def resolve_variant_id(product_name, duration, fallback=None):
    """
    Prefer the exact duration variant from /products.
    Falls back only when a known single variant is configured.
    """
    global _variant_cache, _variant_cache_time

    async with _variant_lock:
        now = asyncio.get_running_loop().time()
        if not _variant_cache or now - _variant_cache_time > 300:
            data = await fetch_products()
            _variant_cache = {}
            for obj in _walk_objects(data):
                vid = obj.get("variant_id", obj.get("variantId", obj.get("id")))
                if not isinstance(vid, (int, str)):
                    continue
                name_parts = []
                for key in ("name", "title", "duration", "label", "code"):
                    if key in obj:
                        name_parts.append(str(obj[key]))
                combined = _norm(" ".join(name_parts))
                if combined:
                    _variant_cache.setdefault(combined, int(vid))
            _variant_cache_time = now

    target_product = _norm(product_name)
    target_duration = _duration_aliases(duration)

    # Search objects again with product context; this handles nested product->variants.
    data = await fetch_products()
    for product_obj in _walk_objects(data):
        pname = product_obj.get("name") or product_obj.get("title")
        variants = product_obj.get("variants") or product_obj.get("plans") or product_obj.get("options")
        if not pname or not isinstance(variants, list):
            continue
        if target_product not in _norm(pname) and _norm(pname) not in target_product:
            continue

        for v in variants:
            if not isinstance(v, dict):
                continue
            vid = v.get("variant_id", v.get("variantId", v.get("id")))
            label = " ".join(
                str(v.get(k, "")) for k in ("name", "title", "duration", "label", "code")
            )
            if vid is not None and (
                _norm(label) in target_duration
                or any(a in _norm(label) for a in target_duration)
            ):
                return int(vid)

    # Exact full-name match in flattened data.
    for combined, vid in _variant_cache.items():
        if target_product in combined:
            if any(a in combined for a in target_duration):
                return vid

    # Only use fallback for plans where we intentionally know it is a single variant.
    if fallback is not None:
        return int(fallback)

    raise RuntimeError(
        f"Variant ID not found for {product_name} / {duration}. "
        "Check the /products API response."
    )

async def generate_api_key(variant_id, idempotency_key=None):
    if not API_TOKEN:
        raise RuntimeError("API_TOKEN is missing in Render Environment Variables.")

    url = f"{BASE_URL}/generate-key"
    headers = {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json",
        "Idempotency-Key": idempotency_key or str(uuid.uuid4()),
    }
    payload = {"variant_id": int(variant_id), "quantity": 1}

    started = time.perf_counter()
    client = await _get_http_client()
    r = await client.post(url, headers=headers, json=payload)
    print(
        f"[VTX] generate-key latency={((time.perf_counter() - started) * 1000):.0f}ms "
        f"| variant={variant_id} | http={r.status_code}",
        flush=True,
    )

    if r.status_code != 200:
        detail = r.text[:700]
        raise RuntimeError(f"Generate-key failed (HTTP {r.status_code}): {detail}")

    data = r.json()

    # Support common response shapes without inventing a key.
    candidates = [
        data.get("key"),
        data.get("license"),
        data.get("key_code"),
    ]
    keys = data.get("keys")
    if isinstance(keys, list) and keys:
        candidates.append(keys[0])
    elif isinstance(keys, str):
        candidates.append(keys)

    # Nested data/result support.
    for container_name in ("data", "result"):
        obj = data.get(container_name)
        if isinstance(obj, dict):
            candidates.extend([
                obj.get("key"),
                obj.get("license"),
                obj.get("key_code"),
            ])
            nested_keys = obj.get("keys")
            if isinstance(nested_keys, list) and nested_keys:
                candidates.append(nested_keys[0])
            elif isinstance(nested_keys, str):
                candidates.append(nested_keys)

    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()

    raise RuntimeError("API returned success but no key was present in the response.")


# ---------------- RAZORPAY DYNAMIC UPI QR ----------------

async def razorpay_create_qr(amount_inr, user, product_name, plan):
    """Create a single-use, fixed-amount UPI QR.

    Primary route: /payments/qr_codes.
    Compatibility fallback: /virtual_accounts with a qr_code receiver.
    The fallback is useful for Razorpay accounts where the newer QR route is
    exposed in Dashboard but the API gateway returns the generic "URL not found"
    response for the direct QR route.
    """
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise RuntimeError(
            "RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET are missing in Render Environment Variables."
        )

    amount_paise = int(round(float(amount_inr) * 100))
    if amount_paise <= 0:
        raise RuntimeError("Invalid payment amount.")

    close_by = int(time.time()) + 1800
    description = f"{product_name} - {plan['duration']}"
    notes = {
        "telegram_user_id": str(user.id),
        "product_name": product_name,
        "plan_code": plan["code"],
    }

    direct_payload = {
        "type": "upi_qr",
        "name": "ASHRAF X STORE",
        "usage": "single_use",
        "fixed_amount": True,
        "payment_amount": amount_paise,
        "description": description,
        "close_by": close_by,
        "notes": notes,
    }

    auth = (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)
    client = await _get_http_client()
    qr_api_started = time.perf_counter()
    r = await client.post(
        f"{RAZORPAY_BASE_URL}/payments/qr_codes",
        auth=auth,
        json=direct_payload,
    )
    qr_api_ms = (time.perf_counter() - qr_api_started) * 1000
    print(
        f"[RAZORPAY] QR create API latency={qr_api_ms:.0f}ms | http={r.status_code}",
        flush=True,
    )

    if r.status_code in (200, 201):
        data = r.json()
        qr_id = str(data.get("id", "")).strip()
        image_url = str(data.get("image_url", "") or data.get("short_url", "")).strip()
        if not qr_id:
            raise RuntimeError("Razorpay returned no QR code ID.")
        if not image_url:
            raise RuntimeError("Razorpay returned no QR image URL.")
        print(
            f"[RAZORPAY] QR created using direct QR API | qr={qr_id} "
            f"| total_api={qr_api_ms:.0f}ms",
            flush=True,
        )
        return {
            "qr_id": qr_id,
            "image_url": image_url,
            "amount_inr": float(amount_inr),
        }

    direct_error = r.text[:1000]

    # Razorpay documents the Virtual Account QR receiver as another API
    # route that returns a qr_code receiver. Use it only for the specific
    # generic URL-not-found response; other validation/auth errors should
    # be surfaced directly instead of hiding them behind a fallback.
    try:
        err_obj = r.json().get("error", {})
    except Exception:
        err_obj = {}
    err_desc = str(err_obj.get("description", "")).lower()

    if r.status_code == 400 and "requested url was not found" in err_desc:
        fallback_payload = {
            "receivers": {
                "types": ["qr_code"],
                "qr_code": {
                    "type": "upi_qr",
                    "name": "ASHRAF X STORE",
                    "usage": "single_use",
                    "fixed_amount": True,
                    "payment_amount": amount_paise,
                    "description": description,
                    "close_by": close_by,
                    "notes": notes,
                },
                "description": description,
                "notes": notes,
            }
        }
        fallback = await client.post(
            f"{RAZORPAY_BASE_URL}/virtual_accounts",
            auth=auth,
            json=fallback_payload,
        )
        if fallback.status_code not in (200, 201):
            raise RuntimeError(
                "Razorpay QR creation failed on both supported API routes. "
                f"Direct: HTTP {r.status_code} {direct_error} | "
                f"Fallback: HTTP {fallback.status_code} {fallback.text[:1000]}"
            )

        va = fallback.json()
        receivers = va.get("receivers") or []
        qr = next(
            (item for item in receivers
             if isinstance(item, dict) and str(item.get("entity", "")).lower() == "qr_code"),
            None,
        )
        if not qr:
            raise RuntimeError("Razorpay Virtual Account API returned no qr_code receiver.")

        qr_id = str(qr.get("id", "")).strip()
        image_url = str(
            qr.get("image_url") or qr.get("short_url") or qr.get("url") or ""
        ).strip()
        if not qr_id:
            raise RuntimeError("Razorpay fallback returned no QR code ID.")
        if not image_url:
            raise RuntimeError("Razorpay fallback returned no QR image URL.")

        print(
            f"[RAZORPAY] QR created using Virtual Account QR fallback | "
            f"qr={qr_id} | va={va.get('id', '')}",
            flush=True,
        )
        return {
            "qr_id": qr_id,
            "image_url": image_url,
            "amount_inr": float(amount_inr),
        }

        raise RuntimeError(
            f"Razorpay QR creation failed (HTTP {r.status_code}): {direct_error}"
        )


async def razorpay_fetch_qr(qr_id):
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise RuntimeError("Razorpay credentials are missing.")

    client = await _get_http_client()
    r = await client.get(
        f"{RAZORPAY_BASE_URL}/payments/qr_codes/{urllib.parse.quote(qr_id, safe='')}",
        auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET),
    )

    if r.status_code != 200:
        raise RuntimeError(
            f"Razorpay QR lookup failed (HTTP {r.status_code}): {r.text[:700]}"
        )
    return r.json()


async def razorpay_fetch_qr_payments(qr_id):
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise RuntimeError("Razorpay credentials are missing.")

    client = await _get_http_client()
    r = await client.get(
        f"{RAZORPAY_BASE_URL}/payments/qr_codes/{urllib.parse.quote(qr_id, safe='')}/payments",
        params={"count": 100},
        auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET),
    )

    if r.status_code != 200:
        raise RuntimeError(
            f"Razorpay QR payment lookup failed (HTTP {r.status_code}): {r.text[:700]}"
        )
    return r.json()


async def download_qr_image(image_url):
    if not image_url:
        return None

    client = await _get_http_client()
    r = await client.get(image_url)

    if r.status_code != 200 or not r.content:
        raise RuntimeError(
            f"Could not download Razorpay QR image (HTTP {r.status_code})."
        )

    content_type = (r.headers.get("content-type") or "").lower()
    if "image" not in content_type:
        # Some QR image URLs can redirect through a download endpoint.
        # Do not send HTML/text as a Telegram photo.
        raise RuntimeError("Razorpay QR image URL did not return an image.")

    return io.BytesIO(r.content)


def save_pending_payment(
    order_id, user_id, product_index, plan_index,
    product_name, plan_code, amount_inr
):
    conn = db()
    conn.execute(
        """INSERT OR REPLACE INTO payment_orders
        (order_id,user_id,product_index,plan_index,product_name,plan_code,amount_inr,status,key_code,internal_order_id,delivery_status)
        VALUES(?,?,?,?,?,?,?,'pending',NULL,NULL,'pending')""",
        (
            order_id, user_id, product_index, plan_index,
            product_name, plan_code, float(amount_inr)
        ),
    )
    conn.commit()
    conn.close()


def get_payment(order_id):
    conn = db()
    row = conn.execute(
        """SELECT order_id,user_id,product_index,plan_index,product_name,
                  plan_code,amount_inr,status,transaction_id,utr,key_code,internal_order_id,delivery_status
           FROM payment_orders WHERE order_id=?""",
        (order_id,),
    ).fetchone()
    conn.close()
    return row


def save_wallet_deposit(deposit_id, user_id, amount_inr, amount_usd, purpose="wallet"):
    conn = db()
    conn.execute("""INSERT OR REPLACE INTO wallet_deposits
        (deposit_id,user_id,amount_inr,amount_usd,status,purpose)
        VALUES(?,?,?,?, 'pending', ?)""",
        (deposit_id, user_id, float(amount_inr), float(amount_usd), purpose))
    conn.commit()
    conn.close()

def get_wallet_deposit(deposit_id):
    conn = db()
    row = conn.execute("""SELECT deposit_id,user_id,amount_inr,amount_usd,status,
        transaction_id,utr,purpose FROM wallet_deposits WHERE deposit_id=?""", (deposit_id,)).fetchone()
    conn.close()
    return row

def get_pending_wallet_deposit_ids(limit=25):
    conn = db()
    rows = conn.execute("SELECT deposit_id FROM wallet_deposits WHERE status='pending' ORDER BY created_at ASC LIMIT ?", (int(limit),)).fetchall()
    conn.close()
    return [r[0] for r in rows]

def mark_wallet_deposit_paid(deposit_id, transaction_id, utr):
    """Atomically mark a verified deposit paid, credit wallet, and activate reseller if applicable."""
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT user_id,amount_usd,purpose,status FROM wallet_deposits WHERE deposit_id=?", (deposit_id,)).fetchone()
        if not row or row[3] != "pending":
            conn.rollback()
            return False
        user_id, amount_usd, purpose, _ = row
        cur = conn.execute("""UPDATE wallet_deposits SET status='paid',transaction_id=?,utr=?
                              WHERE deposit_id=? AND status='pending'""",
                           (transaction_id or "", utr or "", deposit_id))
        if cur.rowcount != 1:
            conn.rollback()
            return False
        user_cur = conn.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (float(amount_usd), int(user_id)))
        if user_cur.rowcount != 1:
            # Roll back the paid marker too: never consume a deposit without crediting its owner.
            conn.rollback()
            print(f"[WALLET] deposit credit aborted; missing user row | {deposit_id} | {user_id}", flush=True)
            return False
        if purpose == "reseller_activation":
            conn.execute("""INSERT INTO resellers(user_id,status) VALUES(?, 'active')
                            ON CONFLICT(user_id) DO UPDATE SET status='active'""", (int(user_id),))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

async def razorpay_create_wallet_qr(amount_inr, user, amount_usd, deposit_id):
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise RuntimeError("Razorpay credentials are missing.")
    amount_paise = int(round(float(amount_inr) * 100))
    close_by = int(time.time()) + 1800
    notes = {"telegram_user_id": str(user.id), "deposit_id": deposit_id, "amount_usd": str(amount_usd)}
    payload = {"type":"upi_qr","name":"ASHRAF X STORE","usage":"single_use","fixed_amount":True,"payment_amount":amount_paise,"description":f"Wallet Balance {deposit_id}","close_by":close_by,"notes":notes}
    client = await _get_http_client()
    r = await client.post(
        f"{RAZORPAY_BASE_URL}/payments/qr_codes",
        auth=(RAZORPAY_KEY_ID,RAZORPAY_KEY_SECRET),
        json=payload,
    )
    if r.status_code not in (200,201):
        raise RuntimeError(f"Razorpay wallet QR creation failed (HTTP {r.status_code}): {r.text[:700]}")
    data=r.json(); qr_id=str(data.get('id','')).strip(); image_url=str(data.get('image_url') or data.get('short_url') or '').strip()
    if not qr_id or not image_url: raise RuntimeError("Razorpay returned incomplete wallet QR data.")
    return {"qr_id":qr_id,"image_url":image_url}

async def fulfill_wallet_deposit(deposit_id):
    row=get_wallet_deposit(deposit_id)
    if not row or row[4] == 'paid': return
    _, user_id, amount_inr, amount_usd, _, _, _, purpose = row
    # deposit_id is also the Razorpay QR id in this implementation
    payments=await razorpay_fetch_qr_payments(deposit_id)
    expected=int(round(float(amount_inr)*100)); match=None
    for p in payments.get('items') or []:
        if not isinstance(p, dict):
            continue
        currency = str(p.get('currency') or '').upper()
        try:
            paid_amount = int(p.get('amount', 0) or 0)
        except (TypeError, ValueError):
            continue
        if (str(p.get('status', '')).lower() == 'captured'
                and currency == 'INR'
                and paid_amount == expected
                and str(p.get('id') or '').strip()):
            match = p
            break
    if not match:
        return
    payment_id=str(match.get('id','')).strip(); utr=str((match.get('acquirer_data') or {}).get('rrn',''))
    if mark_wallet_deposit_paid(deposit_id,payment_id,utr):
        try:
            if purpose == "reseller_activation":
                message = (f"🎉 *RESELLER ACTIVATED!*\n\n"
                           f"💵 Wallet credited: `${float(amount_usd):.2f} USD`\n"
                           f"💳 Deposit: `₹{float(amount_inr):.2f}`\n"
                           f"🏷️ Reseller discount: `20% on all available plans`\n"
                           f"🆔 Deposit: `{deposit_id}`\n\n"
                           "Your full deposit is in your wallet; it was not charged as a fee.")
            else:
                message = (f"🎉 *WALLET RECHARGED*\n\n💵 Added: `${float(amount_usd):.2f} USD`\n"
                           f"💳 Paid: `₹{float(amount_inr):.2f}`\n🆔 Deposit: `{deposit_id}`\n\n"
                           "Your balance has been updated automatically.")
            await TELEGRAM_APPLICATION.bot.send_message(chat_id=user_id,text=ui_html(message),parse_mode='HTML')
        except Exception as e:
            print(f"[RAZORPAY] wallet notification failed | {deposit_id} | {e}",flush=True)

async def reconcile_pending_wallet_deposits():
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET: return
    for deposit_id in get_pending_wallet_deposit_ids(25):
        try: await fulfill_wallet_deposit(deposit_id)
        except Exception as e: print(f"[RAZORPAY] wallet reconciliation failed | {deposit_id} | {e}",flush=True)

def get_pending_payment_ids(limit=25):
    conn = db()
    rows = conn.execute(
        "SELECT order_id FROM payment_orders WHERE order_id LIKE 'qr_%' AND status IN ('pending','processing') ORDER BY created_at ASC LIMIT ?",
        (int(limit),),
    ).fetchall()
    conn.close()
    return [row[0] for row in rows]


def mark_payment_processing(order_id):
    conn = db()
    cur = conn.execute(
        """UPDATE payment_orders
           SET status='processing'
           WHERE order_id=? AND status='pending'""",
        (order_id,),
    )
    changed = cur.rowcount == 1
    conn.commit()
    conn.close()
    return changed


def mark_payment_pending(order_id):
    conn = db()
    conn.execute(
        "UPDATE payment_orders SET status='pending' WHERE order_id=? AND status='processing'",
        (order_id,),
    )
    conn.commit()
    conn.close()

def mark_payment_stock_failed_and_refund(order_id, user_id, refund_usd, transaction_id="", utr=""):
    """Atomically mark one verified, processing order failed and credit its refund once."""
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE payment_orders SET status='stock_failed', transaction_id=?, utr=?, delivery_status='failed' "
            "WHERE order_id=? AND user_id=? AND status='processing'",
            (transaction_id or "", utr or "", order_id, int(user_id)),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        balance_cur = conn.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?",
            (round(float(refund_usd), 2), int(user_id)),
        )
        if balance_cur.rowcount != 1:
            conn.rollback()
            print(f"[RAZORPAY] refund rolled back: user row missing | qr={order_id} | user={user_id}", flush=True)
            return False
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_fulfillment_state(order_id, key_code, internal_order_id):
    conn = db()
    conn.execute(
        """UPDATE payment_orders
           SET key_code=?, internal_order_id=?
           WHERE order_id=? AND status IN ('processing','paid')""",
        (key_code, internal_order_id, order_id),
    )
    conn.commit()
    conn.close()


def mark_delivery_sent(order_id):
    conn = db()
    cur = conn.execute(
        """UPDATE payment_orders SET delivery_status='sent'
           WHERE order_id=? AND status IN ('processing','paid')""",
        (order_id,),
    )
    changed = cur.rowcount == 1
    conn.commit()
    conn.close()
    return changed


def mark_delivery_pending(order_id):
    conn = db()
    conn.execute(
        "UPDATE payment_orders SET delivery_status='pending' WHERE order_id=?",
        (order_id,),
    )
    conn.commit()
    conn.close()


def mark_payment_success(order_id, transaction_id, utr):
    conn = db()
    cur = conn.execute(
        """UPDATE payment_orders
           SET status='paid', transaction_id=?, utr=?
           WHERE order_id=? AND status='processing'""",
        (transaction_id or "", utr or "", order_id),
    )
    changed = cur.rowcount == 1
    conn.commit()
    conn.close()
    return changed


def mark_payment_expired(order_id):
    conn = db()
    conn.execute(
        "UPDATE payment_orders SET status='expired' WHERE order_id=? AND status='pending'",
        (order_id,),
    )
    conn.commit()
    conn.close()


async def _send_razorpay_key(user_id, product_name, plan, expected_amount, qr_id, key):
    await TELEGRAM_APPLICATION.bot.send_message(
        chat_id=user_id,
        text=(
            "🎉 *PAYMENT CONFIRMED*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📦 Product: `{product_name}`\n"
            f"⏱️ Duration: `{plan['duration']}`\n"
            f"💵 Paid: `₹{expected_amount:.2f}`\n"
            f"🆔 QR: `{qr_id}`\n\n"
            "🔑 *YOUR REAL LICENSE KEY:*\n"
            f"`{key}`\n\n"
            "⚡ Razorpay UPI payment verified automatically."
        ),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [
                green("🛒 Shop More", callback_data="btn_shop"),
                blue("📋 My Orders", callback_data="btn_orders"),
            ],
            [blue("📂 Open Product Files", url=product_files_setup_url(product_name))],
        ]),
    )


async def fulfill_razorpay_qr(qr_id):
    fulfillment_started = time.perf_counter()
    # Per-QR lock prevents duplicate webhook/reconciliation runs from creating
    # two keys concurrently.
    lock = RAZORPAY_FULFILLMENT_LOCKS.setdefault(qr_id, asyncio.Lock())
    async with lock:
        try:
            row = get_payment(qr_id)
            if not row:
                print(f"[RAZORPAY] Unknown QR: {qr_id}", flush=True)
                return

            (
                _, user_id, product_index, plan_index, product_name,
                plan_code, expected_amount, status, _, _, stored_key, stored_internal_order, delivery_status
            ) = row

            if status == "paid":
                # Payment is already finalized. If Telegram delivery failed,
                # retry only the saved key; never generate another key.
                if stored_key and delivery_status != "sent":
                    plan = STORE_PRODUCTS[product_name]["plans"][int(plan_index)]
                    try:
                        await _send_razorpay_key(
                            user_id, product_name, plan, float(expected_amount), qr_id, stored_key
                        )
                        mark_delivery_sent(qr_id)
                    except Exception as delivery_error:
                        print(
                            f"[RAZORPAY] saved-key delivery retry failed | qr={qr_id} | {delivery_error}",
                            flush=True,
                        )
                return

            # Fetch authoritative payment information from Razorpay.
            # We only need the QR payments list here; skipping the separate QR
            # metadata request reduces payment-confirmation latency.
            verify_started = time.perf_counter()
            payments_data = await razorpay_fetch_qr_payments(qr_id)
            payments = payments_data.get("items") or []
            print(
                f"[RAZORPAY] authoritative QR verification latency="
                f"{((time.perf_counter() - verify_started) * 1000):.0f}ms | qr={qr_id}",
                flush=True,
            )

            paid_amount_paise = int(round(float(expected_amount) * 100))
            matched_payment = None
            for payment in payments:
                if not isinstance(payment, dict):
                    continue
                p_status = str(payment.get("status", "")).lower()
                p_currency = str(payment.get("currency", "") or "").upper()
                try:
                    p_amount = int(payment.get("amount", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if (
                    p_status == "captured"
                    and p_currency == "INR"
                    and p_amount == paid_amount_paise
                    and str(payment.get("id") or "").strip()
                ):
                    matched_payment = payment
                    break

            if not matched_payment:
                print(
                    f"[RAZORPAY] QR not paid/exact yet | qr={qr_id} "
                    f"expected={paid_amount_paise} payments={len(payments)}",
                    flush=True,
                )
                return

            payment_id = str(matched_payment.get("id", "")).strip()
            utr = str(
                (matched_payment.get("acquirer_data") or {}).get("rrn", "")
            ).strip()

            # Move pending -> processing before generating the key. If the process
            # restarts after generation, stored key + deterministic idempotency key
            # prevent normal webhook retries from creating a fresh order/key.
            newly_processing = False
            if status == "pending":
                if not mark_payment_processing(qr_id):
                    return
                newly_processing = True

            if newly_processing:
                try:
                    await TELEGRAM_APPLICATION.bot.send_message(
                        chat_id=user_id,
                        text=(
                            "✅ *PAYMENT VERIFIED*\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            f"📦 Product: `{product_name}`\n"
                            f"💰 Paid: `₹{float(expected_amount):.2f}`\n\n"
                            "⏳ *YOUR KEY IS BEING GENERATED*\n"
                            "Please wait **30–60 seconds**. Do not press Check Payment again.\n\n"
                            "⚡ Your payment is safe. If generation takes longer, the system will retry automatically."
                        ),
                        parse_mode="Markdown",
                    )
                except Exception as notify_error:
                    print(f"[RAZORPAY] processing notification failed | qr={qr_id} | {notify_error}", flush=True)

            row = get_payment(qr_id)
            if not row:
                return
            stored_key = row[10]
            stored_internal_order = row[11]
            delivery_status = row[12]

            plan = STORE_PRODUCTS[product_name]["plans"][int(plan_index)]
            variant_id = plan.get("variant_id")
            if not variant_id:
                # A confirmed payment for a plan with no provider variant cannot be fulfilled.
                raise RuntimeError(
                    f"OUT OF STOCK / UNAVAILABLE: no exact variant_id configured for {product_name} / {plan_code}"
                )

            key = stored_key
            internal_order = stored_internal_order or ("ORD" + uuid.uuid4().hex[:10].upper())

            if not key:
                # Deterministic idempotency key tied to this Razorpay payment.
                # This is safer than generating a new idempotency key on retries.
                key = await generate_api_key(
                    variant_id,
                    idempotency_key=f"razorpay-qr-{qr_id}",
                )
                save_fulfillment_state(qr_id, key, internal_order)

            # INSERT OR IGNORE keeps the same internal order/key if a retry happens.
            save_order(
                internal_order,
                user_id,
                product_name,
                plan["code"],
                key,
                (inr_to_wallet_usd(expected_amount) if is_reseller(user_id) else float(plan["usd"])),
            )

            # Mark the payment paid only after the real key and internal order
            # are persisted. Delivery has its own state so a Telegram outage can
            # be retried without creating another key.
            if not mark_payment_success(qr_id, payment_id, utr):
                print(
                    f"[RAZORPAY] Payment finalization deferred | qr={qr_id}",
                    flush=True,
                )
                return

            try:
                delivery_started = time.perf_counter()
                await _send_razorpay_key(
                    user_id, product_name, plan, float(expected_amount), qr_id, key
                )
                mark_delivery_sent(qr_id)
                print(
                    f"[RAZORPAY] Telegram key delivery latency="
                    f"{((time.perf_counter() - delivery_started) * 1000):.0f}ms | qr={qr_id}",
                    flush=True,
                )
            except Exception as delivery_error:
                mark_delivery_pending(qr_id)
                print(
                    f"[RAZORPAY] key generated but Telegram delivery failed | "
                    f"qr={qr_id} | {delivery_error}",
                    flush=True,
                )
                return

            print(
                f"[RAZORPAY] QR payment success + real key generated | "
                f"qr={qr_id} | payment={payment_id} | user={user_id} | "
                f"fulfillment_total={((time.perf_counter() - fulfillment_started) * 1000):.0f}ms",
                flush=True,
            )

        except Exception as e:
            current = get_payment(qr_id)
            error_text = str(e).lower()
            stock_failure = any(term in error_text for term in (
                "out of stock", "out-of-stock", "insufficient stock", "stock unavailable",
                "no stock", "sold out", "variant unavailable", "product unavailable",
                "no keys", "key unavailable", "keys unavailable", "no inventory",
                "inventory empty", "inventory unavailable", "no license", "license unavailable",
                "key generation failed", "unable to generate key", "cannot generate key",
                "generation unavailable", "quantity unavailable", "not enough stock",
            ))
            if current and current[7] == "processing" and stock_failure:
                # This branch is reached only after Razorpay server-side verification
                # found a captured payment for this exact QR and exact INR amount.
                # Convert the actual amount paid (not the plan's USD price) to wallet USD.
                _, failed_user_id, _, failed_plan_index, failed_product_name, failed_plan_code, failed_amount_inr, _, payment_id, utr, _, _, _ = current
                refund_usd = inr_to_wallet_usd(failed_amount_inr)
                if mark_payment_stock_failed_and_refund(qr_id, failed_user_id, refund_usd, payment_id, utr):
                    try:
                        await TELEGRAM_APPLICATION.bot.send_message(
                            chat_id=failed_user_id,
                            text=(
                                "❌ *KEY UNAVAILABLE — WALLET REFUNDED*\n"
                                "━━━━━━━━━━━━━━━━━━━━\n"
                                f"📦 Product: `{failed_product_name}`\n"
                                f"⏱️ Plan: `{failed_plan_code}`\n\n"
                                f"💳 Amount paid: `₹{float(failed_amount_inr):.2f}`\n"
                                f"💰 Wallet refund: `${refund_usd:.2f} USD`\n\n"
                                "No key was delivered because the provider reported this plan unavailable."
                            ),
                            parse_mode="Markdown",
                            reply_markup=InlineKeyboardMarkup([[green("🛒 Shop", callback_data="btn_shop"), blue("💰 Wallet", callback_data="btn_profile")]]),
                        )
                    except Exception as notify_error:
                        print(f"[RAZORPAY] stock refund notification failed | qr={qr_id} | {notify_error}", flush=True)
                    print(f"[RAZORPAY] stock refund issued | qr={qr_id} | INR={failed_amount_inr} | USD={refund_usd}", flush=True)
                return

            # Generic/transient failures remain retryable; do not refund until stock failure is explicit.
            if current and current[7] == "processing":
                mark_payment_pending(qr_id)
            print(
                f"[RAZORPAY] QR fulfillment failed | qr={qr_id} | {e}",
                flush=True,
            )
            if current:
                print(
                    f"[RAZORPAY] customer notification suppressed during retry | qr={qr_id}",
                    flush=True,
                )
        finally:
            RAZORPAY_FULFILLMENT_LOCKS.pop(qr_id, None)


async def handle_razorpay_qr_credited(qr_id):
    """Handle a Razorpay QR credited webhook immediately.

    The webhook is only a trigger; fulfillment performs authoritative
    Razorpay verification before generating or delivering a real key.
    """
    try:
        await fulfill_razorpay_qr(qr_id)
    except Exception as e:
        print(f"[RAZORPAY] webhook QR fulfillment failed | qr={qr_id} | {e}", flush=True)


async def automatic_razorpay_qr_retry(qr_id):
    """Webhook follow-up retries for the short window where Razorpay may
    have emitted the event before the QR payments endpoint shows captured.
    The normal per-QR lock + persisted key/idempotency state remains the
    duplicate-protection layer.
    """
    retry_delays = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
    for delay in retry_delays:
        try:
            await asyncio.sleep(delay)
            row = get_payment(qr_id)
            if not row:
                return
            if str(row[7]).lower() == "paid":
                return
            await fulfill_razorpay_qr(qr_id)
            row = get_payment(qr_id)
            if row and str(row[7]).lower() == "paid":
                return
        except Exception as e:
            print(
                f"[RAZORPAY] automatic webhook retry failed | qr={qr_id} | {e}",
                flush=True,
            )

async def reconcile_all_razorpay_payments():
    await reconcile_pending_razorpay_qrs()
    await reconcile_pending_wallet_deposits()

async def reconcile_pending_razorpay_qrs():
    # Webhook is only a trigger. Every pending QR is independently checked
    # against Razorpay's API before fulfillment.
    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        return

    for qr_id in get_pending_payment_ids(limit=25):
        try:
            await fulfill_razorpay_qr(qr_id)
        except Exception as e:
            print(
                f"[RAZORPAY] reconciliation item failed | qr={qr_id} | {e}",
                flush=True,
            )


async def razorpay_watch_qr(qr_id, max_seconds=180):
    """Fast short-lived watcher for a newly-created QR.

    Webhooks remain the primary fast trigger, while this watcher checks the
    authoritative QR payments endpoint at sub-second-to-2-second intervals initially.
    This removes the common 20-30 second wait caused by the safety-net loop
    when a webhook arrives slightly before Razorpay exposes the captured
    payment in the QR payments list.
    """
    started = time.monotonic()
    # Front-load verification checks while the customer is actively paying.
    # Webhook remains the primary trigger; this watcher is the fast safety net.
    delay = 0.5

    while time.monotonic() - started < max_seconds:
        try:
            row = get_payment(qr_id)
            if not row:
                return

            status = str(row[7]).lower()
            if status == "paid":
                return

            await fulfill_razorpay_qr(qr_id)

            row = get_payment(qr_id)
            if row and str(row[7]).lower() == "paid":
                return

        except Exception as e:
            print(f"[RAZORPAY] fast QR watcher error | qr={qr_id} | {e}", flush=True)

        # Keep the first checks fast, then back off gradually to limit API load.
        await asyncio.sleep(delay)
        delay = min(delay + 0.25, 2.0)

    print(f"[RAZORPAY] fast QR watcher expired | qr={qr_id}", flush=True)


async def reconcile_wallet_until_paid(deposit_id, max_seconds=90):
    started=time.monotonic(); delay=1.0
    while time.monotonic()-started < max_seconds:
        row=get_wallet_deposit(deposit_id)
        if not row or row[4]=='paid': return
        try: await fulfill_wallet_deposit(deposit_id)
        except Exception as e: print(f"[RAZORPAY] fast wallet check failed | {deposit_id} | {e}",flush=True)
        row=get_wallet_deposit(deposit_id)
        if row and row[4]=='paid': return
        await asyncio.sleep(delay); delay=min(delay+0.5,3.0)

async def razorpay_reconciliation_loop():
    # Safety-net polling catches missed webhooks, temporary API failures, and
    # temporary VTX key-generation failures. It also retries Telegram delivery
    # using the already-saved key, never generating a second key for the same QR.
    while True:
        try:
            await reconcile_pending_razorpay_qrs()
            await reconcile_pending_wallet_deposits()
        except Exception as e:
            print(f"[RAZORPAY] reconciliation loop error | {e}", flush=True)
        await asyncio.sleep(30)


# ---------------- CUSTOM EMOJI / WHITE-X STYLE ----------------
# Exact custom emoji IDs recovered from the original White X Modz Store message.
CUSTOM_EMOJI_IDS = {
    "store": "5983399041197675256",
    "hello": "5994502837327892086",
    "key": "6005570495603282482",
    "bolt": "6008104758236156926",
    "card": "5987583383021034169",
    "gift": "6030822047150512346",
    "shield": "6019523512908124649",
}

def refresh_emoji_map():
    # Keep the original White-X mapping while allowing the admin to replace
    # any of the seven recovered custom emoji IDs from the Admin Panel.
    global EMOJI_ICON_MAP
    EMOJI_ICON_MAP = {
        "🏪": CUSTOM_EMOJI_IDS["store"], "👋": CUSTOM_EMOJI_IDS["hello"],
        "🔑": CUSTOM_EMOJI_IDS["key"], "🛍": CUSTOM_EMOJI_IDS["store"], "🛍️": CUSTOM_EMOJI_IDS["store"],
        "⚡": CUSTOM_EMOJI_IDS["bolt"], "💳": CUSTOM_EMOJI_IDS["card"], "🎁": CUSTOM_EMOJI_IDS["gift"],
        "🛡": CUSTOM_EMOJI_IDS["shield"], "🛡️": CUSTOM_EMOJI_IDS["shield"], "🧾": CUSTOM_EMOJI_IDS["store"],
        "📋": CUSTOM_EMOJI_IDS["store"], "📦": CUSTOM_EMOJI_IDS["store"], "💰": CUSTOM_EMOJI_IDS["card"],
        "⏱️": CUSTOM_EMOJI_IDS["bolt"], "🎉": CUSTOM_EMOJI_IDS["gift"],
        "💬": CUSTOM_EMOJI_IDS["hello"], "👤": CUSTOM_EMOJI_IDS["hello"], "👑": CUSTOM_EMOJI_IDS["shield"],
        "🎡": CUSTOM_EMOJI_IDS["gift"], "🔴": CUSTOM_EMOJI_IDS["shield"], "💶": CUSTOM_EMOJI_IDS["card"],
        "📁": CUSTOM_EMOJI_IDS["store"], "📱": CUSTOM_EMOJI_IDS["card"], "🔐": CUSTOM_EMOJI_IDS["shield"],
        "❗": CUSTOM_EMOJI_IDS["shield"], "👇": CUSTOM_EMOJI_IDS["hello"], "📩": CUSTOM_EMOJI_IDS["hello"],
        "📤": CUSTOM_EMOJI_IDS["hello"], "💵": CUSTOM_EMOJI_IDS["card"], "🆔": CUSTOM_EMOJI_IDS["shield"],
        "⚠️": CUSTOM_EMOJI_IDS["shield"], "⏳": CUSTOM_EMOJI_IDS["bolt"], "🔄": CUSTOM_EMOJI_IDS["bolt"],
        "❌": CUSTOM_EMOJI_IDS["shield"], "⬅️": CUSTOM_EMOJI_IDS["hello"],
    }

EMOJI_ICON_MAP = {
    "🏪": CUSTOM_EMOJI_IDS["store"],
    "👋": CUSTOM_EMOJI_IDS["hello"],
    "🔑": CUSTOM_EMOJI_IDS["key"],
    "🛍": CUSTOM_EMOJI_IDS["store"],
    "🛍️": CUSTOM_EMOJI_IDS["store"],
    "⚡": CUSTOM_EMOJI_IDS["bolt"],
    "💳": CUSTOM_EMOJI_IDS["card"],
    "🎁": CUSTOM_EMOJI_IDS["gift"],
    "🛡": CUSTOM_EMOJI_IDS["shield"],
    "🛡️": CUSTOM_EMOJI_IDS["shield"],
    # The following UI symbols are not part of the recovered main message.
    # They intentionally reuse the closest recovered monochrome icon family
    # so internal screens do not fall back to colored Unicode emoji.
    "🧾": CUSTOM_EMOJI_IDS["store"],
    "📋": CUSTOM_EMOJI_IDS["store"],
    "📦": CUSTOM_EMOJI_IDS["store"],
    "💰": CUSTOM_EMOJI_IDS["card"],
    "⏱️": CUSTOM_EMOJI_IDS["bolt"],
    "🎉": CUSTOM_EMOJI_IDS["gift"],
    "💬": CUSTOM_EMOJI_IDS["hello"],
    "👤": CUSTOM_EMOJI_IDS["hello"],
    "👑": CUSTOM_EMOJI_IDS["shield"],
    "🎡": CUSTOM_EMOJI_IDS["gift"],
    "🔴": CUSTOM_EMOJI_IDS["shield"],
    "💶": CUSTOM_EMOJI_IDS["card"],
    "📁": CUSTOM_EMOJI_IDS["store"],
    "📱": CUSTOM_EMOJI_IDS["card"],
    "🔐": CUSTOM_EMOJI_IDS["shield"],
    "❗": CUSTOM_EMOJI_IDS["shield"],
    "👇": CUSTOM_EMOJI_IDS["hello"],
    "📩": CUSTOM_EMOJI_IDS["hello"],
    "📤": CUSTOM_EMOJI_IDS["hello"],
    "💵": CUSTOM_EMOJI_IDS["card"],
    "🆔": CUSTOM_EMOJI_IDS["shield"],
    "⚠️": CUSTOM_EMOJI_IDS["shield"],
    "⏳": CUSTOM_EMOJI_IDS["bolt"],
    "🔄": CUSTOM_EMOJI_IDS["bolt"],
    "❌": CUSTOM_EMOJI_IDS["shield"],
    "⬅️": CUSTOM_EMOJI_IDS["hello"],
}

# Load any admin-edited emoji IDs saved in SQLite.
for _emoji_key in CUSTOM_EMOJI_IDS:
    _saved_emoji = get_setting(f"emoji_{_emoji_key}")
    if _saved_emoji:
        CUSTOM_EMOJI_IDS[_emoji_key] = _saved_emoji
refresh_emoji_map()


def custom_emoji(name, fallback):
    emoji_id = CUSTOM_EMOJI_IDS[name]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def ui_html(text):
    """Convert the bot's existing lightweight Markdown UI to HTML and
    replace the exact recovered White X emojis with Telegram custom emojis.
    """
    import html as _html
    import re as _re

    value = _html.escape(str(text), quote=False)

    # Preserve the existing Markdown-like formatting used by the source.
    value = _re.sub(r'`([^`]+)`', r'<code>\1</code>', value)
    value = _re.sub(r'\*\*([^*]+)\*\*', r'<b>\1</b>', value)
    value = _re.sub(r'\*([^*]+)\*', r'<b>\1</b>', value)
    value = _re.sub(r'_([^_]+)_', r'<i>\1</i>', value)

    # Longest first so variation-selector forms are handled correctly.
    for emoji, emoji_id in sorted(EMOJI_ICON_MAP.items(), key=lambda x: len(x[0]), reverse=True):
        value = value.replace(emoji, f'<tg-emoji emoji-id="{emoji_id}">{emoji}</tg-emoji>')

    return value


def button_icon_id(text):
    for emoji, emoji_id in sorted(EMOJI_ICON_MAP.items(), key=lambda x: len(x[0]), reverse=True):
        if str(text).startswith(emoji):
            return emoji_id
    return None

# ---------------- TELEGRAM UI HELPERS ----------------

def ui_button(text, callback_data=None, url=None, style=None, custom_icon_id=None, **kwargs):
    """Build buttons while allowing a per-button custom emoji icon replacement."""
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url

    # python-telegram-bot 22.7+ exposes these Bot API 9.4 fields directly.
    # Use the typed arguments rather than relying on undocumented passthrough.
    if style:
        kwargs["style"] = style

    icon_id = custom_icon_id or button_icon_id(text)
    if icon_id:
        kwargs["icon_custom_emoji_id"] = str(icon_id)
        # Telegram renders the custom icon before the label, so remove the
        # ordinary Unicode prefix to avoid showing both icons together.
        if custom_icon_id:
            first = str(text)[:1]
            if first and first not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 ":
                text = str(text)[1:].lstrip()
        else:
            for emoji in sorted(EMOJI_ICON_MAP, key=len, reverse=True):
                if str(text).startswith(emoji):
                    text = str(text)[len(emoji):].lstrip()
                    break

    return InlineKeyboardButton(text, **kwargs)

def green(text, callback_data=None, url=None, **kwargs):
    return ui_button(text, callback_data=callback_data, url=url, style="success", **kwargs)

def blue(text, callback_data=None, url=None, **kwargs):
    return ui_button(text, callback_data=callback_data, url=url, style="primary", **kwargs)

def red(text, callback_data=None, url=None, **kwargs):
    return ui_button(text, callback_data=callback_data, url=url, style="danger", **kwargs)

async def safe_edit_or_resend(query, context, text, reply_markup=None):
    try:
        await query.edit_message_text(
            text=ui_html(text), reply_markup=reply_markup, parse_mode="HTML"
        )
    except Exception:
        try:
            await query.message.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=ui_html(text),
            reply_markup=reply_markup,
            parse_mode="HTML",
        )

def generate_upi_qr_url(upi_id, amount, order_id):
    pay = (
        f"upi://pay?pa={upi_id}&pn=ASHRAF%20X%20STORE"
        f"&am={amount}&cu=INR&tn={order_id}"
    )
    return (
        "https://api.qrserver.com/v1/create-qr-code/"
        f"?size=350x350&data={urllib.parse.quote(pay)}"
    )


# ---------------- PRODUCT / CATEGORY VISUAL MANAGER ----------------
# Telegram file_id values are stored in SQLite settings/catalog JSON (not local disk),
# so uploaded logos remain reusable across Render restarts while the bot token stays the same.
CATEGORY_DEFAULTS = {
    "non_root": "🤖 Non Root", "root": "🧟 Root Device", "ios": " iOS - iPhone",
    "pc": "💻 PC - Computer", "guild": "🌟 Guild Glory Bot",
}

def product_categories(name, product):
    explicit = product.get("shop_categories")
    if isinstance(explicit, list) and explicit:
        return [x for x in explicit if x in CATEGORY_DEFAULTS]
    value = str(name).lower()
    result = []
    if any(x in value for x in ("ios", "iphone", "ipad")): result.append("ios")
    if any(x in value for x in ("pc", "computer")): result.append("pc")
    if any(x in value for x in ("non root", "nonroot", "apkmod")): result.append("non_root")
    if "root" in value and "non root" not in value and "nonroot" not in value: result.append("root")
    if "guild" in value or "glory bot" in value: result.append("guild")
    return list(dict.fromkeys(result))

def category_logo_file_id(slug):
    return get_setting(f"category_logo_{slug}") or ""

def product_logo_file_id(product):
    return str(product.get("logo_file_id") or category_logo_file_id((product_categories("", product) or [""])[0]) or "")

# ---------------- RAFI-STYLE SHOP NAVIGATION ----------------
SHOP_CATEGORIES = [
    ("non_root", "🤖 Non Root"),
    ("root", "🧟 Root Device"),
    ("ios", " iOS - iPhone"),
    ("pc", "💻 PC - Computer"),
    ("guild", "🌟 Guild Glory Bot"),
]

def product_shop_categories(name, product):
    return product_categories(name, product)

async def show_shop_categories(query, context):
    context.user_data.pop("shop_category", None)
    text = (
        "🏪 — *ASHRAF X STORE — SHOP* — 🏪\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "🔥 *Choose your device category:*"
    )
    kb = [[blue(label, callback_data=f"shopcat_{slug}")] for slug, label in SHOP_CATEGORIES]
    kb.append([green("↩️ Back to Menu", callback_data="main_menu")])
    await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))

async def show_category_products(query, context, slug):
    category = dict(SHOP_CATEGORIES).get(slug)
    if not category:
        await query.answer("Category not found.", show_alert=True)
        return
    context.user_data["shop_category"] = slug
    items = []
    for index, (name, product) in enumerate(catalog_products()):
        if product_enabled(product) and slug in product_shop_categories(name, product):
            items.append((index, name, product))
    text = (
        "⭐ *Product Lineup*\n\n"
        "➡️ 🔑 Premium Keys\n"
        "➡️ ⚡ Instant Delivery\n"
        "➡️ 🔒 Secure Payment\n"
        "➡️ 🏆 24/7 Support\n\n"
        "📦 *Pick what you want 👇*\n"
        "_Tap any product to see options._"
    )
    kb = [[blue(f"{product.get('logo_emoji') or '🛒'} {name}", callback_data=f"prod_{index}")] for index, name, product in items]
    if not items:
        text += "\n\n_This category is being prepared. Check back soon._"
    kb.append([green("⬅️ Categories", callback_data="btn_shop")])
    logo_id = category_logo_file_id(slug)
    if logo_id:
        try:
            await context.bot.send_photo(chat_id=query.message.chat_id, photo=logo_id, caption=category)
        except Exception as exc:
            print(f"[UI] category logo send failed for {slug}: {exc}", flush=True)
    await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))

# ---------------- START / ADMIN ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    row = get_user_data(user.id, user.username)
    if maintenance_mode() and not is_admin(user):
        text = "🛠️ *STORE MAINTENANCE*\n\nThe store is temporarily under maintenance. Please try again shortly."
        markup = InlineKeyboardMarkup([[blue("🎬 Tutorial", callback_data="btn_tutorial")], [blue("💬 Support", url=f"https://t.me/{support_username()}")]])
        if update.message:
            await update.message.reply_text(ui_html(text), reply_markup=markup, parse_mode="HTML")
        else:
            await safe_edit_or_resend(update.callback_query, context, text, markup)
        return
    balance = row[2]

    # Optional referral attribution: /start ref_<telegram_user_id>
    if context.args:
        token = str(context.args[0]).strip()
        if token.startswith("ref_"):
            try:
                register_referral(user.id, int(token[4:]))
            except (TypeError, ValueError):
                pass

    # Product deep-link: https://t.me/<bot>?start=product_<product_id>
    # Resolve by the current catalog ID; never accept price/variant values from a URL.
    if context.args:
        token = str(context.args[0]).strip()
        if token.startswith("product_"):
            try:
                requested_pid = int(token.split("_", 1)[1])
                found = next(((i, n, p) for i, (n, p) in enumerate(catalog_products())
                              if int(p.get("product_id", -1)) == requested_pid and product_enabled(p)), None)
                if found:
                    idx, pname, product = found
                    plans = product.get("plans", [])
                    detail = f"🔑 *{pname}*\n━━━━━━━━━━━━━━━━━━━━\n\n📦 *Plans & Pricing:*\n"
                    kb = []
                    for pi, plan in enumerate(plans):
                        if not plan_can_be_selected(plan): continue
                        price = wallet_price_usd(plan, user.id)
                        detail += f"• {plan.get('duration','Plan')} — ${price:.2f}\n"
                        kb.append([green(f"🛒 Buy {plan.get('duration','Plan')} — ${price:.2f}", callback_data=f"select_{idx}_{pi}")])
                    kb.append([blue("📁 Files & Setup", url=product_files_setup_url(pname))])
                    kb.append([blue("‹ Main Menu", callback_data="main_menu")])
                    logo = product_logo_file_id(product)
                    if logo:
                        try: await update.message.reply_photo(photo=logo, caption=pname)
                        except Exception as exc: print(f"[UI] product logo send failed: {exc}", flush=True)
                    await update.message.reply_text(ui_html(detail), reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")
                    return
            except (TypeError, ValueError):
                pass

    text = (
        "👑 — *ASHRAF X STORE* — 👑\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"👋 *Welcome, {user.first_name}! \n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⭐ *— SHOP FEATURES —* ⭐\n\n"
        "├ 🔑 Premium Game Keys\n"
        "├ ⚡ Instant Delivery 24/7\n"
        "├ 💳 Secure Payment\n"
        "├ 🛍️ Best Prices\n"
        "├ 🎁 Referral Rewards\n"
        "└ 🛡️ 24/7 Support\n\n"
        f"💰 *Balance: ${balance:.2f}*\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🚀 *Click Shop Now to Start!*"
    )
    keyboard = [
        [blue("🛒 Shop Now", callback_data="btn_shop")],
        [blue("💰 Add Balance", callback_data="btn_add_balance"), blue("📜 My Orders", callback_data="btn_orders")],
        [blue("👤 Profile", callback_data="btn_profile"), blue("🎬 Tutorial", callback_data="btn_tutorial")],
        [blue("🎁 Refer & Earn", callback_data="btn_referral")],
        [blue("📁 Files & Setup ↗", url=files_setup_url())],
        [red("🤖 Root Service ↗", callback_data="btn_root_service"), blue("📞 Get Help ↗", url=f"https://t.me/{support_username()}")],
    ]
    if is_admin(user):
        keyboard.insert(0, [red("🛠️ ADMIN PANEL", callback_data="admin_panel")])

    markup = InlineKeyboardMarkup(keyboard)
    if update.message:
        await update.message.reply_text(ui_html(text), reply_markup=markup, parse_mode="HTML")
    else:
        await safe_edit_or_resend(update.callback_query, context, text, markup)

async def add_balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.message.reply_text("❌ Admin only.")
        return
    try:
        identifier = context.args[0]
        amount = float(context.args[1])
        if amount <= 0:
            raise ValueError
        row = find_user_exact(identifier)
        if not row:
            raise LookupError
        update_balance(int(row[0]), amount)
        await update.message.reply_text(
            ui_html(f"✅ Added `${amount:.2f} USD` to `{row[0]}` (@{row[1] or 'NoUsername'})."),
            parse_mode="HTML",
        )
    except LookupError:
        await update.message.reply_text(
            ui_html("❌ User not found. Use a valid Telegram User ID or @username."), parse_mode="HTML"
        )
    except Exception:
        await update.message.reply_text(
            ui_html("Usage: `/addbalance USER_ID_OR_USERNAME AMOUNT`\nExample: `/addbalance @username 5`"), parse_mode="HTML"
        )


# ---------------- ADMIN PANEL ----------------

async def admin_panel_view(query, context):
    text = (
        "🛠️ *ADMIN CONTROL PANEL*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Users: `{get_total_users_count()}`\n"
        f"📦 Orders: `{count_all_orders()}`\n"
        f"💰 Today Sales: `${count_today_sales():.2f}`\n"
        f"⏳ Pending Payments: `{count_pending_payments()}`\n"
        f"🛍️ Products: `{len(STORE_PRODUCTS)}` / Active `{len(active_catalog_products())}`\n\n"
        "Select an admin function:"
    )
    kb = [
        [green("📢 Broadcast", callback_data="adm_broadcast")],
        [blue("🛍️ Products / Plans", callback_data="adm_products")],
        [blue("👤 Users / Wallet", callback_data="adm_users")],
        [blue("📋 Orders / Payments", callback_data="adm_orders")],
        [blue("⚙️ Store Settings", callback_data="adm_settings")],
        [blue("🎨 Custom Emoji IDs", callback_data="adm_emojis")],
        [blue("🖼️ Product / Category Logos", callback_data="adm_logos")],
        [blue("‹ Back to Main Menu", callback_data="main_menu")],
    ]
    await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))

async def admin_products_view(query, context):
    kb=[]
    for i,(name,product) in enumerate(catalog_products()):
        icon = "🗑️" if product.get("removed", False) else product_status_emoji(product)
        label = f"{icon} {name}" + (" [REMOVED — RESTORE AVAILABLE]" if product.get("removed", False) else "")
        kb.append([blue(label, callback_data=f"adm_prod_{i}")])
    kb += [
        [green("➕ Add Product / Plan", callback_data="adm_add_product")],
        [blue("‹ Admin Panel", callback_data="admin_panel")],
    ]
    text=("🛍️ *PRODUCT MANAGEMENT*\n━━━━━━━━━━━━━━━━━━━━\n"
          "🟢 Active  ·  ❌ Maintenance / Disabled\n\n"
          "Choose a product to edit its plans, prices, variant IDs or status.")
    await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))

async def admin_product_detail(query, context, index):
    name, product = catalog_products()[index]
    status="ACTIVE" if product_enabled(product) else "MAINTENANCE / DISABLED"
    text=(f"🛍️ *{name}*\n━━━━━━━━━━━━━━━━━━━━\n"
          f"Product ID: `{product.get('product_id','-')}`\n"
          f"Status: {product_status_emoji(product)} `{status}`\n"
          f"Status Emoji: `{product_status_emoji(product)}`\n"
          f"Shop Categories: `{', '.join(product_categories(name, product)) or 'Not mapped'}`\n"
          f"Files/Setup Link: `{product.get('setup_url') or 'Using default store link'}`\n\n*Plans:*\n")
    kb=[]
    for j,plan in enumerate(product.get("plans",[])):
        text += f"{j+1}. `{plan.get('duration','-')}` · ${float(plan.get('usd',0)):.2f} · ₹{plan.get('inr',0)} · VID `{plan.get('variant_id','-')}`\n"
        kb.append([
            blue(f"✏️ {plan.get('duration','Plan')} · ${float(plan.get('usd',0)):.2f}", callback_data=f"adm_plan_{index}_{j}"),
            red("🗑️ Remove", callback_data=f"adm_remove_plan_{index}_{j}"),
        ])
    kb += [
        [green("➕ Add Plan", callback_data=f"adm_add_plan_{index}")],
        [blue("✏️ Status Emoji", callback_data=f"adm_status_emoji_{index}")],
        [blue("📁 Set Product Files/Telegram Link", callback_data=f"adm_setup_url_{index}")],
        [blue("🗂️ Set Shop Categories", callback_data=f"adm_product_cats_{index}")],
    ]
    if product.get("removed", False):
        kb.append([green("♻️ Restore Product", callback_data=f"adm_restore_{index}")])
    else:
        kb.append([blue("🔄 Enable / Disable", callback_data=f"adm_toggle_{index}")])
        kb.append([red("🗑️ Remove Product", callback_data=f"adm_remove_{index}")])
    kb.append([blue("‹ Products", callback_data="adm_products")])
    await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))

async def admin_plan_detail(query, context, pidx, lidx):
    name, product, plan = admin_get_plan(pidx,lidx)
    if plan is None:
        await query.answer("Plan not found.", show_alert=True); return
    text=(f"✏️ *EDIT PLAN*\n━━━━━━━━━━━━━━━━━━━━\n"
          f"Product: `{name}`\n"
          f"Duration: `{plan.get('duration','-')}`\n"
          f"Variant ID: `{plan.get('variant_id','-')}`\n"
          f"USD: `${float(plan.get('usd',0)):.2f}`\n"
          f"INR: `₹{plan.get('inr',0)}`\n\n"
          "Choose what to change:")
    kb=[
        [blue("💵 Edit USD Price", callback_data=f"adm_edit_usd_{pidx}_{lidx}"), blue("₹ Edit INR", callback_data=f"adm_edit_inr_{pidx}_{lidx}")],
        [blue("🆔 Edit Variant ID", callback_data=f"adm_edit_vid_{pidx}_{lidx}")],
        [blue("⏱️ Edit Duration", callback_data=f"adm_edit_duration_{pidx}_{lidx}")],
        [red("🗑️ Remove Plan", callback_data=f"adm_remove_plan_{pidx}_{lidx}"), blue("‹ Back", callback_data=f"adm_prod_{pidx}")],
    ]
    await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))

async def admin_users_view(query, context):
    total,today,month=get_user_stats()
    text=("👤 *USER / WALLET MANAGEMENT*\n━━━━━━━━━━━━━━━━━━━━\n"
          f"👥 Total Users: `{total}`\n"
          f"🆕 Today New: `{today}`\n"
          f"📅 This Month: `{month}`\n\n"
          "Search by Telegram User ID or username.")
    kb=[[green("💰 Add Balance", callback_data="adm_add_balance"), blue("🔎 Search User", callback_data="adm_search_user")],
        [blue("👥 All Users", callback_data="adm_all_users")],
        [blue("‹ Admin Panel", callback_data="admin_panel")]]
    await safe_edit_or_resend(query,context,text,InlineKeyboardMarkup(kb))

async def admin_all_users_view(query, context, offset=0):
    conn=db()
    rows=conn.execute("SELECT user_id,username,balance FROM users ORDER BY user_id DESC LIMIT 20 OFFSET ?",(int(offset),)).fetchall()
    conn.close()
    kb=[]
    for uid,uname,bal in rows:
        kb.append([blue(f"{uname or 'NoUsername'} · {uid} · ${float(bal):.2f}",callback_data=f"adm_user_{uid}")])
    nav=[]
    if offset>0: nav.append(blue("‹ Previous",callback_data=f"adm_all_users_{max(0,offset-20)}"))
    if len(rows)==20: nav.append(blue("Next ›",callback_data=f"adm_all_users_{offset+20}"))
    if nav: kb.append(nav)
    kb.append([blue("‹ Users",callback_data="adm_users")])
    text=f"👥 *ALL USERS*\n━━━━━━━━━━━━━━━━━━━━\nShowing `{offset+1}`–`{offset+len(rows)}`" if rows else "👥 *ALL USERS*\n\nNo users found."
    await safe_edit_or_resend(query,context,text,InlineKeyboardMarkup(kb))

async def admin_orders_view(query, context):
    conn=db()
    payments=conn.execute("SELECT order_id,user_id,product_name,amount_inr,status,created_at FROM payment_orders ORDER BY created_at DESC LIMIT 8").fetchall()
    orders=conn.execute("SELECT order_id,user_id,product_name,amount,status,date FROM orders ORDER BY date DESC LIMIT 8").fetchall()
    conn.close()
    text="📋 *ORDERS / PAYMENTS*\n━━━━━━━━━━━━━━━━━━━━\n"
    text += "*Recent Orders:*\n"
    for r in orders:
        text += f"`{r[0]}` · `{r[1]}` · {r[2][:22]} · ${float(r[3]):.2f} · `{r[4]}`\n"
    text += "\n*Recent UPI Payments:*\n"
    for r in payments:
        text += f"`{r[0]}` · `{r[1]}` · ₹{float(r[3]):.0f} · `{r[4]}`\n"
    if not orders and not payments: text += "No records yet.\n"
    kb=[[blue("🔎 Search Order",callback_data="adm_search_order")],[blue("‹ Admin Panel",callback_data="admin_panel")]]
    await safe_edit_or_resend(query,context,text,InlineKeyboardMarkup(kb))

async def admin_settings_view(query, context):
    text=("⚙️ *STORE SETTINGS*\n━━━━━━━━━━━━━━━━━━━━\n"
          f"💳 UPI: `{get_setting('upi_id')}`\n"
          f"🌐 Binance: `{get_setting('binance_id')}`\n"
          f"📁 Files & Setup: `{files_setup_url()}`\n"
          f"🎬 Tutorial Video: `{tutorial_video_url() or 'Not Set'}`\n"
          f"🛠️ Maintenance: `{'ON' if maintenance_mode() else 'OFF'}`\n"
          f"💬 Support: `@{support_username()}`\n\n"
          "Payment/API credentials remain in Render Environment Variables.")
    kb=[[blue("✏️ Change UPI",callback_data="adm_change_upi")],
        [blue("✏️ Change Binance",callback_data="adm_change_binance")],
        [blue("📁 Change Files & Setup",callback_data="adm_change_files")],
        [blue("🎬 Set Tutorial Video",callback_data="adm_change_tutorial")],
        [green("🟢 Turn Maintenance ON",callback_data="adm_maintenance_on")],
        [red("❌ Turn Maintenance OFF",callback_data="adm_maintenance_off")],
        [blue("💬 Change Support",callback_data="adm_change_support")],
        [blue("‹ Admin Panel",callback_data="admin_panel")]]
    await safe_edit_or_resend(query,context,text,InlineKeyboardMarkup(kb))

async def admin_emoji_view(query, context):
    text=("🎨 *CUSTOM EMOJI IDs*\n━━━━━━━━━━━━━━━━━━━━\n"
          "These IDs control the custom icons used across the store UI.\n\n")
    for k,v in CUSTOM_EMOJI_IDS.items(): text += f"`{k}` → `{v}`\n"
    text += ("\nTo set an animated emoji: tap a slot below, then send that custom emoji "
             "from your Telegram Premium emoji panel. The bot reads its real ID automatically.\n"
             "You can also paste a numeric custom emoji ID if needed.")
    kb=[]
    for k in CUSTOM_EMOJI_IDS:
        kb.append([blue(f"✏️ Set {k}",callback_data=f"adm_emoji_{k}")])
    kb.append([blue("‹ Admin Panel",callback_data="admin_panel")])
    await safe_edit_or_resend(query,context,text,InlineKeyboardMarkup(kb))

async def admin_logo_view(query, context):
    text = ("🖼️ *LOGO & CATEGORY MANAGER*\n━━━━━━━━━━━━━━━━━━━━\n"
            "Product logo: choose a product, then send a photo.\n"
            "Category default: new products can inherit the selected category logo.\n\n"
            "Photo uploads are stored as Telegram file_id values, not temporary Render files.")
    kb = [[blue(label, callback_data=f"adm_catlogo_{slug}")] for slug, label in SHOP_CATEGORIES]
    kb.append([green("🛍️ Set Product Logo", callback_data="adm_product_logo")])
    kb.append([blue("‹ Admin Panel", callback_data="admin_panel")])
    await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))

# ---------------- BUTTON HANDLER ----------------

def clear_admin_input_state(context):
    """Clear any pending Admin Panel text prompt and its temporary selectors."""
    for key in (
        "waiting_for",
        "waiting_for_photo",
        "admin_wallet_user",
        "admin_product_index",
        "admin_plan_index",
        "admin_setup_product_index",
        "admin_status_product_index",
        "admin_emoji_key",
    ):
        context.user_data.pop(key, None)


async def button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    # These callbacks leave the current text-entry prompt or are explicit
    # Cancel destinations. Clear it before rendering the destination screen.
    if (
        data in {
            "admin_panel", "adm_products", "adm_users", "adm_orders",
            "adm_settings", "adm_emojis", "adm_logos", "main_menu",
        }
        or data.startswith(("adm_user_", "adm_prod_", "adm_plan_"))
    ):
        clear_admin_input_state(context)
    user = update.effective_user
    user_row = get_user_data(user.id, user.username)
    balance = user_row[2]

    if maintenance_mode() and not is_admin(user) and data not in {"btn_tutorial", "main_menu"}:
        await query.answer("🛠️ Store is currently under maintenance.", show_alert=True)
        return

    if data == "admin_panel":
        if not is_admin(user):
            await query.answer("Access denied.", show_alert=True)
            return
        await admin_panel_view(query, context)
        return

    if data == "adm_products":
        if is_admin(user): await admin_products_view(query, context)
        return

    if data.startswith("adm_prod_"):
        if is_admin(user):
            try: await admin_product_detail(query, context, int(data.split("_")[-1]))
            except Exception: await query.answer("Invalid product.", show_alert=True)
        return

    if data.startswith("adm_plan_"):
        if is_admin(user):
            try:
                _,_,pidx,lidx=data.split("_")
                await admin_plan_detail(query,context,int(pidx),int(lidx))
            except Exception: await query.answer("Invalid plan.", show_alert=True)
        return

    if data == "adm_users":
        if is_admin(user): await admin_users_view(query,context)
        return
    if data == "adm_orders":
        if is_admin(user): await admin_orders_view(query,context)
        return
    if data == "adm_settings":
        if is_admin(user): await admin_settings_view(query,context)
        return
    if data == "adm_emojis":
        if is_admin(user): await admin_emoji_view(query,context)
        return

    if data == "adm_logos":
        if is_admin(user): await admin_logo_view(query, context)
        return

    if data.startswith("adm_catlogo_"):
        if is_admin(user):
            slug = data[len("adm_catlogo_"):]
            if slug not in CATEGORY_DEFAULTS:
                await query.answer("Invalid category.", show_alert=True); return
            context.user_data["waiting_for_photo"] = {"kind": "category", "slug": slug}
            await safe_edit_or_resend(query, context, f"🖼️ Send the new default logo photo for *{CATEGORY_DEFAULTS[slug]}*. Send /cancel to cancel.", InlineKeyboardMarkup([[red("Cancel", callback_data="adm_logos")]]))
        return

    if data == "adm_product_logo":
        if is_admin(user):
            kb = [[blue(name, callback_data=f"adm_setprodlogo_{i}")] for i, (name, _) in enumerate(catalog_products())]
            kb.append([blue("‹ Logos", callback_data="adm_logos")])
            await safe_edit_or_resend(query, context, "Choose the product whose logo you want to upload:", InlineKeyboardMarkup(kb))
        return

    if data.startswith("adm_setprodlogo_"):
        if is_admin(user):
            try:
                pidx = int(data.rsplit("_", 1)[1]); name = admin_product_name(pidx)
                if not name: raise ValueError
                context.user_data["waiting_for_photo"] = {"kind": "product", "index": pidx}
                await safe_edit_or_resend(query, context, f"🖼️ Send the logo photo for *{name}*. Send /cancel to cancel.", InlineKeyboardMarkup([[red("Cancel", callback_data="adm_logos")]]))
            except Exception:
                await query.answer("Product not found.", show_alert=True)
        return

    if data == "adm_add_balance":
        if is_admin(user):
            context.user_data["waiting_for"]="admin_balance_user"
            await safe_edit_or_resend(query,context,"💰 Send Telegram User ID or @username:",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_users")]]))
        return

    if data == "adm_search_user":
        if is_admin(user):
            context.user_data["waiting_for"]="admin_search_user"
            await safe_edit_or_resend(query,context,"🔎 Send User ID or @username:",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_users")]]))
        return

    if data == "adm_all_users":
        if is_admin(user): await admin_all_users_view(query,context,0)
        return

    if data.startswith("adm_all_users_"):
        if is_admin(user):
            try: await admin_all_users_view(query,context,int(data.rsplit("_",1)[1]))
            except Exception: await query.answer("Invalid page.",show_alert=True)
        return

    if data.startswith("adm_user_"):
        if is_admin(user):
            try:
                uid=int(data.split("_")[-1]); row=get_user_data(uid)
                orders=user_orders_admin(uid)
                total_paid,last,payments=get_user_admin_summary(uid)
                last_text=f"{last[0]} · {last[1]} · ${float(last[2]):.2f} · {last[3]}" if last else "No purchase"
                pay_text="No payment records"
                if payments:
                    pay_text="\n".join(f"{r[0]} · {r[1]} · delivery={r[4] or 'pending'}" for r in payments[:3])
                text=(f"👤 *USER DETAILS*\n━━━━━━━━━━━━━━━━━━━━\n"
                      f"🆔 ID: `{row[0]}`\n"
                      f"📱 Username: @{row[1] or 'NoUsername'}\n"
                      f"💰 Wallet: `${float(row[2]):.2f}`\n"
                      f"💵 Total Paid: `${total_paid:.2f}`\n"
                      f"📋 Orders: `{len(orders)}`\n"
                      f"🛒 Last Purchase: `{last_text}`\n\n"
                      f"🔎 Recent Payments:\n`{pay_text}`")
                kb=[[green("💰 Add Wallet",callback_data=f"adm_wallet_add_{uid}"),red("➖ Deduct Wallet",callback_data=f"adm_wallet_sub_{uid}")],
                    [blue("📋 View Orders",callback_data=f"adm_user_orders_{uid}")],
                    [blue("‹ Users",callback_data="adm_users")]]
                await safe_edit_or_resend(query,context,text,InlineKeyboardMarkup(kb))
            except Exception: await query.answer("User not found.",show_alert=True)
        return

    if data.startswith("adm_user_orders_"):
        if is_admin(user):
            uid=int(data.split("_")[-1]); rows=user_orders_admin(uid)
            text=f"📋 *ORDERS FOR `{uid}`*\n━━━━━━━━━━━━━━━━━━━━\n"
            for r in rows: text += f"`{r[0]}` · {r[2]} · `{r[3]}` · ${float(r[4]):.2f} · `{r[5]}`\n"
            if not rows: text += "No orders.\n"
            await safe_edit_or_resend(query,context,text,InlineKeyboardMarkup([[blue("‹ User",callback_data=f"adm_user_{uid}")]]))
        return

    if data.startswith("adm_wallet_add_") or data.startswith("adm_wallet_sub_"):
        if is_admin(user):
            uid=int(data.split("_")[-1]); context.user_data["waiting_for"]="admin_wallet_add" if data.startswith("adm_wallet_add_") else "admin_wallet_sub"; context.user_data["admin_wallet_user"]=uid
            await safe_edit_or_resend(query,context,"💰 Send amount in USD (example: `5`):",InlineKeyboardMarkup([[red("❌ Cancel",callback_data=f"adm_user_{uid}")]]))
        return

    if data == "adm_search_order":
        if is_admin(user):
            context.user_data["waiting_for"]="admin_search_order"
            await safe_edit_or_resend(query,context,"🔎 Send Order ID or Razorpay QR ID:",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_orders")]]))
        return

    if data == "adm_broadcast":
        if is_admin(user):
            context.user_data["waiting_for"]="admin_broadcast"
            await safe_edit_or_resend(query,context,"📢 *BROADCAST*\n\nSend the message you want to broadcast to all registered users.",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="admin_panel")]]))
        return

    if data == "adm_add_product":
        if is_admin(user):
            context.user_data["waiting_for"]="admin_add_product"
            await safe_edit_or_resend(query,context,"➕ *ADD PRODUCT / PLAN*\n\nSend one line:\n`Product Name | Product ID | Duration | Variant ID | USD Price | INR Price`\n\nIf the product already exists, a new plan is added to it.",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_products")]]))
        return

    if data.startswith("adm_add_plan_"):
        if is_admin(user):
            pidx=int(data.split("_")[-1]); context.user_data["waiting_for"]="admin_add_plan"; context.user_data["admin_product_index"]=pidx
            await safe_edit_or_resend(query,context,"➕ Send plan:\n`Duration | Variant ID | USD Price | INR Price`",InlineKeyboardMarkup([[red("❌ Cancel",callback_data=f"adm_prod_{pidx}")]]))
        return

    if data.startswith("adm_product_cats_"):
        if is_admin(user):
            try:
                pidx = int(data.rsplit("_", 1)[1]); pname = admin_product_name(pidx)
                if not pname: raise ValueError
                selected = product_categories(pname, STORE_PRODUCTS[pname])
                kb = []
                for slug, label in SHOP_CATEGORIES:
                    mark = "✅ " if slug in selected else "▫️ "
                    kb.append([blue(mark + label, callback_data=f"adm_togglecat_{pidx}_{slug}")])
                kb.append([green("💾 Save Categories", callback_data=f"adm_savecats_{pidx}")])
                kb.append([blue("‹ Product", callback_data=f"adm_prod_{pidx}")])
                context.user_data[f"admin_cat_selection_{pidx}"] = selected
                await safe_edit_or_resend(query, context, f"🗂️ Choose one or more shop categories for *{pname}*:", InlineKeyboardMarkup(kb))
            except Exception:
                await query.answer("Product not found.", show_alert=True)
        return

    if data.startswith("adm_togglecat_"):
        if is_admin(user):
            try:
                _, _, pidx, slug = data.split("_")
                pidx = int(pidx)
                if slug not in CATEGORY_DEFAULTS: raise ValueError
                selected = context.user_data.setdefault(f"admin_cat_selection_{pidx}", [])
                if slug in selected: selected.remove(slug)
                else: selected.append(slug)
                pname = admin_product_name(pidx)
                kb = []
                for cslug, label in SHOP_CATEGORIES:
                    mark = "✅ " if cslug in selected else "▫️ "
                    kb.append([blue(mark + label, callback_data=f"adm_togglecat_{pidx}_{cslug}")])
                kb += [[green("💾 Save Categories", callback_data=f"adm_savecats_{pidx}")], [blue("‹ Product", callback_data=f"adm_prod_{pidx}")]]
                await safe_edit_or_resend(query, context, f"🗂️ Choose categories for *{pname}*:", InlineKeyboardMarkup(kb))
            except Exception:
                await query.answer("Invalid category selection.", show_alert=True)
        return

    if data.startswith("adm_savecats_"):
        if is_admin(user):
            try:
                pidx = int(data.rsplit("_", 1)[1]); pname = admin_product_name(pidx)
                selected = context.user_data.pop(f"admin_cat_selection_{pidx}", [])
                if not pname or not selected: raise ValueError
                STORE_PRODUCTS[pname]["shop_categories"] = selected
                save_catalog()
                await query.answer("Categories saved.", show_alert=True)
                await admin_product_detail(query, context, pidx)
            except Exception:
                await query.answer("Select at least one category.", show_alert=True)
        return

    if data.startswith("adm_setup_url_"):
        if is_admin(user):
            pidx = int(data.split("_")[-1])
            name = admin_product_name(pidx)
            if not name:
                await query.answer("Product not found.", show_alert=True)
                return
            context.user_data["waiting_for"] = "admin_product_setup_url"
            context.user_data["admin_setup_product_index"] = pidx
            await safe_edit_or_resend(
                query, context,
                "📁 Send this product's Telegram channel/group link (https://t.me/...).\n\n"
                "Send `default` to use the store-wide Files & Setup link instead.",
                InlineKeyboardMarkup([[red("❌ Cancel", callback_data=f"adm_prod_{pidx}")]])
            )
        return

    if data.startswith("adm_status_emoji_"):
        if is_admin(user):
            pidx=int(data.split("_")[-1]); context.user_data["waiting_for"]="admin_status_emoji"; context.user_data["admin_status_product_index"]=pidx
            await safe_edit_or_resend(query,context,"✏️ Send the status emoji for this product. Example: 🟢 or ❌",InlineKeyboardMarkup([[red("❌ Cancel",callback_data=f"adm_prod_{pidx}")]]))
        return

    if data.startswith("adm_toggle_"):
        if is_admin(user):
            pidx=int(data.split("_")[-1]); name=admin_product_name(pidx)
            if name:
                STORE_PRODUCTS[name]["disabled"]=not product_enabled(STORE_PRODUCTS[name])
                STORE_PRODUCTS[name]["status_emoji"] = "🟢" if product_enabled(STORE_PRODUCTS[name]) else "❌"
                save_catalog()
                await admin_product_detail(query,context,pidx)
        return

    if data.startswith("adm_remove_") and not data.startswith("adm_remove_plan_"):
        if is_admin(user):
            pidx=int(data.split("_")[-1]); name=admin_product_name(pidx)
            if name:
                STORE_PRODUCTS[name]["removed"]=True; STORE_PRODUCTS[name]["disabled"]=True; save_catalog()
                await admin_products_view(query,context)
        return

    if data.startswith("adm_restore_"):
        if is_admin(user):
            try:
                pidx = int(data.split("_")[-1])
                name = admin_product_name(pidx)
                if not name:
                    await query.answer("Product not found.", show_alert=True)
                    return
                STORE_PRODUCTS[name].pop("removed", None)
                STORE_PRODUCTS[name]["disabled"] = False
                STORE_PRODUCTS[name]["vtx_unavailable"] = False
                save_catalog()
                await query.answer("Product restored.", show_alert=True)
                await admin_product_detail(query, context, pidx)
            except Exception:
                await query.answer("Could not restore product.", show_alert=True)
        return

    if data.startswith("adm_remove_plan_"):
        if is_admin(user):
            parts=data.split("_")
            pidx=int(parts[3]); lidx=int(parts[4])
            name=admin_product_name(pidx)
            if not name:
                await query.answer("Product not found.", show_alert=True)
                return
            plans=STORE_PRODUCTS[name].get("plans",[])
            if not (0 <= lidx < len(plans)):
                await query.answer("Plan not found.", show_alert=True)
                return
            if len(plans) <= 1:
                await query.answer("Cannot remove the last plan. Remove the product instead.", show_alert=True)
                return
            plans.pop(lidx)
            save_catalog()
            await query.answer("Plan removed.", show_alert=True)
            await admin_product_detail(query,context,pidx)
        return

    if data.startswith("adm_edit_usd_") or data.startswith("adm_edit_inr_") or data.startswith("adm_edit_vid_") or data.startswith("adm_edit_duration_"):
        if is_admin(user):
            parts=data.split("_")
            action=parts[2]
            pidx=int(parts[3])
            lidx=int(parts[4])
            context.user_data["waiting_for"]={"usd":"admin_edit_usd","inr":"admin_edit_inr","vid":"admin_edit_vid","duration":"admin_edit_duration"}[action]
            context.user_data["admin_product_index"]=pidx; context.user_data["admin_plan_index"]=lidx
            labels={"usd":"new USD price (example: 2.50)","inr":"new INR price (example: 200)","vid":"new Variant ID","duration":"new duration (example: 7 Days)"}
            await safe_edit_or_resend(query,context,f"✏️ Send {labels[action]}:",InlineKeyboardMarkup([[red("❌ Cancel",callback_data=f"adm_plan_{pidx}_{lidx}")]]))
        return

    if data.startswith("adm_emoji_"):
        if is_admin(user):
            key=data[len("adm_emoji_"):]; context.user_data["waiting_for"]="admin_emoji"; context.user_data["admin_emoji_key"]=key
            await safe_edit_or_resend(
                query, context,
                f"🎨 Send ONE animated custom emoji for `{key}` from your Telegram Premium emoji panel.\n\n"
                "Do not type its name. Send the emoji itself. I will detect and save its ID automatically.\n"
                "Or paste a numeric custom emoji ID.",
                InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_emojis")]])
            )
        return

    if data == "adm_maintenance_on":
        if is_admin(user):
            update_setting("maintenance_mode","1")
            await admin_settings_view(query,context)
        return

    if data == "adm_maintenance_off":
        if is_admin(user):
            update_setting("maintenance_mode","0")
            await admin_settings_view(query,context)
        return

    if data == "adm_change_tutorial":
        if is_admin(user):
            context.user_data["waiting_for"]="new_tutorial_url"
            await safe_edit_or_resend(query,context,"Send the Telegram setup/tutorial video URL:",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_settings")]]))
        return

    if data == "adm_change_files":
        if is_admin(user):
            context.user_data["waiting_for"]="new_files_url"
            await safe_edit_or_resend(query,context,"Send the new Files & Setup Telegram URL:",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_settings")]]))
        return

    if data == "adm_change_support":
        if is_admin(user):
            context.user_data["waiting_for"]="new_support"
            await safe_edit_or_resend(query,context,"Send the new Support username without @:",InlineKeyboardMarkup([[red("❌ Cancel",callback_data="adm_settings")]]))
        return

    if data == "adm_change_upi":
        if is_admin(user):
            context.user_data["waiting_for"] = "new_upi"
            await safe_edit_or_resend(
                query, context, "Send the new UPI ID:",
                InlineKeyboardMarkup([[red("❌ Cancel", callback_data="admin_panel")]]),
            )
        return

    if data == "adm_change_binance":
        if is_admin(user):
            context.user_data["waiting_for"] = "new_binance"
            await safe_edit_or_resend(
                query, context, "Send the new Binance ID:",
                InlineKeyboardMarkup([[red("❌ Cancel", callback_data="admin_panel")]]),
            )
        return

    if data == "btn_root_service":
        text = (
            "🤖 *ROOT SERVICE*\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "For device root service availability and details, contact our support team."
        )
        kb = [
            [blue("📞 Contact Support ↗", url=f"https://t.me/{support_username()}")],
            [green("⬅️ Back to Menu", callback_data="main_menu")],
        ]
        await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data == "btn_shop":
        await show_shop_categories(query, context)
        return

    if data.startswith("shopcat_"):
        await show_category_products(query, context, data[len("shopcat_"):])
        return

    if data.startswith("prod_"):
        try:
            index = int(data.split("_", 1)[1])
            product_name = admin_product_name(index)
        except Exception:
            await query.answer("Product not found.", show_alert=True)
            return

        if not product_name or not product_enabled(STORE_PRODUCTS[product_name]):
            await query.answer("This product is currently unavailable.", show_alert=True)
            return
        plans = STORE_PRODUCTS[product_name]["plans"]
        kb = []

        # Product-detail screen follows the reference layout: a clean
        # STOCK & PRICING section followed by green plan buttons. Prices
        # below are read directly from STORE_PRODUCTS and are not changed.
        text = (
            f"🔑 *{product_name}*\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "📊 *PLANS & PRICING:*\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
        )
        for plan in plans:
            shown_inr = effective_plan_inr(plan, user.id)
            shown_usd = wallet_price_usd(plan, user.id)
            stock_label = plan_stock_label(plan)
            status_icon = "❌" if not plan_can_be_selected(plan) else "✅"
            discount_note = " · 20% OFF" if is_reseller(user.id) else ""
            text += (
                f"{status_icon} *{plan['duration']}*{discount_note}\n"
                f"➡️ 📦 Stock: *{stock_label}*\n"
                f"➡️ 💰 Price: `${shown_usd:.2f}`\n\n"
            )

        text += "🎯 *CHOOSE A PLAN:*"

        for idx, plan in enumerate(plans):
            if not plan_can_be_selected(plan):
                continue
            shown_inr = effective_plan_inr(plan, user.id)
            shown_usd = wallet_price_usd(plan, user.id)
            discount_note = " · 20% OFF" if is_reseller(user.id) else ""
            kb.append([
                green(
                    f"🛒 Buy {plan['duration']} - ${shown_usd:.2f}{discount_note}",
                    callback_data=f"select_{index}_{idx}",
                )
            ])
        kb.append([red("📁 Files & Setup ↗", url=product_files_setup_url(product_name))])
        back_slug = context.user_data.get("shop_category")
        back_callback = f"shopcat_{back_slug}" if back_slug in dict(SHOP_CATEGORIES) else "btn_shop"
        kb.append([green("⬅️ All Products", callback_data=back_callback)])
        logo_id = product_logo_file_id(STORE_PRODUCTS[product_name])
        if logo_id:
            try:
                await context.bot.send_photo(chat_id=query.message.chat_id, photo=logo_id, caption=product_name)
            except Exception as exc:
                print(f"[UI] product logo send failed for {product_name}: {exc}", flush=True)
        await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data.startswith("select_"):
        try:
            _, product_index, plan_index = data.split("_")
            product_name = list(STORE_PRODUCTS.keys())[int(product_index)]
            if not product_enabled(STORE_PRODUCTS[product_name]):
                await query.answer("This product is currently unavailable.", show_alert=True)
                return
            plan = STORE_PRODUCTS[product_name]["plans"][int(plan_index)]
        except Exception:
            await query.answer("Invalid plan.", show_alert=True)
            return
        if not plan_can_be_selected(plan):
            await query.answer("This plan is out of stock. Please choose another plan.", show_alert=True)
            return

        shown_inr = effective_plan_inr(plan, user.id)
        price_usd = wallet_price_usd(plan, user.id)
        discount_note = " · 20% OFF" if is_reseller(user.id) else ""
        text = (
            "📋 *ORDER SUMMARY*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🔑 Product: `{product_name}`\n"
            f"⏱️ Duration: `{plan['duration']}`\n"
            f"💰 Price: `${price_usd:.2f} USD`{discount_note}\n"
            f"💳 Wallet: `${balance:.2f} USD`\n\n"
            "👇 Choose payment method:"
        )
        kb = [
            [green(
                f"⚡ Pay with Wallet (${price_usd:.2f})",
                callback_data=f"paywallet_{int(product_index)}_{int(plan_index)}",
            )],
            [green(
                f"💳 UPI — ₹{shown_inr:g}",
                callback_data=f"paydetails_upi_{int(product_index)}_{int(plan_index)}",
            )],
            [blue(
                f"💶 Binance Pay — ${price_usd:.2f} USDT",
                callback_data=f"paydetails_binance_{int(product_index)}_{int(plan_index)}",
            )],
            [blue("‹ Back", callback_data=f"prod_{int(product_index)}")],
        ]
        await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data.startswith("paywallet_"):
        try:
            _, product_index, plan_index = data.split("_")
            product_name = list(STORE_PRODUCTS.keys())[int(product_index)]
            if not product_enabled(STORE_PRODUCTS[product_name]):
                await query.answer("This product is currently unavailable.", show_alert=True)
                return
            plan = STORE_PRODUCTS[product_name]["plans"][int(plan_index)]
        except Exception:
            await query.answer("Invalid order.", show_alert=True)
            return
        if not plan_can_be_selected(plan):
            await query.answer("This plan is out of stock. You have not been charged.", show_alert=True)
            return

        cost = wallet_price_usd(plan, user.id)
        if balance < cost:
            await safe_edit_or_resend(
                query,
                context,
                f"❌ *INSUFFICIENT BALANCE*\n\nYour balance: `${balance:.2f}`\nRequired: `${cost:.2f}`",
                InlineKeyboardMarkup([
                    [green("💰 Add Balance", callback_data="btn_add_balance")],
                    [blue("⬅️ Back", callback_data=f"select_{int(product_index)}_{int(plan_index)}")],
                ]),
            )
            return

        await query.edit_message_text(ui_html("⏳ *Generating your real license key...*"), parse_mode="HTML")

        try:
            variant_id = plan.get("variant_id")
            if not variant_id:
                raise RuntimeError(
                    f"No exact variant_id configured for {product_name} / {plan['duration']}"
                )
            key = await generate_api_key(variant_id)
        except Exception as e:
            print(f"[API ERROR] {e}")
            await query.edit_message_text(
                ui_html("❌ *KEY GENERATION FAILED*\n\n"
                "Your wallet was NOT charged.\n"
                "Please try again later or contact Admin."),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [green("🛒 Back to Shop", callback_data="btn_shop")]
                ]),
            )
            return

        # Charge only after the real API key was successfully returned.
        if not deduct_balance_if_possible(user.id, cost):
            await query.edit_message_text(
                "❌ Your wallet balance changed before checkout completed. "
                "No key was delivered. Please contact Admin.",
                parse_mode="HTML",
            )
            return

        order_id = "ORD" + uuid.uuid4().hex[:10].upper()
        save_order(order_id, user.id, product_name, plan["code"], key, cost)

        await query.edit_message_text(
            ui_html(
                "🎉 *PURCHASE SUCCESSFUL!*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📦 Product: `{product_name}`\n"
                f"⏱️ Duration: `{plan['duration']}`\n"
                f"🆔 Order: `{order_id}`\n\n"
                "🔑 *YOUR REAL LICENSE KEY:*\n"
                f"`{key}`\n\n"
                "⚡ Delivered automatically."
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    green("🛒 Shop More", callback_data="btn_shop"),
                    blue("📋 My Orders", callback_data="btn_orders"),
                ],
                [blue("📂 Open Product Files", url=product_files_setup_url(product_name))],
            ]),
        )
        return

    if data.startswith("checkqr_"):
        qr_id = data[len("checkqr_"):].strip()
        if not qr_id:
            return
        row_before = get_payment(qr_id)
        if row_before and str(row_before[7]).lower() == "processing":
            await query.answer("⏳ Payment is verified and your key is being generated. Please wait 30–60 seconds.", show_alert=True)
            return
        await query.answer("Checking payment...")
        try:
            await fulfill_razorpay_qr(qr_id)
            row = get_payment(qr_id)
            if row and row[7] == "paid":
                if row[12] == "sent":
                    await query.answer("Payment already confirmed and key delivered.", show_alert=True)
                else:
                    await query.answer("Payment confirmed. Delivery is being retried automatically.", show_alert=True)
            else:
                await query.answer("Payment not confirmed yet. If you already paid, wait a few seconds and check again.", show_alert=True)
        except Exception as e:
            print(f"[RAZORPAY] manual QR check failed | qr={qr_id} | {e}", flush=True)
            await query.answer("Payment is not confirmed yet. Please try again in a few seconds.", show_alert=True)
        return

    if data.startswith("paydetails_"):
        parts = data.split("_")
        if len(parts) != 4:
            return

        pay_method = parts[1]
        product_index = int(parts[2])
        plan_index = int(parts[3])
        product_name = list(STORE_PRODUCTS.keys())[product_index]
        if not product_enabled(STORE_PRODUCTS[product_name]):
            await query.answer("This product is currently unavailable.", show_alert=True)
            return
        plan = STORE_PRODUCTS[product_name]["plans"][plan_index]
        if not plan_can_be_selected(plan):
            await query.answer("This plan is out of stock. Please choose another plan.", show_alert=True)
            return

        if pay_method == "upi":
            try:
                rz = await razorpay_create_qr(
                    effective_plan_inr(plan, user.id), user, product_name, plan
                )

                save_pending_payment(
                    rz["qr_id"],
                    user.id,
                    product_index,
                    plan_index,
                    product_name,
                    plan["code"],
                    rz["amount_inr"],
                )

                # Fast path: let Telegram fetch the Razorpay image URL directly.
                # The binary download remains only as a fallback if Telegram
                # cannot fetch the URL itself.
                qr_photo = None
                caption = (
                    "💳 *RAZORPAY UPI PAYMENT*\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"📦 Product: `{product_name}`\n"
                    f"⏱️ Duration: `{plan['duration']}`\n"
                    f"💵 Amount: `₹{rz['amount_inr']:.2f}`\n"
                    f"🆔 QR: `{rz['qr_id']}`\n\n"
                    "📱 *Scan this QR with PhonePe / Google Pay / any supported UPI app.*\n"
                    "🔐 This QR is single-use and locked to the exact amount.\n"
                    "⚡ After successful payment, your real license key will be delivered automatically.\n\n"
                    "❗ Do not pay again if payment is already completed."
                )

                kb = [
                    [blue("🔗 Open Razorpay QR", url=rz["image_url"])] if rz["image_url"] else [],
                    [green("🔄 Check Payment", callback_data=f"checkqr_{rz['qr_id']}")],
                    [blue("⬅️ Back", callback_data=f"select_{product_index}_{plan_index}")],
                ]
                kb = [row for row in kb if row]

                # Fast path: Telegram can fetch the Razorpay image URL directly,
                # avoiding an extra Render -> Razorpay image download round-trip.
                # If Telegram rejects the URL, fall back to the existing local
                # download path.
                sent_photo = False
                qr_delivery_started = time.perf_counter()
                try:
                    await query.message.reply_photo(
                        photo=rz["image_url"],
                        caption=ui_html(caption),
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup(kb),
                    )
                    sent_photo = True
                    print(
                        f"[RAZORPAY] Telegram direct QR image send latency="
                        f"{((time.perf_counter() - qr_delivery_started) * 1000):.0f}ms "
                        f"| qr={rz['qr_id']}",
                        flush=True,
                    )
                except Exception as direct_photo_error:
                    print(
                        f"[RAZORPAY] direct QR image send failed, using download fallback | "
                        f"qr={rz['qr_id']} | {direct_photo_error}",
                        flush=True,
                    )

                if not sent_photo:
                    qr_photo = await download_qr_image(rz["image_url"])
                    if qr_photo is not None:
                        qr_photo.seek(0)
                        try:
                            await query.message.reply_photo(
                                photo=qr_photo,
                                caption=ui_html(caption),
                                parse_mode="HTML",
                                reply_markup=InlineKeyboardMarkup(kb),
                            )
                        finally:
                            qr_photo.close()
                    else:
                        await safe_edit_or_resend(
                            query, context, caption, InlineKeyboardMarkup(kb)
                        )

                try:
                    await query.message.delete()
                except Exception:
                    pass

                # Start a short-lived fast watcher immediately. This is in
                # addition to the webhook and 30-second safety-net loop.
                context.application.create_task(razorpay_watch_qr(rz["qr_id"]))

                print(
                    f"[RAZORPAY] dynamic UPI QR created | qr={rz['qr_id']} "
                    f"| user={user.id} | amount={plan['inr']} | fast_watcher=on",
                    flush=True,
                )

            except Exception as e:
                print(f"[RAZORPAY ERROR] create/show QR failed | {e}", flush=True)
                await safe_edit_or_resend(
                    query,
                    context,
                    "❌ *PAYMENT QR FAILED*\n\n"
                    "Razorpay could not create/display the payment QR. No payment was charged. Please try again.",
                    InlineKeyboardMarkup([
                        [blue(
                            "⬅️ Back",
                            callback_data=f"select_{product_index}_{plan_index}"
                        )]
                    ]),
                )
        else:
            binance = get_setting("binance_id")
            text = (
                "⚠️ *BINANCE PAYMENT*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"💰 Amount: `${wallet_price_usd(plan, user.id):.2f} USDT`\n"
                f"📍 Binance Pay ID: `{binance}`\n\n"
                "⚠️ *Automatic payment verification is not connected for Binance.*\n"
                "After payment, send proof to Admin."
            )
            kb = [[
                blue(
                    "📩 Send Proof to Admin",
                    url=f"https://t.me/{support_username()}"
                )
            ],[
                blue(
                    "⬅️ Back",
                    callback_data=f"select_{product_index}_{plan_index}"
                )
            ]]
            await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data == "btn_referral":
        me = await context.bot.get_me()
        count = get_referral_count(user.id)
        link = f"https://t.me/{me.username}?start=ref_{user.id}" if me.username else ""
        text = (
            "🎁 *REFERRAL PROGRAM*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"👥 Referred users: `{count}`\n\n"
            "Share your personal referral link with friends.\n"
            "New users who join through your link are counted automatically.\n\n"
            f"🔗 *Your referral link:*\n`{link}`"
        )
        kb = [
            [blue("📤 Share Referral Link", url=(f"https://t.me/share/url?url={urllib.parse.quote(link)}&text={urllib.parse.quote('Join ASHRAF X STORE')}") if link else SHARE_URL)],
            [blue("‹ Back to Main Menu", callback_data="main_menu")],
        ]
        await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data == "btn_lucky":
        if not can_lucky_spin(user.id):
            last_spin, last_prize = get_lucky_spin(user.id)
            text = (
                "🎡 *LUCKY SPIN*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "⏳ Your daily spin has already been used.\n\n"
                f"🏆 Last result: `{last_prize or 'Completed'}`\n"
                f"🕒 Last spin: `{last_spin}`\n\n"
                "Come back after 24 hours for another spin."
            )
            kb = [[blue("‹ Back to Main Menu", callback_data="main_menu")]]
            await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
            return

        import random
        # Additive table: records only new Lucky bonuses; existing tables/data stay untouched.
        conn = db()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS lucky_bonus_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                claimed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        bonus_count = conn.execute(
            "SELECT COUNT(*) FROM lucky_bonus_claims "
            "WHERE user_id=? AND claimed_at >= datetime('now','-7 days')",
            (user.id,),
        ).fetchone()[0]
        conn.close()

        amount = 0.00
        prize = "Better luck next time"
        # Usually no prize; 1/7 chance per daily spin, maximum 2 bonuses per rolling 7 days.
        if bonus_count < 2 and random.random() < (1 / 7):
            amount = 0.01
            prize = "$0.01 Wallet Bonus"
            update_balance(user.id, amount)
            conn = db()
            conn.execute(
                "INSERT INTO lucky_bonus_claims(user_id, amount) VALUES(?, ?)",
                (user.id, amount),
            )
            conn.commit()
            conn.close()

        save_lucky_spin(user.id, prize)
        new_balance = get_user_data(user.id, user.username)[2]
        text = (
            "🎉 *LUCKY SPIN RESULT*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🎡 Result: *{prize}*\n"
            + (f"💰 Added to wallet: `${amount:.2f}`\n" if amount > 0 else "")
            + f"💳 Current balance: `${new_balance:.2f}`\n\n"
            "Come back after 24 hours for another spin."
        )
        kb = [
            [green("🛒 Shop", callback_data="btn_shop")],
            [blue("‹ Back to Main Menu", callback_data="main_menu")],
        ]
        await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data == "btn_reseller":
        if is_reseller(user.id):
            text = (
                "👑 *RESELLER DASHBOARD*\n━━━━━━━━━━━━━━━━━━━━\n"
                "Status: ✅ ACTIVE\n"
                "Discount: *20% OFF* all available panels and plans.\n"
                "Shop prices and checkout both use the discounted price.\n\n"
                f"💰 Current wallet: `${float(balance):.2f} USD`"
            )
            kb = [
                [green("🛍️ Open Reseller Shop", callback_data="btn_shop")],
                [blue("💬 Contact Support", url=f"https://t.me/{support_username()}")],
                [blue("‹ Back to Main Menu", callback_data="main_menu")],
            ]
        else:
            text = (
                "👑 *BECOME A RESELLER*\n━━━━━━━━━━━━━━━━━━━━\n"
                "One-time activation deposit: *₹500 / $5.00*\n\n"
                "✅ The full ₹500 will be credited to your wallet.\n"
                "🏷️ Reseller status activates after payment verification.\n"
                "💸 Then you get *20% OFF* all available panels and plans.\n"
                "🔐 Activation requires verified payment of the exact amount."
            )
            kb = [
                [green("💳 Deposit ₹500 & Activate", callback_data="reseller_activate")],
                [blue("💰 Add Wallet Balance", callback_data="btn_add_balance")],
                [blue("💬 Contact Support", url=f"https://t.me/{support_username()}")],
                [blue("‹ Back to Main Menu", callback_data="main_menu")],
            ]
        await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data == "reseller_activate":
        if is_reseller(user.id):
            await query.answer("Your reseller account is already active.", show_alert=True)
            return
        try:
            amount_inr = 500.0
            amount_usd = round(amount_inr / USD_TO_INR_RATE, 2)
            rz = await razorpay_create_wallet_qr(amount_inr, user, amount_usd, "")
            save_wallet_deposit(rz["qr_id"], user.id, amount_inr, amount_usd, purpose="reseller_activation")
            caption = (
                "👑 *RESELLER ACTIVATION DEPOSIT*\n━━━━━━━━━━━━━━━━━━━━\n"
                "💳 Pay exactly: `₹500` / `$5.00`\n"
                "💰 Full amount will be credited to your wallet.\n"
                "🏷️ 20% discount activates after payment verification.\n"
                "⚡ Do not pay again if you already completed this payment."
            )
            kb = [
                [blue("🔗 Open Razorpay QR", url=rz["image_url"])],
                [green("🔄 Check Payment", callback_data=f"checkdeposit_{rz['qr_id']}")],
                [blue("‹ Back", callback_data="btn_reseller")],
            ]
            await query.message.delete()
            await context.bot.send_photo(chat_id=user.id, photo=rz["image_url"],
                caption=ui_html(caption), reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML")
            context.application.create_task(reconcile_wallet_until_paid(rz["qr_id"], 90))
        except Exception as e:
            print(f"[RESELLER] activation QR failed | {e}", flush=True)
            await safe_edit_or_resend(query, context,
                "❌ *ACTIVATION QR FAILED*\n\nNo payment was charged. Please try again.",
                InlineKeyboardMarkup([[blue("⬅️ Back", callback_data="btn_reseller")]]))
        return

    if data == "btn_add_balance":
        kb = [
            [
                green("$1 / ₹100", callback_data="addamt_1_100"),
                green("$2 / ₹200", callback_data="addamt_2_200"),
            ],
            [
                green("$5 / ₹500", callback_data="addamt_5_500"),
                green("$10 / ₹1000", callback_data="addamt_10_1000"),
            ],
            [green("$20 / ₹2000", callback_data="addamt_20_2000")],
            [blue("‹ Back to Main Menu", callback_data="main_menu")],
        ]
        await safe_edit_or_resend(
            query, context,
            f"💰 *ADD WALLET BALANCE*\n\nCurrent balance: `${balance:.2f}`\n\nChoose amount:",
            InlineKeyboardMarkup(kb),
        )
        return

    if data.startswith("addamt_"):
        _, usd, inr = data.split("_")
        try:
            rz = await razorpay_create_wallet_qr(float(inr), user, float(usd), "")
            save_wallet_deposit(rz["qr_id"], user.id, float(inr), float(usd))
            caption = (
                "💳 *ADD WALLET BALANCE*\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"💵 Amount: `${usd}.00 USD` / `₹{inr}.00`\n"
                f"🆔 Deposit QR: `{rz['qr_id']}`\n\n"
                "📱 Scan with PhonePe / Google Pay / any supported UPI app.\n"
                "⚡ Payment is verified automatically and your wallet is credited after exact amount confirmation.\n"
                "❗ Do not pay again if you already paid."
            )
            kb = [
                [blue("🔗 Open Razorpay QR", url=rz["image_url"])],
                [green("🔄 Check Payment", callback_data=f"checkdeposit_{rz['qr_id']}")],
                [blue("⬅️ Back", callback_data="btn_add_balance")],
            ]
            await query.message.delete()
            await context.bot.send_photo(
                chat_id=user.id, photo=rz["image_url"], caption=ui_html(caption),
                reply_markup=InlineKeyboardMarkup(kb), parse_mode="HTML"
            )
            context.application.create_task(reconcile_wallet_until_paid(rz["qr_id"], 90))
        except Exception as e:
            print(f"[RAZORPAY] wallet QR failed | {e}", flush=True)
            await safe_edit_or_resend(
                query, context,
                "❌ *WALLET QR FAILED*\n\nRazorpay could not create the payment QR. No payment was charged. Please try again.",
                InlineKeyboardMarkup([[blue("⬅️ Back", callback_data="btn_add_balance")]])
            )
        return

    if data.startswith("checkdeposit_"):
        deposit_id = data[len("checkdeposit_"):].strip()
        try:
            await fulfill_wallet_deposit(deposit_id)
            row = get_wallet_deposit(deposit_id)
            if row and row[4] == "paid":
                await query.answer("✅ Payment confirmed. Wallet credited.", show_alert=True)
            else:
                await query.answer("Payment not confirmed yet. Please wait a few seconds.", show_alert=True)
        except Exception as e:
            print(f"[RAZORPAY] manual wallet check failed | {deposit_id} | {e}", flush=True)
            await query.answer("Payment not confirmed yet. Please try again in a few seconds.", show_alert=True)
        return

    if data == "btn_profile":
        text = (
            "👤 *USER PROFILE*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 User ID: `{user.id}`\n"
            f"📛 Name: {user.full_name}\n"
            f"📱 Username: @{user.username or 'Not Set'}\n"
            f"💰 Wallet: `${balance:.2f} USD`"
        )
        await safe_edit_or_resend(
            query, context, text,
            InlineKeyboardMarkup([
                [green("💰 Add Funds", callback_data="btn_add_balance")],
                [blue("‹ Back to Main Menu", callback_data="main_menu")],
            ]),
        )
        return

    if data == "btn_tutorial":
        video = tutorial_video_url()
        text = (
            "🎬 *TUTORIAL / HELP*\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "🛒 *How To Buy:*\n"
            "1. Open Shop\n2. Select Product\n3. Select Plan\n4. Complete Payment\n5. Payment is verified\n6. Real key is generated\n7. Key is delivered automatically\n\n"
            "📱 Use the setup video below for installation/setup help."
        )
        kb=[]
        if video: kb.append([blue("🎬 Open Setup Video", url=video)])
        kb.append([blue("💬 Contact Admin", url=f"https://t.me/{support_username()}")])
        kb.append([blue("‹ Back to Main Menu", callback_data="main_menu")])
        await safe_edit_or_resend(query, context, text, InlineKeyboardMarkup(kb))
        return

    if data == "btn_orders":
        orders = get_user_orders(user.id)
        if not orders:
            text = "📋 *MY ORDERS*\n\nNo orders yet."
        else:
            text = "📋 *MY ORDERS*\n━━━━━━━━━━━━━━━━━━━━\n\n"
            for product, plan_code, key, amount, date in orders[:10]:
                text += (
                    f"📦 `{product}`\n"
                    f"⏱️ `{plan_code}`\n"
                    f"🔑 `{key}`\n"
                    f"💰 `${amount:.2f}`\n"
                    f"🗓️ `{date}`\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                )
        await safe_edit_or_resend(
            query, context, text,
            InlineKeyboardMarkup([
                [green("🛒 Shop", callback_data="btn_shop")],
                [blue("‹ Back to Main Menu", callback_data="main_menu")],
            ]),
        )
        return

    if data == "main_menu":
        await start(update, context)
        return


# ---------------- ADMIN TEXT INPUT ----------------

async def handle_admin_photo_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return
    pending = context.user_data.get("waiting_for_photo")
    if not pending:
        return
    if not update.message or not update.message.photo:
        return
    file_id = update.message.photo[-1].file_id
    try:
        if pending.get("kind") == "category":
            slug = pending.get("slug")
            if slug not in CATEGORY_DEFAULTS: raise ValueError("invalid category")
            update_setting(f"category_logo_{slug}", file_id)
            msg = f"✅ Default category logo saved: {CATEGORY_DEFAULTS[slug]}"
        elif pending.get("kind") == "product":
            idx = int(pending.get("index", -1)); name = admin_product_name(idx)
            if not name: raise ValueError("product not found")
            STORE_PRODUCTS[name]["logo_file_id"] = file_id
            save_catalog()
            msg = f"✅ Product logo saved: {name}"
        else:
            raise ValueError("unknown upload type")
        context.user_data.pop("waiting_for_photo", None)
        await update.message.reply_text(msg)
    except Exception as exc:
        await update.message.reply_text(f"❌ Logo save failed: {exc}")

async def cancel_admin_photo_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user) and context.user_data.pop("waiting_for_photo", None):
        await update.message.reply_text("Logo upload cancelled.")

async def handle_admin_text_inputs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return

    waiting = context.user_data.get("waiting_for")
    if not waiting:
        return

    value = (update.message.text or "").strip()

    if waiting in {"admin_wallet_add","admin_wallet_sub"}:
        try:
            uid=int(context.user_data["admin_wallet_user"]); amount=float(value)
            if amount <= 0: raise ValueError
            if waiting=="admin_wallet_add":
                update_balance(uid, amount)
            else:
                if not deduct_balance_if_possible(uid, amount):
                    raise ValueError("insufficient")
            context.user_data["waiting_for"]=None
            row=get_user_data(uid)
            await update.message.reply_text(ui_html(f"✅ Wallet updated.\n\nUser: `{uid}`\nBalance: `${float(row[2]):.2f}`"),parse_mode="HTML")
        except Exception: await update.message.reply_text("❌ Invalid amount.")
        return

    if waiting == "admin_broadcast":
        context.user_data["waiting_for"] = None
        sent = 0; failed = 0
        # Keep the original text unchanged so Telegram entity offsets remain valid.
        # In particular, custom_emoji entities carry the Premium emoji IDs; sending
        # only message.text would flatten those animated emojis to ordinary Unicode.
        broadcast_text = update.message.text or ""
        broadcast_entities = list(update.message.entities or [])
        for uid in all_user_ids():
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=broadcast_text,
                    entities=broadcast_entities or None,
                    # Do not set parse_mode here: incoming entities are passed through
                    # directly, preserving custom emojis and normal Telegram formatting.
                )
                sent += 1
            except Exception as e:
                # If Telegram rejects an entity (e.g. unavailable custom emoji ID),
                # retry as plain text rather than failing the whole broadcast.
                try:
                    await context.bot.send_message(chat_id=uid, text=broadcast_text)
                    sent += 1
                except Exception:
                    failed += 1
        await update.message.reply_text(ui_html(f"📢 Broadcast complete.\n\n✅ Sent: `{sent}`\n❌ Failed: `{failed}`"), parse_mode="HTML")
        return

    if waiting == "admin_balance_user":
        row = find_user_exact(value)
        if not row:
            await update.message.reply_text("❌ User not found. Send a valid Telegram User ID or @username.")
            return
        context.user_data["admin_wallet_user"] = int(row[0])
        context.user_data["waiting_for"] = "admin_wallet_add"
        await update.message.reply_text(
            ui_html(f"👤 User: `{row[0]}`\n📱 Username: @{row[1] or 'NoUsername'}\n💰 Current balance: `${float(row[2]):.2f}`\n\nSend amount in USD (example: `5`):"),
            parse_mode="HTML",
        )
        return

    if waiting == "admin_search_user":
        context.user_data["waiting_for"] = None
        rows=find_users(value)
        if not rows:
            await update.message.reply_text("No user found."); return
        kb=[]
        for uid,uname,bal in rows:
            kb.append([blue(f"{uname or 'NoUsername'} · {uid} · ${bal:.2f}",callback_data=f"adm_user_{uid}")])
        await update.message.reply_text(ui_html("👤 *USER SEARCH RESULTS*"),reply_markup=InlineKeyboardMarkup(kb),parse_mode="HTML")
        return

    if waiting == "admin_search_order":
        context.user_data["waiting_for"] = None
        conn=db(); orders=conn.execute("SELECT order_id,user_id,product_name,plan_code,amount,status,date FROM orders WHERE order_id=? OR order_id LIKE ? LIMIT 10",(value,f"%{value}%")).fetchall(); payments=conn.execute("SELECT order_id,user_id,product_name,plan_code,amount_inr,status,created_at FROM payment_orders WHERE order_id=? OR order_id LIKE ? LIMIT 10",(value,f"%{value}%")).fetchall(); deposits=conn.execute("SELECT deposit_id,user_id,amount_inr,amount_usd,status,created_at FROM wallet_deposits WHERE deposit_id=? OR deposit_id LIKE ? LIMIT 10",(value,f"%{value}%")).fetchall(); conn.close()
        if not orders and not payments and not deposits: await update.message.reply_text("No order/payment found."); return
        out="📋 *ORDER / PAYMENT SEARCH*\n━━━━━━━━━━━━━━━━━━━━\n"
        for r in orders: out += f"Order: `{r[0]}`\nUser: `{r[1]}`\nProduct: `{r[2]}`\nPlan: `{r[3]}`\nAmount: `${float(r[4]):.2f}`\nStatus: `{r[5]}`\nDate: `{r[6]}`\n\n"
        for r in payments: out += f"Razorpay QR: `{r[0]}`\nUser: `{r[1]}`\nProduct: `{r[2]}`\nPlan: `{r[3]}`\nAmount: `₹{float(r[4]):.2f}`\nStatus: `{r[5]}`\nDate: `{r[6]}`\n\n"
        for r in deposits: out += f"Wallet Deposit: `{r[0]}`\nUser: `{r[1]}`\nAmount: `₹{float(r[2]):.2f}` / `${float(r[3]):.2f}`\nStatus: `{r[4]}`\nDate: `{r[5]}`\n\n"
        await update.message.reply_text(ui_html(out),parse_mode="HTML")
        return

    if waiting == "admin_add_product":
        try:
            a=[x.strip() for x in value.split("|")]
            if len(a)!=6: raise ValueError
            pname,pid,duration,vid,usd,inr=a
            product_id, variant_id = int(pid), int(vid)
            usd_value, inr_value = float(usd), float(inr)
            if not pname or product_id <= 0 or variant_id <= 0 or usd_value <= 0 or inr_value <= 0 or not duration:
                raise ValueError
            if any(int(p.get("product_id", -1)) == product_id and n != pname for n, p in STORE_PRODUCTS.items()):
                raise ValueError("duplicate product id")
            if any(int(pl.get("variant_id", -1)) == variant_id for pr in STORE_PRODUCTS.values() for pl in pr.get("plans", [])):
                raise ValueError("duplicate variant id")
            if pname not in STORE_PRODUCTS:
                STORE_PRODUCTS[pname]={"product_id":product_id,"plans":[],"shop_categories":product_categories(pname,{})}
            elif int(STORE_PRODUCTS[pname].get("product_id", product_id)) != product_id:
                raise ValueError("product id mismatch")
            STORE_PRODUCTS[pname].setdefault("plans",[]).append({"code":duration.lower().replace(" ",""),"duration":duration,"variant_id":variant_id,"usd":round(usd_value,2),"inr":int(round(inr_value)),"price_override":True})
            STORE_PRODUCTS[pname].pop("removed",None); STORE_PRODUCTS[pname].pop("disabled",None); save_catalog(); context.user_data["waiting_for"]=None
            await update.message.reply_text("✅ Product/plan added and saved.")
        except Exception:
            await update.message.reply_text("❌ Invalid format. Use: Product Name | Product ID | Duration | Variant ID | USD Price | INR Price")
        return

    if waiting == "admin_add_plan":
        try:
            pidx=int(context.user_data["admin_product_index"]); name=admin_product_name(pidx)
            a=[x.strip() for x in value.split("|")]
            if len(a)!=4 or not name: raise ValueError
            duration,vid,usd,inr=a
            variant_id, usd_value, inr_value = int(vid), float(usd), float(inr)
            if not duration or variant_id <= 0 or usd_value <= 0 or inr_value <= 0:
                raise ValueError
            if any(int(pl.get("variant_id", -1)) == variant_id for pr in STORE_PRODUCTS.values() for pl in pr.get("plans", [])):
                raise ValueError("duplicate variant id")
            STORE_PRODUCTS[name].setdefault("plans",[]).append({"code":duration.lower().replace(" ",""),"duration":duration,"variant_id":variant_id,"usd":round(usd_value,2),"inr":int(round(inr_value)),"price_override":True})
            save_catalog(); context.user_data["waiting_for"]=None
            await update.message.reply_text("✅ Plan added and saved.")
        except Exception: await update.message.reply_text("❌ Invalid format. Use: Duration | Variant ID | USD Price | INR Price")
        return

    if waiting in {"admin_edit_usd","admin_edit_inr","admin_edit_vid","admin_edit_duration"}:
        try:
            pidx=int(context.user_data["admin_product_index"]); lidx=int(context.user_data["admin_plan_index"]); name=admin_product_name(pidx); plan=STORE_PRODUCTS[name]["plans"][lidx]
            if waiting=="admin_edit_usd":
                amount = float(value)
                if amount <= 0: raise ValueError
                plan["usd"] = round(amount, 2)
                plan["price_override"] = True
            elif waiting=="admin_edit_inr":
                amount = float(value)
                if amount <= 0: raise ValueError
                plan["inr"] = int(round(amount))
                plan["price_override"] = True
            elif waiting=="admin_edit_vid":
                variant_id = int(value)
                if variant_id <= 0: raise ValueError
                plan["variant_id"] = variant_id
            else:
                if not value: raise ValueError
                plan["duration"] = value
                plan["code"] = value.lower().replace(" ","")
            save_catalog(); context.user_data["waiting_for"]=None
            await update.message.reply_text("✅ Plan updated and saved.")
        except Exception: await update.message.reply_text("❌ Invalid value.")
        return

    if waiting == "admin_product_setup_url":
        try:
            pidx = int(context.user_data.get("admin_setup_product_index", -1))
            name = admin_product_name(pidx)
            if not name:
                raise ValueError("product not found")
            if value.strip().lower() == "default":
                STORE_PRODUCTS[name].pop("setup_url", None)
                result = "Default store-wide Files & Setup link restored."
            else:
                if not valid_telegram_or_https_url(value):
                    raise ValueError("invalid URL")
                STORE_PRODUCTS[name]["setup_url"] = value.strip()
                result = f"Product-specific files link saved for {name}."
            save_catalog()
            context.user_data["waiting_for"] = None
            await update.message.reply_text(result)
        except Exception:
            await update.message.reply_text("❌ Invalid link. Send a valid https://t.me/channel or https://... URL, or send `default`.")
        return

    if waiting == "admin_status_emoji":
        try:
            pidx=int(context.user_data["admin_status_product_index"]); name=admin_product_name(pidx)
            if not name or not value: raise ValueError
            STORE_PRODUCTS[name]["status_emoji"]=value[:8]
            save_catalog(); context.user_data["waiting_for"]=None
            await update.message.reply_text("✅ Product status emoji saved.")
        except Exception:
            await update.message.reply_text("❌ Invalid emoji.")
        return

    if waiting == "admin_emoji":
        try:
            key = context.user_data.get("admin_emoji_key")
            if key not in CUSTOM_EMOJI_IDS:
                raise ValueError("unknown emoji slot")

            # Telegram includes the real custom_emoji_id in the entity when
            # an admin sends an animated emoji from the Premium emoji picker.
            custom_entities = [
                entity for entity in (update.message.entities or [])
                if str(getattr(entity, "type", "")) in {"custom_emoji", "MessageEntityType.CUSTOM_EMOJI"}
                and getattr(entity, "custom_emoji_id", None)
            ]
            if len(custom_entities) == 1:
                emoji_id = str(custom_entities[0].custom_emoji_id)
            elif len(custom_entities) > 1:
                await update.message.reply_text("❌ Please send only ONE animated custom emoji at a time.")
                return
            else:
                emoji_id = value.strip()
                if not emoji_id.isdigit():
                    await update.message.reply_text(
                        "❌ I could not detect a Telegram custom emoji. Send one directly from your Premium emoji panel."
                    )
                    return

            CUSTOM_EMOJI_IDS[key] = emoji_id
            refresh_emoji_map()
            update_setting(f"emoji_{key}", emoji_id)
            context.user_data["waiting_for"] = None
            context.user_data.pop("admin_emoji_key", None)
            await update.message.reply_text(
                f"✅ Animated custom emoji saved for `{key}`.\nID: `{emoji_id}`",
                parse_mode="Markdown"
            )
        except Exception as exc:
            print(f"[EMOJI] Save failed: {exc}", flush=True)
            await update.message.reply_text("❌ Could not save this custom emoji. Please try again.")
        return

    if waiting == "new_tutorial_url":
        update_setting("tutorial_video_url", value)
        context.user_data["waiting_for"] = None
        await update.message.reply_text(ui_html(f"✅ Tutorial video updated to `{value}`"), parse_mode="HTML")
        return

    if waiting == "new_files_url":
        update_setting("files_setup_url", value)
        context.user_data["waiting_for"] = None
        await update.message.reply_text(ui_html(f"✅ Files & Setup updated to `{value}`"), parse_mode="HTML")
    elif waiting == "new_support":
        update_setting("support_username", value.lstrip("@"))
        context.user_data["waiting_for"] = None
        await update.message.reply_text(ui_html(f"✅ Support updated to `@{value.lstrip('@')}`"), parse_mode="HTML")
    elif waiting == "new_upi":
        update_setting("upi_id", value)
        context.user_data["waiting_for"] = None
        await update.message.reply_text(ui_html(f"✅ UPI updated to `{value}`"), parse_mode="HTML")
    elif waiting == "new_binance":
        update_setting("binance_id", value)
        context.user_data["waiting_for"] = None
        await update.message.reply_text(
            ui_html(f"✅ Binance ID updated to `{value}`"), parse_mode="HTML"
        )


async def post_init(application):
    global TELEGRAM_APPLICATION, TELEGRAM_LOOP
    TELEGRAM_APPLICATION = application
    TELEGRAM_LOOP = asyncio.get_running_loop()

    # Warm the shared HTTP connection pool before the first customer payment.
    await _get_http_client()

    await application.bot.set_my_commands([
        BotCommand("start", "Open Store"),
        BotCommand("addbalance", "Admin: add user balance"),
    ])

    # Safety-net reconciliation: webhook is primary, polling catches missed
    # webhooks and retries temporary key-generation/API failures.
    application.create_task(razorpay_reconciliation_loop())

    # Keep the VTX product/variant catalog current without manual JSON exports.
    application.create_task(vtx_catalog_sync_loop(application))


async def post_shutdown(application):
    await _close_http_client()


# ---------------- START ----------------

if __name__ == "__main__":
    # Flush startup logs so Render shows exactly where startup reaches.
    import traceback

    try:
        print("[STARTUP] ASHRAF X STORE booting...", flush=True)

        if not TELEGRAM_BOT_TOKEN:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is missing.")

        if not API_TOKEN:
            print(
                "WARNING: API_TOKEN is missing. Wallet key purchases will fail safely until it is set.",
                flush=True,
            )
        if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
            print(
                "WARNING: RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET are missing. "
                "Razorpay QR payments will fail safely until they are set.",
                flush=True,
            )

        if not RAZORPAY_WEBHOOK_SECRET:
            print(
                "WARNING: RAZORPAY_WEBHOOK_SECRET is missing. "
                "Automatic QR webhook fulfillment will not work until it is set.",
                flush=True,
            )

        print("[STARTUP] Starting health server thread...", flush=True)
        keep_alive()
        print("[STARTUP] Health server thread started.", flush=True)

        print("[STARTUP] Building Telegram application...", flush=True)
        application = (
            ApplicationBuilder()
            .token(TELEGRAM_BOT_TOKEN)
            .post_init(post_init)
            .post_shutdown(post_shutdown)
            .build()
        )
        print("[STARTUP] Telegram application built.", flush=True)

        application.add_handler(CommandHandler("start", start))
        application.add_handler(CommandHandler("addbalance", add_balance_command))
        application.add_handler(CommandHandler("cancel", cancel_admin_photo_upload))
        application.add_handler(CallbackQueryHandler(button_click))
        application.add_handler(MessageHandler(filters.PHOTO, handle_admin_photo_upload))
        application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_text_inputs)
        )

        print("[STARTUP] Handlers registered.", flush=True)
        print("[STARTUP] Starting Telegram polling...", flush=True)

        application.run_polling(
            drop_pending_updates=True,
            allowed_updates=Update.ALL_TYPES,
        )

    except Exception:
        print("[STARTUP ERROR] Bot stopped because of an exception:", flush=True)
        traceback.print_exc()
        raise
