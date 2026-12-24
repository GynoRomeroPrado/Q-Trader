"""Microstructure Strategy — Multi-Signal Composite Engine.

Signals:
    1. OBI  (Order Book Imbalance)        — bid/ask volume asymmetry (multi-level)
    2. BPG  (Book Pressure Gradient)      — deep BPG with exponential decay per level
    3. MP   (Micro-Price)                 — volume-weighted mid-price trend

Mejora #6 (Abril 2026): Multi-nivel OBI/BPG
    - OBI ahora usa los primeros N niveles (default 5) → más robusto frente a spoofing
    - BPG extendido con decay exponencial por nivel (default 0.85^i)
      Basado en: LOBFrame 2025 (Briola et al.) — los 10 primeros niveles contienen
      la mayor parte de la señal predictiva del order book.
    - Ambas funciones son @njit(cache=True) → sin impacto en latencia del hot-path

All numeric hot-paths are JIT-compiled via Numba when available.
Threshold adapts dynamically to market volatility (ATR proxy).
"""

from __future__ import annotations

import logging
import time
from collections import deque
from enum import Enum
from typing import Any, Dict, Tuple

import numpy as np

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────
# Numba JIT — optional, graceful fallback
# ──────────────────────────────────────────────────────────────

_NUMBA_AVAILABLE = False

try:
    from numba import njit

    @njit(cache=True)
    def _fast_obi(bid_vols: np.ndarray, ask_vols: np.ndarray) -> float:
        """Order Book Imbalance — top-of-book, compiled to machine code."""
        bid_sum = 0.0
        for i in range(bid_vols.shape[0]):
            bid_sum += bid_vols[i]
        ask_sum = 0.0
        for i in range(ask_vols.shape[0]):
            ask_sum += ask_vols[i]
        total = bid_sum + ask_sum
        if total == 0.0:
            return 0.0
        return (bid_sum - ask_sum) / total

    @njit(cache=True)
    def _fast_multi_level_obi(bids: np.ndarray, asks: np.ndarray,
                               levels: int = 5) -> float:
        """OBI multi-nivel: promedio ponderado de los primeros N niveles.

        Más robusto que OBI top-of-book frente a spoofing.
        Mejora #6 — LOBFrame 2025 (Briola et al.)

        Args:
            bids: array (n, 2) — [[price, qty], ...]
            asks: array (n, 2) — [[price, qty], ...]
            levels: número de niveles a usar

        Returns:
            OBI ∈ [-1, 1]
        """
        total_bid = 0.0
        total_ask = 0.0
        n = min(levels, bids.shape[0], asks.shape[0])
        for i in range(n):
            total_bid += bids[i, 1]
            total_ask += asks[i, 1]
        total = total_bid + total_ask
        if total < 1e-9:
            return 0.0
        return (total_bid - total_ask) / total

    @njit(cache=True)
    def _fast_deep_bpg(bids: np.ndarray, asks: np.ndarray,
                        n_levels: int = 10, decay: float = 0.85) -> float:
        """BPG extendido con decay exponencial por nivel.

        Cada nivel i tiene peso decay^i — los niveles más profundos pesan menos.
        Mejora #6 — LOBFrame 2025 (Briola et al.)

        Args:
            bids: array (n, 2) — [[price, qty], ...]
            asks: array (n, 2) — [[price, qty], ...]
            n_levels: niveles a considerar
            decay: factor de decaimiento por nivel (0.85 = 15% menos por nivel)

        Returns:
            Gradiente normalizado ∈ [-1, 1]
        """
        bid_pressure = 0.0
        ask_pressure = 0.0
        weight = 1.0
        total_weight = 0.0
        n = min(n_levels, bids.shape[0], asks.shape[0])

        for i in range(n):
            bid_pressure += bids[i, 1] * weight
            ask_pressure += asks[i, 1] * weight
            total_weight += weight
            weight *= decay

        total = bid_pressure + ask_pressure
        if total < 1e-9:
            return 0.0
        return (bid_pressure - ask_pressure) / total

    @njit(cache=True)
    def _fast_micro_price(
        best_bid: float, best_ask: float,
        bid_vol_top: float, ask_vol_top: float,
    ) -> float:
        """Volume-weighted mid-price (micro-price)."""
        total = bid_vol_top + ask_vol_top
        if total == 0.0:
            return (best_bid + best_ask) / 2.0
        return (best_bid * ask_vol_top + best_ask * bid_vol_top) / total

    @njit(cache=True)
    def _fast_atr_proxy(best_bid: float, best_ask: float) -> float:
        """Spread as ATR proxy."""
        if best_bid == 0.0:
            return 0.0
        return (best_ask - best_bid) / best_bid

    # Warm up the JIT (first call triggers compilation)
    _dummy_arr  = np.array([1.0, 2.0], dtype=np.float64)
    _dummy_mat  = np.array([[100.0, 1.0], [99.9, 2.0]], dtype=np.float64)
    _fast_obi(_dummy_arr, _dummy_arr)
    _fast_multi_level_obi(_dummy_mat, _dummy_mat, 2)
    _fast_deep_bpg(_dummy_mat, _dummy_mat, 2, 0.85)
    _fast_micro_price(100.0, 101.0, 1.0, 1.0)
    _fast_atr_proxy(100.0, 101.0)

    _NUMBA_AVAILABLE = True
    logger.info("⚡ Numba JIT compiled — OBI/BPG multi-nivel running at native speed")

except Exception as e:
    logger.warning(f"⚠️  Numba not available ({e}), using pure-Python fallback")

    def _fast_obi(bid_vols, ask_vols) -> float:  # type: ignore[misc]
        bid_sum = float(np.sum(bid_vols))
        ask_sum = float(np.sum(ask_vols))
        total = bid_sum + ask_sum
        if total == 0.0:
            return 0.0
        return (bid_sum - ask_sum) / total

    def _fast_multi_level_obi(bids, asks, levels=5) -> float:  # type: ignore[misc]
        n = min(levels, bids.shape[0], asks.shape[0])
        total_bid = float(np.sum(bids[:n, 1]))
        total_ask = float(np.sum(asks[:n, 1]))
        total = total_bid + total_ask
        if total < 1e-9:
            return 0.0
        return (total_bid - total_ask) / total

    def _fast_deep_bpg(bids, asks, n_levels=10, decay=0.85) -> float:  # type: ignore[misc]
        n = min(n_levels, bids.shape[0], asks.shape[0])
        bid_p, ask_p, w, tw = 0.0, 0.0, 1.0, 0.0
        for i in range(n):
            bid_p += bids[i, 1] * w
            ask_p += asks[i, 1] * w
            tw += w
            w *= decay
        total = bid_p + ask_p
        if total < 1e-9:
            return 0.0
        return (bid_p - ask_p) / total

    def _fast_micro_price(best_bid, best_ask, bid_vol_top, ask_vol_top) -> float:  # type: ignore[misc]
        total = bid_vol_top + ask_vol_top
        if total == 0.0:
            return (best_bid + best_ask) / 2.0
        return (best_bid * ask_vol_top + best_ask * bid_vol_top) / total

    def _fast_atr_proxy(best_bid, best_ask) -> float:  # type: ignore[misc]
        if best_bid == 0.0:
            return 0.0
        return (best_ask - best_bid) / best_bid


# ──────────────────────────────────────────────────────────────
# Signal Enum
# ──────────────────────────────────────────────────────────────

class Signal(Enum):
    BUY  = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


# ──────────────────────────────────────────────────────────────
# Composite Strategy
# ──────────────────────────────────────────────────────────────

class OrderBookStrategy:
    """Multi-signal microstructure strategy with adaptive threshold.

    Computes a composite score from:
        - OBI  (Order Book Imbalance, multi-nivel)  weight: w_obi
        - BPG  (Book Pressure Gradient, deep)       weight: w_bpg
        - MP   (Micro-Price trend)                  weight: w_mp

    Mejora #6 (Abril 2026):
        - use_deep_signals=True activa multi-nivel OBI y deep BPG
        - multi_obi_levels controla cuántos niveles del book se usan para OBI
        - deep_bpg_levels y deep_bpg_decay controlan el BPG extendido
        - Compatible con el hot-path existente — O(depth) sin cambio de latencia

    Threshold adapts inversely to volatility:
        high vol → higher threshold → fewer trades (safety)
        low  vol → lower threshold  → more opportunities
    """

    def __init__(
        self,
        depth: int = 10,
        imbalance_threshold: float = 0.65,
        history_size: int = 20,
        # Signal weights
        w_obi: float = 0.50,
        w_bpg: float = 0.25,
        w_mp:  float = 0.25,
        # Adaptive threshold params
        adaptive_threshold: bool = True,
        vol_baseline_bps: float = 10.0,
        min_threshold: float = 0.40,
        max_threshold: float = 0.85,
        # ── MEJORA #6: Deep multi-nivel signals ──
        use_deep_signals: bool = True,
        multi_obi_levels: int = 5,
        deep_bpg_levels: int = 10,
        deep_bpg_decay: float = 0.85,
    ) -> None:
        self.depth = depth
        self.thresh = imbalance_threshold
        self.history_size = history_size

        # Weights (must sum to 1.0)
        self.w_obi = w_obi
        self.w_bpg = w_bpg
        self.w_mp  = w_mp

        # Adaptive threshold
        self.adaptive     = adaptive_threshold
        self.vol_baseline = vol_baseline_bps / 10000.0
        self.min_thresh   = min_threshold
        self.max_thresh   = max_threshold

        # ── Mejora #6: deep signals ──
        self.use_deep_signals  = use_deep_signals
        self.multi_obi_levels  = multi_obi_levels
        self.deep_bpg_levels   = deep_bpg_levels
        self.deep_bpg_decay    = deep_bpg_decay

        # Rolling history for gradient / trend signals
        self._obi_history: deque[float] = deque(maxlen=history_size)
        self._mp_history:  deque[float] = deque(maxlen=history_size)
        self._atr_history: deque[float] = deque(maxlen=history_size)

        # Pre-allocated numpy arrays — avoid per-tick allocation
        self._bid_vols = np.zeros(depth, dtype=np.float64)
        self._ask_vols = np.zeros(depth, dtype=np.float64)
        # 2D matrices for deep signals: (depth, 2) → [[price, qty], ...]
        self._bids_matrix = np.zeros((depth, 2), dtype=np.float64)
        self._asks_matrix = np.zeros((depth, 2), dtype=np.float64)

        # Internal state for get_status()
        self._last_obi: float = 0.0
        self._last_deep_bpg: float = 0.0
        self._last_mp: float = 0.0

        # Stats
        self.ticks_processed: int   = 0
        self._last_signal_time: float = 0.0

    @property
    def name(self) -> str:
        mode  = "Numba" if _NUMBA_AVAILABLE else "Python"
        depth_mode = f"D={self.depth}(OBI-{self.multi_obi_levels}L/BPG-{self.deep_bpg_levels}L)" \
                     if self.use_deep_signals else f"D={self.depth}"
        return (
            f"OBI-MultiSignal({depth_mode}, T={self.thresh:.2f}, "
            f"W=[{self.w_obi}/{self.w_bpg}/{self.w_mp}], {mode})"
        )

    def _compute_adaptive_threshold(self) -> float:
        """Scale threshold inversely to volatility."""
        if not self.adaptive or len(self._atr_history) < 3:
            return self.thresh
        avg_atr  = sum(self._atr_history) / len(self._atr_history)
        safe_atr = max(avg_atr, 0.000001)
        vol_scaler = self.vol_baseline / safe_atr
        adapted = self.thresh * (1.0 / max(vol_scaler, 0.3))
        return max(self.min_thresh, min(adapted, self.max_thresh))

    def _compute_bpg(self) -> float:
        """Book Pressure Gradient — rate of change of OBI over last N ticks."""
        if len(self._obi_history) < 3:
            return 0.0
        recent = list(self._obi_history)
        n = min(5, len(recent))
        tail = recent[-n:]
        if n < 2:
            return 0.0
        gradient = tail[-1] - tail[0]
        return max(-1.0, min(1.0, gradient * 2.0))

    def _compute_mp_trend(self) -> float:
        """Micro-Price trend — direction of fair price movement."""
        if len(self._mp_history) < 3:
            return 0.0
        recent = list(self._mp_history)
        n = min(5, len(recent))
        tail = recent[-n:]
        if tail[0] == 0.0:
            return 0.0
        pct_change = (tail[-1] - tail[0]) / tail[0]
        return max(-1.0, min(1.0, pct_change * 5000.0))

    def process_orderbook(self, ob: Dict[str, Any]) -> Tuple[Signal, float]:
        """Full multi-signal analysis — O(depth) per tick.

        Returns:
            (Signal, atr_proxy)
        """
        bids = ob.get("bids", [])
        asks = ob.get("asks", [])

        if len(bids) < self.depth or len(asks) < self.depth:
            return Signal.HOLD, 0.0

        self.ticks_processed += 1

        # ── Extract data into pre-allocated arrays ──
        actual_depth = min(self.depth, len(bids), len(asks))
        for i in range(actual_depth):
            self._bid_vols[i]       = float(bids[i][1])
            self._ask_vols[i]       = float(asks[i][1])
            self._bids_matrix[i, 0] = float(bids[i][0])  # price
            self._bids_matrix[i, 1] = float(bids[i][1])  # qty
            self._asks_matrix[i, 0] = float(asks[i][0])
            self._asks_matrix[i, 1] = float(asks[i][1])

        bid_slice = self._bid_vols[:actual_depth]
        ask_slice = self._ask_vols[:actual_depth]
        bids_mat  = self._bids_matrix[:actual_depth]
        asks_mat  = self._asks_matrix[:actual_depth]

        best_bid    = float(bids[0][0])
        best_ask    = float(asks[0][0])
        bid_vol_top = float(bids[0][1])
        ask_vol_top = float(asks[0][1])

        # ── Signal 1: OBI ──
        if self.use_deep_signals and actual_depth >= self.multi_obi_levels:
            # Multi-nivel OBI (Mejora #6)
            obi = _fast_multi_level_obi(bids_mat, asks_mat, self.multi_obi_levels)
        else:
            obi = _fast_obi(bid_slice, ask_slice)
        self._last_obi = obi

        # ── Signal 2: ATR Proxy ──
        atr_proxy = _fast_atr_proxy(best_bid, best_ask)

        # ── Signal 3: Micro-Price ──
        micro_price  = _fast_micro_price(best_bid, best_ask, bid_vol_top, ask_vol_top)
        self._last_mp = micro_price

        # ── Update rolling history ──
        self._obi_history.append(obi)
        self._mp_history.append(micro_price)
        self._atr_history.append(atr_proxy)

        # ── Signal 2b: Book Pressure Gradient ──
        if self.use_deep_signals and actual_depth >= 2:
            # Deep BPG con decay exponencial (Mejora #6)
            bpg = _fast_deep_bpg(bids_mat, asks_mat,
                                   self.deep_bpg_levels, self.deep_bpg_decay)
            self._last_deep_bpg = bpg
        else:
            bpg = self._compute_bpg()

        # ── Signal 3b: Micro-Price trend ──
        mp_trend = self._compute_mp_trend()

        # ── Composite Score [-1.0, +1.0] ──
        composite = (
            self.w_obi * obi
            + self.w_bpg * bpg
            + self.w_mp  * mp_trend
        )

        # ── Adaptive threshold ──
        threshold = self._compute_adaptive_threshold()

        # ── Signal generation ──
        if composite > threshold:
            return Signal.BUY, atr_proxy
        elif composite < -threshold:
            return Signal.SELL, atr_proxy

        return Signal.HOLD, atr_proxy

    def get_status(self) -> Dict[str, Any]:
        """Return internal state for get_status() compatibility (tests)."""
        return {
            "prev_obi":         self._obi_history[-1] if self._obi_history else 0.0,
            "prev_micro_price": self._mp_history[-1]  if self._mp_history  else 0.0,
            "base_threshold":   self.thresh,
            "adaptive_threshold": self._compute_adaptive_threshold(),
            "deep_bpg":         self._last_deep_bpg,
            "multi_obi_levels": self.multi_obi_levels,
            "deep_bpg_levels":  self.deep_bpg_levels,
            "use_deep_signals": self.use_deep_signals,
            "numba_active":     _NUMBA_AVAILABLE,
        }

    def get_diagnostics(self) -> Dict[str, Any]:
        """Return extended diagnostics for dashboard / debugging."""
        return {
            "ticks_processed":    self.ticks_processed,
            "numba_active":       _NUMBA_AVAILABLE,
            "current_obi":        self._last_obi,
            "current_deep_bpg":   self._last_deep_bpg,
            "current_mp_trend":   self._compute_mp_trend(),
            "avg_atr_proxy": (
                sum(self._atr_history) / len(self._atr_history)
                if self._atr_history else 0.0
            ),
            "adaptive_threshold": self._compute_adaptive_threshold(),
            "history_depth":      len(self._obi_history),
            "use_deep_signals":   self.use_deep_signals,
            "multi_obi_levels":   self.multi_obi_levels,
            "deep_bpg_levels":    self.deep_bpg_levels,
            "deep_bpg_decay":     self.deep_bpg_decay,
        }
