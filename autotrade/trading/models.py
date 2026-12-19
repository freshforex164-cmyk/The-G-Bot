from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from typing import Any

from ..config import Config
from ..errors import SettingsError

SETTINGS_DEFAULTS_VERSION = 5
MARTINGALE_MIN_BALANCE = 20.0
MARTINGALE_MAX_STEPS = 2
# v1 -> v2: follow-mode max_concurrent 1 -> 2 and cooldown 60 s -> 5 s; the "gap" setting was removed.
_V1_DEFAULTS = {"max_concurrent": (1, 2), "cooldown_seconds": (60, 5)}
# v2 -> v3: the hard-coded daily stop-loss/take-profit (10/20) were removed; saved defaults become "off".
_V2_DEFAULTS = {"daily_stop_loss": (10.0, None), "daily_take_profit": (20.0, None), "martingale_max_steps": (3, 2)}
# v3 -> v4: saved daily stop-loss/take-profit values (any amount) are cleared; Stop Balance replaces them.
_V4_CLEARED = ("daily_stop_loss", "daily_take_profit")
# Settings that accept 0 in an update to mean "off" (stored as None).
OPTIONAL_LIMITS = ("daily_stop_loss", "daily_take_profit", "stop_balance")

DEMO = "demo"
LIVE = "live"
MODES = (DEMO, LIVE)
FIXED = "fixed"
MARTINGALE = "martingale"
STAKE_MODES = (FIXED, MARTINGALE)


@dataclass(frozen=True)
class TradingSettings:
    """Per-user parameters. Defaults are conservative and Demo only."""

    mode: str = DEMO
    live_confirmed: bool = False       # set only by an explicit Live toggle, cleared on re-login
    strategy: str = "price_action"
    symbol_real: str = "EURUSD"
    symbol_otc: str = "EURUSD_otc"
    stake: float = 1.0
    expiry_seconds: int = 60
    max_concurrent: int = 2            # follow mode: two back-to-back signals can both be placed
    daily_stop_loss: float | None = None     # optional, user-set; None = no daily stop-loss
    daily_take_profit: float | None = None   # optional, user-set; None = no daily take-profit
    # Optional "Stop Balance": auto-trading pauses once the account balance falls to this amount or below.
    stop_balance: float | None = None
    cooldown_seconds: int = 5          # follow mode: a signal right after another one is not skipped
    min_payout: int = 80
    max_tick_age_seconds: float = 3.0
    # True: place exactly the GBot signals this user receives (no separate engine).
    # False: the service runs its own price-action engine on symbol_otc.
    follow_signals: bool = True
    # Stake strategy. "fixed": every trade uses ``stake``. "martingale": start at ``base_stake`` (or ``stake``
    # when unset), multiply by ``martingale_multiplier`` after each loss for at most ``martingale_max_steps``
    # steps, back to the base stake after a win or after the last step.
    stake_mode: str = FIXED
    martingale_multiplier: float = 2.0
    martingale_max_steps: int = 2      # 2-step recovery: base, x2, x4, then back to base
    base_stake: float | None = None
    # Engine mode only: extra OTC symbols scanned with their own candles (e.g. UKBrent_otc, XAUUSD_otc).
    # Each needs its own valid pattern; the payout router then picks the best one. Empty = symbol_otc only.
    route_assets: tuple[str, ...] = ()
    # Bumped when defaults change, so saved settings that still hold the old defaults get the new ones.
    defaults_version: int = SETTINGS_DEFAULTS_VERSION

    def __post_init__(self) -> None:
        if isinstance(self.route_assets, list):
            object.__setattr__(self, "route_assets", tuple(self.route_assets))

    def validate(self, cfg: Config) -> "TradingSettings":
        def bad(msg: str):
            raise SettingsError(msg)

        if self.mode not in MODES:
            bad("mode must be 'demo' or 'live'")
        if self.mode == LIVE and not self.live_confirmed:
            bad("live mode requires explicit confirmation")
        cap = cfg.live_max_stake if self.mode == LIVE else cfg.max_stake
        if not (1.0 <= self.stake <= cap):
            bad(f"stake must be between 1 and {cap:g} in {self.mode} mode")
        if self.expiry_seconds != 60:
            bad("expiry_seconds must be 60 (1 minute)")
        if not (1 <= self.max_concurrent <= 5):
            bad("max_concurrent must be between 1 and 5")
        for name in OPTIONAL_LIMITS:
            v = getattr(self, name)
            if v is not None and not (isinstance(v, (int, float)) and v > 0):
                bad(f"{name} must be greater than 0 (or 0 to turn it off)")
        if self.daily_stop_loss is not None and self.stake > self.daily_stop_loss:
            bad("stake must not exceed daily_stop_loss")
        if not (5 <= self.cooldown_seconds <= 3600):
            bad("cooldown_seconds must be between 5 and 3600")
        if not (50 <= self.min_payout <= 100):
            bad("min_payout must be between 50 and 100")
        if not (0.5 <= self.max_tick_age_seconds <= 30):
            bad("max_tick_age_seconds must be between 0.5 and 30")
        for name in ("symbol_real", "symbol_otc"):
            v = getattr(self, name)
            if not (isinstance(v, str) and 3 <= len(v) <= 32 and v.replace("_", "").replace("-", "").replace("#", "").isalnum()):
                bad(f"{name} is not a valid symbol")
        if not isinstance(self.follow_signals, bool):
            bad("follow_signals must be true or false")
        if not isinstance(self.route_assets, tuple) or len(self.route_assets) > 4:
            bad("route_assets takes at most 4 symbols")
        for v in self.route_assets:
            if not (isinstance(v, str) and 3 <= len(v) <= 32 and v.replace("_", "").replace("-", "").replace("#", "").isalnum()):
                bad("route_assets contains an invalid symbol")
        if len(set(self.route_assets)) != len(self.route_assets) or self.symbol_otc in self.route_assets:
            bad("route_assets must be distinct and different from symbol_otc")
        if self.stake_mode not in STAKE_MODES:
            bad("stake_mode must be 'fixed' or 'martingale'")
        if not (isinstance(self.martingale_multiplier, (int, float)) and self.martingale_multiplier == 2.0):
            bad("martingale_multiplier must be 2")
        if not (isinstance(self.martingale_max_steps, int) and self.martingale_max_steps == MARTINGALE_MAX_STEPS):
            bad("martingale_max_steps must be 2 (maximum two recovery trades)")
        if self.base_stake is not None:
            if not (1.0 <= self.base_stake <= cap):
                bad(f"base_stake must be between 1 and {cap:g} in {self.mode} mode")
            if self.daily_stop_loss is not None and self.base_stake > self.daily_stop_loss:
                bad("base_stake must not exceed daily_stop_loss")
        ladder_cap = cap * (2 ** MARTINGALE_MAX_STEPS) if self.mode == LIVE else cfg.max_stake
        if self.stake_mode == MARTINGALE and self.max_ladder_stake > ladder_cap:
            bad(f"the martingale ladder reaches {self.max_ladder_stake:g}, above the {ladder_cap:g} ladder limit; "
                "lower base_stake, martingale_multiplier or martingale_max_steps")
        return self

    @property
    def effective_base_stake(self) -> float:
        return float(self.base_stake if self.base_stake is not None else self.stake)

    def ladder_stake(self, step: int) -> float:
        """Stake for a ladder step (0 = base). Fixed mode always returns ``stake``."""
        if self.stake_mode != MARTINGALE:
            return round(float(self.stake), 2)
        step = max(0, min(int(step), MARTINGALE_MAX_STEPS))
        base = round(float(self.effective_base_stake), 2)
        mult = float(self.martingale_multiplier)
        return round(base * (mult ** step), 2)

    @property
    def max_ladder_stake(self) -> float:
        return self.ladder_stake(self.martingale_max_steps)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TradingSettings":
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in known}     # drops removed keys such as gap_threshold
        if int(values.get("defaults_version") or 1) < 2:
            for name, (old, new) in _V1_DEFAULTS.items():
                if values.get(name, old) == old:
                    values[name] = new
        if int(values.get("defaults_version") or 1) < 3:
            for name, (old, new) in _V2_DEFAULTS.items():
                if name in values and values[name] == old:
                    values[name] = new
        if int(values.get("defaults_version") or 1) < 4:
            for name in _V4_CLEARED:
                values[name] = None
        if values.get("strategy") == "gap":                        # removed alias of price_action
            values["strategy"] = "price_action"
        values["martingale_multiplier"] = 2.0
        values["martingale_max_steps"] = MARTINGALE_MAX_STEPS
        values["defaults_version"] = SETTINGS_DEFAULTS_VERSION
        return cls(**values)

    def with_changes(self, **changes: Any) -> "TradingSettings":
        return replace(self, **changes)


@dataclass(frozen=True)
class Tick:
    symbol: str
    price: float
    received_at: float  # Clock.monotonic() when the tick arrived here (not the provider timestamp)
    broker_time: float | None = None


@dataclass(frozen=True)
class Decision:
    asset: str
    direction: str  # "CALL" | "PUT"
    expiry_seconds: int
    reason: str
    meta: dict[str, Any] = field(default_factory=dict)
    signal_id: str | None = None          # set for GBot signals pushed to the service
    valid_until: datetime | None = None   # pushed signals are never placed after this moment


@dataclass
class TradeRecord:
    user_id: str
    client_ref: str
    mode: str
    asset: str
    direction: str
    stake: float
    expiry_seconds: int
    status: str = "pending"      # pending | open | settled | failed | unknown
    broker_trade_id: str | None = None
    payout: int | None = None
    outcome: str | None = None   # win | loss | draw
    profit: float | None = None
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    opened_at: datetime | None = None
    settled_at: datetime | None = None
    error: str | None = None


class MartingaleStatus:
    IDLE = "IDLE"
    INITIAL_TRADE_OPEN = "INITIAL_TRADE_OPEN"
    RECOVERY_PENDING = "RECOVERY_PENDING"
    RECOVERY_TRADE_OPEN = "RECOVERY_TRADE_OPEN"
    COMPLETED_SUCCESS = "COMPLETED_SUCCESS"
    COMPLETED_LOSS = "COMPLETED_LOSS"
    SETTLEMENT_UNKNOWN = "SETTLEMENT_UNKNOWN"
    PAUSED = "PAUSED"
    EXPIRED = "expired"
    MRVC_INVALIDATED = "mrvc_invalidated"


@dataclass
class MartingaleSequenceRecord:
    sequence_id: str
    user_id: str
    mode: str                          # demo | live
    asset: str
    base_stake: float
    current_step: int = 0             # 0, 1, 2
    current_stake: float = 1.0
    status: str = MartingaleStatus.IDLE
    initial_client_ref: str | None = None
    recovery_client_refs: list[str] = field(default_factory=list)
    initial_broker_trade_id: str | None = None
    recovery_broker_trade_ids: list[str] = field(default_factory=list)
    accumulated_pnl: float = 0.0
    last_confirmed_outcome: str | None = None
    recovery_pending: bool = False
    direction: str = "CALL"            # original / recovery direction
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def __getitem__(self, item: str) -> Any:
        if item == "id":
            return self.sequence_id
        if item == "step":
            return self.current_step
        return getattr(self, item)

    def __setitem__(self, item: str, value: Any) -> None:
        if item == "id":
            self.sequence_id = value
        elif item == "step":
            self.current_step = value
        else:
            setattr(self, item, value)

    def get(self, item: str, default: Any = None) -> Any:
        if item == "id":
            return self.sequence_id
        if item == "step":
            return self.current_step
        return getattr(self, item, default)

    def __contains__(self, item: str) -> bool:
        if item in ("id", "step"):
            return True
        return hasattr(self, item)

    def keys(self) -> list[str]:
        return [
            "id", "sequence_id", "user_id", "mode", "asset", "base_stake",
            "current_step", "step", "current_stake", "status", "accumulated_pnl",
            "last_confirmed_outcome", "recovery_pending", "direction"
        ]

    def __iter__(self):
        return iter(self.keys())
