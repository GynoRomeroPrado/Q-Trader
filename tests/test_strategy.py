"""Tests for Multi-Signal Order Book Strategy — incluyendo Mejora #6.

Covers:
    - OBI signal with confluence (deep BPG + micro-price)
    - Multi-nivel OBI anti-spoofing
    - Deep BPG with exponential decay
    - Adaptive threshold scaling
    - Hold on insufficient data / balanced market
    - Strategy name / metadata
    - Mejora #6: compute_deep_bpg, compute_multi_level_obi
"""

import pytest
import numpy as np

from core.strategy_base import Signal, OrderBookStrategy, _fast_deep_bpg, _fast_multi_level_obi


@pytest.fixture
def strategy():
    return OrderBookStrategy(
        depth=3,
        imbalance_threshold=0.55,   # ligeramente más bajo para test reproducibles
        adaptive_threshold=False,   # threshold fijo para tests deterministas
        min_threshold=0.40,
        use_deep_signals=False,     # desactivar deep signals para los tests legacy
    )


@pytest.fixture
def deep_strategy():
    """Estrategia con deep signals activos — Mejora #6."""
    return OrderBookStrategy(
        depth=10,
        imbalance_threshold=0.6,
        adaptive_threshold=False,
        use_deep_signals=True,
        multi_obi_levels=5,
        deep_bpg_levels=10,
        deep_bpg_decay=0.85,
    )


def _make_ob(bid_base, ask_base, bid_vols, ask_vols, spread_bps=1):
    """Helper: build a realistic order book with configurable spread.

    spread_bps = 1 means 0.01% spread (1 basis point) — realistic for BTC/USDT.
    Prices are spaced by 0.01 increments.
    """
    spread = bid_base * (spread_bps / 10000)
    ask_start = bid_base + spread
    bids = [[bid_base - i * 0.01, v] for i, v in enumerate(bid_vols)]
    asks = [[ask_start + i * 0.01, v] for i, v in enumerate(ask_vols)]
    return {"bids": bids, "asks": asks}


def _make_ob_10(bid_vol=10.0, ask_vol=10.0):
    """Helper: order book de 10 niveles con volúmenes uniformes."""
    base = 50000.0
    spread = base * 0.0001
    bids = [[base - i * 0.01, bid_vol] for i in range(10)]
    asks = [[base + spread + i * 0.01, ask_vol] for i in range(10)]
    return {"bids": bids, "asks": asks}


class TestOrderBookStrategy:
    """Test suite for multi-signal OBI strategy (legacy — use_deep_signals=False)."""

    def test_hold_insufficient_data(self, strategy):
        """HOLD when not enough order book levels."""
        ob = {
            "bids": [[50000.0, 1.0], [49999.0, 1.0]],
            "asks": [[50001.0, 1.0], [50002.0, 1.0]]
        }
        signal, atr = strategy.process_orderbook(ob)
        assert signal == Signal.HOLD
        assert atr == 0.0

    def test_hold_in_balanced_market(self, strategy):
        """HOLD when orders are relatively balanced."""
        ob = _make_ob(50000.0, 50001.0, [10.0, 10.0, 10.0], [12.0, 10.0, 10.0])
        signal, atr = strategy.process_orderbook(ob)
        assert signal == Signal.HOLD

    def test_buy_signal_requires_confluence(self, strategy):
        """BUY only when OBI, BPG, AND micro-price all agree.

        Prime with 3 neutral ticks to build gradient history, then
        send a heavy bullish tick to create strong positive gradient.
        """
        neutral_ob = _make_ob(50000.0, 50005.0, [10.0, 10.0, 10.0], [10.0, 10.0, 10.0])
        for _ in range(3):
            strategy.process_orderbook(neutral_ob)  # build gradient history

        # Heavy bid-side imbalance — OBI ≈ 0.89, BPG ≈ 0.89, micro-price bullish
        bullish_ob = _make_ob(50000.0, 50005.0, [50.0, 40.0, 30.0], [2.0, 3.0, 2.0])
        signal, atr = strategy.process_orderbook(bullish_ob)
        assert signal == Signal.BUY
        assert atr > 0

    def test_sell_signal_requires_confluence(self, strategy):
        """SELL only with full bearish confluence."""
        neutral_ob = _make_ob(50000.0, 50005.0, [10.0, 10.0, 10.0], [10.0, 10.0, 10.0])
        for _ in range(3):
            strategy.process_orderbook(neutral_ob)  # build gradient history

        # Heavy ask-side imbalance — OBI ≈ -0.89, BPG ≈ -0.89
        bearish_ob = _make_ob(50000.0, 50005.0, [2.0, 3.0, 2.0], [50.0, 40.0, 30.0])
        signal, atr = strategy.process_orderbook(bearish_ob)
        assert signal == Signal.SELL

    def test_no_signal_without_gradient(self, strategy):
        """HOLD if OBI is strong but gradient is flat (same book twice)."""
        bullish_ob = _make_ob(50000.0, 50005.0, [50.0, 40.0, 30.0], [2.0, 3.0, 2.0])
        strategy.process_orderbook(bullish_ob)

        signal, atr = strategy.process_orderbook(bullish_ob)
        assert signal == Signal.HOLD

    def test_strategy_name(self, strategy):
        assert "OBI-MultiSignal" in strategy.name
        assert "Depth=3" in strategy.name or "D=3" in strategy.name

    def test_get_status(self, strategy):
        status = strategy.get_status()
        assert "prev_obi" in status
        assert "prev_micro_price" in status
        assert "base_threshold" in status

    def test_hold_on_empty_book(self, strategy):
        """HOLD when book is empty."""
        ob = {"bids": [], "asks": []}
        signal, atr = strategy.process_orderbook(ob)
        assert signal == Signal.HOLD

    def test_hold_zero_volume(self, strategy):
        """HOLD when all volumes are zero."""
        ob = _make_ob(50000.0, 50005.0, [0.0, 0.0, 0.0], [0.0, 0.0, 0.0])
        signal, atr = strategy.process_orderbook(ob)
        assert signal == Signal.HOLD


# ──────────────────────────────────────────────────────────────
# MEJORA #6 — Tests de multi-nivel OBI y deep BPG
# ──────────────────────────────────────────────────────────────

class TestDeepSignalFunctions:
    """Tests para las funciones Numba de Mejora #6."""

    def test_multi_level_obi_balanced(self):
        """OBI multi-nivel = 0 cuando bids y asks están balanceados."""
        mat = np.array([[50000.0, 10.0], [49999.0, 10.0], [49998.0, 10.0]], dtype=np.float64)
        result = _fast_multi_level_obi(mat, mat, 3)
        assert abs(result) < 1e-9

    def test_multi_level_obi_bid_heavy(self):
        """OBI multi-nivel > 0 cuando bids dominan."""
        bids = np.array([[50000.0, 30.0], [49999.0, 20.0], [49998.0, 10.0]], dtype=np.float64)
        asks = np.array([[50001.0, 5.0],  [50002.0, 5.0],  [50003.0, 5.0]],  dtype=np.float64)
        result = _fast_multi_level_obi(bids, asks, 3)
        assert result > 0.5

    def test_multi_level_obi_ask_heavy(self):
        """OBI multi-nivel < 0 cuando asks dominan."""
        bids = np.array([[50000.0, 5.0],  [49999.0, 5.0],  [49998.0, 5.0]],  dtype=np.float64)
        asks = np.array([[50001.0, 30.0], [50002.0, 20.0], [50003.0, 10.0]], dtype=np.float64)
        result = _fast_multi_level_obi(bids, asks, 3)
        assert result < -0.5

    def test_multi_level_obi_clamps_to_range(self):
        """OBI multi-nivel siempre ∈ [-1, 1]."""
        bids = np.array([[50000.0, 1000.0], [49999.0, 1000.0]], dtype=np.float64)
        asks = np.array([[50001.0, 0.001],  [50002.0, 0.001]],  dtype=np.float64)
        result = _fast_multi_level_obi(bids, asks, 2)
        assert -1.0 <= result <= 1.0

    def test_deep_bpg_balanced(self):
        """Deep BPG = 0 cuando bids y asks están balanceados."""
        mat = np.array([[50000.0, 10.0], [49999.0, 10.0], [49998.0, 10.0]], dtype=np.float64)
        result = _fast_deep_bpg(mat, mat, 3, 0.85)
        assert abs(result) < 1e-9

    def test_deep_bpg_bid_heavy(self):
        """Deep BPG > 0 cuando bids tienen presión dominante."""
        bids = np.array([[50000.0, 50.0], [49999.0, 40.0], [49998.0, 30.0]], dtype=np.float64)
        asks = np.array([[50001.0, 2.0],  [50002.0, 2.0],  [50003.0, 2.0]],  dtype=np.float64)
        result = _fast_deep_bpg(bids, asks, 3, 0.85)
        assert result > 0.8

    def test_deep_bpg_ask_heavy(self):
        """Deep BPG < 0 cuando asks tienen presión dominante."""
        bids = np.array([[50000.0, 2.0],  [49999.0, 2.0],  [49998.0, 2.0]],  dtype=np.float64)
        asks = np.array([[50001.0, 50.0], [50002.0, 40.0], [50003.0, 30.0]], dtype=np.float64)
        result = _fast_deep_bpg(bids, asks, 3, 0.85)
        assert result < -0.8

    def test_deep_bpg_decay_weights_first_level_more(self):
        """El primer nivel tiene mayor peso con decay < 1."""
        # Solo el primer nivel difiere: bids[0] = 100 vs asks[0] = 1
        # Niveles 1-2 son iguales → BPG depende casi solo del nivel 0
        bids = np.array([[50000.0, 100.0], [49999.0, 5.0], [49998.0, 5.0]], dtype=np.float64)
        asks = np.array([[50001.0, 1.0],   [50002.0, 5.0], [50003.0, 5.0]], dtype=np.float64)
        result_high_decay  = _fast_deep_bpg(bids, asks, 3, 0.95)
        result_low_decay   = _fast_deep_bpg(bids, asks, 3, 0.50)
        # Con decay más bajo, los niveles profundos pesan menos → más influencia del nivel 0
        # BPG debería ser más alto con decay más bajo
        assert result_low_decay >= result_high_decay - 0.01

    def test_deep_bpg_zero_volume(self):
        """Deep BPG = 0 con volumen total cero."""
        bids = np.array([[50000.0, 0.0], [49999.0, 0.0]], dtype=np.float64)
        asks = np.array([[50001.0, 0.0], [50002.0, 0.0]], dtype=np.float64)
        result = _fast_deep_bpg(bids, asks, 2, 0.85)
        assert result == 0.0


class TestDeepStrategyIntegration:
    """Tests de integración: deep_strategy (use_deep_signals=True)."""

    def test_deep_strategy_produces_signal(self, deep_strategy):
        """Con book balanceado de 10 niveles → HOLD."""
        ob = _make_ob_10(10.0, 10.0)
        signal, atr = deep_strategy.process_orderbook(ob)
        assert signal == Signal.HOLD

    def test_deep_strategy_buy_on_bid_imbalance(self, deep_strategy):
        """Con bids muy dominantes en todos los niveles → señal BUY."""
        neutral = _make_ob_10(10.0, 10.0)
        deep_strategy.process_orderbook(neutral)  # prime gradient

        # Primer nivel con volumen masivo, ask pequeño
        base = 50000.0
        spread = base * 0.0001
        bids = [[base - i * 0.01, 50.0] for i in range(10)]
        asks = [[base + spread + i * 0.01, 2.0] for i in range(10)]
        ob = {"bids": bids, "asks": asks}
        signal, atr = deep_strategy.process_orderbook(ob)
        assert signal == Signal.BUY

    def test_deep_strategy_status_has_deep_fields(self, deep_strategy):
        """get_status() expone campos de Mejora #6."""
        status = deep_strategy.get_status()
        assert "deep_bpg" in status
        assert "multi_obi_levels" in status
        assert "deep_bpg_levels" in status
        assert "use_deep_signals" in status
        assert status["use_deep_signals"] is True

    def test_deep_strategy_diagnostics(self, deep_strategy):
        """get_diagnostics() expone métricas completas."""
        ob = _make_ob_10()
        deep_strategy.process_orderbook(ob)
        diag = deep_strategy.get_diagnostics()
        assert "current_deep_bpg" in diag
        assert "multi_obi_levels" in diag
        assert "deep_bpg_decay" in diag
        assert diag["use_deep_signals"] is True
