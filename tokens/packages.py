"""Centralized Token Packages catalog and configuration for G BOT Monetization."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TokenPackage:
    id: str
    name: str
    tokens: int
    target_price_usd: float
    stars_price: int | None = None  # None indicates Telegram Stars pricing will be configured in Stage 4
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "tokens": self.tokens,
            "target_price_usd": self.target_price_usd,
            "stars_price": self.stars_price,
            "description": self.description,
        }


# Proposed commercial packages defined centrally per Stage 3 specification.
# Prices are target USD prices. XTR Stars pricing architecture is prepared for Stage 4.
TOKEN_PACKAGES: tuple[TokenPackage, ...] = (
    TokenPackage(
        id="starter",
        name="Starter",
        tokens=100,
        target_price_usd=1.00,
        description="Great for trying out Real Auto-Trade sequences.",
    ),
    TokenPackage(
        id="basic",
        name="Basic",
        tokens=300,
        target_price_usd=2.50,
        description="Balanced package for active daily trading.",
    ),
    TokenPackage(
        id="standard",
        name="Standard",
        tokens=500,
        target_price_usd=4.00,
        description="Popular choice for regular auto-traders.",
    ),
    TokenPackage(
        id="premium",
        name="Premium",
        tokens=1000,
        target_price_usd=7.00,
        description="High volume package with substantial savings.",
    ),
    TokenPackage(
        id="ultimate",
        name="Ultimate",
        tokens=2000,
        target_price_usd=12.00,
        description="Maximum value for heavy automated execution.",
    ),
)


def get_token_packages() -> list[TokenPackage]:
    """Return the centralized list of available token packages."""
    return list(TOKEN_PACKAGES)


def get_package_by_id(package_id: str) -> TokenPackage | None:
    """Retrieve a specific package by its identifier."""
    for pkg in TOKEN_PACKAGES:
        if pkg.id == package_id:
            return pkg
    return None


def format_packages_text() -> str:
    """Render the standard user-facing Token Packages catalog message."""
    lines = [
        "📦 <b>G BOT TOKEN PACKAGES</b>",
        "",
        "Fuel your Real Auto-Trade execution with token packages.",
        "✨ <i>Purchased tokens never expire!</i>",
        "",
        "<b>Available Packages:</b>",
    ]
    for pkg in TOKEN_PACKAGES:
        price_str = f"${pkg.target_price_usd:.2f}" if pkg.target_price_usd >= 1 else f"${pkg.target_price_usd:.2f}"
        if pkg.target_price_usd == int(pkg.target_price_usd):
            price_str = f"${int(pkg.target_price_usd)}"
        lines.append(f"• <b>{pkg.name}:</b> {pkg.tokens:,} tokens — {price_str} target price")

    lines.extend([
        "",
        "⭐ <b>Payment Method:</b>",
        "Telegram Stars (XTR) payment integration is coming soon in Stage 4.",
        "<i>Direct in-app purchases will be enabled shortly.</i>",
    ])
    return "\n".join(lines)
