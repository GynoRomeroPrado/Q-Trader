"""VPIN — Volume-Synchronized Probability of Informed Trading.

Detector de toxicidad de flujo de órdenes. Mejora #1.

Base científica:
    Easley et al. (2025, Cornell/SEC): "VPIN y Roll measure tienen AUC > 0.55
    para predecir cambios de volatilidad en crypto, muy por encima del azar"
    VisualHFT (2026) — implementación de referencia open-source

Arquitectura (compatible con hot-path O(1)):
    - on_trade()        → llamar por cada trade en background task
    - is_flow_toxic()   → lectura O(1) de bool en hot-path
    - get_status()      → dict para dashboard / /api/microstructure

El cálculo usa Bulk Volume Classification (BVC): si price >= mid_price,
el trade se clasifica como buy; si price < mid_price, como sell.
"""

from __future__ import annotations

from collections import deque
from typing import Any

import numpy as np


class VPINCalculator:
    """Volume-Synchronized Probability of Informed Trading.

    Implementa el algoritmo de Easley et al. adaptado para crypto:
        1. Acumula trades en buckets de volumen fijo (bucket_size)
        2. Por cada bucket lleno: computa |buy_vol - sell_vol| / total_vol
        3. VPIN = media del desequilibrio absoluto sobre la ventana de n_buckets
        4. is_flow_toxic = VPIN >= toxicity_threshold

    Ejemplo de uso:
        vpin = VPINCalculator(bucket_size=50.0, n_buckets=50)
        vpin.on_trade(price=43800.0, qty=0.5, prev_price=43795.0, mid_price=43799.0)
        if vpin.is_flow_toxic():
            logger.warning("VPIN tóxico — skipping trade")
    """

    def __init__(
        self,
        bucket_size: float = 50.0,
        n_buckets: int = 50,
        toxicity_threshold: float = 0.70,
    ) -> None:
        """
        Args:
            bucket_size:          Volumen por bucket (en unidades base, ej. BTC).
            n_buckets:            Ventana de buckets para calcular VPIN.
            toxicity_threshold:   Umbral de VPIN para declarar flujo tóxico [0, 1].
        """
        if bucket_size <= 0:
            raise ValueError("bucket_size must be > 0")
        if n_buckets < 2:
            raise ValueError("n_buckets must be >= 2")
        if not 0.0 < toxicity_threshold <= 1.0:
            raise ValueError("toxicity_threshold must be in (0, 1]")

        self.bucket_size          = bucket_size
        self.n_buckets            = n_buckets
        self.toxicity_threshold   = toxicity_threshold

        # Circular buffers for completed buckets
        self._buy_vols:  deque[float] = deque(maxlen=n_buckets)
        self._sell_vols: deque[float] = deque(maxlen=n_buckets)

        # Accumulator for the current in-progress bucket
        self._current_buy:  float = 0.0
        self._current_sell: float = 0.0
        self._current_vol:  float = 0.0

        # O(1) readable state for hot-path
        self._vpin:      float = 0.0
        self._is_toxic:  bool  = False

        # Stats
        self._total_trades:   int = 0
        self._total_buckets:  int = 0

    # ──────────────────────────────────────────────────────────────
    # Public API — call from background task
    # ──────────────────────────────────────────────────────────────

    def on_trade(
        self,
        price:      float,
        qty:        float,
        prev_price: float,
        mid_price:  float,
    ) -> None:
        """Registrar un trade ejecutado.

        Llamar desde un background task (NO desde el hot-path).
        Clasificación de lado: Bulk Volume Classification (BVC).
            price >= mid_price → buy
            price <  mid_price → sell

        Args:
            price:      Precio de ejecución del trade.
            qty:        Cantidad ejecutada (en unidades base).
            prev_price: Precio del trade anterior (no usado en BVC pero disponible).
            mid_price:  Mid-price del order book en el momento del trade.
        """
        if qty <= 0:
            return

        self._total_trades += 1

        # BVC classification
        if price >= mid_price:
            self._current_buy  += qty
        else:
            self._current_sell += qty
        self._current_vol += qty

        # Fill as many complete buckets as possible
        while self._current_vol >= self.bucket_size:
            self._flush_bucket()

    def reset(self) -> None:
        """Reset all state. Útil en tests."""
        self._buy_vols.clear()
        self._sell_vols.clear()
        self._current_buy  = 0.0
        self._current_sell = 0.0
        self._current_vol  = 0.0
        self._vpin         = 0.0
        self._is_toxic     = False
        self._total_trades  = 0
        self._total_buckets = 0

    # ──────────────────────────────────────────────────────────────
    # O(1) hot-path readable properties
    # ──────────────────────────────────────────────────────────────

    def is_flow_toxic(self) -> bool:
        """O(1) — integrar en RISK_VALIDATION igual que is_market_safe().

        Returns True si VPIN >= toxicity_threshold, indicando que el flujo
        actual es probablemente informado (HFT, insider) y el spread está
        a punto de ensancharse adversamente.
        """
        return self._is_toxic

    @property
    def vpin(self) -> float:
        """VPIN actual ∈ [0, 1]. Actualizado por on_trade()."""
        return self._vpin

    @property
    def buckets_filled(self) -> int:
        """Número de buckets completados en la ventana actual."""
        return len(self._buy_vols)

    def get_status(self) -> dict[str, Any]:
        """Dict para el endpoint /api/microstructure."""
        return {
            "vpin":             round(self._vpin, 4),
            "is_toxic":         self._is_toxic,
            "threshold":        self.toxicity_threshold,
            "buckets_filled":   len(self._buy_vols),
            "buckets_needed":   self.n_buckets,
            "bucket_size":      self.bucket_size,
            "current_vol_pct":  round(
                self._current_vol / self.bucket_size * 100, 1
            ) if self.bucket_size > 0 else 0.0,
            "total_trades":     self._total_trades,
            "total_buckets":    self._total_buckets,
        }

    # ──────────────────────────────────────────────────────────────
    # Private helpers
    # ──────────────────────────────────────────────────────────────

    def _flush_bucket(self) -> None:
        """Consume un bucket completo y recomputa VPIN."""
        # Fracción a asignar a este bucket
        frac = self.bucket_size / max(self._current_vol, 1e-12)

        buy_bucket  = self._current_buy  * frac
        sell_bucket = self._current_sell * frac

        self._buy_vols.append(buy_bucket)
        self._sell_vols.append(sell_bucket)

        # Restar lo consumido
        self._current_buy  *= (1.0 - frac)
        self._current_sell *= (1.0 - frac)
        self._current_vol  -= self.bucket_size
        self._total_buckets += 1

        self._recompute_vpin()

    def _recompute_vpin(self) -> None:
        """Recalcular VPIN sobre la ventana actual de buckets."""
        if len(self._buy_vols) < 2:
            return

        buys  = np.array(self._buy_vols,  dtype=np.float64)
        sells = np.array(self._sell_vols, dtype=np.float64)
        total = buys + sells

        with np.errstate(divide="ignore", invalid="ignore"):
            imbalance = np.where(
                total > 1e-12,
                np.abs(buys - sells) / total,
                0.0,
            )

        self._vpin     = float(np.mean(imbalance))
        self._is_toxic = self._vpin >= self.toxicity_threshold
