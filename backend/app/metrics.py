from __future__ import annotations

import math
from collections.abc import Sequence


def normalized_power(power_w: Sequence[float]) -> float | None:
    values = [float(v) for v in power_w if v is not None and float(v) >= 0]
    if not values:
        return None
    return round((sum(v**4 for v in values) / len(values)) ** 0.25, 1)


def training_metrics(power_w: Sequence[float], ftp_w: float | None, duration_s: float) -> dict[str, float | None]:
    np = normalized_power(power_w)
    if np is None or not ftp_w or ftp_w <= 0 or duration_s <= 0:
        return {"normalized_power_w": np, "intensity_factor": None, "tss": None}
    intensity = np / ftp_w
    return {"normalized_power_w": np, "intensity_factor": round(intensity, 3), "tss": round(duration_s * np * intensity / (ftp_w * 3600) * 100, 1)}
