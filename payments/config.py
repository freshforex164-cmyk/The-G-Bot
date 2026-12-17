"""Configuration for G-Bot Monetization and Payment Providers."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from runtime_env import load_environment

load_environment()

logger = logging.getLogger("gbot.payments.config")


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
    default_email_domain: str = "gbot.app"

    @property
    def is_paystack_configured(self) -> bool:
        sec = self.paystack_secret_key.strip()
        return bool(sec and (sec.startswith("sk_") or sec.startswith("sec_") or len(sec) > 10))

    def get_effective_callback_url(self, backend_url: str = "") -> str:
        if self.callback_url and self.callback_url.strip():
            url = self.callback_url.strip()
            # If user configured a base domain without path, append callback path
            if url.startswith(("http://", "https://")):
                from urllib.parse import urlparse
                parsed = urlparse(url)
                if not parsed.path or parsed.path == "/":
                    return f"{url.rstrip('/')}/payments/paystack/callback"
            return url
        base = (
            backend_url
            or os.environ.get("AUTOTRADE_PUBLIC_URL", "")
            or os.environ.get("PUBLIC_URL", "")
        ).strip().rstrip("/")
        if base and base.startswith(("http://", "https://")):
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
        if base and base.startswith(("http://", "https://")):
            return f"{base}/payments/paystack/webhook"
        return ""


def load_payment_config() -> PaymentConfig:
    provider = (os.environ.get("PAYMENT_PROVIDER", "paystack").strip() or "paystack").lower()
    paystack_pub = os.environ.get("PAYSTACK_PUBLIC_KEY", "").strip().strip("'\"")
    paystack_sec = os.environ.get("PAYSTACK_SECRET_KEY", "").strip().strip("'\"")
    paystack_whsec = os.environ.get("PAYSTACK_WEBHOOK_SECRET", "").strip().strip("'\"")
    callback_url = os.environ.get("PAYMENT_CALLBACK_URL", "").strip().strip("'\"")
    webhook_url = os.environ.get("PAYMENT_WEBHOOK_URL", "").strip().strip("'\"")
    currency = (os.environ.get("PAYMENT_CURRENCY", "NGN").strip() or "NGN").upper()
    email_domain = (os.environ.get("PAYSTACK_DEFAULT_EMAIL_DOMAIN", "gbot.app").strip() or "gbot.app").lstrip("@")
    try:
        ngn_rate = float(os.environ.get("PAYMENT_NGN_PER_USD", "1500.0").strip())
    except ValueError:
        ngn_rate = 1500.0

    # Auto-heal accidental key inversion (putting public key into secret key variable)
    if paystack_sec.startswith("pk_") and paystack_pub.startswith("sk_"):
        logger.warning("Detected inverted Paystack keys in environment variables; swapping to correct roles")
        paystack_sec, paystack_pub = paystack_pub, paystack_sec
    elif paystack_sec.startswith("pk_"):
        logger.warning("PAYSTACK_SECRET_KEY starts with 'pk_'. Paystack secret keys must start with 'sk_'.")

    # Validate environment alignment
    if paystack_pub and paystack_sec:
        pub_test = "test" in paystack_pub.lower()
        sec_test = "test" in paystack_sec.lower()
        if pub_test != sec_test:
            logger.warning(
                "Paystack environment mismatch: public key is %s but secret key is %s",
                "test" if pub_test else "live",
                "test" if sec_test else "live",
            )

    return PaymentConfig(
        provider=provider,
        paystack_public_key=paystack_pub,
        paystack_secret_key=paystack_sec,
        paystack_webhook_secret=paystack_whsec,
        callback_url=callback_url,
        webhook_url=webhook_url,
        currency=currency,
        ngn_per_usd=ngn_rate,
        default_email_domain=email_domain,
    )
