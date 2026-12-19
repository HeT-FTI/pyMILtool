# -*- coding: utf-8 -*-
"""检验：`fmu_steady_loss` 的"稳态"到底是不是稳态。

`fmu_steady_loss` 的流程是：以 Tw0 初始化 -> settle_s 秒 -> 再测 1 h 的
-C·dT/dt。如果 FMU 内部有池壁/土壤慢节点，那么 1 h 量到的不是稳态失热，
而是"水体 + 尚未平衡的池壁"的合力。判据：把 settle_s 拉长，若测得的 Q
持续下降，则确认为瞬态。

副产物：池壁节点的初始温度（用 Q 的外推极限估）。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "AIpump"))
sys.path.insert(0, str(ROOT / "tools"))

from fit_pool_params import fmu_steady_loss, steady_loss_w   # noqa: E402

CASES = [
    (26.0, 20.0, 60.0, 0.0),
    (26.0, 20.0, 80.0, 0.0),
    (22.0, 22.0, 80.0, 1.0),
]
SETTLES = [300.0, 3600.0, 10800.0, 21600.0, 43200.0, 86400.0]

print("%-28s %10s %10s %10s" % ("条件", "settle_h", "Tw起->止", "Q(W)"))
print("-" * 64)
for tw, ta, rh, v in CASES:
    print(f"Tw0={tw:.0f} Ta={ta:.0f} RH={rh:.0f} v={v:.0f}")
    for s in SETTLES:
        tw0, tw1 = fmu_steady_loss(tw, ta, rh, v, 0.0, 0.0, settle_s=s)
        q = steady_loss_w(tw0, tw1, 3600.0)
        print("%28s %10.2f %6.3f->%6.3f %10.0f"
              % ("", s / 3600.0, tw0, tw1, q))
