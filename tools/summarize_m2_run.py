"""汇总 M2 + weather FMU 的 MIL 测试结果，输出报告用的数据摘要。

用法: python tools/summarize_m2_run.py results/m2_weather_20261201
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def fmu_meta(path: Path) -> dict:
    from fmpy import read_model_description
    md = read_model_description(str(path))
    inputs = [v.name for v in md.modelVariables if v.causality == "input"]
    return {"guid": md.guid,
            "generation_tool": getattr(md, "generationTool", ""),
            "generation_date": str(getattr(md, "generationDateAndTime", "")),
            "inputs": inputs,
            "outputs": [v.name for v in md.modelVariables
                        if v.causality == "output"]}


def main(out_dir: str) -> int:
    base = (ROOT / out_dir).resolve()
    summary = pd.read_csv(base / "summary.csv", encoding="utf-8-sig")
    params = json.loads((ROOT / "tools" / "pool_params.json")
                        .read_text(encoding="utf-8"))
    probe_path = base / "probes.json"
    probes = (json.loads(probe_path.read_text(encoding="utf-8"))
              if probe_path.exists() else {})

    digest = {
        "out_dir": str(base),
        "weather_fmu": fmu_meta(ROOT / "FMU_HP_Tank_RLF_weather.fmu"),
        "legacy_fmu": fmu_meta(ROOT / "FMU_HP_Tank_RLF.fmu"),
        "m2_params": {k: v for k, v in params.items() if not k.startswith("_")},
        "m2_meta": params.get("_meta", {}),
        "probe_keys": list(probes),
    }

    ok = summary[summary["status"] == "ok"]
    reached = ok[ok["reached"] == True]          # noqa: E712
    digest["counts"] = {
        "cases": int(len(summary)),
        "ok": int(len(ok)),
        "expected_error": int((summary["status"] == "expected_error").sum()),
        "reached": int(len(reached)),
        "not_reached": int(len(ok) - len(reached)),
    }
    digest["totals"] = {
        "energy_kWh": round(float(ok["energy_kWh"].sum()), 1),
        "cost_yuan": round(float(ok["cost_yuan"].sum()), 1),
        "k_median": round(float(ok["k_loss_final"].median()), 3),
        "k_min": round(float(ok["k_loss_final"].min()), 3),
        "k_max": round(float(ok["k_loss_final"].max()), 3),
        "k_valid_mean": round(float(ok["k_loss_valid_ratio"].mean()), 3),
    }
    digest["reached_ids"] = reached["id"].tolist()
    digest["not_reached_ids"] = ok.loc[ok["reached"] != True, "id"].tolist()
    digest["reached_table"] = reached[
        ["id", "t_reach_h", "energy_kWh", "k_loss_final", "k_loss_valid_ratio"]
    ].round(3).to_dict("records")
    digest["slowest"] = ok.nlargest(8, "elapsed_s")[
        ["id", "elapsed_s"]].to_dict("records")
    digest["elapsed_sum_s"] = round(float(ok["elapsed_s"].sum()), 1)

    (base / "report_data.json").write_text(
        json.dumps(digest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: digest[k] for k in ("counts", "totals", "elapsed_sum_s")},
                     ensure_ascii=False, indent=2))
    print("reached:", len(digest["reached_ids"]))
    print("not reached:", digest["not_reached_ids"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "results/m2_weather_20261201"))
