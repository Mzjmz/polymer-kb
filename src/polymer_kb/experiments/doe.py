"""Deterministic statistical DoE engine (Wave 6D Track 1).

Uses Python stdlib + numpy only: zero LLM calls, zero DB/network IO, zero IO at import time.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from polymer_kb.domain.properties import PROPERTY_VOCABULARY, canonicalize_ul94_rating
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.experiments.analytics import (
    _UL94_RANK,
    _evaluate_target_gap,
    _prop_enum_value,
    _prop_numeric_value,
    _target_si_value,
)
from polymer_kb.experiments.models import (
    DoeCandidateRun,
    DoeFactorSummary,
    DoeRecommendation,
    ProjectAnalysisSnapshot,
    RunSummary,
    TargetSpecItem,
)

DoeMethod = Literal[
    "orthogonal_l4",
    "orthogonal_l8",
    "orthogonal_l9",
    "rsm_ccd",
    "steepest_ascent",
    "insufficient_data",
]

_VALID_METHODS: frozenset[str] = frozenset(
    {
        "orthogonal_l4",
        "orthogonal_l8",
        "orthogonal_l9",
        "rsm_ccd",
        "steepest_ascent",
    }
)

_TEMP_CONSTRAINT_KEYS: tuple[str, ...] = (
    "max_melt_temp_c",
    "max_temp_c",
    "max_barrel_temp_c",
    "max_cure_temp_c",
)

_PRIORITY_WEIGHT: dict[str, float] = {
    "must": 2.0,
    "should": 1.0,
    "nice": 0.5,
}

# Classic Taguchi orthogonal arrays (0-indexed levels).
_ORTHOGONAL_L4: tuple[tuple[int, ...], ...] = (
    (0, 0, 0),
    (0, 1, 1),
    (1, 0, 1),
    (1, 1, 0),
)

_ORTHOGONAL_L8: tuple[tuple[int, ...], ...] = (
    (0, 0, 0, 0, 0, 0, 0),
    (0, 0, 0, 1, 1, 1, 1),
    (0, 1, 1, 0, 0, 1, 1),
    (0, 1, 1, 1, 1, 0, 0),
    (1, 0, 1, 0, 1, 0, 1),
    (1, 0, 1, 1, 0, 1, 0),
    (1, 1, 0, 0, 1, 1, 0),
    (1, 1, 0, 1, 0, 0, 1),
)

_ORTHOGONAL_L9: tuple[tuple[int, ...], ...] = (
    (0, 0, 0, 0),
    (0, 1, 1, 2),
    (0, 2, 2, 1),
    (1, 0, 1, 1),
    (1, 1, 2, 0),
    (1, 2, 0, 2),
    (2, 0, 2, 2),
    (2, 1, 0, 1),
    (2, 2, 1, 0),
)

_NUM_PARSE_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)")
_TEMP_RAW_UNIT_RE = re.compile(
    r"^\s*[-+]?\d+(?:\.\d+)?\s*(°[cfCF]|℃|℉|deg\s*[cfCF]|kelvin|[cfkCFK])\s*$",
    re.IGNORECASE,
)
_TEMP_C_UNITS: frozenset[str] = frozenset({"°c", "℃", "c", "degc", "deg c", "celsius"})
_TEMP_K_UNITS: frozenset[str] = frozenset({"k", "kelvin"})
_TEMP_F_UNITS: frozenset[str] = frozenset({"°f", "℉", "f", "degf", "deg f", "fahrenheit"})
_TEMP_ALL_UNITS: frozenset[str] = _TEMP_C_UNITS | _TEMP_K_UNITS | _TEMP_F_UNITS
_RIDGE_LINEAR_ALPHA = 0.1
_RIDGE_QUAD_ALPHA = 0.15
_MIN_MATRIX_WT_PCT = 5.0
_WT_SUM_TOL = 0.1
_BLOCKER_TOL_FRAC = 0.05
_REDLINE_ADDITIVE_MARGIN = 0.5
_EPS = 1e-8
_SQRT5 = math.sqrt(5.0)
_INV_SQRT2 = 1.0 / math.sqrt(2.0)
_INV_SQRT2PI = 1.0 / math.sqrt(2.0 * math.pi)
_GP_LENGTH_SCALES: tuple[float, ...] = (0.5, 1.0, 2.0)
_GP_NOISE_LEVELS: tuple[float, ...] = (1e-3, 5e-2, 0.15, 0.30)
_GP_ARD_BOUNDS: tuple[float, float] = (0.2, 5.0)
_GP_ARD_MAX_EVALS = 40
_GP_ARD_SWEEPS = 2
_GP_JITTERS: tuple[float, ...] = (0.0, 1e-8, 1e-6, 1e-4, 1e-2, 1e-1)
_GP_EXPLORATION_BETA = 0.10
_UL94_ORDINAL_ORDER: tuple[str, ...] = ("HB", "V-2", "V-1", "V-0", "5VB", "5VA")
_HALTON_PRIMES: tuple[int, ...] = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)
_MIN_SURROGATE_SAMPLES = 6
_HIGH_CONF_LOOCV_R2 = 0.65
_MED_CONF_LOOCV_R2 = 0.30


def _std_norm_pdf(z: float) -> float:
    if not math.isfinite(z):
        return 0.0
    if abs(z) > 38.0:
        return 0.0
    return _INV_SQRT2PI * math.exp(-0.5 * z * z)


def _std_norm_cdf(z: float) -> float:
    if not math.isfinite(z):
        return 0.0 if z < 0.0 else 1.0
    return 0.5 * (1.0 + math.erf(z * _INV_SQRT2))


def _sigmoid(x: np.ndarray | float) -> np.ndarray | float:
    arr = np.clip(x, -40.0, 40.0)
    return 1.0 / (1.0 + np.exp(-arr))


def _halton_value(index: int, base: int) -> float:
    result = 0.0
    f = 1.0 / float(base)
    i = index
    while i > 0:
        result += f * float(i % base)
        i //= base
        f /= float(base)
    return result


def _matern52_kernel(
    x1: np.ndarray,
    x2: np.ndarray,
    length_scale: float | np.ndarray,
    signal_var: float = 1.0,
) -> np.ndarray:
    diff = x1[:, None, :] - x2[None, :, :]
    ls_arr = np.asarray(length_scale, dtype=float)
    if ls_arr.ndim == 0:
        ell = max(float(ls_arr), 1e-6)
        scaled_diff = diff / ell
    else:
        ell_vec = np.maximum(ls_arr.reshape(1, 1, -1), 1e-6)
        if ell_vec.shape[2] != diff.shape[2]:
            raise ValueError(
                f"ARD length_scale dimension {ell_vec.shape[2]} does not match feature dimension {diff.shape[2]}."
            )
        scaled_diff = diff / ell_vec
    dist = np.sqrt(np.maximum(np.sum(scaled_diff * scaled_diff, axis=2), 0.0))
    scaled = _SQRT5 * dist
    return signal_var * (1.0 + scaled + (scaled * scaled) / 3.0) * np.exp(-scaled)


def _augment_interaction_features(
    z_base: np.ndarray,
    active_col_map: dict[int, int],
    interaction_pairs: Sequence[tuple[int, int]],
) -> np.ndarray:
    if not interaction_pairs:
        return z_base
    extra_cols: list[np.ndarray] = []
    for i_idx, j_idx in interaction_pairs:
        zi = active_col_map.get(i_idx)
        zj = active_col_map.get(j_idx)
        if zi is None or zj is None:
            continue
        # Centered bilinear cross term mapped onto [0, 1] to match unit-hypercube base coordinates.
        cross = 0.5 + 2.0 * (z_base[:, zi] - 0.5) * (z_base[:, zj] - 0.5)
        extra_cols.append(cross.reshape(-1, 1))
    if not extra_cols:
        return z_base
    return np.hstack([z_base, *extra_cols])


def _gp_lml_eval(
    x_z: np.ndarray,
    y_z: np.ndarray,
    ls_vec: np.ndarray,
    nl: float,
    eye: np.ndarray,
) -> tuple[float, float, float, np.ndarray, np.ndarray]:
    n = x_z.shape[0]
    k_mat = _matern52_kernel(x_z, x_z, ls_vec, signal_var=1.0) + (nl * nl) * eye
    chol, jitter = _cholesky_with_jitter(k_mat)
    v = np.linalg.solve(chol, y_z)
    alpha = np.linalg.solve(chol.T, v)
    sigma2_hat = max(float(np.dot(y_z, alpha)) / float(n), 1e-6)
    log_det = 2.0 * float(np.sum(np.log(np.maximum(np.diag(chol), 1e-12))))
    lml = -0.5 * float(n) * (math.log(2.0 * math.pi * sigma2_hat) + 1.0) - 0.5 * log_det
    return lml, sigma2_hat, jitter, chol, alpha


def _fit_gp_hyperparams(
    x_z: np.ndarray,
    y_z: np.ndarray,
    length_scales: Sequence[float],
    noise_levels: Sequence[float],
    *,
    enable_ard: bool = True,
) -> tuple[np.ndarray, float, float, float, np.ndarray, np.ndarray, float]:
    n, d = x_z.shape
    eye = np.eye(n, dtype=float)
    best_lml = float("-inf")
    best_ls = 1.0
    best_nl = 1e-1
    best_sigma2 = 1.0
    best_jitter = 0.0
    best_chol: np.ndarray | None = None
    best_alpha: np.ndarray | None = None

    for ls in length_scales:
        k_base = _matern52_kernel(x_z, x_z, ls, signal_var=1.0)
        for nl in noise_levels:
            k_mat = k_base + (nl * nl) * eye
            chol, jitter = _cholesky_with_jitter(k_mat)
            v = np.linalg.solve(chol, y_z)
            alpha = np.linalg.solve(chol.T, v)
            sigma2_hat = max(float(np.dot(y_z, alpha)) / float(n), 1e-6)
            log_det = 2.0 * float(np.sum(np.log(np.maximum(np.diag(chol), 1e-12))))
            lml = -0.5 * float(n) * (math.log(2.0 * math.pi * sigma2_hat) + 1.0) - 0.5 * log_det
            if math.isfinite(lml) and lml > best_lml:
                best_lml = lml
                best_ls = float(ls)
                best_nl = float(nl)
                best_sigma2 = sigma2_hat
                best_jitter = jitter
                best_chol = chol
                best_alpha = alpha

    if best_chol is None or best_alpha is None:
        best_lml, best_sigma2, best_jitter, best_chol, best_alpha = _gp_lml_eval(
            x_z, y_z, np.full(d, 1.0, dtype=float), 1e-1, eye
        )
        best_ls = 1.0
        best_nl = 1e-1

    ard_lo, ard_hi = _GP_ARD_BOUNDS
    ard_ls = np.full(d, float(np.clip(best_ls, ard_lo, ard_hi)), dtype=float)
    can_tune_ard = (
        enable_ard
        and d >= 2
        and n >= max(2 * d + 3, 7)
        and (len(length_scales) > 1 or len(noise_levels) > 1)
    )
    if can_tune_ard:
        # Use a standard LogNormal(0, 1) MAP prior on log length-scales during ARD tuning
        # so small-sample Type-II MLE cannot collapse onto degenerate boundary spikes (e.g. [5.0, 0.2])
        # on smooth isotropic responses, while genuine anisotropy easily dominates the prior.
        def _ard_map_score(lml_val: float, ls_vec: np.ndarray) -> float:
            log_ls = np.log(np.maximum(ls_vec, 1e-6))
            return lml_val - 0.5 * float(np.sum(log_ls * log_ls))

        ard_ls = np.full(d, float(np.clip(best_ls, ard_lo, ard_hi)), dtype=float)
        evals = 0
        cur_lml, cur_s2, cur_j, cur_chol, cur_alpha = _gp_lml_eval(
            x_z, y_z, ard_ls, best_nl, eye
        )
        best_map = _ard_map_score(cur_lml, ard_ls) if math.isfinite(cur_lml) else float("-inf")
        if math.isfinite(cur_lml):
            best_lml = cur_lml
            best_sigma2 = cur_s2
            best_jitter = cur_j
            best_chol = cur_chol
            best_alpha = cur_alpha

        for _sweep in range(_GP_ARD_SWEEPS):
            improved_any = False
            for dim in range(d):
                if evals >= _GP_ARD_MAX_EVALS:
                    break
                base_val = float(ard_ls[dim])
                candidates: list[float] = []
                for mult in (0.4, 0.7, 1.5, 2.5, 4.0):
                    c = round(float(np.clip(base_val * mult, ard_lo, ard_hi)), 6)
                    if abs(c - base_val) > 1e-4 and c not in candidates:
                        candidates.append(c)
                for anchor in (ard_lo, ard_hi):
                    if abs(anchor - base_val) > 1e-4 and anchor not in candidates:
                        candidates.append(anchor)
                for cand_val in candidates:
                    if evals >= _GP_ARD_MAX_EVALS:
                        break
                    trial = ard_ls.copy()
                    trial[dim] = cand_val
                    evals += 1
                    lml, s2, j, chol, alpha = _gp_lml_eval(x_z, y_z, trial, best_nl, eye)
                    if not math.isfinite(lml):
                        continue
                    cand_map = _ard_map_score(lml, trial)
                    if cand_map > best_map + 1e-6:
                        ard_ls = trial
                        best_map = cand_map
                        best_lml = lml
                        best_sigma2 = s2
                        best_jitter = j
                        best_chol = chol
                        best_alpha = alpha
                        improved_any = True
            if not improved_any or evals >= _GP_ARD_MAX_EVALS:
                break
        # Refresh noise level conditioned on the learned anisotropic length-scales.
        for cand_nl in noise_levels:
            if abs(float(cand_nl) - best_nl) <= 1e-12:
                continue
            lml, s2, j, chol, alpha = _gp_lml_eval(x_z, y_z, ard_ls, float(cand_nl), eye)
            if not math.isfinite(lml):
                continue
            cand_map = _ard_map_score(lml, ard_ls)
            if cand_map > best_map + 1e-6:
                best_nl = float(cand_nl)
                best_map = cand_map
                best_lml = lml
                best_sigma2 = s2
                best_jitter = j
                best_chol = chol
                best_alpha = alpha
    else:
        ard_ls = np.full(d, best_ls, dtype=float)

    return ard_ls, best_nl, best_sigma2, best_jitter, best_chol, best_alpha, best_lml


def _cholesky_with_jitter(k_mat: np.ndarray) -> tuple[np.ndarray, float]:
    n = k_mat.shape[0]
    eye = np.eye(n, dtype=float)
    sym = 0.5 * (k_mat + k_mat.T)
    for jitter in _GP_JITTERS:
        try:
            chol = np.linalg.cholesky(sym + jitter * eye)
            return chol, jitter
        except np.linalg.LinAlgError:
            continue
    # Last-resort eigenvalue floor so Cholesky never crashes.
    eigvals, _eigvecs = np.linalg.eigh(sym)
    min_eig = float(np.min(eigvals))
    extra = max(1e-2, -min_eig + 1e-2)
    chol = np.linalg.cholesky(sym + extra * eye)
    return chol, extra


class Matern52GaussianProcess:
    """Pure-NumPy Matérn 5/2 Gaussian Process surrogate with ARD length-scales and leak-free CV."""

    def __init__(
        self,
        *,
        length_scales: Sequence[float] = _GP_LENGTH_SCALES,
        noise_levels: Sequence[float] = _GP_NOISE_LEVELS,
        signal_var: float = 1.0,
        enable_ard: bool = True,
        interaction_pairs: Sequence[tuple[int, int]] = (),
    ) -> None:
        self.length_scales = tuple(float(ls) for ls in length_scales) or _GP_LENGTH_SCALES
        self.noise_levels = tuple(float(nl) for nl in noise_levels) or _GP_NOISE_LEVELS
        self.signal_var = max(float(signal_var), 1e-6)
        self.enable_ard = bool(enable_ard)
        self.interaction_pairs = tuple((int(a), int(b)) for a, b in interaction_pairs)

        self.x_min_: np.ndarray | None = None
        self.x_span_: np.ndarray | None = None
        self.active_mask_: np.ndarray | None = None
        self.active_col_map_: dict[int, int] = {}
        self.x_train_z_: np.ndarray | None = None
        self.y_train_: np.ndarray | None = None
        self.y_mean_: float = 0.0
        self.y_std_: float = 1.0
        self.length_scale_: float = 1.0
        self.length_scales_ard_: np.ndarray | None = None
        self.noise_level_: float = 1e-3
        self.signal_var_: float = 1.0
        self.jitter_: float = 0.0
        self.log_marginal_likelihood_: float = float("-inf")
        self.chol_: np.ndarray | None = None
        self.alpha_: np.ndarray | None = None
        self.k_inv_: np.ndarray | None = None
        self.loocv_preds_: np.ndarray | None = None
        self.loocv_r2_: float | None = None
        self.loocv_rmse_: float | None = None
        self.constant_target_: bool = False

    def _transform_x(
        self,
        x_arr: np.ndarray,
        x_min: np.ndarray,
        x_span: np.ndarray,
        active_mask: np.ndarray,
        active_col_map: dict[int, int],
    ) -> np.ndarray:
        z_base = (x_arr[:, active_mask] - x_min[active_mask]) / x_span[active_mask]
        return _augment_interaction_features(z_base, active_col_map, self.interaction_pairs)

    def fit(self, x: np.ndarray, y: np.ndarray) -> Matern52GaussianProcess:
        x_arr = np.asarray(x, dtype=float)
        if x_arr.ndim == 1:
            x_arr = x_arr.reshape(-1, 1)
        y_arr = np.asarray(y, dtype=float).reshape(-1)
        n = x_arr.shape[0]
        if n == 0 or y_arr.shape[0] != n:
            raise ValueError("X and y must be non-empty with matching sample counts.")
        if not np.all(np.isfinite(x_arr)) or not np.all(np.isfinite(y_arr)):
            raise ValueError("X and y must contain only finite numeric values.")

        self.y_train_ = y_arr.copy()
        self.y_mean_ = float(np.mean(y_arr))
        raw_y_std = float(np.std(y_arr))
        self.x_min_ = np.min(x_arr, axis=0)
        raw_span = np.max(x_arr, axis=0) - self.x_min_
        self.active_mask_ = raw_span > _EPS
        self.x_span_ = np.where(self.active_mask_, raw_span, 1.0)
        active_positions = [int(i) for i in np.flatnonzero(self.active_mask_)]
        self.active_col_map_ = {orig: pos for pos, orig in enumerate(active_positions)}

        if raw_y_std <= _EPS or n < 2 or not np.any(self.active_mask_):
            self.constant_target_ = True
            self.y_std_ = 0.0
            self.x_train_z_ = np.zeros((n, max(1, len(active_positions))), dtype=float)
            self.length_scales_ard_ = np.ones(self.x_train_z_.shape[1], dtype=float)
            self.chol_ = None
            self.alpha_ = None
            self.k_inv_ = None
            self.loocv_preds_ = np.full(n, self.y_mean_, dtype=float)
            self.loocv_rmse_ = 0.0 if raw_y_std <= _EPS else raw_y_std
            self.loocv_r2_ = 0.0
            return self

        self.constant_target_ = False
        self.y_std_ = raw_y_std
        # Unit-hypercube [0, 1]^d scaling so length_scales=(0.5, 1.0, 2.0) map directly to domain span.
        x_z = self._transform_x(x_arr, self.x_min_, self.x_span_, self.active_mask_, self.active_col_map_)
        y_z = (y_arr - self.y_mean_) / self.y_std_
        self.x_train_z_ = x_z
        eye = np.eye(n, dtype=float)

        ard_ls, nl, sigma2_hat, jitter, chol, alpha, best_lml = _fit_gp_hyperparams(
            x_z,
            y_z,
            self.length_scales,
            self.noise_levels,
            enable_ard=self.enable_ard,
        )
        inv_l = np.linalg.solve(chol, eye)
        k_inv = inv_l.T @ inv_l

        self.length_scales_ard_ = ard_ls.copy()
        self.length_scale_ = float(np.exp(np.mean(np.log(np.maximum(ard_ls, 1e-6)))))
        self.noise_level_ = nl
        self.signal_var_ = sigma2_hat
        self.jitter_ = jitter
        self.log_marginal_likelihood_ = best_lml
        self.chol_ = chol
        self.alpha_ = alpha
        self.k_inv_ = k_inv

        self._compute_loocv_stats(x_arr)
        return self

    def _compute_loocv_stats(self, x_raw: np.ndarray | None = None) -> None:
        if (
            self.y_train_ is None
            or self.alpha_ is None
            or self.k_inv_ is None
            or self.y_std_ <= _EPS
        ):
            self.loocv_preds_ = (
                np.full_like(self.y_train_, self.y_mean_, dtype=float)
                if self.y_train_ is not None
                else None
            )
            self.loocv_r2_ = 0.0
            self.loocv_rmse_ = 0.0
            return

        y_arr = self.y_train_
        n = y_arr.shape[0]
        fixed_hp = len(self.length_scales) == 1 and len(self.noise_levels) == 1

        if fixed_hp or x_raw is None or n < 3:
            # When hyperparameters are fixed singletons there is no selection leakage;
            # closed-form Cholesky identity matches exact brute-force LOO refit.
            y_z = (y_arr - self.y_mean_) / self.y_std_
            diag_inv = np.maximum(np.diag(self.k_inv_), 1e-12)
            loo_z = y_z - self.alpha_ / diag_inv
            oof_y = self.y_mean_ + self.y_std_ * loo_z
        else:
            # Leak-free outer CV: re-select GP hyperparameters independently inside each fold.
            oof_y = np.empty(n, dtype=float)
            if n <= 24:
                folds: list[np.ndarray] = [np.asarray([i], dtype=int) for i in range(n)]
            else:
                fold_ids = np.arange(n) % 5
                folds = [np.flatnonzero(fold_ids == f) for f in range(5)]

            all_idx = np.arange(n)
            for val_idx in folds:
                if val_idx.size == 0:
                    continue
                tr_mask = np.ones(n, dtype=bool)
                tr_mask[val_idx] = False
                tr_idx = all_idx[tr_mask]
                x_tr = x_raw[tr_idx]
                y_tr = y_arr[tr_idx]
                x_val = x_raw[val_idx]
                y_tr_mean = float(np.mean(y_tr))
                y_tr_std = float(np.std(y_tr))
                x_tr_min = np.min(x_tr, axis=0)
                raw_tr_span = np.max(x_tr, axis=0) - x_tr_min
                tr_active = raw_tr_span > _EPS
                if y_tr_std <= _EPS or tr_idx.size < 2 or not np.any(tr_active):
                    oof_y[val_idx] = y_tr_mean
                    continue
                x_tr_span = np.where(tr_active, raw_tr_span, 1.0)
                tr_pos = [int(i) for i in np.flatnonzero(tr_active)]
                tr_col_map = {orig: pos for pos, orig in enumerate(tr_pos)}
                z_tr = self._transform_x(x_tr, x_tr_min, x_tr_span, tr_active, tr_col_map)
                z_val = self._transform_x(x_val, x_tr_min, x_tr_span, tr_active, tr_col_map)
                yz_tr = (y_tr - y_tr_mean) / y_tr_std
                f_ls, _f_nl, _f_s2, _f_j, _f_chol, f_alpha, _f_lml = _fit_gp_hyperparams(
                    z_tr,
                    yz_tr,
                    self.length_scales,
                    self.noise_levels,
                    enable_ard=self.enable_ard,
                )
                k_star = _matern52_kernel(z_val, z_tr, f_ls, signal_var=1.0)
                pred_val = y_tr_mean + y_tr_std * (k_star @ f_alpha)
                oof_y[val_idx] = np.where(np.isfinite(pred_val), pred_val, y_tr_mean)

        self.loocv_preds_ = oof_y.copy()
        residuals = y_arr - oof_y
        rmse = float(np.sqrt(np.mean(residuals * residuals)))
        ss_res = float(np.sum(residuals * residuals))
        centered = y_arr - self.y_mean_
        ss_tot = float(np.sum(centered * centered))
        r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-12 else 0.0
        self.loocv_rmse_ = rmse if math.isfinite(rmse) else None
        self.loocv_r2_ = r2 if math.isfinite(r2) else None

    def loocv_predictions(self) -> np.ndarray:
        """Return leak-free out-of-fold CV predicted values at training points."""

        if self.y_train_ is None:
            raise RuntimeError("GP must be fitted before calling loocv_predictions.")
        if self.loocv_preds_ is not None:
            return self.loocv_preds_.copy()
        if self.constant_target_ or self.alpha_ is None or self.k_inv_ is None:
            return np.full_like(self.y_train_, self.y_mean_, dtype=float)
        y_z = (self.y_train_ - self.y_mean_) / self.y_std_
        diag_inv = np.maximum(np.diag(self.k_inv_), 1e-12)
        loo_z = y_z - self.alpha_ / diag_inv
        return self.y_mean_ + self.y_std_ * loo_z

    def loocv(self) -> tuple[float | None, float | None]:
        """Return ``(loocv_r2, loocv_rmse)`` from leak-free outer cross-validation."""

        return self.loocv_r2_, self.loocv_rmse_

    def predict(
        self,
        x_cand: np.ndarray,
        *,
        return_std: bool = True,
        include_noise: bool = True,
    ) -> tuple[np.ndarray, np.ndarray] | np.ndarray:
        arr = np.asarray(x_cand, dtype=float)
        single = arr.ndim == 1
        if single:
            arr = arr.reshape(1, -1)
        m = arr.shape[0]
        if (
            self.constant_target_
            or self.x_train_z_ is None
            or self.x_min_ is None
            or self.x_span_ is None
            or self.active_mask_ is None
            or self.chol_ is None
            or self.alpha_ is None
        ):
            mu = np.full(m, self.y_mean_, dtype=float)
            std = np.zeros(m, dtype=float)
            if return_std:
                return (mu, std)
            return mu

        z_cand = self._transform_x(
            arr, self.x_min_, self.x_span_, self.active_mask_, self.active_col_map_
        )
        ls_use: float | np.ndarray = (
            self.length_scales_ard_
            if self.length_scales_ard_ is not None
            else self.length_scale_
        )
        k_star = _matern52_kernel(z_cand, self.x_train_z_, ls_use, signal_var=1.0)
        mu_z = k_star @ self.alpha_
        mu = self.y_mean_ + self.y_std_ * mu_z
        mu = np.where(np.isfinite(mu), mu, self.y_mean_)
        if not return_std:
            return mu
        v = np.linalg.solve(self.chol_, k_star.T)
        latent_var_z = np.maximum(1.0 - np.sum(v * v, axis=0), 0.0)
        if include_noise:
            var_z = self.signal_var_ * (latent_var_z + self.noise_level_ * self.noise_level_)
        else:
            var_z = self.signal_var_ * latent_var_z
        std = self.y_std_ * np.sqrt(np.maximum(var_z, 0.0))
        std = np.where(np.isfinite(std), std, 0.0)
        return mu, std

    def predict_scalar(self, x_row: np.ndarray) -> tuple[float, float]:
        mu, std = self.predict(np.asarray(x_row, dtype=float).reshape(1, -1), return_std=True)
        return float(mu[0]), float(std[0])

    def predict_value(self, x_row: np.ndarray) -> float:
        return self.predict_scalar(x_row)[0]


class OrdinalCumulativeLogistic:
    """Pure-NumPy proportional-odds cumulative logistic model for UL94 (HB < V-2 < V-1 < V-0 < 5VB < 5VA)."""

    def __init__(self, *, n_classes: int = 6, l2_reg: float = 0.25, max_iter: int = 200) -> None:
        self.n_classes = int(n_classes)
        self.n_thresholds = max(1, self.n_classes - 1)
        self.l2_reg = float(l2_reg)
        self.max_iter = int(max_iter)

        self.x_mean_: np.ndarray | None = None
        self.x_std_: np.ndarray | None = None
        self.active_mask_: np.ndarray | None = None
        self.weights_: np.ndarray = np.zeros(0, dtype=float)
        self.thresholds_: np.ndarray = np.linspace(-2.0, 2.0, self.n_thresholds)
        self.constant_class_: int | None = None

    def _unpack_thresholds(self, theta0: float, log_gaps: np.ndarray) -> np.ndarray:
        thresholds = np.empty(self.n_thresholds, dtype=float)
        thresholds[0] = theta0
        gaps = np.exp(np.clip(log_gaps, -4.0, 4.0))
        for k in range(1, self.n_thresholds):
            thresholds[k] = thresholds[k - 1] + gaps[k - 1]
        return thresholds

    def _objective(
        self,
        z: np.ndarray,
        y: np.ndarray,
        w: np.ndarray,
        theta0: float,
        log_gaps: np.ndarray,
    ) -> float:
        thresholds = self._unpack_thresholds(theta0, log_gaps)
        eta = z @ w if z.shape[1] > 0 else np.zeros(z.shape[0], dtype=float)
        cdf = _sigmoid(thresholds[None, :] - eta[:, None])  # (n, K-1)
        n = z.shape[0]
        f_hi = np.where(y < self.n_classes - 1, cdf[np.arange(n), np.minimum(y, self.n_thresholds - 1)], 1.0)
        f_lo = np.where(y > 0, cdf[np.arange(n), np.maximum(y - 1, 0)], 0.0)
        probs = np.clip(f_hi - f_lo, 1e-12, 1.0)
        nll = -float(np.sum(np.log(probs)))
        # Mild L2 penalty on weights and gap deviations from 1.0 (log_gap=0) keeps thresholds finite & separated.
        reg = (
            0.5 * self.l2_reg * float(np.sum(w * w))
            + 0.02 * theta0 * theta0
            + 0.08 * float(np.sum(log_gaps * log_gaps))
        )
        return nll + reg

    def fit(self, x: np.ndarray, y_rank: np.ndarray) -> OrdinalCumulativeLogistic:
        x_arr = np.asarray(x, dtype=float)
        if x_arr.ndim == 1:
            x_arr = x_arr.reshape(-1, 1)
        y = np.clip(np.asarray(y_rank, dtype=int).reshape(-1), 0, self.n_classes - 1)
        n = x_arr.shape[0]
        if n == 0 or y.shape[0] != n:
            raise ValueError("X and y_rank must be non-empty with matching lengths.")
        if not np.all(np.isfinite(x_arr)):
            raise ValueError("X must contain only finite numeric values.")

        self.x_mean_ = np.mean(x_arr, axis=0)
        raw_std = np.std(x_arr, axis=0)
        self.active_mask_ = raw_std > _EPS
        self.x_std_ = np.where(self.active_mask_, raw_std, 1.0)

        unique_classes = np.unique(y)
        if len(unique_classes) == 1 or n < 2 or not np.any(self.active_mask_):
            # Fit smoothed empirical cumulative logits with zero feature weights.
            self.weights_ = np.zeros(int(np.sum(self.active_mask_)), dtype=float)
            counts = np.bincount(y, minlength=self.n_classes).astype(float) + 0.15
            cum = np.cumsum(counts[:-1]) / np.sum(counts)
            cum = np.clip(cum, 1e-3, 1.0 - 1e-3)
            self.thresholds_ = np.log(cum / (1.0 - cum))
            self.constant_class_ = int(unique_classes[0]) if len(unique_classes) == 1 else None
            return self

        self.constant_class_ = None
        z = (x_arr[:, self.active_mask_] - self.x_mean_[self.active_mask_]) / self.x_std_[self.active_mask_]
        d = z.shape[1]

        # Initialize thresholds from smoothed empirical cumulative probabilities.
        counts = np.bincount(y, minlength=self.n_classes).astype(float) + 0.25
        cum = np.cumsum(counts[:-1]) / np.sum(counts)
        cum = np.clip(cum, 1e-3, 1.0 - 1e-3)
        init_thresh = np.log(cum / (1.0 - cum))
        theta0 = float(init_thresh[0])
        init_gaps = np.maximum(np.diff(init_thresh), 0.1)
        log_gaps = np.log(init_gaps)
        w = np.zeros(d, dtype=float)

        cur_obj = self._objective(z, y, w, theta0, log_gaps)
        n_params = d + 1 + len(log_gaps)

        def _pack(w_v: np.ndarray, t0: float, lg: np.ndarray) -> np.ndarray:
            return np.concatenate([w_v, np.asarray([t0], dtype=float), lg])

        def _unpack(vec: np.ndarray) -> tuple[np.ndarray, float, np.ndarray]:
            return vec[:d], float(vec[d]), vec[d + 1 :]

        def _grad(vec: np.ndarray) -> np.ndarray:
            g = np.zeros(n_params, dtype=float)
            base_w, base_t0, base_lg = _unpack(vec)
            # Analytic gradient wrt eta and thresholds via chain rule for speed & accuracy.
            thresholds = self._unpack_thresholds(base_t0, base_lg)
            eta = z @ base_w
            cdf = _sigmoid(thresholds[None, :] - eta[:, None])  # (n, K-1)
            pdf = cdf * (1.0 - cdf)
            idx = np.arange(n)
            f_hi = np.where(y < self.n_classes - 1, cdf[idx, np.minimum(y, self.n_thresholds - 1)], 1.0)
            f_lo = np.where(y > 0, cdf[idx, np.maximum(y - 1, 0)], 0.0)
            probs = np.clip(f_hi - f_lo, 1e-12, 1.0)

            d_nll_d_eta = np.zeros(n, dtype=float)
            d_nll_d_thresh = np.zeros(self.n_thresholds, dtype=float)
            for i in range(n):
                yi = int(y[i])
                inv_p = -1.0 / float(probs[i])
                if yi < self.n_classes - 1:
                    dp = float(pdf[i, yi])
                    d_nll_d_thresh[yi] += inv_p * dp
                    d_nll_d_eta[i] -= inv_p * dp
                if yi > 0:
                    dp = float(pdf[i, yi - 1])
                    d_nll_d_thresh[yi - 1] -= inv_p * dp
                    d_nll_d_eta[i] += inv_p * dp

            g[:d] = z.T @ d_nll_d_eta + self.l2_reg * base_w
            g[d] = float(np.sum(d_nll_d_thresh)) + 0.04 * base_t0
            gaps = np.exp(np.clip(base_lg, -4.0, 4.0))
            for k in range(self.n_thresholds - 1):
                g[d + 1 + k] = float(np.sum(d_nll_d_thresh[k + 1 :])) * float(gaps[k]) + 0.16 * float(base_lg[k])
            return np.where(np.isfinite(g), g, 0.0)

        vec = _pack(w, theta0, log_gaps)
        step = 0.5
        for _ in range(self.max_iter):
            g = _grad(vec)
            gnorm = float(np.linalg.norm(g))
            if gnorm < 1e-5:
                break
            accepted = False
            trial_step = min(step, 1.0 / max(gnorm, 1.0)) if step > 1.0 else step
            for _ls in range(18):
                cand = vec - trial_step * g
                cw, ct0, clg = _unpack(cand)
                clg = np.clip(clg, -4.0, 4.0)
                cand_obj = self._objective(z, y, cw, ct0, clg)
                if math.isfinite(cand_obj) and cand_obj < cur_obj - 1e-9:
                    vec = _pack(cw, ct0, clg)
                    cur_obj = cand_obj
                    step = min(trial_step * 1.3, 1.0)
                    accepted = True
                    break
                trial_step *= 0.5
            if not accepted:
                break

        fw, ft0, flg = _unpack(vec)
        self.weights_ = fw
        self.thresholds_ = self._unpack_thresholds(ft0, flg)
        return self

    def _linear_score(self, x_row: np.ndarray) -> float:
        if (
            self.active_mask_ is None
            or self.x_mean_ is None
            or self.x_std_ is None
            or not np.any(self.active_mask_)
            or self.weights_.size == 0
        ):
            return 0.0
        arr = np.asarray(x_row, dtype=float).reshape(-1)
        z = (arr[self.active_mask_] - self.x_mean_[self.active_mask_]) / self.x_std_[self.active_mask_]
        return float(np.dot(z, self.weights_))

    def predict_proba_at_most(self, x_row: np.ndarray, rank: int) -> float:
        r = int(rank)
        if r < 0:
            return 0.0
        if r >= self.n_classes - 1:
            return 1.0
        eta = self._linear_score(x_row)
        return float(_sigmoid(self.thresholds_[r] - eta))

    def predict_proba_at_least(self, x_row: np.ndarray, rank: int) -> float:
        r = int(rank)
        if r <= 0:
            return 1.0
        if r >= self.n_classes:
            return 0.0
        return float(1.0 - self.predict_proba_at_most(x_row, r - 1))

    def predict_class_probs(self, x_row: np.ndarray) -> np.ndarray:
        probs = np.empty(self.n_classes, dtype=float)
        prev_cdf = 0.0
        for k in range(self.n_classes):
            cur_cdf = 1.0 if k == self.n_classes - 1 else self.predict_proba_at_most(x_row, k)
            probs[k] = max(cur_cdf - prev_cdf, 0.0)
            prev_cdf = cur_cdf
        total = float(np.sum(probs))
        return probs / total if total > _EPS else np.full(self.n_classes, 1.0 / self.n_classes)

    def predict_proba_eq(self, x_row: np.ndarray, rank: int) -> float:
        r = int(rank)
        if r < 0 or r >= self.n_classes:
            return 0.0
        return float(self.predict_class_probs(x_row)[r])

    def predict_expected_rank(self, x_row: np.ndarray) -> float:
        probs = self.predict_class_probs(x_row)
        return float(np.dot(np.arange(self.n_classes, dtype=float), probs))

    def predict_feasibility(self, x_row: np.ndarray, op: str, target_rank: int) -> float:
        r = max(0, min(self.n_classes - 1, int(target_rank)))
        if op in (">=", ">"):
            eff_r = r if op == ">=" else r + 1
            return self.predict_proba_at_least(x_row, eff_r)
        if op in ("<=", "<"):
            eff_r = r if op == "<=" else r - 1
            return self.predict_proba_at_most(x_row, eff_r)
        return self.predict_proba_eq(x_row, r)


def _project_bounded_simplex(
    vec: np.ndarray,
    lower: np.ndarray,
    upper: np.ndarray,
    target_sum: float,
) -> np.ndarray | None:
    """Project ``vec`` onto ``{x : lower <= x <= upper, sum(x) == target_sum}`` via bisection."""

    lo_sum = float(np.sum(lower))
    hi_sum = float(np.sum(upper))
    if lo_sum > target_sum + 1e-4 or hi_sum < target_sum - 1e-4:
        return None
    if abs(hi_sum - lo_sum) <= 1e-9:
        return lower.copy()

    # Solve sum(clip(vec - lam, lower, upper)) == target_sum.
    lam_lo = float(np.min(vec - upper)) - 1.0
    lam_hi = float(np.max(vec - lower)) + 1.0
    for _ in range(60):
        lam_mid = 0.5 * (lam_lo + lam_hi)
        s = float(np.sum(np.clip(vec - lam_mid, lower, upper)))
        if abs(s - target_sum) <= 1e-9:
            return np.clip(vec - lam_mid, lower, upper)
        if s > target_sum:
            lam_lo = lam_mid
        else:
            lam_hi = lam_mid
    return np.clip(vec - 0.5 * (lam_lo + lam_hi), lower, upper)


def _round_mixture_exact_sum(
    values: np.ndarray,
    lower: np.ndarray,
    upper: np.ndarray,
    target_sum: float,
) -> np.ndarray | None:
    """Round mixture components to 2 decimals while preserving exact sum strictly within bounds."""

    # Floor upper bounds and ceil lower bounds at 2 decimals so rounding never overshoots redlines.
    eff_lo = np.ceil((lower - 1e-9) * 100.0) / 100.0
    eff_hi = np.floor((upper + 1e-9) * 100.0) / 100.0
    if np.any(eff_lo > eff_hi + 1e-9):
        eff_lo = lower.copy()
        eff_hi = upper.copy()

    rounded = np.clip(np.round(values, 2), eff_lo, eff_hi)
    residual = round(float(target_sum - np.sum(rounded)), 2)
    if abs(residual) <= 1e-9:
        return np.where(rounded == 0.0, 0.0, rounded)

    # Adjust components with the largest headroom strictly within [eff_lo, eff_hi].
    step_sign = 1.0 if residual > 0.0 else -1.0
    rem = abs(residual)
    order = sorted(
        range(len(rounded)),
        key=lambda i: (
            -(float(eff_hi[i] - rounded[i]) if step_sign > 0 else float(rounded[i] - eff_lo[i])),
            i,
        ),
    )
    for idx in order:
        if rem <= 1e-9:
            break
        cap = float(eff_hi[idx] - rounded[idx]) if step_sign > 0 else float(rounded[idx] - eff_lo[idx])
        delta = min(rem, max(0.0, math.floor((cap + 1e-9) * 100.0) / 100.0))
        if delta > 0.0:
            rounded[idx] = round(float(rounded[idx] + step_sign * delta), 2)
            rem = round(rem - delta, 2)

    if abs(float(np.sum(rounded)) - target_sum) > 0.01:
        return None
    if np.any(rounded < lower - 1e-9) or np.any(rounded > upper + 1e-9):
        return None
    return np.where(rounded == 0.0, 0.0, rounded)


def generate_scheffe_mixture_candidates(
    component_names: Sequence[str],
    bounds: dict[str, tuple[float, float]],
    *,
    fixed_components: dict[str, float] | None = None,
    redline_max: dict[str, float] | None = None,
    n_extra: int = 64,
    total_wt_pct: float = 100.0,
) -> list[dict[str, float]]:
    """Generate Scheffé extreme-vertices, edge-midpoint, centroid, axial, and space-filling mixture candidates.

    Strictly satisfies ``abs(sum(wt%) - total_wt_pct) <= 0.01`` and respects all component bounds & redlines.
    """

    fixed = {k: _clean_float(float(v), 2) for k, v in (fixed_components or {}).items()}
    fixed_sum = sum(fixed.values())
    budget = round(float(total_wt_pct) - fixed_sum, 4)
    names = [str(n) for n in component_names]
    q = len(names)
    if q < 2 or budget <= 0.0:
        return []

    lo_list: list[float] = []
    hi_list: list[float] = []
    for name in names:
        raw_lo, raw_hi = bounds.get(name, (0.0, budget))
        lo = max(0.0, float(raw_lo))
        hi = min(budget, float(raw_hi))
        if redline_max and name in redline_max:
            hi = min(hi, float(redline_max[name]))
        lo = min(lo, hi)
        lo_list.append(lo)
        hi_list.append(hi)

    lower = np.asarray(lo_list, dtype=float)
    upper = np.asarray(hi_list, dtype=float)
    if float(np.sum(lower)) > budget + 1e-4 or float(np.sum(upper)) < budget - 1e-4:
        return []

    raw_vertices: list[np.ndarray] = []
    # Extreme vertices: choose q-1 components at {lo, hi} and solve the free one.
    if q <= 6:
        for free_idx in range(q):
            fixed_indices = [i for i in range(q) if i != free_idx]
            for bits in itertools.product((0, 1), repeat=q - 1):
                vec = np.empty(q, dtype=float)
                s_other = 0.0
                for idx, bit in zip(fixed_indices, bits, strict=True):
                    val = lower[idx] if bit == 0 else upper[idx]
                    vec[idx] = val
                    s_other += val
                rem = budget - s_other
                if lower[free_idx] - 1e-6 <= rem <= upper[free_idx] + 1e-6:
                    vec[free_idx] = float(np.clip(rem, lower[free_idx], upper[free_idx]))
                    raw_vertices.append(vec)
    else:
        # For high-dimensional mixtures, project coordinate-extreme anchors deterministically.
        for i in range(q):
            for val in (lower[i], upper[i]):
                anchor = 0.5 * (lower + upper)
                anchor[i] = val
                proj = _project_bounded_simplex(anchor, lower, upper, budget)
                if proj is not None:
                    raw_vertices.append(proj)

    # Deduplicate vertices.
    vertices: list[np.ndarray] = []
    seen_v: set[tuple[float, ...]] = set()
    for v in raw_vertices:
        sig = tuple(round(float(x), 3) for x in v)
        if sig not in seen_v:
            seen_v.add(sig)
            vertices.append(v)

    pool_vecs: list[np.ndarray] = []
    pool_vecs.extend(vertices)

    if len(vertices) >= 2:
        centroid = _project_bounded_simplex(np.mean(np.vstack(vertices), axis=0), lower, upper, budget)
        if centroid is not None:
            pool_vecs.append(centroid)
            # Axial check blends between centroid and each extreme vertex.
            for v in vertices:
                pool_vecs.append(0.5 * (centroid + v))
        # Edge midpoints (cap pairs cleanly for large vertex counts).
        pair_count = 0
        for i in range(len(vertices)):
            for j in range(i + 1, len(vertices)):
                pool_vecs.append(0.5 * (vertices[i] + vertices[j]))
                pair_count += 1
                if pair_count >= 48:
                    break
            if pair_count >= 48:
                break

    # Deterministic Halton space-filling interior candidates projected onto the bounded simplex.
    n_fill = max(0, int(n_extra))
    for sample_idx in range(1, n_fill + 1):
        u = np.asarray(
            [
                lower[j] + (upper[j] - lower[j]) * _halton_value(sample_idx, _HALTON_PRIMES[j % len(_HALTON_PRIMES)])
                for j in range(q)
            ],
            dtype=float,
        )
        proj = _project_bounded_simplex(u, lower, upper, budget)
        if proj is not None:
            pool_vecs.append(proj)

    candidates: list[dict[str, float]] = []
    seen_c: set[tuple[float, ...]] = set()
    for vec in pool_vecs:
        rounded = _round_mixture_exact_sum(vec, lower, upper, budget)
        if rounded is None:
            continue
        sig = tuple(float(x) for x in rounded)
        if sig in seen_c:
            continue
        seen_c.add(sig)
        recipe: dict[str, float] = {names[i]: float(rounded[i]) for i in range(q)}
        for fk, fv in fixed.items():
            recipe[fk] = fv
        if abs(sum(recipe.values()) - float(total_wt_pct)) <= 0.01:
            candidates.append(recipe)

    return candidates


@dataclass(frozen=True)
class _FactorMeta:
    factor_key: str
    factor_kind: Literal["formulation", "process"]
    label: str
    unit: str
    material_name: str | None = None
    process_key: str | None = None
    is_temp_c: bool = False


@dataclass(frozen=True)
class _TargetMeta:
    target_key: str
    spec: TargetSpecItem
    is_enum: bool
    direction: float  # +1 higher better, -1 lower better, 0 target/range
    target_val: float
    target_upper: float | None
    weight: float
    obs_indices: tuple[int, ...]
    obs_values: tuple[float, ...]


@dataclass
class _LinearModel:
    x_mean: np.ndarray
    x_std: np.ndarray
    active_mask: np.ndarray
    y_mean: float
    y_std: float
    beta_std: np.ndarray  # length == active_mask.sum()

    def predict(self, x_row: np.ndarray) -> float:
        if not np.any(self.active_mask) or self.y_std <= _EPS:
            return self.y_mean
        z = (x_row[self.active_mask] - self.x_mean[self.active_mask]) / self.x_std[self.active_mask]
        val = self.y_mean + self.y_std * float(np.dot(z, self.beta_std))
        return val if math.isfinite(val) else self.y_mean


@dataclass
class _QuadraticModel:
    col_indices: tuple[int, ...]
    mid: np.ndarray
    half_range: np.ndarray
    weights: np.ndarray
    y_fallback: float

    def predict(self, x_row: np.ndarray) -> float:
        z = (x_row[list(self.col_indices)] - self.mid) / self.half_range
        phi = _quadratic_features(z)
        val = float(np.dot(phi, self.weights))
        return val if math.isfinite(val) else self.y_fallback


def _clean_float(value: float, digits: int = 2) -> float:
    if not math.isfinite(value):
        return 0.0
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0.0 else rounded


def _fmt_num(value: float) -> str:
    cleaned = _clean_float(value, 2)
    if cleaned == int(cleaned):
        return str(int(cleaned))
    return f"{cleaned:g}"


def _extract_temp_limit(snapshot: ProjectAnalysisSnapshot) -> float | None:
    limits: list[float] = []
    for key in _TEMP_CONSTRAINT_KEYS:
        raw = snapshot.constraints.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
            limits.append(float(raw))
    return min(limits) if limits else None


def _is_temp_param(param_name: str, unit: str) -> bool:
    name_l = param_name.lower()
    if "temp" not in name_l:
        return False
    unit_l = unit.strip().lower()
    return unit_l in _TEMP_ALL_UNITS or unit_l == ""


def _to_celsius(value: float, unit: str) -> float | None:
    if not math.isfinite(value):
        return None
    unit_l = unit.strip().lower()
    if unit_l in _TEMP_C_UNITS or unit_l == "":
        return float(value)
    if unit_l in _TEMP_K_UNITS:
        return float(value) - 273.15
    if unit_l in _TEMP_F_UNITS:
        return (float(value) - 32.0) * (5.0 / 9.0)
    return None


def _from_celsius(temp_c: float, unit: str) -> float:
    unit_l = unit.strip().lower()
    if unit_l in _TEMP_K_UNITS:
        return float(temp_c) + 273.15
    if unit_l in _TEMP_F_UNITS:
        return float(temp_c) * (9.0 / 5.0) + 32.0
    return float(temp_c)


def _max_native_temp(max_temp_c: float, unit: str) -> float:
    raw = _from_celsius(max_temp_c, unit)
    # Floor at 2 decimals so _clean_float(..., 2) never rounds above max_temp_c.
    floored = math.floor((raw + 1e-9) * 100.0) / 100.0
    return _clean_float(floored, 2)


def _infer_proc_unit(si_unit: str, raw_value_str: str) -> str:
    stripped = si_unit.strip()
    if stripped:
        return stripped
    match = _TEMP_RAW_UNIT_RE.match(raw_value_str or "")
    if match:
        return match.group(1).strip()
    return ""


def _parse_process_numeric(raw_si: float | None, raw_str: str) -> float | None:
    if raw_si is not None and math.isfinite(raw_si):
        return float(raw_si)
    match = _NUM_PARSE_RE.match(raw_str)
    if match:
        val = float(match.group(1))
        if math.isfinite(val):
            return val
    return None


def _blocker_run_codes(snapshot: ProjectAnalysisSnapshot) -> set[str]:
    codes = {r.run_code for r in snapshot.redlines if r.severity == "blocker"}
    for run in snapshot.runs:
        if run.overall_status == "failed" or any(o.severity == "blocker" for o in run.outcomes):
            codes.add(run.run_code)
    return codes


def _select_baseline_run(
    snapshot: ProjectAnalysisSnapshot,
    active_runs: Sequence[RunSummary],
) -> RunSummary | None:
    non_failed = [r for r in active_runs if r.overall_status not in ("failed", "aborted")]
    if not non_failed:
        return active_runs[-1] if active_runs else None

    if snapshot.joint_best_run_code:
        for run in non_failed:
            if run.run_code == snapshot.joint_best_run_code:
                return run

    must_specs = [s for s in snapshot.target_spec if s.priority == "must"]
    should_specs = [s for s in snapshot.target_spec if s.priority == "should"]

    best_run = non_failed[-1]
    best_score: tuple[int, int, str, str] | None = None
    for run in non_failed:
        must_met = sum(1 for s in must_specs if _evaluate_target_gap(s, [run]).met)
        should_met = sum(1 for s in should_specs if _evaluate_target_gap(s, [run]).met)
        score = (must_met, should_met, run.run_date or "", run.run_code)
        if best_score is None or score > best_score:
            best_score = score
            best_run = run
    return best_run


def _detect_primary_formulation_unit(active_runs: Sequence[RunSummary]) -> str | None:
    counts: dict[str, int] = {}
    canonical_display: dict[str, str] = {}
    for run in active_runs:
        for comp in run.formulation:
            raw_unit = comp.amount_unit.strip()
            if not raw_unit:
                continue
            unit_l = raw_unit.lower()
            counts[unit_l] = counts.get(unit_l, 0) + 1
            canonical_display.setdefault(unit_l, "wt%" if unit_l == "wt%" else raw_unit)
    if not counts:
        return None
    if "wt%" in counts:
        return "wt%"
    best_l = min(counts.items(), key=lambda item: (-item[1], item[0]))[0]
    return canonical_display[best_l]


def _normalize_run_formulation(
    run: RunSummary,
    primary_unit: str,
) -> tuple[dict[str, float] | None, Literal["ok", "converted_phr", "incompatible", "empty"], dict[str, float]]:
    """Normalize a single run's formulation into ``primary_unit`` when possible."""

    valid_items: list[tuple[str, str, float, str]] = []
    for comp in run.formulation:
        mat = comp.material_name.strip()
        if not mat or not math.isfinite(comp.amount_value):
            continue
        valid_items.append((mat, comp.component_role, float(comp.amount_value), comp.amount_unit.strip().lower()))

    if not valid_items:
        return None, "empty", {}

    units = {item[3] for item in valid_items}
    primary_l = primary_unit.strip().lower()

    if units == {primary_l}:
        comp_map: dict[str, float] = {}
        matrix_contrib: dict[str, float] = {}
        for mat, role, val, _u in valid_items:
            comp_map[mat] = comp_map.get(mat, 0.0) + val
            if role == "matrix":
                matrix_contrib[mat] = matrix_contrib.get(mat, 0.0) + val
        return comp_map, "ok", matrix_contrib

    if primary_l == "wt%" and units == {"phr"}:
        total_phr = sum(item[2] for item in valid_items)
        if total_phr > _EPS and all(item[2] >= 0.0 for item in valid_items):
            comp_map = {}
            matrix_contrib = {}
            for mat, role, val, _u in valid_items:
                wt_val = _clean_float(val / total_phr * 100.0, 2)
                comp_map[mat] = _clean_float(comp_map.get(mat, 0.0) + wt_val, 2)
                if role == "matrix":
                    matrix_contrib[mat] = _clean_float(matrix_contrib.get(mat, 0.0) + wt_val, 2)
            return comp_map, "converted_phr", matrix_contrib

    return None, "incompatible", {}


def _extract_matrix_and_formulation(
    active_runs: Sequence[RunSummary],
    primary_unit: str | None,
) -> tuple[str | None, dict[str, float], list[dict[str, float] | None], list[str], list[str]]:
    if primary_unit is None:
        return None, {}, [None for _ in active_runs], [], []

    matrix_totals: dict[str, float] = {}
    all_materials: set[str] = set()
    per_run_maps: list[dict[str, float] | None] = []
    converted_phr = False
    skipped_incompatible = 0

    for run in active_runs:
        comp_map, status, matrix_contrib = _normalize_run_formulation(run, primary_unit)
        if status == "converted_phr":
            converted_phr = True
        elif status == "incompatible":
            skipped_incompatible += 1
        per_run_maps.append(comp_map)
        if comp_map is not None:
            all_materials.update(comp_map.keys())
            for mat, amt in matrix_contrib.items():
                matrix_totals[mat] = matrix_totals.get(mat, 0.0) + amt

    primary_matrix: str | None = None
    if matrix_totals:
        primary_matrix = min(matrix_totals.items(), key=lambda item: (-item[1], item[0]))[0]

    ordered_materials = sorted(all_materials)
    valid_maps = [m for m in per_run_maps if m is not None]
    baseline_recipe: dict[str, float] = {}
    for mat in ordered_materials:
        vals = [m.get(mat, 0.0) for m in valid_maps]
        baseline_recipe[mat] = _clean_float(float(np.median(vals)), 4) if vals else 0.0

    form_notes: list[str] = []
    if converted_phr:
        form_notes.append("已将 phr 批次按比例归一化折算为 wt% 参与统计分析。")
    if skipped_incompatible > 0:
        form_notes.append(f"已跳过 {skipped_incompatible} 组单位与 {primary_unit} 不兼容的配方批次（未补零）。")

    return primary_matrix, baseline_recipe, per_run_maps, ordered_materials, form_notes


def _extract_factors_and_matrix(
    active_runs: Sequence[RunSummary],
    baseline_run: RunSummary | None,
    primary_unit: str | None,
    primary_matrix: str | None,
    median_form: dict[str, float],
    per_run_form: Sequence[dict[str, float] | None],
    ordered_materials: Sequence[str],
) -> tuple[
    list[_FactorMeta],
    np.ndarray,
    dict[str, float],
    dict[str, float],
    dict[str, float],
    dict[str, str],
]:
    baseline_form: dict[str, float] = {}
    baseline_proc: dict[str, float] = {}
    baseline_idx: int | None = None
    if baseline_run is not None:
        for idx, run in enumerate(active_runs):
            if run.run_code == baseline_run.run_code:
                baseline_idx = idx
                break
        if primary_unit is not None:
            base_map = per_run_form[baseline_idx] if baseline_idx is not None else None
            if base_map is not None:
                baseline_form = dict(base_map)
            elif median_form:
                baseline_form = dict(median_form)
        for param in baseline_run.process_params:
            val = _parse_process_numeric(param.si_value, param.raw_value_str)
            if val is not None:
                baseline_proc[f"{param.stage}.{param.param_name_std}"] = val
    elif primary_unit is not None and median_form:
        baseline_form = dict(median_form)

    # Fill missing baseline formulation materials with 0.0 only when a valid recipe exists.
    if primary_unit is not None and baseline_form:
        for mat in ordered_materials:
            baseline_form.setdefault(mat, 0.0)

    # Collect process params across active runs cleanly in two passes.
    all_proc_keys = sorted(
        {f"{p.stage}.{p.param_name_std}" for r in active_runs for p in r.process_params}
    )
    proc_matrix_raw: dict[str, list[float | None]] = {k: [] for k in all_proc_keys}
    proc_units: dict[str, str] = {}
    for run in active_runs:
        run_map: dict[str, float] = {}
        for p in run.process_params:
            pkey = f"{p.stage}.{p.param_name_std}"
            val = _parse_process_numeric(p.si_value, p.raw_value_str)
            if val is not None:
                run_map[pkey] = val
                inferred_unit = _infer_proc_unit(p.si_unit, p.raw_value_str)
                if pkey not in proc_units and inferred_unit:
                    proc_units[pkey] = inferred_unit
        for pkey in all_proc_keys:
            proc_matrix_raw[pkey].append(run_map.get(pkey))

    proc_defaults: dict[str, float] = {}
    for pkey in all_proc_keys:
        observed = [v for v in proc_matrix_raw[pkey] if v is not None]
        if not observed:
            continue
        fallback = baseline_proc.get(pkey, float(np.median(observed)))
        proc_defaults[pkey] = fallback
        baseline_proc.setdefault(pkey, fallback)

    # Identify active (varying) controllable factors.
    factors: list[_FactorMeta] = []
    columns: list[list[float]] = []
    valid_form_indices = [i for i, m in enumerate(per_run_form) if m is not None]

    if primary_unit is not None and len(valid_form_indices) >= 2:
        for mat in ordered_materials:
            if mat == primary_matrix:
                continue
            observed_vals = [float(per_run_form[i].get(mat, 0.0)) for i in valid_form_indices]  # type: ignore[union-attr]
            if max(observed_vals) - min(observed_vals) <= _EPS:
                continue
            fill_val = baseline_form.get(mat, float(np.median(observed_vals)))
            col = [
                float(m.get(mat, 0.0)) if m is not None else float(fill_val)
                for m in per_run_form
            ]
            factors.append(
                _FactorMeta(
                    factor_key=f"form:{mat}",
                    factor_kind="formulation",
                    label=f"{mat} ({primary_unit})",
                    unit=primary_unit,
                    material_name=mat,
                )
            )
            columns.append(col)

    for pkey in all_proc_keys:
        raw_vals = proc_matrix_raw[pkey]
        observed = [v for v in raw_vals if v is not None]
        if len(observed) < 2:
            continue
        if max(observed) - min(observed) <= _EPS:
            continue
        fill = proc_defaults[pkey]
        col = [float(v if v is not None else fill) for v in raw_vals]
        unit = proc_units.get(pkey, "")
        param_name = pkey.split(".", 1)[1] if "." in pkey else pkey
        factors.append(
            _FactorMeta(
                factor_key=f"proc:{pkey}",
                factor_kind="process",
                label=pkey,
                unit=unit,
                process_key=pkey,
                is_temp_c=_is_temp_param(param_name, unit),
            )
        )
        columns.append(col)

    if not factors:
        return (
            [],
            np.zeros((len(active_runs), 0), dtype=float),
            baseline_form,
            baseline_proc,
            proc_defaults,
            proc_units,
        )

    x_mat = np.column_stack([np.asarray(col, dtype=float) for col in columns])
    return factors, x_mat, baseline_form, baseline_proc, proc_defaults, proc_units


def _prop_std_family(prop: object) -> str | None:
    fam = getattr(prop, "test_standard_family", None)
    if isinstance(fam, str) and fam.strip():
        return fam.strip()
    raw = getattr(prop, "test_standard_raw", None)
    if isinstance(raw, str) and raw.strip():
        norm = normalize_test_standard(raw)
        if norm.family:
            return norm.family
        return raw.strip()
    return None


def _safe_finite_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


_PropCondBucket = tuple[
    str,
    str | None,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
    str | None,
]


def _prop_cond_bucket(prop: object) -> _PropCondBucket:
    state = str(getattr(prop, "condition_state", "unspecified") or "unspecified")
    fam = _prop_std_family(prop)
    temp_val = _safe_finite_float(getattr(prop, "condition_temp_c", None))
    temp = round(temp_val, 2) if temp_val is not None else None
    hum_val = _safe_finite_float(getattr(prop, "condition_humidity_pct", None))
    hum = round(hum_val, 2) if hum_val is not None else None
    thick_val = _safe_finite_float(getattr(prop, "condition_thickness_mm", None))
    thick = round(thick_val, 2) if thick_val is not None else None
    load_val = _safe_finite_float(getattr(prop, "condition_load_mpa", None))
    load = round(load_val, 2) if load_val is not None else None
    freq_val = _safe_finite_float(getattr(prop, "condition_frequency_hz", None))
    freq = round(freq_val, 4) if freq_val is not None else None
    raw_spec = getattr(prop, "specimen_code", None)
    specimen = raw_spec.strip() if isinstance(raw_spec, str) and raw_spec.strip() else None
    return (state, fam, temp, hum, thick, load, freq, specimen)


def _cond_bucket_sort_key(item: tuple[_PropCondBucket, int]) -> tuple[object, ...]:
    b, count = item
    return (
        -count,
        b[0],
        b[1] or "",
        b[2] if b[2] is not None else 1e9,
        b[3] if b[3] is not None else 1e9,
        b[4] if b[4] is not None else 1e9,
        b[5] if b[5] is not None else 1e9,
        b[6] if b[6] is not None else 1e18,
        b[7] or "",
    )


def _select_condition_matched_props(
    spec: TargetSpecItem,
    active_runs: Sequence[RunSummary],
) -> list[object | None]:
    """Match at most one property row per run with consistent 8-dim test conditions.

    Strictly honors ``condition_state``, ``test_standard_family``, ``condition_temp_c``,
    ``condition_humidity_pct``, ``condition_thickness_mm``, ``condition_load_mpa``,
    ``condition_frequency_hz``, and ``specimen_code`` (aligned with ``domain/conditions.py``)
    so distinct test regimes are NEVER pooled into a single surrogate target.
    """

    req_temp = _safe_finite_float(getattr(spec, "condition_temp_c", None))
    req_hum = _safe_finite_float(getattr(spec, "condition_humidity_pct", None))
    req_thick = _safe_finite_float(getattr(spec, "condition_thickness_mm", None))
    req_load = _safe_finite_float(getattr(spec, "condition_load_mpa", None))
    req_freq = _safe_finite_float(getattr(spec, "condition_frequency_hz", None))
    raw_req_spec = getattr(spec, "specimen_code", None)
    req_specimen = (
        raw_req_spec.strip() if isinstance(raw_req_spec, str) and raw_req_spec.strip() else None
    )
    req_fam = _prop_std_family(spec)

    per_run_filtered: list[list[object]] = []
    for run in active_runs:
        cands: list[object] = []
        for p in run.properties:
            if p.property_name_std != spec.property_name_std:
                continue
            if spec.condition_state != "unspecified" and p.condition_state != spec.condition_state:
                continue
            if req_temp is not None:
                ptemp = _safe_finite_float(getattr(p, "condition_temp_c", None))
                if ptemp is None or abs(ptemp - req_temp) > 2.0 + 1e-9:
                    continue
            if req_hum is not None:
                phum = _safe_finite_float(getattr(p, "condition_humidity_pct", None))
                if phum is None or abs(phum - req_hum) > 5.0 + 1e-9:
                    continue
            if req_thick is not None:
                pt = _safe_finite_float(getattr(p, "condition_thickness_mm", None))
                if pt is None or abs(pt - req_thick) > 0.05 + 1e-9:
                    continue
            if req_load is not None:
                pl = _safe_finite_float(getattr(p, "condition_load_mpa", None))
                if pl is None or abs(pl - req_load) > 0.05 + 1e-9:
                    continue
            if req_freq is not None:
                pfreq = _safe_finite_float(getattr(p, "condition_frequency_hz", None))
                if pfreq is None:
                    continue
                scale = max(abs(pfreq), abs(req_freq))
                if abs(pfreq - req_freq) > 0.05 * scale + 1e-12:
                    continue
            if req_specimen is not None:
                pspec = getattr(p, "specimen_code", None)
                if not isinstance(pspec, str) or pspec.strip() != req_specimen:
                    continue
            if req_fam is not None:
                pf = _prop_std_family(p)
                if pf is None or pf != req_fam:
                    continue
            cands.append(p)
        per_run_filtered.append(cands)

    # Pick the single most frequent full 8-dim condition bucket across active runs
    # so distinct temperatures/humidities/loads/thicknesses/frequencies/specimens/standards
    # are never pooled together.
    bucket_counts: dict[_PropCondBucket, int] = {}
    for cands in per_run_filtered:
        seen_b = {_prop_cond_bucket(p) for p in cands}
        for b in seen_b:
            bucket_counts[b] = bucket_counts.get(b, 0) + 1
    if not bucket_counts:
        return [None for _ in active_runs]
    dominant_bucket = min(bucket_counts.items(), key=_cond_bucket_sort_key)[0]
    return [
        next((p for p in cands if _prop_cond_bucket(p) == dominant_bucket), None)
        for cands in per_run_filtered
    ]


def _extract_targets(
    snapshot: ProjectAnalysisSnapshot,
    active_runs: Sequence[RunSummary],
) -> list[_TargetMeta]:
    seen_keys: dict[str, int] = {}
    targets: list[_TargetMeta] = []

    for spec in snapshot.target_spec:
        prop_spec = PROPERTY_VOCABULARY.get(spec.property_name_std)
        is_enum = prop_spec is not None and prop_spec.is_enum
        base_key = spec.property_name_std
        if spec.condition_state != "unspecified":
            base_key = f"{spec.property_name_std}:{spec.condition_state}"
        count = seen_keys.get(base_key, 0)
        seen_keys[base_key] = count + 1
        target_key = base_key if count == 0 else f"{base_key}_{count + 1}"

        if spec.op in (">=", ">"):
            direction = 1.0
        elif spec.op in ("<=", "<"):
            direction = -1.0
        else:
            direction = 1.0 if is_enum else 0.0

        obs_indices: list[int] = []
        obs_values: list[float] = []
        matched_props = _select_condition_matched_props(spec, active_runs)

        if is_enum:
            canon = canonicalize_ul94_rating(spec.enum_value or "")
            target_val = float(_UL94_RANK.get(canon or "", 4))
            target_upper: float | None = None
            for idx, prop in enumerate(matched_props):
                if prop is None:
                    continue
                rating = _prop_enum_value(prop)  # type: ignore[arg-type]
                if rating is None or rating not in _UL94_RANK:
                    continue
                obs_indices.append(idx)
                obs_values.append(float(_UL94_RANK[rating]))
        else:
            t_val = _target_si_value(spec.property_name_std, spec.target_value, spec.unit)
            if t_val is None:
                continue
            target_val = float(t_val)
            t_hi = _target_si_value(spec.property_name_std, spec.target_upper, spec.unit)
            target_upper = float(t_hi) if t_hi is not None else None
            prefer = "high" if spec.op in (">=", ">") else ("low" if spec.op in ("<=", "<") else "mid")
            for idx, prop in enumerate(matched_props):
                if prop is None:
                    continue
                val = _prop_numeric_value(prop, prefer=prefer)  # type: ignore[arg-type]
                if val is None or not math.isfinite(val):
                    continue
                obs_indices.append(idx)
                obs_values.append(float(val))

        if len(obs_values) < 2:
            continue

        targets.append(
            _TargetMeta(
                target_key=target_key,
                spec=spec,
                is_enum=is_enum,
                direction=direction,
                target_val=target_val,
                target_upper=target_upper,
                weight=_PRIORITY_WEIGHT.get(spec.priority, 1.0),
                obs_indices=tuple(obs_indices),
                obs_values=tuple(obs_values),
            )
        )

    return targets


def _fit_ridge_linear(x_obs: np.ndarray, y_obs: np.ndarray) -> _LinearModel:
    x_mean = np.mean(x_obs, axis=0)
    x_std = np.std(x_obs, axis=0)
    active_mask = x_std > _EPS
    y_mean = float(np.mean(y_obs))
    y_std = float(np.std(y_obs))

    if not np.any(active_mask) or y_std <= _EPS or x_obs.shape[0] < 2:
        return _LinearModel(
            x_mean=x_mean,
            x_std=x_std,
            active_mask=active_mask,
            y_mean=y_mean,
            y_std=y_std,
            beta_std=np.zeros(int(np.sum(active_mask)), dtype=float),
        )

    z = (x_obs[:, active_mask] - x_mean[active_mask]) / x_std[active_mask]
    y_z = (y_obs - y_mean) / y_std
    k = z.shape[1]
    a_mat = z.T @ z + _RIDGE_LINEAR_ALPHA * np.eye(k)
    b_vec = z.T @ y_z
    try:
        beta = np.linalg.solve(a_mat, b_vec)
    except np.linalg.LinAlgError:
        beta, _, _, _ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
    beta = np.where(np.isfinite(beta), beta, 0.0)
    return _LinearModel(
        x_mean=x_mean,
        x_std=x_std,
        active_mask=active_mask,
        y_mean=y_mean,
        y_std=y_std,
        beta_std=beta,
    )


def _quadratic_features(z: np.ndarray) -> np.ndarray:
    k = z.shape[0]
    feats: list[float] = [1.0]
    feats.extend(float(z[i]) for i in range(k))
    feats.extend(float(z[i] * z[i]) for i in range(k))
    for i in range(k):
        for j in range(i + 1, k):
            feats.append(float(z[i] * z[j]))
    return np.asarray(feats, dtype=float)


def _fit_ridge_quadratic(
    x_obs: np.ndarray,
    y_obs: np.ndarray,
    col_indices: tuple[int, ...],
    bounds: Sequence[tuple[float, float]],
) -> _QuadraticModel:
    sub = x_obs[:, list(col_indices)]
    lo = np.asarray([bounds[i][0] for i in col_indices], dtype=float)
    hi = np.asarray([bounds[i][1] for i in col_indices], dtype=float)
    mid = 0.5 * (lo + hi)
    half_range = np.maximum(0.5 * (hi - lo), 1e-6)
    z_mat = (sub - mid) / half_range
    phi = np.vstack([_quadratic_features(z_mat[row]) for row in range(z_mat.shape[0])])
    n_feat = phi.shape[1]
    reg = np.diag([0.0] + [_RIDGE_QUAD_ALPHA] * (n_feat - 1))
    a_mat = phi.T @ phi + reg
    b_vec = phi.T @ y_obs
    try:
        weights = np.linalg.solve(a_mat, b_vec)
    except np.linalg.LinAlgError:
        weights, _, _, _ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
    weights = np.where(np.isfinite(weights), weights, 0.0)
    return _QuadraticModel(
        col_indices=col_indices,
        mid=mid,
        half_range=half_range,
        weights=weights,
        y_fallback=float(np.mean(y_obs)),
    )


def _classify_effect_direction(
    sensitivity_by_target: dict[str, float],
    target_map: dict[str, _TargetMeta],
) -> str:
    pos_strength = 0.0
    neg_strength = 0.0
    for t_key, coef in sensitivity_by_target.items():
        meta = target_map.get(t_key)
        if meta is None or meta.direction == 0.0:
            continue
        aligned = coef * meta.direction * meta.weight
        if aligned >= 0.15 * meta.weight:
            pos_strength += aligned
        elif aligned <= -0.15 * meta.weight:
            neg_strength += abs(aligned)
    if pos_strength > 0.0 and neg_strength > 0.0:
        return "tradeoff"
    if pos_strength > 0.0:
        return "positive"
    if neg_strength > 0.0:
        return "negative"
    return "neutral"


def _single_desirability(pred: float, meta: _TargetMeta) -> float:
    y_min = min(meta.obs_values)
    y_max = max(meta.obs_values)
    op = meta.spec.op
    t_val = meta.target_val

    if meta.is_enum:
        if op in (">=", ">", "=="):
            if pred >= t_val:
                return 1.0
            span = max(t_val - 1.0, 1.0)
            return float(np.clip((pred - 1.0) / span, 0.01, 1.0))
        if op in ("<=", "<"):
            if pred <= t_val:
                return 1.0
            span = max(6.0 - t_val, 1.0)
            return float(np.clip((6.0 - pred) / span, 0.01, 1.0))
        return 1.0 if abs(pred - t_val) < 0.25 else float(np.clip(1.0 - abs(pred - t_val) / 4.0, 0.01, 1.0))

    obs_span = max(y_max - y_min, abs(t_val) * 0.1, 1.0)
    if op in (">=", ">"):
        if pred >= t_val:
            return 1.0
        lo = min(y_min, t_val - obs_span)
        return float(np.clip((pred - lo) / max(t_val - lo, _EPS), 0.01, 1.0))
    if op in ("<=", "<"):
        if pred <= t_val:
            return 1.0
        hi = max(y_max, t_val + obs_span)
        return float(np.clip((hi - pred) / max(hi - t_val, _EPS), 0.01, 1.0))
    if op == "range" and meta.target_upper is not None:
        t_hi = meta.target_upper
        if t_val <= pred <= t_hi:
            return 1.0
        if pred < t_val:
            lo = min(y_min, t_val - obs_span)
            return float(np.clip((pred - lo) / max(t_val - lo, _EPS), 0.01, 1.0))
        hi = max(y_max, t_hi + obs_span)
        return float(np.clip((hi - pred) / max(hi - t_hi, _EPS), 0.01, 1.0))
    tol = max(abs(t_val) * 0.15, obs_span)
    return float(np.clip(1.0 - abs(pred - t_val) / tol, 0.01, 1.0))


def _composite_desirability(
    x_row: np.ndarray,
    targets: Sequence[_TargetMeta],
    predictors: dict[str, _LinearModel | _QuadraticModel],
) -> float:
    if not targets:
        return 0.5
    weighted_log = 0.0
    total_w = 0.0
    for meta in targets:
        model = predictors.get(meta.target_key)
        if model is None:
            continue
        pred = model.predict(x_row)
        d = _single_desirability(pred, meta)
        w = meta.weight
        weighted_log += w * math.log(max(d, 1e-4))
        total_w += w
    if total_w <= _EPS:
        return 0.5
    score = math.exp(weighted_log / total_w)
    return _clean_float(float(np.clip(score, 0.0, 1.0)), 4)


def _select_method(
    n_runs_used: int,
    n_factors: int,
    requested: str | None,
) -> DoeMethod:
    if n_runs_used < 2 or n_factors == 0:
        return "insufficient_data"
    if requested is not None and requested in _VALID_METHODS:
        if requested == "rsm_ccd" and n_factors == 1:
            return "steepest_ascent"
        return requested  # type: ignore[return-value]
    if n_factors == 1:
        return "steepest_ascent"
    # Honest sample-size stratification: NEVER auto-select quadratic RSM on < 6 runs or n <= k.
    if n_runs_used < _MIN_SURROGATE_SAMPLES or n_runs_used <= n_factors:
        return "orthogonal_l8" if n_factors >= 4 else "orthogonal_l4"
    if 2 <= n_factors <= 3:
        return "rsm_ccd"
    return "orthogonal_l8"


def _confidence_level(
    n_runs_used: int,
    n_factors: int = 1,
    loocv_r2: float | None = None,
) -> Literal["low", "medium", "high"]:
    if n_runs_used < _MIN_SURROGATE_SAMPLES or n_runs_used <= n_factors:
        return "low"
    if loocv_r2 is None or not math.isfinite(loocv_r2):
        return "low"
    if n_runs_used >= max(10, 2 * n_factors + 2) and loocv_r2 >= _HIGH_CONF_LOOCV_R2:
        return "high"
    if loocv_r2 >= _MED_CONF_LOOCV_R2:
        return "medium"
    return "low"


def _build_blocker_profiles(
    snapshot: ProjectAnalysisSnapshot,
    blocker_codes: set[str],
    primary_unit: str | None,
    primary_matrix: str | None,
) -> tuple[list[dict[str, float]], list[tuple[str, float, set[float]]]]:
    """Return (blocker_run_settings, redline_additive_rules).

    Each redline rule is (material_name_lower, blocker_amount, safe_amounts_set).
    """

    primary_l = primary_unit.strip().lower() if primary_unit else None
    non_failed_amts: dict[tuple[str, str], set[float]] = {}
    for run in snapshot.runs:
        if run.overall_status in ("failed", "aborted"):
            continue
        if primary_unit is not None:
            norm_map, _status, _mat = _normalize_run_formulation(run, primary_unit)
            if norm_map is not None:
                for mat, amt in norm_map.items():
                    non_failed_amts.setdefault((mat.strip().lower(), primary_l or ""), set()).add(
                        round(float(amt), 4)
                    )
                continue
        for comp in run.formulation:
            key = (comp.material_name.strip().lower(), comp.amount_unit.strip().lower())
            non_failed_amts.setdefault(key, set()).add(round(float(comp.amount_value), 4))

    blocker_profiles: list[dict[str, float]] = []
    additive_rules: list[tuple[str, float, set[float]]] = []

    for run in snapshot.runs:
        if run.run_code not in blocker_codes:
            continue
        profile: dict[str, float] = {}
        matrix_names_lower = {
            c.material_name.strip().lower() for c in run.formulation if c.component_role == "matrix"
        }
        if primary_unit is not None:
            norm_map, _status, _mat = _normalize_run_formulation(run, primary_unit)
            if norm_map is not None:
                for mat, amt in norm_map.items():
                    mat_l = mat.strip().lower()
                    if not mat or mat == primary_matrix or mat_l in matrix_names_lower:
                        continue
                    profile[f"form:{mat}"] = float(amt)
                    safe_amts = non_failed_amts.get((mat_l, primary_l or ""), set())
                    if round(float(amt), 4) not in safe_amts:
                        additive_rules.append((mat_l, float(amt), safe_amts))
        else:
            for comp in run.formulation:
                mat = comp.material_name.strip()
                if not mat or mat == primary_matrix or comp.component_role == "matrix":
                    continue
                amt = float(comp.amount_value)
                profile[f"form:{mat}"] = amt
                unit_l = comp.amount_unit.strip().lower()
                safe_amts = non_failed_amts.get((mat.lower(), unit_l), set())
                if round(amt, 4) not in safe_amts:
                    additive_rules.append((mat.lower(), amt, safe_amts))
        for p in run.process_params:
            val = _parse_process_numeric(p.si_value, p.raw_value_str)
            if val is not None:
                profile[f"proc:{p.stage}.{p.param_name_std}"] = val
        if profile:
            blocker_profiles.append(profile)

    return blocker_profiles, additive_rules


def _avoids_blockers(
    factor_settings: dict[str, float],
    formulation_wt_pct: dict[str, float],
    blocker_profiles: Sequence[dict[str, float]],
    additive_rules: Sequence[tuple[str, float, set[float]]],
    factors: Sequence[_FactorMeta],
    baseline_form: dict[str, float] | None = None,
) -> bool:
    # Build unified formulation amount map so Rule 1 applies to both wt% and phr projects.
    proposed_amounts: dict[str, float] = {}
    if baseline_form:
        for mat_name, amt in baseline_form.items():
            proposed_amounts[mat_name.strip().lower()] = float(amt)
    for key, amt in factor_settings.items():
        if key.startswith("form:"):
            proposed_amounts[key[5:].strip().lower()] = float(amt)
    for mat_name, amt in formulation_wt_pct.items():
        proposed_amounts[mat_name.strip().lower()] = float(amt)

    # Rule 1: match advisor.py structured redline check so proposals stay warning-free.
    for mat_lower, blocker_amt, safe_amts in additive_rules:
        proposed_amt = proposed_amounts.get(mat_lower)
        if proposed_amt is None:
            continue
        if round(proposed_amt, 4) in safe_amts:
            continue
        if proposed_amt >= blocker_amt - _REDLINE_ADDITIVE_MARGIN:
            return False

    # Rule 2: avoid reproducing any failed blocker run's exact factor settings (5% tolerance).
    factor_map = {f.factor_key: f for f in factors}
    for profile in blocker_profiles:
        comparable = [k for k in factor_settings if k in profile]
        if not comparable:
            continue
        all_close = True
        for key in comparable:
            val = factor_settings[key]
            b_val = profile[key]
            tol = max(abs(b_val) * _BLOCKER_TOL_FRAC, 0.25 if factor_map[key].factor_kind == "formulation" else 1.0)
            if abs(val - b_val) > tol:
                all_close = False
                break
        if all_close:
            return False

    return True


def _safe_factor_levels(
    factors: Sequence[_FactorMeta],
    x_mat: np.ndarray,
    active_runs: Sequence[RunSummary],
    baseline_run: RunSummary | None,
    max_temp_c: float | None,
    additive_rules: Sequence[tuple[str, float, set[float]]],
    form_valid_indices: Sequence[int] | None = None,
) -> list[tuple[float, float, float]]:
    """Compute (low, mid, high) safe operating bounds per factor."""

    non_failed_indices = [
        i for i, r in enumerate(active_runs) if r.overall_status not in ("failed", "aborted")
    ]
    valid_form_set = set(form_valid_indices) if form_valid_indices is not None else None
    blocker_ceilings: dict[str, float] = {}
    for mat_lower, blocker_amt, safe_amts in additive_rules:
        safe_cap = blocker_amt - _REDLINE_ADDITIVE_MARGIN - 0.1
        if safe_amts and max(safe_amts) < blocker_amt:
            safe_cap = min(safe_cap, max(safe_amts))
        if safe_cap >= 0.0:
            prev = blocker_ceilings.get(mat_lower)
            blocker_ceilings[mat_lower] = safe_cap if prev is None else min(prev, safe_cap)

    baseline_idx: int | None = None
    if baseline_run is not None:
        for i, r in enumerate(active_runs):
            if r.run_code == baseline_run.run_code:
                baseline_idx = i
                break

    bounds: list[tuple[float, float, float]] = []
    for col_idx, meta in enumerate(factors):
        if meta.factor_kind == "formulation" and valid_form_set is not None and valid_form_set:
            obs_indices = sorted(valid_form_set)
            nf_indices = [i for i in non_failed_indices if i in valid_form_set]
        else:
            obs_indices = list(range(x_mat.shape[0]))
            nf_indices = non_failed_indices

        col = x_mat[:, col_idx]
        obs_col = col[obs_indices]
        obs_min = float(np.min(obs_col))
        obs_max = float(np.max(obs_col))
        lo = obs_min
        hi = obs_max

        if nf_indices:
            nf_vals = col[nf_indices]
            nf_min = float(np.min(nf_vals))
            nf_max = float(np.max(nf_vals))
            if nf_max < obs_max - _EPS:
                hi = nf_max
            if nf_min > obs_min + _EPS:
                lo = nf_min

        if meta.factor_kind == "formulation" and meta.material_name:
            ceil = blocker_ceilings.get(meta.material_name.strip().lower())
            if ceil is not None and hi > ceil:
                hi = max(lo, ceil)
            lo = max(0.0, lo)

        if meta.is_temp_c and max_temp_c is not None:
            max_native = _max_native_temp(max_temp_c, meta.unit)
            hi = min(hi, max_native)
            lo = min(lo, hi)

        if hi - lo <= _EPS:
            mid = _clean_float(lo, 2)
            bounds.append((mid, mid, mid))
            continue

        # Round gently: formulation additives to 0.5 or 0.1 steps? 2 decimals preserves precision.
        if baseline_idx is not None:
            base_val = float(col[baseline_idx])
            if lo < base_val < hi:
                mid = base_val
            else:
                mid = 0.5 * (lo + hi)
        else:
            mid = 0.5 * (lo + hi)

        bounds.append((_clean_float(lo, 2), _clean_float(mid, 2), _clean_float(hi, 2)))

    return bounds


def _build_candidate_recipe(
    x_row: np.ndarray,
    factors: Sequence[_FactorMeta],
    primary_unit: str | None,
    primary_matrix: str | None,
    baseline_form: dict[str, float],
    baseline_proc: dict[str, float],
    max_temp_c: float | None,
) -> tuple[dict[str, float], dict[str, float], dict[str, float], bool, bool] | None:
    """Return (factor_settings, formulation_wt_pct, process_settings, wt_sum_ok, feasible)."""

    factor_settings: dict[str, float] = {}
    form_values = dict(baseline_form)
    proc_values = dict(baseline_proc)

    for idx, meta in enumerate(factors):
        val = _clean_float(float(x_row[idx]), 2)
        if not math.isfinite(val):
            return None
        if meta.factor_kind == "formulation":
            if val < 0.0:
                return None
            if meta.material_name:
                form_values[meta.material_name] = val
        else:
            if meta.is_temp_c and max_temp_c is not None:
                temp_c = _to_celsius(val, meta.unit)
                if temp_c is not None and temp_c > max_temp_c + 1e-6:
                    return None
            if meta.process_key:
                proc_values[meta.process_key] = val
        factor_settings[meta.factor_key] = val

    formulation_wt_pct: dict[str, float] = {}
    wt_sum_ok = True
    if primary_unit == "wt%" and primary_matrix is not None:
        non_matrix_sum = 0.0
        for mat in sorted(form_values):
            if mat == primary_matrix:
                continue
            v = _clean_float(form_values[mat], 2)
            if v < 0.0:
                return None
            if v > 0.0 or mat in {f.material_name for f in factors if f.material_name}:
                formulation_wt_pct[mat] = v
                non_matrix_sum += v
        matrix_val = _clean_float(100.0 - non_matrix_sum, 2)
        if matrix_val < _MIN_MATRIX_WT_PCT:
            return None
        # Put primary matrix first for readability.
        ordered_wt: dict[str, float] = {primary_matrix: matrix_val}
        for mat in sorted(formulation_wt_pct):
            ordered_wt[mat] = formulation_wt_pct[mat]
        formulation_wt_pct = ordered_wt
        wt_sum_ok = abs(sum(formulation_wt_pct.values()) - 100.0) <= _WT_SUM_TOL
        if not wt_sum_ok:
            return None

    # Clean process settings (include active process factors, sorted).
    process_settings = {k: _clean_float(v, 2) for k, v in sorted(proc_values.items())}
    return factor_settings, formulation_wt_pct, process_settings, wt_sum_ok, True


def _generate_design_points(
    selected_method: DoeMethod,
    factors: Sequence[_FactorMeta],
    level_bounds: Sequence[tuple[float, float, float]],
    active_runs: Sequence[RunSummary],
    x_mat: np.ndarray,
    baseline_run: RunSummary | None,
    sensitivity_by_factor: Sequence[dict[str, float]],
    targets: Sequence[_TargetMeta],
    linear_models: dict[str, _LinearModel],
) -> tuple[list[tuple[np.ndarray, str]], dict[str, _LinearModel | _QuadraticModel], list[str]]:
    n_factors = len(factors)
    notes: list[str] = []
    predictors: dict[str, _LinearModel | _QuadraticModel] = dict(linear_models)
    raw_points: list[tuple[np.ndarray, str]] = []

    base_vec = np.asarray([b[1] for b in level_bounds], dtype=float)
    if baseline_run is not None:
        for i, r in enumerate(active_runs):
            if r.run_code == baseline_run.run_code:
                base_vec = np.asarray(x_mat[i], dtype=float).copy()
                break
    # Clamp every baseline entry into safe level bounds so held-constant factors
    # (e.g. non-top-3 high-temp factors in rsm_ccd) never drop all candidates.
    for pos in range(n_factors):
        lo, _mid, hi = level_bounds[pos]
        base_vec[pos] = _clean_float(float(np.clip(base_vec[pos], lo, hi)), 2)

    if selected_method == "rsm_ccd":
        # Pick up to 3 most influential factors for quadratic RSM.
        if n_factors <= 3:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:3]))
            notes.append(
                "Active factor count exceeds 3; quadratic RSM focused on top-3 sensitive factors: "
                + ", ".join(factors[i].label for i in col_indices)
            )
        fit_bounds = [(b[0], b[2]) for b in level_bounds]
        for meta in targets:
            obs_idx = list(meta.obs_indices)
            obs_y = np.asarray(meta.obs_values, dtype=float)
            predictors[meta.target_key] = _fit_ridge_quadratic(
                x_mat[obs_idx], obs_y, col_indices, fit_bounds
            )

        k = len(col_indices)
        grid_levels = (-1.0, -0.5, 0.0, 0.5, 1.0) if k == 2 else (-1.0, 0.0, 1.0)
        for combo in itertools.product(grid_levels, repeat=k):
            vec = base_vec.copy()
            is_center = all(abs(c) < _EPS for c in combo)
            is_axial = sum(1 for c in combo if abs(c) > _EPS) == 1
            for pos, c in zip(col_indices, combo, strict=True):
                lo, _mid, hi = level_bounds[pos]
                mid = 0.5 * (lo + hi)
                half = 0.5 * (hi - lo)
                vec[pos] = _clean_float(mid + c * half, 2)
            tag = "rsm_center" if is_center else ("rsm_axial" if is_axial else "rsm_grid")
            raw_points.append((vec, tag))

    elif selected_method == "steepest_ascent":
        lo, mid, hi = level_bounds[0]
        span = hi - lo
        fractions = (0.25, 0.5, 0.75, 0.15, 0.85, 0.0, 1.0)
        for frac in fractions:
            vec = base_vec.copy()
            vec[0] = _clean_float(lo + frac * span, 2)
            raw_points.append((vec, "steepest_ascent"))
        if span <= _EPS:
            vec = base_vec.copy()
            vec[0] = _clean_float(mid, 2)
            raw_points.append((vec, "steepest_ascent"))
        notes.append("Single active factor detected; generated bracketed interior step candidates.")

    elif selected_method == "orthogonal_l9":
        if n_factors <= 4:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:4]))
            notes.append(
                "Taguchi L9 supports up to 4 factors; remaining factors held at baseline."
            )
        for row in _ORTHOGONAL_L9:
            vec = base_vec.copy()
            for pos, f_idx in enumerate(col_indices):
                lo, mid, hi = level_bounds[f_idx]
                lvl = (lo, mid, hi)[row[pos]]
                vec[f_idx] = _clean_float(lvl, 2)
            raw_points.append((vec, "orthogonal_l9"))

    elif selected_method == "orthogonal_l8":
        if n_factors <= 7:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:7]))
            notes.append(
                "Taguchi L8 supports up to 7 factors; remaining factors held at baseline."
            )
        for row in _ORTHOGONAL_L8:
            vec = base_vec.copy()
            for pos, f_idx in enumerate(col_indices):
                lo, _mid, hi = level_bounds[f_idx]
                lvl = (lo, hi)[row[pos]]
                vec[f_idx] = _clean_float(lvl, 2)
            raw_points.append((vec, "orthogonal_l8"))

    else:  # orthogonal_l4
        if n_factors <= 3:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:3]))
            notes.append(
                "Taguchi L4 supports up to 3 factors; remaining factors held at baseline."
            )
        for row in _ORTHOGONAL_L4:
            vec = base_vec.copy()
            for pos, f_idx in enumerate(col_indices):
                lo, _mid, hi = level_bounds[f_idx]
                lvl = (lo, hi)[row[pos]]
                vec[f_idx] = _clean_float(lvl, 2)
            raw_points.append((vec, "orthogonal_l4"))

    return raw_points, predictors, notes


def _coded_distance(
    a: dict[str, float],
    b: dict[str, float],
    factors: Sequence[_FactorMeta],
    bounds: Sequence[tuple[float, float, float]],
) -> float:
    sq = 0.0
    for f, (lo, _mid, hi) in zip(factors, bounds, strict=True):
        span = max(hi - lo, _EPS)
        diff = (a.get(f.factor_key, 0.0) - b.get(f.factor_key, 0.0)) / span
        sq += diff * diff
    return math.sqrt(sq / max(len(factors), 1))


def _gp_prob_feasible(mu: float, std: float, meta: _TargetMeta) -> float:
    sigma = max(float(std), 1e-6)
    op = meta.spec.op
    t_val = meta.target_val
    if op in (">=", ">"):
        return _std_norm_cdf((mu - t_val) / sigma)
    if op in ("<=", "<"):
        return _std_norm_cdf((t_val - mu) / sigma)
    if op == "range" and meta.target_upper is not None:
        return max(
            0.0,
            _std_norm_cdf((meta.target_upper - mu) / sigma) - _std_norm_cdf((t_val - mu) / sigma),
        )
    obs_span = max(max(meta.obs_values) - min(meta.obs_values), abs(t_val) * 0.05, 1e-3)
    half_tol = max(abs(t_val) * 0.05, 0.1 * obs_span)
    return max(
        0.0,
        _std_norm_cdf((t_val + half_tol - mu) / sigma) - _std_norm_cdf((t_val - half_tol - mu) / sigma),
    )


def _gp_expected_improvement(mu: float, std: float, best_y: float, direction: float, xi: float) -> float:
    if direction == 0.0:
        return 0.0
    sigma = max(float(std), 0.0)
    imp = (mu - best_y - xi) if direction > 0.0 else (best_y - mu - xi)
    if sigma <= 1e-9:
        return max(imp, 0.0)
    z = imp / sigma
    ei = imp * _std_norm_cdf(z) + sigma * _std_norm_pdf(z)
    return max(ei, 0.0)


def _score_gp_mobo_pool(
    x_pool: np.ndarray,
    targets: Sequence[_TargetMeta],
    gp_models: dict[str, Matern52GaussianProcess],
    ordinal_models: dict[str, OrdinalCumulativeLogistic],
) -> np.ndarray:
    """Compute constrained multi-objective Bayesian optimization scores in ``[0, 1]``."""

    m = x_pool.shape[0]
    if m == 0:
        return np.zeros(0, dtype=float)
    if not targets:
        return np.full(m, 0.5, dtype=float)

    log_pof = np.zeros(m, dtype=float)
    ei_weighted = np.zeros(m, dtype=float)
    unc_weighted = np.zeros(m, dtype=float)
    ei_weight_sum = 0.0
    unc_weight_sum = 0.0
    modeled_targets = 0

    for meta in targets:
        w = meta.weight
        if meta.is_enum:
            ord_model = ordinal_models.get(meta.target_key)
            if ord_model is None:
                continue
            target_rank_0 = round(meta.target_val) - 1
            probs = np.asarray(
                [
                    ord_model.predict_feasibility(x_pool[i], meta.spec.op, target_rank_0)
                    for i in range(m)
                ],
                dtype=float,
            )
            log_pof += np.log(np.clip(probs, 1e-12, 1.0))
            modeled_targets += 1
            continue

        gp = gp_models.get(meta.target_key)
        if gp is None:
            continue
        modeled_targets += 1
        # Use observation std (include_noise=True) for feasibility probability, and latent std
        # (include_noise=False) for Expected Improvement so high observation noise never prevents
        # EI from vanishing at already-observed points.
        try:
            mu_arr, std_obs_arr = gp.predict(x_pool, return_std=True, include_noise=True)
            _mu_lat, std_lat_arr = gp.predict(x_pool, return_std=True, include_noise=False)
        except TypeError:
            mu_arr, std_obs_arr = gp.predict(x_pool, return_std=True)
            std_lat_arr = std_obs_arr
        obs_y = np.asarray(meta.obs_values, dtype=float)
        y_span = max(float(np.std(obs_y)), 1e-6)
        xi = 0.01 * y_span

        target_pof = np.asarray(
            [_gp_prob_feasible(float(mu_arr[i]), float(std_obs_arr[i]), meta) for i in range(m)],
            dtype=float,
        )
        log_pof += np.log(np.clip(target_pof, 1e-12, 1.0))

        if meta.direction != 0.0:
            best_y = float(np.max(obs_y)) if meta.direction > 0.0 else float(np.min(obs_y))
            raw_ei = np.asarray(
                [
                    _gp_expected_improvement(float(mu_arr[i]), float(std_lat_arr[i]), best_y, meta.direction, xi)
                    for i in range(m)
                ],
                dtype=float,
            )
            ei_max = float(np.max(raw_ei))
            norm_ei = raw_ei / ei_max if ei_max > 1e-12 else np.zeros(m, dtype=float)
            ei_weighted += w * norm_ei
            ei_weight_sum += w

        std_max = float(np.max(std_lat_arr))
        if std_max > 1e-12:
            unc_weighted += w * (std_lat_arr / std_max)
            unc_weight_sum += w

    mean_ei = ei_weighted / ei_weight_sum if ei_weight_sum > _EPS else np.zeros(m, dtype=float)
    mean_unc = unc_weighted / unc_weight_sum if unc_weight_sum > _EPS else np.zeros(m, dtype=float)

    # Accumulate true joint feasibility probability in log space (no 1/n_targets root distortion).
    # Any single-constraint-violating candidate receives a collapsed joint_pof and strictly ranks
    # below reasonable feasible candidates, while a tiny monotonic tie-breaker keeps all-infeasible
    # pools ordered by proximity to the feasible region.
    n_eff = max(1, modeled_targets)
    joint_pof = np.exp(log_pof)
    if ei_weight_sum > _EPS:
        acq = joint_pof * (0.65 + 0.35 * mean_ei + _GP_EXPLORATION_BETA * mean_unc)
    else:
        acq = joint_pof * (1.0 + _GP_EXPLORATION_BETA * mean_unc)
    tie_break = 1e-5 * np.exp(log_pof / float(n_eff))
    return np.clip(acq + tie_break, 0.0, 1.0)


def _generate_scheffe_and_process_pool(
    factors: Sequence[_FactorMeta],
    level_bounds: Sequence[tuple[float, float, float]],
    primary_unit: str | None,
    primary_matrix: str | None,
    baseline_form: dict[str, float],
    baseline_proc: dict[str, float],
    additive_rules: Sequence[tuple[str, float, set[float]]],
    active_runs: Sequence[RunSummary],
    valid_form_indices: Sequence[int],
    max_temp_c: float | None,
    n_extra: int = 72,
) -> tuple[list[tuple[np.ndarray, str]], bool]:
    """Generate Scheffé mixture candidates paired with deterministic Halton process coordinates."""

    form_factors = [(i, f) for i, f in enumerate(factors) if f.factor_kind == "formulation" and f.material_name]
    is_scheffe = (
        primary_unit == "wt%"
        and primary_matrix is not None
        and len(form_factors) >= 2
    )
    if not is_scheffe or primary_matrix is None:
        return [], False

    varying_mats = [f.material_name for _i, f in form_factors if f.material_name]
    fixed_mats: dict[str, float] = {}
    for mat, amt in baseline_form.items():
        if mat == primary_matrix or mat in varying_mats:
            continue
        fixed_mats[mat] = _clean_float(float(amt), 2)

    mix_names = [primary_matrix, *varying_mats]
    mix_bounds: dict[str, tuple[float, float]] = {}

    # Derive matrix observed min/max across valid wt% runs, floored at _MIN_MATRIX_WT_PCT.
    matrix_obs: list[float] = []
    for i in valid_form_indices:
        run = active_runs[i]
        norm_map, _st, _m = _normalize_run_formulation(run, "wt%")
        if norm_map is not None and primary_matrix in norm_map:
            matrix_obs.append(float(norm_map[primary_matrix]))
    mat_budget = max(_MIN_MATRIX_WT_PCT, 100.0 - sum(fixed_mats.values()))
    if matrix_obs:
        m_lo = max(_MIN_MATRIX_WT_PCT, min(matrix_obs) - 5.0)
        m_hi = min(mat_budget, max(matrix_obs) + 5.0)
        if m_lo > m_hi:
            m_lo = _MIN_MATRIX_WT_PCT
            m_hi = mat_budget
    else:
        m_lo = _MIN_MATRIX_WT_PCT
        m_hi = mat_budget
    mix_bounds[primary_matrix] = (m_lo, m_hi)

    redline_max: dict[str, float] = {}
    for mat_lower, blocker_amt, safe_amts in additive_rules:
        safe_cap = blocker_amt - _REDLINE_ADDITIVE_MARGIN - 0.1
        if safe_amts and max(safe_amts) < blocker_amt:
            safe_cap = min(safe_cap, max(safe_amts))
        for _idx, f in form_factors:
            if f.material_name and f.material_name.strip().lower() == mat_lower and safe_cap >= 0.0:
                redline_max[f.material_name] = min(redline_max.get(f.material_name, safe_cap), safe_cap)

    for idx, f in form_factors:
        assert f.material_name is not None
        lo, _mid, hi = level_bounds[idx]
        mix_bounds[f.material_name] = (lo, hi)

    mix_recipes = generate_scheffe_mixture_candidates(
        mix_names,
        mix_bounds,
        fixed_components=fixed_mats,
        redline_max=redline_max,
        n_extra=n_extra,
        total_wt_pct=100.0,
    )
    if not mix_recipes:
        return [], False

    proc_factors = [(i, f) for i, f in enumerate(factors) if f.factor_kind == "process"]
    pool: list[tuple[np.ndarray, str]] = []
    for r_idx, recipe in enumerate(mix_recipes):
        vec = np.asarray([b[1] for b in level_bounds], dtype=float)
        for idx, f in form_factors:
            assert f.material_name is not None
            vec[idx] = float(recipe[f.material_name])
        for p_pos, (idx, f) in enumerate(proc_factors):
            lo, _mid, hi = level_bounds[idx]
            if hi - lo <= _EPS:
                vec[idx] = _clean_float(lo, 2)
            else:
                h = _halton_value(r_idx + 1, _HALTON_PRIMES[p_pos % len(_HALTON_PRIMES)])
                val = lo + h * (hi - lo)
                if f.is_temp_c and max_temp_c is not None:
                    val = min(val, _max_native_temp(max_temp_c, f.unit))
                vec[idx] = _clean_float(val, 2)
        pool.append((vec, "scheffe_gp_mobo"))

    return pool, True


def _generate_halton_pool(
    factors: Sequence[_FactorMeta],
    level_bounds: Sequence[tuple[float, float, float]],
    n_samples: int = 80,
) -> list[tuple[np.ndarray, str]]:
    k = len(factors)
    pts: list[tuple[np.ndarray, str]] = []
    for s in range(1, n_samples + 1):
        vec = np.empty(k, dtype=float)
        for j in range(k):
            lo, _mid, hi = level_bounds[j]
            h = _halton_value(s, _HALTON_PRIMES[j % len(_HALTON_PRIMES)])
            vec[j] = _clean_float(lo + h * (hi - lo), 2)
        pts.append((vec, "gp_matern52_mobo"))
    return pts


def _build_rationale(
    strategy: str,
    factor_settings: dict[str, float],
    factors: Sequence[_FactorMeta],
    has_blockers: bool,
    avoids_blockers: bool,
    baseline_code: str | None,
) -> str:
    parts: list[str] = []
    if strategy == "scheffe_gp_mobo":
        parts.append("Scheffé 混料设计 + Matérn 5/2 GP-MOBO 约束采集函数寻优候选点")
    elif strategy == "gp_matern52_mobo":
        parts.append("Matérn 5/2 GP-MOBO 约束多目标贝叶斯寻优候选点")
    elif strategy.startswith("rsm"):
        parts.append("二次响应面（RSM）网格寻优候选点")
    elif strategy == "orthogonal_l9":
        parts.append("Taguchi L9 正交三水平组合")
    elif strategy == "orthogonal_l8":
        parts.append("Taguchi L8 正交二水平组合")
    elif strategy == "orthogonal_l4":
        parts.append("Taguchi L4 正交二水平组合")
    else:
        parts.append("单因素区间插值探索点")

    if baseline_code:
        parts.append(f"锚定基准 {baseline_code}")

    if factors:
        top_labels = ", ".join(
            f"{f.label}={_fmt_num(factor_settings.get(f.factor_key, 0.0))}"
            for f in factors[:3]
        )
        parts.append(f"主要设定: {top_labels}")

    if has_blockers:
        parts.append("避开历史 blocker 红线" if avoids_blockers else "接近历史 blocker 需谨慎核查")

    return "；".join(parts) + "（[课题内推]）。"


def generate_doe_recommendation(
    snapshot: ProjectAnalysisSnapshot,
    *,
    method: str | None = None,
    max_candidates: int = 4,
) -> DoeRecommendation:
    """Generate deterministic statistical DoE factor summaries and candidate runs."""

    clamped_max = max(1, min(8, int(max_candidates)))
    active_runs = sorted(
        (r for r in snapshot.runs if r.overall_status != "aborted"),
        key=lambda r: (r.run_date or "", r.run_code),
    )
    n_runs_used = len(active_runs)
    confidence = _confidence_level(n_runs_used)

    if n_runs_used < 2:
        return DoeRecommendation(
            method="insufficient_data",
            confidence="low",
            n_runs_used=n_runs_used,
            active_factors=[],
            candidates=[],
            notes=[
                "至少需要 2 组非中止（non-aborted）实验数据才能估算敏感度并生成 DoE 候选方案。"
            ],
            surrogate_model="heuristic_screening",
            uncertainty_tier="low",
        )

    baseline_run = _select_baseline_run(snapshot, active_runs)
    primary_unit = _detect_primary_formulation_unit(active_runs)
    primary_matrix, median_form, per_run_form, ordered_materials, form_notes = (
        _extract_matrix_and_formulation(active_runs, primary_unit)
    )

    factors, x_mat, baseline_form, baseline_proc, _proc_defaults, proc_units = (
        _extract_factors_and_matrix(
            active_runs,
            baseline_run,
            primary_unit,
            primary_matrix,
            median_form,
            per_run_form,
            ordered_materials,
        )
    )

    if not factors:
        return DoeRecommendation(
            method="insufficient_data",
            confidence="low",
            n_runs_used=n_runs_used,
            active_factors=[],
            candidates=[],
            notes=[
                *form_notes,
                "当前历史实验中未检测到具有方差的可控配方或工艺数值变量，无法生成 DoE 矩阵。",
            ],
            surrogate_model="heuristic_screening",
            uncertainty_tier="low",
        )

    valid_form_indices = [i for i, m in enumerate(per_run_form) if m is not None]
    has_form_factors = any(f.factor_kind == "formulation" for f in factors)
    raw_targets = _extract_targets(snapshot, active_runs)
    targets: list[_TargetMeta] = []
    for meta in raw_targets:
        if has_form_factors and len(valid_form_indices) < len(active_runs):
            valid_set = set(valid_form_indices)
            kept = [
                (idx, val)
                for idx, val in zip(meta.obs_indices, meta.obs_values, strict=True)
                if idx in valid_set
            ]
            if len(kept) >= 2:
                targets.append(
                    _TargetMeta(
                        target_key=meta.target_key,
                        spec=meta.spec,
                        is_enum=meta.is_enum,
                        direction=meta.direction,
                        target_val=meta.target_val,
                        target_upper=meta.target_upper,
                        weight=meta.weight,
                        obs_indices=tuple(item[0] for item in kept),
                        obs_values=tuple(item[1] for item in kept),
                    )
                )
            continue
        targets.append(meta)
    target_map = {t.target_key: t for t in targets}

    # Fit Ridge-regularized standardized linear models per target.
    linear_models: dict[str, _LinearModel] = {}
    sensitivity_by_factor: list[dict[str, float]] = [{} for _ in factors]

    for meta in targets:
        obs_idx = list(meta.obs_indices)
        obs_y = np.asarray(meta.obs_values, dtype=float)
        model = _fit_ridge_linear(x_mat[obs_idx], obs_y)
        linear_models[meta.target_key] = model

        active_positions = np.flatnonzero(model.active_mask)
        for col_idx in range(len(factors)):
            if model.active_mask[col_idx]:
                pos = int(np.searchsorted(active_positions, col_idx))
                coef = _clean_float(float(model.beta_std[pos]), 4)
            else:
                coef = 0.0
            sensitivity_by_factor[col_idx][meta.target_key] = coef

    baseline_idx: int | None = None
    if baseline_run is not None:
        for i, r in enumerate(active_runs):
            if r.run_code == baseline_run.run_code:
                baseline_idx = i
                break

    active_factor_summaries: list[DoeFactorSummary] = []
    for col_idx, meta in enumerate(factors):
        col = x_mat[:, col_idx]
        obs_col = (
            col[valid_form_indices]
            if meta.factor_kind == "formulation" and valid_form_indices
            else col
        )
        if baseline_idx is not None and (
            meta.factor_kind != "formulation" or baseline_idx in valid_form_indices
        ):
            best_val = _clean_float(float(col[baseline_idx]), 2)
        else:
            best_val = None
        sens = sensitivity_by_factor[col_idx]
        direction = _classify_effect_direction(sens, target_map)
        active_factor_summaries.append(
            DoeFactorSummary(
                factor_key=meta.factor_key,
                factor_kind=meta.factor_kind,
                label=meta.label,
                unit=meta.unit,
                observed_min=_clean_float(float(np.min(obs_col)), 2),
                observed_max=_clean_float(float(np.max(obs_col)), 2),
                best_run_value=best_val,
                sensitivity_by_target=sens,
                effect_direction=direction,
            )
        )

    blocker_codes = _blocker_run_codes(snapshot)
    has_blockers = bool(blocker_codes)
    blocker_profiles, additive_rules = _build_blocker_profiles(
        snapshot, blocker_codes, primary_unit, primary_matrix
    )
    max_temp_c = _extract_temp_limit(snapshot)

    notes: list[str] = list(form_notes)
    # Clamp non-varying (and baseline) temperature parameters against max_temp_c.
    active_factor_keys = {f.factor_key for f in factors}
    if max_temp_c is not None:
        for pkey, raw_val in list(baseline_proc.items()):
            unit = proc_units.get(pkey, "")
            param_name = pkey.split(".", 1)[1] if "." in pkey else pkey
            if not _is_temp_param(param_name, unit):
                continue
            temp_c = _to_celsius(raw_val, unit)
            if temp_c is not None and temp_c > max_temp_c + 1e-6:
                clamped = _max_native_temp(max_temp_c, unit)
                baseline_proc[pkey] = clamped
                if f"proc:{pkey}" not in active_factor_keys:
                    unit_sfx = f" {unit}" if unit else ""
                    notes.append(
                        f"已将恒定超温参数 `{pkey}` 从 {_fmt_num(raw_val)}{unit_sfx} 钳位至 "
                        f"{_fmt_num(clamped)}{unit_sfx}（≤ {_fmt_num(max_temp_c)} °C）。"
                    )

    selected_method = _select_method(n_runs_used, len(factors), method)
    level_bounds = _safe_factor_levels(
        factors,
        x_mat,
        active_runs,
        baseline_run,
        max_temp_c,
        additive_rules,
        form_valid_indices=valid_form_indices,
    )

    is_small_sample = n_runs_used < _MIN_SURROGATE_SAMPLES or n_runs_used <= len(factors)
    if is_small_sample:
        notes.append(
            f"样本量较小（n={n_runs_used}, k={len(factors)}），"
            "不拟合 10 参数二次 RSM 或复杂 GP 代理模型，改用 heuristic_screening / 正交筛选（confidence=low）；"
            "小样本下敏感度系数仅作方向性参考。"
        )
    if max_temp_c is not None:
        notes.append(f"已应用温度上限硬约束：不超过 {_fmt_num(max_temp_c)} °C。")
    if has_blockers:
        codes_str = ", ".join(sorted(blocker_codes))
        notes.append(f"已对历史 blocker 失败轮次（{codes_str}）执行回避过滤。")
    if not targets:
        notes.append("未找到可量化目标（>=2 组观测值），合意度评分默认按 0.50 中性排序。")

    # Never fit 10-param quadratic RSM on small samples even if requested.
    effective_design_method: DoeMethod = selected_method
    if is_small_sample and selected_method == "rsm_ccd":
        effective_design_method = "orthogonal_l8" if len(factors) >= 4 else "orthogonal_l4"
        notes.append("样本量不足（n < 6 或 n <= k），已阻止二次 RSM 过拟合，回退至正交筛选设计。")

    raw_points, predictors, design_notes = _generate_design_points(
        effective_design_method,
        factors,
        level_bounds,
        active_runs,
        x_mat,
        baseline_run,
        sensitivity_by_factor,
        targets,
        linear_models,
    )
    notes.extend(design_notes)

    surrogate_model = "heuristic_screening" if is_small_sample else "gp_matern52_mobo"
    gp_models: dict[str, Matern52GaussianProcess] = {}
    ordinal_models: dict[str, OrdinalCumulativeLogistic] = {}
    ul94_modeling: str | None = None
    agg_loocv_r2: float | None = None
    agg_loocv_rmse: float | None = None

    # Fit Ordinal Cumulative Logistic for UL94 only when sample size satisfies
    # the same gate as continuous GP (never overfit multi-parameter ordinal model
    # on small samples like n=3, k=5).
    for meta in targets:
        if meta.is_enum:
            obs_idx = list(meta.obs_indices)
            if (
                is_small_sample
                or len(obs_idx) < _MIN_SURROGATE_SAMPLES
                or len(obs_idx) <= len(factors)
            ):
                if ul94_modeling is None:
                    ul94_modeling = "insufficient_samples"
                notes.append(
                    f"枚举目标 `{meta.target_key}` 有效实测样本数不足"
                    f"（n={len(obs_idx)}, k={len(factors)}），已跳过 OrdinalCumulativeLogistic 拟合以避免过拟合。"
                )
                continue
            # _UL94_RANK is 1..6 -> map to ordinal 0..5 (HB..5VA).
            obs_ranks = np.asarray([round(v) - 1 for v in meta.obs_values], dtype=int)
            ord_clf = OrdinalCumulativeLogistic(n_classes=len(_UL94_ORDINAL_ORDER)).fit(
                x_mat[obs_idx], obs_ranks
            )
            ordinal_models[meta.target_key] = ord_clf
            ul94_modeling = "ordinal_cumulative_logistic"

    min_loocv_r2: float | None = None
    if not is_small_sample:
        form_col_indices = [i for i, f in enumerate(factors) if f.factor_kind == "formulation"]
        proc_col_indices = [i for i, f in enumerate(factors) if f.factor_kind == "process"]
        base_fp_pairs = [
            (fi, pi) for fi in form_col_indices for pi in proc_col_indices
        ]
        r2_weighted = 0.0
        r2_w_sum = 0.0
        r2_values: list[float] = []
        rmse_weighted = 0.0
        rmse_w_sum = 0.0
        used_fp_interactions = False
        for meta in targets:
            if meta.is_enum:
                continue
            obs_idx = list(meta.obs_indices)
            obs_y = np.asarray(meta.obs_values, dtype=float)
            # Per-target sample gate: never fit a GP on < 6 (or <= k) measured points
            # just because total n_runs_used includes pending_test runs.
            if len(obs_y) < _MIN_SURROGATE_SAMPLES or len(obs_y) <= len(factors):
                notes.append(
                    f"目标 `{meta.target_key}` 有效实测样本数不足（n={len(obs_y)}, k={len(factors)}），已跳过 GP 拟合。"
                )
                continue
            # Include bounded formulation × process cross-terms when both factor kinds exist
            # and sample size supports extra dimensions without over-parameterization.
            max_pairs = max(0, min(6, len(obs_y) - len(factors) - 2))
            fp_pairs = tuple(base_fp_pairs[:max_pairs]) if base_fp_pairs and max_pairs > 0 else ()
            if fp_pairs:
                used_fp_interactions = True
                gp = Matern52GaussianProcess(interaction_pairs=fp_pairs).fit(x_mat[obs_idx], obs_y)
            else:
                gp = Matern52GaussianProcess().fit(x_mat[obs_idx], obs_y)
            gp_models[meta.target_key] = gp
            if gp.loocv_r2_ is not None and math.isfinite(gp.loocv_r2_):
                r2_weighted += meta.weight * gp.loocv_r2_
                r2_w_sum += meta.weight
                r2_values.append(gp.loocv_r2_)
            if gp.loocv_rmse_ is not None and math.isfinite(gp.loocv_rmse_):
                rmse_weighted += meta.weight * gp.loocv_rmse_
                rmse_w_sum += meta.weight
        if used_fp_interactions:
            notes.append("已在 GP 代理模型中显式引入配方×工艺交互特征项（formulation × process）。")

        if r2_w_sum > _EPS:
            agg_loocv_r2 = _clean_float(r2_weighted / r2_w_sum, 4)
        if r2_values:
            min_loocv_r2 = _clean_float(min(r2_values), 4)
        if rmse_w_sum > _EPS:
            agg_loocv_rmse = _clean_float(rmse_weighted / rmse_w_sum, 4)

        scheffe_pool, used_scheffe = _generate_scheffe_and_process_pool(
            factors,
            level_bounds,
            primary_unit,
            primary_matrix,
            baseline_form,
            baseline_proc,
            additive_rules,
            active_runs,
            valid_form_indices,
            max_temp_c,
        )
        if used_scheffe:
            surrogate_model = "scheffe_gp_mobo"
            raw_points = [*raw_points, *scheffe_pool]
        elif gp_models or ordinal_models:
            raw_points = [*raw_points, *_generate_halton_pool(factors, level_bounds, n_samples=72)]

        confidence = _confidence_level(n_runs_used, len(factors), min_loocv_r2)
        if confidence == "low":
            notes.append(
                "最弱目标 LOOCV 交叉验证拟合度偏低或缺少连续目标（confidence=low），"
                "建议优先执行探索性实验以补充数据。"
            )
    else:
        confidence = "low"

    uncertainty_tier: Literal["low", "medium", "high"] = confidence

    scored_candidates: list[tuple[tuple[object, ...], DoeCandidateRun]] = []
    seen_sigs: set[tuple[float, ...]] = set()
    valid_recipes: list[
        tuple[dict[str, float], dict[str, float], dict[str, float], bool, bool, str, tuple[float, ...]]
    ] = []

    for vec, strategy in raw_points:
        recipe = _build_candidate_recipe(
            vec,
            factors,
            primary_unit,
            primary_matrix,
            baseline_form,
            baseline_proc,
            max_temp_c,
        )
        if recipe is None:
            continue
        factor_settings, formulation_wt_pct, process_settings, wt_sum_ok, _feasible = recipe
        sig = tuple(round(factor_settings[f.factor_key], 3) for f in factors)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        avoids = _avoids_blockers(
            factor_settings,
            formulation_wt_pct,
            blocker_profiles,
            additive_rules,
            factors,
            baseline_form=baseline_form,
        )
        valid_recipes.append(
            (factor_settings, formulation_wt_pct, process_settings, wt_sum_ok, avoids, strategy, sig)
        )

    use_gp_mobo = (not is_small_sample) and bool(gp_models or ordinal_models) and bool(valid_recipes)
    gp_scores: np.ndarray | None = None
    if use_gp_mobo:
        x_pool = np.vstack(
            [
                np.asarray([item[0][f.factor_key] for f in factors], dtype=float)
                for item in valid_recipes
            ]
        )
        gp_scores = _score_gp_mobo_pool(x_pool, targets, gp_models, ordinal_models)

    for idx_rec, (
        factor_settings,
        formulation_wt_pct,
        process_settings,
        wt_sum_ok,
        avoids,
        strategy,
        sig,
    ) in enumerate(valid_recipes):
        if gp_scores is not None:
            desirability = _clean_float(float(gp_scores[idx_rec]), 4)
        else:
            score_vec = np.asarray([factor_settings[f.factor_key] for f in factors], dtype=float)
            # Never regress ordinal UL94 linearly: exclude enum targets from continuous predictors.
            cont_targets = [m for m in targets if not m.is_enum]
            if cont_targets and ordinal_models:
                cont_score = _composite_desirability(score_vec, cont_targets, predictors)
                ord_probs = [
                    ordinal_models[m.target_key].predict_feasibility(
                        score_vec, m.spec.op, round(m.target_val) - 1
                    )
                    for m in targets
                    if m.is_enum and m.target_key in ordinal_models
                ]
                ord_factor = float(np.mean(ord_probs)) if ord_probs else 1.0
                desirability = _clean_float(
                    float(np.clip(0.6 * cont_score + 0.4 * ord_factor, 0.0, 1.0)), 4
                )
            elif ordinal_models:
                ord_probs = [
                    ordinal_models[m.target_key].predict_feasibility(
                        score_vec, m.spec.op, round(m.target_val) - 1
                    )
                    for m in targets
                    if m.is_enum and m.target_key in ordinal_models
                ]
                desirability = _clean_float(
                    float(np.clip(float(np.mean(ord_probs)) if ord_probs else 0.5, 0.0, 1.0)), 4
                )
            else:
                desirability = _composite_desirability(score_vec, targets, predictors)

        rationale = _build_rationale(
            strategy,
            factor_settings,
            factors,
            has_blockers,
            avoids,
            baseline_run.run_code if baseline_run is not None else None,
        )
        sort_key = (
            0 if avoids else 1,
            0 if wt_sum_ok else 1,
            -desirability,
            sig,
        )
        scored_candidates.append(
            (
                sort_key,
                DoeCandidateRun(
                    candidate_code="",
                    strategy=strategy,
                    factor_settings=factor_settings,
                    formulation_wt_pct=formulation_wt_pct,
                    process_settings=process_settings,
                    desirability_score=desirability,
                    rationale=rationale,
                    avoids_blockers=avoids,
                    wt_sum_ok=wt_sum_ok,
                ),
            )
        )

    scored_candidates.sort(key=lambda item: item[0])

    # Diverse greedy selection up to clamped_max.
    chosen: list[DoeCandidateRun] = []
    remaining: list[DoeCandidateRun] = [item[1] for item in scored_candidates]
    if remaining:
        chosen.append(remaining.pop(0))
        while len(chosen) < clamped_max and remaining:
            picked_idx = 0
            found_diverse = False
            for idx, cand in enumerate(remaining):
                min_dist = min(
                    _coded_distance(cand.factor_settings, prev.factor_settings, factors, level_bounds)
                    for prev in chosen
                )
                if min_dist >= 0.15 and cand.avoids_blockers == chosen[0].avoids_blockers:
                    picked_idx = idx
                    found_diverse = True
                    break
            if not found_diverse:
                picked_idx = 0
            chosen.append(remaining.pop(picked_idx))

    final_candidates = [
        cand.model_copy(update={"candidate_code": f"DoE-{idx:02d}"})
        for idx, cand in enumerate(chosen, start=1)
    ]

    if blocker_codes and final_candidates and not any(c.avoids_blockers for c in final_candidates):
        notes.append("警告：当前约束与区间内未能找到完全避开 blocker 的候选组合，请人工复核。")

    return DoeRecommendation(
        method=effective_design_method,
        confidence=confidence,
        n_runs_used=n_runs_used,
        active_factors=active_factor_summaries,
        candidates=final_candidates,
        notes=notes,
        surrogate_model=surrogate_model,
        loocv_r2=agg_loocv_r2,
        loocv_rmse=agg_loocv_rmse,
        uncertainty_tier=uncertainty_tier,
        ul94_modeling=ul94_modeling,
    )


def render_doe_markdown_section(doe: DoeRecommendation) -> str:
    """Render a deterministic Markdown DoE section safe under proposal guardrails."""

    diag_parts = [
        f"代理模型：`{doe.surrogate_model}`",
        f"不确定性等级：`{doe.uncertainty_tier or doe.confidence}`",
    ]
    if doe.loocv_r2 is not None:
        diag_parts.append(f"LOOCV R²：`{doe.loocv_r2:.3f}`")
    if doe.loocv_rmse is not None:
        diag_parts.append(f"LOOCV RMSE：`{doe.loocv_rmse:.3f}`")
    if doe.ul94_modeling:
        diag_parts.append(f"UL94 建模：`{doe.ul94_modeling}`")

    lines: list[str] = [
        "## 5. 确定性统计 DoE 数值建议",
        f"- 推荐方法：`{doe.method}` | 置信度：`{doe.confidence}` | 有效轮次数：`{doe.n_runs_used}`",
        f"- 模型诊断：{' | '.join(diag_parts)}",
        "- 说明：以下仅为基于历史数据的无量纲敏感度趋势、LOOCV 拟合度与综合合意度/采集评分（0~1）排序，不包含未来实验性能数值的预测。",
    ]

    if doe.notes:
        lines.append("- 提示：" + "；".join(doe.notes))

    if doe.active_factors:
        lines.extend(
            [
                "",
                "### 活跃因素与标准化敏感度",
                "| 因素 | 类型 | 观测区间 | 趋势方向 | 标准化敏感度系数 |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for factor in doe.active_factors:
            unit_sfx = f" {factor.unit}" if factor.unit else ""
            rng = f"{_fmt_num(factor.observed_min)}~{_fmt_num(factor.observed_max)}{unit_sfx}"
            sens_parts = [f"{k}:{v:+.2f}" for k, v in sorted(factor.sensitivity_by_target.items())]
            sens_str = ", ".join(sens_parts) if sens_parts else "n/a"
            lines.append(
                f"| `{factor.label}` | {factor.factor_kind} | {rng} | {factor.effect_direction} | {sens_str} |"
            )

    if doe.candidates:
        lines.extend(["", "### 推荐候选实验组合"])
        for cand in doe.candidates:
            blocker_tag = "避开红线" if cand.avoids_blockers else "接近红线"
            wt_tag = "质量分数合计 100%" if cand.wt_sum_ok else "需复核配比"
            lines.append(
                f"### {cand.candidate_code} ({cand.strategy}, 合意度 `{cand.desirability_score:.2f}`, {blocker_tag}, {wt_tag})"
            )
            if cand.formulation_wt_pct:
                recipe_str = " + ".join(
                    f"{mat} {_fmt_num(amt)} wt%"
                    for mat, amt in cand.formulation_wt_pct.items()
                )
                lines.append(f"- 配方: {recipe_str}")
            if cand.process_settings:
                proc_str = ", ".join(
                    f"{k}={_fmt_num(v)}" for k, v in sorted(cand.process_settings.items())
                )
                lines.append(f"- 工艺参数: {proc_str}")
            lines.append(f"- 依据: {cand.rationale}")
    else:
        lines.append("- 暂无可生成的候选组合。")

    return "\n".join(lines)


__all__ = [
    "Matern52GaussianProcess",
    "OrdinalCumulativeLogistic",
    "generate_doe_recommendation",
    "generate_scheffe_mixture_candidates",
    "render_doe_markdown_section",
]
