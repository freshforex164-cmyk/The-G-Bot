"""Configuration for G-Bot Monetization and Payment Providers."""
from __future__ import annotations

import os
from dataclasses import dataclass
from runtime_env import load_environment

load_environment()


@dataclass(frozen=True)
class PaymentConfig:
    provider: str = "paystack"
    paystack_public_key: str = ""
    paystack_secret_key: str = ""
    paystack_webhook_secret: str = ""
    callback_url: str = ""
    webhook_url: str = ""
    currency: str = "NGN"
    ngn_per_usd: float = 1500.0

    @property
    def is_paystack_configured(self) -> bool:
        return bool(self.paystack_secret_key and self.paystack_secret_key.strip())

    def get_effective_callback_url(self, backend_url: str = "") -> str:
        if self.callback_url and self.callback_url.strip():
            return self.callback_url.strip()
        base = (
            backend_url
            or os.environ.get("PAYMENT_CALLBACK_URL", "")
            or os.environ.get("AUTOTRADE_PUBLIC_URL", "")
            or os.environ.get("PUBLIC_URL", "")
        ).strip().rstrip("/")
        if base:
            return f"{base}/payments/paystack/callback"
        return ""

    def get_effective_webhook_url(self, backend_url: str = "") -> str:
        if self.webhook_url and self.webhook_url.strip():
            return self.webhook_url.strip()
        base = (
            backend_url
            or os.environ.get("PAYMENT_WEBHOOK_URL", "")
            or os.environ.get("AUTOTRADE_PUBLIC_URL", "")
            or os.environ.get("PUBLIC_URL", "")
        ).strip().rstrip("/")
        if base:
            return f"{base}/payments/paystack/webhook"
        return ""


def load_payment_config() -> PaymentConfig:
    provider = (os.environ.get("PAYMENT_PROVIDER", "paystack").strip() or "paystack").lower()
    paystack_pub = os.environ.get("PAYSTACK_PUBLIC_KEY", "").strip()
    paystack_sec = os.environ.get("PAYSTACK_SECRET_KEY", "").strip()
    paystack_whsec = os.environ.get("PAYSTACK_WEBHOOK_SECRET", "").strip()
    callback_url = os.environ.get("PAYMENT_CALLBACK_URL", "").strip()
    webhook_url = os.environ.get("PAYMENT_WEBHOOK_URL", "").strip()
    currency = (os.environ.get("PAYMENT_CURRENCY", "NGN").strip() or "NGN").upper()
    try:
        ngn_rate = float(os.environ.get("PAYMENT_NGN_PER_USD", "1500.0").strip())
    except ValueError:
        ngn_rate = 1500.0

    return PaymentConfig(
        provider=provider,
        paystack_public_key=paystack_pub,
        paystack_secret_key=paystack_sec,
        paystack_webhook_secret=paystack_whsec,
        callback_url=callback_url,
        webhook_url=webhook_url,
        currency=currency,
        ngn_per_usd=ngn_rate,
    )
