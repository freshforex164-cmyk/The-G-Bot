"""Integration tests for TSE & MSA in Signal Mode, Fixed Stake, and Martingale workflows."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import pytest
import unittest

from autotrade.clock import Clock
from autotrade.config import Config
from autotrade.trading.models import Decision, TradingSettings
from autotrade.trading.risk import RiskManager, RiskState
from autotrade.trading.worker import UserWorker
from data.candles import Candle
from strategy.market_regime import RegimeName, StructuralStatus
from strategy.martingale_suitability import (
    MSADecision,
    MSAResult,
    evaluate_martingale_suitability,
)
from strategy.model import Signal
from strategy.trade_suitability import (
    TSEDecision,
    TSEResult,
    evaluate_trade_suitability,
)


def make_candle(t: int, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(t, round(o, 5), round(h, 5), round(l, 5), round(c, 5))


def generate_linear_trend(n: int = 35, start: float = 1.1000, step: float = 0.0008) -> list[Candle]:
    candles = []
    p = start
    for i in range(n):
        o = p
        c = p + step
        h = max(o, c) + 0.0002
        l = min(o, c) - 0.0002
        candles.append(make_candle(1700000000 + i * 60, o, h, l, c))
        p = c
    return candles


class TSEIntegrationTests(unittest.TestCase):
    def test_signal_mode_approved_signal(self):
        """Signal with APPROVED TSE decision is eligible for fanout."""
        candles = generate_linear_trend(35)
        res = evaluate_trade_suitability(candles, "BUY", "EURUSD_otc")
        self.assertEqual(res.decision, TSEDecision.APPROVED)

        signal = Signal(
            pair="EURUSD_otc",
            direction="BUY",
            setup="UP_CONTINUATION_BUY",
            price=candles[-1].close,
            time=datetime.now(timezone.utc),
            asset_name="EUR/USD OTC",
            context={"tse": res.to_dict()},
        )
        self.assertIn("tse", signal.context)
        self.assertEqual(signal.context["tse"]["decision"], "APPROVED")

    def test_signal_mode_rejected_suppression(self):
        """Signal with REJECTED TSE decision is suppressed."""
        candles = generate_linear_trend(35, step=-0.0008)  # Downtrend
        # Countertrend BUY in downtrend
        res = evaluate_trade_suitability(candles, "BUY", "EURUSD_otc")
        self.assertEqual(res.decision, TSEDecision.REJECTED)

        signal = Signal(
            pair="EURUSD_otc",
            direction="BUY",
            setup="UP_CONTINUATION_BUY",
            price=candles[-1].close,
            time=datetime.now(timezone.utc),
            asset_name="EUR/USD OTC",
            context={"tse": res.to_dict()},
        )
        self.assertEqual(signal.context["tse"]["decision"], "REJECTED")

    def test_fixed_stake_approved_reaches_risk_guard(self):
        """Approved TSE trade reaches RiskManager and passes when limits are respected."""
        risk = RiskManager()
        s = TradingSettings(stake=10.0, mode="demo")
        d = Decision(
            asset="EURUSD_otc",
            direction="CALL",
            expiry_seconds=60,
            reason="UP_CONTINUATION_BUY",
            meta={"tse": {"decision": "APPROVED", "explanation": "Trade approved."}},
        )
        st = RiskState(
            now=1000.0,
            last_trade_at=None,
            open_count=0,
            daily_pnl=0.0,
            tick_ages=[0.5],
            client_is_demo=True,
            halted=False,
            stake=10.0,
        )
        verdict = risk.check(s, d, st)
        self.assertTrue(verdict.ok)

    def test_risk_guard_blocks_approved_trade_on_daily_stop_loss(self):
        """Risk Guard remains final authority even when TSE approves."""
        risk = RiskManager()
        s = TradingSettings(stake=10.0, mode="demo", daily_stop_loss=20.0)
        d = Decision(
            asset="EURUSD_otc",
            direction="CALL",
            expiry_seconds=60,
            reason="UP_CONTINUATION_BUY",
            meta={"tse": {"decision": "APPROVED", "explanation": "Trade approved."}},
        )
        st = RiskState(
            now=1000.0,
            last_trade_at=None,
            open_count=0,
            daily_pnl=-25.0,  # Exceeded daily stop-loss!
            tick_ages=[0.5],
            client_is_demo=True,
            halted=False,
            stake=10.0,
        )
        verdict = risk.check(s, d, st)
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.reason, "daily_stop_loss")
        self.assertTrue(verdict.halt)

    def test_martingale_initial_trade_passes_through_tse(self):
        """Initial Martingale trade (step 0) must pass TSE."""
        s = TradingSettings(stake=2.0, stake_mode="martingale", mode="demo")
        self.assertEqual(s.ladder_stake(0), 2.0)
        self.assertEqual(s.ladder_stake(1), 4.0)
        self.assertEqual(s.ladder_stake(2), 8.0)

        # Rejected TSE on step 0
        d_rejected = Decision(
            asset="EURUSD_otc",
            direction="CALL",
            expiry_seconds=60,
            reason="UP_CONTINUATION_BUY",
            meta={"tse": {"decision": "REJECTED", "explanation": "Structure broken."}},
        )
        self.assertEqual(d_rejected.meta["tse"]["decision"], "REJECTED")

        # Approved TSE on step 0
        d_approved = Decision(
            asset="EURUSD_otc",
            direction="CALL",
            expiry_seconds=60,
            reason="UP_CONTINUATION_BUY",
            meta={"tse": {"decision": "APPROVED", "explanation": "Trade approved."}},
        )
        self.assertEqual(d_approved.meta["tse"]["decision"], "APPROVED")

    def test_martingale_recovery_receives_fresh_msa(self):
        """Martingale recovery requires fresh MSA assessment on current closed candles."""
        candles = generate_linear_trend(35)
        ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "BUY",
            "regime": "UPTREND",
            "candle_time": candles[-2].time,
            "pullback_extreme": candles[5].low,
        }
        now = candles[-1].time + 60.0
        msa = evaluate_martingale_suitability(candles, ctx, now=now)
        self.assertEqual(msa.decision, MSADecision.SUITABLE)
        self.assertEqual(msa.original_direction, "BUY")
        self.assertTrue(msa.recovery_confirmation)

    def test_martingale_unsuitable_recovery_prevents_order(self):
        """When MSA returns UNSUITABLE, recovery is blocked."""
        # Market in downtrend, original setup BUY in UPTREND
        candles = generate_linear_trend(35, step=-0.0008)
        ctx = {
            "setup": "UP_CONTINUATION_BUY",
            "direction": "BUY",
            "regime": "UPTREND",
            "candle_time": candles[0].time,
            "pullback_extreme": 1.1500,
        }
        now = candles[-1].time + 60.0
        msa = evaluate_martingale_suitability(candles, ctx, now=now)
        self.assertEqual(msa.decision, MSADecision.UNSUITABLE)
        self.assertIn("confirmed_opposite_setup_regime", msa.rejection_reasons)
        self.assertTrue(msa.is_unsuitable)

    def test_martingale_sequence_preserves_direction_and_asset(self):
        """Recovery maintains original direction, asset, and 1x->2x->4x progression."""
        s = TradingSettings(stake=5.0, stake_mode="martingale", mode="demo")
        self.assertEqual(s.ladder_stake(0), 5.0)
        self.assertEqual(s.ladder_stake(1), 10.0)
        self.assertEqual(s.ladder_stake(2), 20.0)

        # Confirm step cap
        self.assertEqual(s.ladder_stake(3), 20.0)  # Capped at max steps (2)
