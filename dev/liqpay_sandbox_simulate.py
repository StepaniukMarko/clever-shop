#!/usr/bin/env python3
"""LOCAL helper for the sandbox guide: send a correctly SIGNED LiqPay-style callback to a LOCAL Clever Shop.

This is a *simulation of LiqPay's server*, not LiqPay. It proves how OUR endpoint reacts to repeated / late / failed
notifications. It is NOT evidence that real LiqPay (sandbox or live) works; only a run through the LiqPay sandbox is.

Keys are read from the environment (LIQPAY_PUBLIC_KEY / LIQPAY_PRIVATE_KEY) and are never printed. Refuses to run unless
the public key starts with "sandbox_" and the target is localhost / 127.0.0.1.

  python dev/liqpay_sandbox_simulate.py --order 12 --status success --amount 4400 [--payment-id 555] [--base http://127.0.0.1:5000]
"""
import argparse
import base64
import hashlib
import json
import os
import sys
from urllib.parse import urlsplit

import requests


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--order", required=True, type=int)
    ap.add_argument("--status", default="success", help="success | failure | error | reversed | sandbox | wait_accept ...")
    ap.add_argument("--amount", required=True, type=float)
    ap.add_argument("--currency", default="UAH")
    ap.add_argument("--payment-id", type=int, default=900000001)
    ap.add_argument("--base", default="http://127.0.0.1:5000")
    ap.add_argument("--algo", default=os.environ.get("LIQPAY_SIGNATURE_ALGO", "sha1"), choices=["sha1", "sha3_256"])
    a = ap.parse_args()
    pub, priv = os.environ.get("LIQPAY_PUBLIC_KEY", ""), os.environ.get("LIQPAY_PRIVATE_KEY", "")
    if not pub.startswith("sandbox_") or not priv:
        sys.exit("refusing: LIQPAY_PUBLIC_KEY must be a sandbox_* key and LIQPAY_PRIVATE_KEY must be set")
    if urlsplit(a.base).hostname not in ("127.0.0.1", "localhost"):
        sys.exit("refusing: this helper only talks to a local server")
    payload = {"action": "pay", "payment_id": a.payment_id, "status": a.status, "version": 3, "type": "buy",
               "paytype": "card", "public_key": pub, "acq_id": 414963, "order_id": str(a.order), "amount": a.amount,
               "currency": a.currency, "description": "local sandbox simulation"}
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    h = hashlib.sha3_256 if a.algo == "sha3_256" else hashlib.sha1
    sig = base64.b64encode(h((priv + data + priv).encode()).digest()).decode()
    r = requests.post(f"{a.base}/payment/callback/{a.order}", data={"data": data, "signature": sig}, timeout=15)
    print(r.status_code, r.text.strip())


if __name__ == "__main__":
    main()
