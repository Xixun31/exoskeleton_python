"""
單腳站立 + 體重 → 18 點線性回歸校正（每隻腳：F = Σ w_i·P_i + b）
=====================================================================

做法
----
1. 讀鞋墊原始檔 runXXX_foot.csv（每列一個封包，P1–P18），可選讀主檔 runXXX.csv（小腿 IMU，用來判斷靜止）。
2. 自動找出「單腳站立」區段：一腳懸空、另一腳承重，持續 ≥ MIN_SEG_S 秒，且（有 IMU 時）小腿靜止。
   也可以用 SEGMENTS_FILE 手動指定區段（優先）。
3. 右鞋墊等有預壓的點：用「腳懸空」時段的中位數估預壓，依時間內插後逐點扣除。
4. 訓練資料（每隻腳各自一個模型）：
     - 該腳承重的單腳站立樣本 → 目標 = (體重 + 額外負重) × g
     - 該腳懸空的樣本         → 目標 = 0 N   ← 很重要，見下方說明
5. 模型：18 點各自權重 + 偏移量，權重限制為非負（物理上壓得越大力越大），
   並讓各點權重「向共同權重收縮」：資料足以區分的點才會偏離共同值，
   單腳站立時幾乎沒受力的點（例如腳尖）會自動退回共同權重，不會學到亂跳的大權重。
   收縮強度 LAMBDA 用「留一區段」交叉驗證挑。LAMBDA 很大時就等於只用 Total 的模型。
   同時訓練一個「只用 Total」的基準模型做對照。
6. 驗證（都沒有參與訓練）：
     - 雙腳靜止站立：左右預測相加，應為 1 BW
     - 走路：每個左腳步態週期的 L+R 平均，應為 1 BW

為什麼一定要加「懸空 = 0 N」的樣本
--------------------------------
單腳站立時目標永遠是同一個數字（體重）。如果只用這些樣本，
「所有權重 = 0、偏移量 = 體重」就是完美解，模型等於什麼都沒學到。
加入懸空樣本（0 N）才有兩個負載水準，權重才有意義。
若能再加「背已知重量的單腳站立」（EXTRA_LOADS），就有第三、四個負載水準，效果更好。

注意：只有 0 和 1 BW（或略高）兩群負載時，中間負載（雙腳站、走路谷底）是線性內插出來的。
FSR 讀值與力不成正比（冪次曲線向下彎），所以線性模型在中間負載可能偏低，
請一定要看輸出的「雙腳站立」與「走路週期平均」驗證結果。
"""
# --- 路徑：資料在 data/foot_sensor/，輸出在 results/foot_sensor/（不受執行時所在資料夾影響）---
from pathlib import Path as _Path
ROOT_DIR = _Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data" / "foot_sensor"
RESULTS_DIR = ROOT_DIR / "results" / "foot_sensor"
DATA_DIR.mkdir(parents=True, exist_ok=True)
RESULTS_DIR.mkdir(parents=True, exist_ok=True)


from pathlib import Path
from datetime import datetime
import json
import warnings

import joblib
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from scipy.optimize import lsq_linear

# =====================================================================
# 設定
# =====================================================================
G = 9.81

# 每筆錄製：鞋墊原始檔、主檔（可留 None，沒有 IMU 時改用讀值穩定度判斷靜止）、受試者、總質量
RUNS = [
    {"name": "run022", "foot_csv": str(DATA_DIR / "run022_foot.csv"), "main_csv": str(DATA_DIR / "run022.csv"),
     "subject_id": "p1", "mass_kg": 72.2},
]

# 手動指定區段（可選）。CSV 欄位：run, side(L/R=承重腳), t_start, t_end, extra_kg(可空), posture(可空)
# 有這個檔就不用自動偵測。
SEGMENTS_FILE = None

OUTPUT_BASE_DIR = str(RESULTS_DIR / "single_leg_linear_output")

GRID_HZ = 20.0            # 左右腳對齊用的時間網格
MAX_GAP_S = 0.15          # 封包間隔超過這個就不內插
MIN_SEG_S = 1.5           # 單腳站立至少持續多久才算
TRIM_S = 0.3              # 區段頭尾各去掉多少秒（轉換瞬間）
GYRO_STATIC_DPS = 15.0    # 小腿角速度 < 這個值（0.5 s 平均）才算靜止
SKIP_BEFORE_FIRST_LIFT = True   # 第一次抬腳前 FSR 尚未穩定，雙腳站立驗證不用這段

LIFT_FRAC = 0.10          # 讀值 < 低點 + 10% 範圍 → 懸空
LOAD_FRAC = 0.40          # 讀值 > 低點 + 40% 範圍 → 承重（單腳站）
BOTH_FRAC = 0.15          # 雙腳站時兩腳都 > 低點 + 15% 範圍

PRELOAD_MIN = 100.0       # 懸空時中位數超過這個值的點，視為有預壓並扣除
ZERO_SAMPLE_WEIGHT = 1.0  # 懸空(0 N)樣本相對於承重樣本的權重

POSITIVE_WEIGHTS = True   # 權重限制非負
LAMBDA_GRID = [0.0, 0.01, 0.03, 0.1, 0.3, 1.0, 3.0, 10.0]   # 向共同權重收縮的強度（相對值）
DEFAULT_LAMBDA = 1.0      # 區段太少無法交叉驗證時使用

P_COLS = [f"P{i}" for i in range(1, 19)]


# =====================================================================
# 讀檔與對齊
# =====================================================================
def load_foot(path):
    d = pd.read_csv(path)
    need = {"foot", "t_rx_s"} | set(P_COLS)
    miss = need - set(d.columns)
    if miss:
        raise ValueError(f"{path} 缺少欄位 {sorted(miss)}")
    d[P_COLS] = d[P_COLS].apply(pd.to_numeric, errors="coerce").clip(lower=0)
    d = d.dropna(subset=P_COLS + ["t_rx_s"])
    return {s: g.sort_values("t_rx_s").reset_index(drop=True) for s, g in d.groupby("foot") if s in ("L", "R")}


def to_grid(df, cols, t):
    """把一隻腳的封包線性內插到時間網格；封包間隔 > MAX_GAP_S 的地方設為 NaN。"""
    ts = df["t_rx_s"].to_numpy()
    out = pd.DataFrame({"t": t})
    for c in cols:
        out[c] = np.interp(t, ts, df[c].to_numpy(), left=np.nan, right=np.nan)
    idx = np.searchsorted(ts, t)
    idx = np.clip(idx, 1, len(ts) - 1)
    gap = ts[idx] - ts[idx - 1]
    out.loc[gap > MAX_GAP_S, cols] = np.nan
    return out


def shank_static(main_csv, t):
    """用左右小腿 IMU（imuA=左、imuB=右）判斷靜止；沒有主檔就回傳 None。"""
    if not main_csv or not Path(main_csv).exists():
        return None
    cols = ["t_s"] + [f"imu{s}_g{a}" for s in "AB" for a in "xyz"]
    m = pd.read_csv(main_csv, usecols=lambda c: c in cols)
    if len(m.columns) < len(cols):
        warnings.warn(f"{main_csv} 沒有完整的小腿 IMU 欄位，改用讀值穩定度判斷靜止。")
        return None
    m = m.dropna().sort_values("t_s")
    ok = np.ones(len(t), bool)
    for s in "AB":
        w = np.sqrt(sum(m[f"imu{s}_g{a}"] ** 2 for a in "xyz"))
        w = w.rolling(50, center=True, min_periods=10).mean()   # 100 Hz × 0.5 s
        ok &= np.interp(t, m["t_s"], w, left=np.inf, right=np.inf) < GYRO_STATIC_DPS
    return ok


def runs_of(mask, t, min_s):
    """回傳 mask 連續為 True 且長度 ≥ min_s 的 (t0, t1)。"""
    out, start = [], None
    for i, v in enumerate(mask):
        if v and start is None:
            start = i
        if (not v or i == len(mask) - 1) and start is not None:
            end = i if v else i - 1
            if t[end] - t[start] >= min_s:
                out.append((t[start], t[end]))
            start = None
    return out


# =====================================================================
# 步態事件（只用來找擺盪期估預壓、以及走路驗證）
# =====================================================================
def gait_events(total, t):
    x = np.nan_to_num(total, nan=0.0)
    lo, hi = np.percentile(x, 5), np.percentile(x, 95)
    thr = lo + 0.20 * (hi - lo)
    on, contacts, start = False, [], None
    for i, v in enumerate(x):
        if not on and v > thr:
            on, start = True, t[i]
        elif on and v < 0.85 * thr:
            on = False
            contacts.append([start, t[i]])
    merged = []
    for c in contacts:
        if merged and c[0] - merged[-1][1] < 0.15:
            merged[-1][1] = c[1]
        else:
            merged.append(c)
    return [c for c in merged if c[1] - c[0] >= 0.20]


def strides(contacts):
    """同一隻腳連續兩次著地 = 一個步態週期；只留像走路的週期。"""
    out = []
    for a, b in zip(contacts[:-1], contacts[1:]):
        T = b[0] - a[0]
        stance = a[1] - a[0]
        if 0.8 <= T <= 1.8 and 0.40 <= stance / T <= 0.75:
            out.append({"hs": a[0], "to": a[1], "next_hs": b[0]})
    return out


# =====================================================================
# 區段偵測、預壓
# =====================================================================
def detect(run, grid, static):
    t = grid["t"].to_numpy()
    tot = {s: grid[f"{s}_total"].to_numpy() for s in "LR"}
    lo = {s: np.nanpercentile(tot[s], 2) for s in "LR"}
    rng = {s: np.nanpercentile(tot[s], 98) - lo[s] for s in "LR"}
    lifted = {s: tot[s] < lo[s] + LIFT_FRAC * rng[s] for s in "LR"}
    loaded = {s: tot[s] > lo[s] + LOAD_FRAC * rng[s] for s in "LR"}
    both = (tot["L"] > lo["L"] + BOTH_FRAC * rng["L"]) & (tot["R"] > lo["R"] + BOTH_FRAC * rng["R"])
    if static is None:   # 沒有 IMU：用承重腳讀值 1 s 內的變異係數 < 10% 當作靜止
        s_all = pd.Series(tot["L"] + tot["R"])
        static = (s_all.rolling(int(GRID_HZ), center=True).std() /
                  s_all.rolling(int(GRID_HZ), center=True).mean()).fillna(1).to_numpy() < 0.10

    segs = []
    for stance, air in (("L", "R"), ("R", "L")):
        for t0, t1 in runs_of(loaded[stance] & lifted[air] & static, t, MIN_SEG_S):
            t0, t1 = t0 + TRIM_S, t1 - TRIM_S
            if t1 > t0:
                segs.append({"run": run, "side": stance, "t_start": t0, "t_end": t1,
                             "extra_kg": 0.0, "posture": "single_leg_auto"})
    first_lift = min([s["t_start"] for s in segs], default=t[0])
    dbl = []
    for t0, t1 in runs_of(both & static, t, MIN_SEG_S):
        if SKIP_BEFORE_FIRST_LIFT and t1 <= first_lift:
            continue
        t0 = max(t0, first_lift) if SKIP_BEFORE_FIRST_LIFT else t0
        if t1 - t0 >= MIN_SEG_S:
            dbl.append((t0 + TRIM_S, t1 - TRIM_S))
    return segs, dbl


def preload_tables(feet, segs, strides_by_side):
    """每隻腳、每個點：在懸空時段取中位數；回傳 {side: DataFrame(t_center, P1..P18)}。"""
    tables = {}
    for side in "LR":
        d = feet[side]
        wins = [(s["t_start"], s["t_end"]) for s in segs if s["side"] != side]          # 另一腳承重 = 這腳懸空
        wins += [(st["to"] + 0.1, st["next_hs"] - 0.1) for st in strides_by_side[side]
                 if st["next_hs"] - st["to"] > 0.3]                                     # 擺盪中段
        rows = []
        for a, b in wins:
            w = d[(d.t_rx_s >= a) & (d.t_rx_s <= b)]
            if len(w) >= 2:
                rows.append({"t": (a + b) / 2, **w[P_COLS].median().to_dict()})
        tab = pd.DataFrame(rows).sort_values("t") if rows else pd.DataFrame(columns=["t"] + P_COLS)
        tables[side] = tab
    return tables


def subtract_preload(d, tab):
    d = d.copy()
    info = {}
    if tab.empty:
        return d, info
    for p in P_COLS:
        med = float(tab[p].median())
        if med > PRELOAD_MIN:
            pre = np.interp(d["t_rx_s"], tab["t"], tab[p])     # 兩端用最近一個值
            d[p] = (d[p] - pre).clip(lower=0)
            info[p] = {"median": med, "min": float(tab[p].min()), "max": float(tab[p].max())}
    return d, info


# =====================================================================
# 模型
# =====================================================================
def fit_shrink(X, y, sw, lam):
    """加權最小平方：min Σ sw·(y − X·w − b)² + s·Σ(w_i − w̄)²，w ≥ 0（可選）。
    s = lam × 各欄能量平均，讓 lam 與讀值大小無關。回傳 (w, b)。"""
    n, p = X.shape
    r = np.sqrt(sw)
    A = np.hstack([X, np.ones((n, 1))]) * r[:, None]
    bv = y * r
    if p > 1 and lam > 0:
        s = lam * np.mean(np.sum((X * r[:, None]) ** 2, axis=0))
        D = np.eye(p) - np.ones((p, p)) / p
        A = np.vstack([A, np.hstack([np.sqrt(s) * D, np.zeros((p, 1))])])
        bv = np.r_[bv, np.zeros(p)]
    lb = np.r_[np.zeros(p) if POSITIVE_WEIGHTS else np.full(p, -np.inf), -np.inf]
    sol = lsq_linear(A, bv, bounds=(lb, np.full(p + 1, np.inf)), lsmr_tol="auto")
    return sol.x[:p], float(sol.x[p])


def pred_lin(X, w, b):
    return np.clip(X @ w + b, 0, None)


def fit_with_cv(X, y, sw, groups, label, grid):
    """依區段做留一區段交叉驗證挑 lambda；回傳 (w, b, lam, cv_rmse, cv_pred)。"""
    ug = np.unique(groups)
    if len(ug) < 3:
        warnings.warn(f"[{label}] 區段數 {len(ug)} < 3，無法可靠交叉驗證，lambda 用 {DEFAULT_LAMBDA}。"
                      "建議每隻腳錄 3–5 段不同姿勢的單腳站立。")
        w, b = fit_shrink(X, y, sw, DEFAULT_LAMBDA)
        return w, b, DEFAULT_LAMBDA, np.nan, np.full(len(y), np.nan)
    best = None
    for lam in grid:
        pred = np.full(len(y), np.nan)
        for g in ug:
            tr, te = groups != g, groups == g
            if np.unique(y[tr]).size < 2:     # 拿掉這段後只剩一種負載 → 無法學
                continue
            w, b = fit_shrink(X[tr], y[tr], sw[tr], lam)
            pred[te] = pred_lin(X[te], w, b)
        ok = ~np.isnan(pred)
        if ok.sum() == 0:
            continue
        # 每個區段的平均誤差同等重要（避免長區段主導）
        seg_err = [np.average(pred[ok & (groups == g)] - y[ok & (groups == g)]) for g in ug if (ok & (groups == g)).any()]
        r = float(np.sqrt(np.mean(np.square(seg_err))))
        if best is None or r < best[2]:
            best = (lam, pred, r)
    lam, pred, r = best
    w, b = fit_shrink(X, y, sw, lam)
    return w, b, lam, r, pred


# =====================================================================
# 主程式
# =====================================================================
def main():
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = Path(OUTPUT_BASE_DIR) / f"run_{stamp}"
    out.mkdir(parents=True, exist_ok=True)

    manual = pd.read_csv(SEGMENTS_FILE) if SEGMENTS_FILE else None
    samples = {s: [] for s in "LR"}      # 訓練樣本
    per_run = {}

    for r in RUNS:
        name, bw = r["name"], r["mass_kg"] * G
        feet = load_foot(r["foot_csv"])
        for s in "LR":
            feet[s]["total"] = feet[s][P_COLS].sum(axis=1)
        t0 = max(feet["L"].t_rx_s.min(), feet["R"].t_rx_s.min())
        t1 = min(feet["L"].t_rx_s.max(), feet["R"].t_rx_s.max())
        t = np.arange(np.ceil(t0 * GRID_HZ) / GRID_HZ, t1, 1 / GRID_HZ)
        raw_grid = pd.DataFrame({"t": t})
        for s in "LR":
            raw_grid[f"{s}_total"] = to_grid(feet[s], ["total"], t)["total"]
        static = shank_static(r.get("main_csv"), t)

        segs, dbl = detect(name, raw_grid, static)
        if manual is not None:
            segs = manual[manual["run"] == name].fillna({"extra_kg": 0.0, "posture": "manual"}).to_dict("records")
        if not segs:
            warnings.warn(f"{name} 找不到單腳站立區段，略過。")
            continue

        cont = {s: gait_events(raw_grid[f"{s}_total"].to_numpy(), t) for s in "LR"}
        strd = {s: strides(cont[s]) for s in "LR"}
        tabs = preload_tables(feet, segs, strd)
        pre_info = {}
        for s in "LR":
            feet[s], pre_info[s] = subtract_preload(feet[s], tabs[s])

        for k, sg in enumerate(segs):
            gid = f"{name}#{k}"
            target = (r["mass_kg"] + float(sg.get("extra_kg", 0) or 0)) * G
            for s in "LR":
                d = feet[s]
                w = d[(d.t_rx_s >= sg["t_start"]) & (d.t_rx_s <= sg["t_end"])]
                y = target if s == sg["side"] else 0.0
                samples[s].append(pd.DataFrame({**{p: w[p].to_numpy() for p in P_COLS},
                                                "y": y, "group": gid, "run": name,
                                                "posture": sg.get("posture", ""),
                                                "t": w.t_rx_s.to_numpy()}))
        per_run[name] = {"feet": feet, "t": t, "bw": bw, "segs": segs, "dbl": dbl,
                         "strides": strd, "preload": pre_info}
        print(f"[{name}] 單腳站立區段 {len(segs)} 段（L 承重 {sum(s['side']=='L' for s in segs)}、"
              f"R 承重 {sum(s['side']=='R' for s in segs)}），雙腳靜止驗證段 {len(dbl)} 段，"
              f"左腳步態週期 {len(strd['L'])} 個；預壓扣除：L {list(pre_info['L'])} R {list(pre_info['R'])}")

    if not per_run:
        raise SystemExit("沒有可用的錄製。")

    # ---------------- 訓練 ----------------
    bundles, summary, coef_rows, seg_rows = {}, [], [], []
    for s in "LR":
        D = pd.concat(samples[s], ignore_index=True)
        y = D["y"].to_numpy(float)
        w = np.where(y > 0, 1.0, ZERO_SAMPLE_WEIGHT)
        groups = D["group"].to_numpy()
        stance = y > 0

        # 感測點覆蓋：訓練資料裡幾乎沒受力的點，權重學不到，提醒
        cover = (D.loc[stance, P_COLS] > 50).mean()
        weak = [p for p in P_COLS if cover[p] < 0.05]
        if weak:
            warnings.warn(f"[{s}] 這些點在單腳站立時幾乎沒受力，權重學不到：{weak}。"
                          "走路時（例如腳尖蹬地）若受力，會被低估。建議錄單腳站時重心前後左右移動。")

        res = {}
        for label, cols in (("18點+偏移", P_COLS), ("Total+偏移(對照)", None)):
            if cols is None:
                X = D[P_COLS].sum(axis=1).to_numpy(float)[:, None]
            else:
                X = D[cols].to_numpy(float)
            wts_, b_, a, cv_rmse, cv_pred = fit_with_cv(X, y, w, groups, f"{s}/{label}",
                                                        LAMBDA_GRID if cols is not None else [0.0])
            tr = pred_lin(X, wts_, b_)
            res[label] = (wts_, b_, a)
            bw_mean = np.mean([v["bw"] for v in per_run.values()])
            summary.append({
                "foot": s, "model": label, "lambda": a, "n_stance": int(stance.sum()),
                "n_zero": int((~stance).sum()), "n_segments": len(np.unique(groups)),
                "train_stance_mean_N": float(tr[stance].mean()),
                "train_stance_RMSE_N": float(np.sqrt(np.mean((tr[stance] - y[stance]) ** 2))),
                "train_zero_mean_N": float(tr[~stance].mean()),
                "CV_segment_mean_RMSE_N": cv_rmse,
                "CV_stance_mean_N": float(np.nanmean(cv_pred[stance])) if np.isfinite(cv_pred).any() else np.nan,
                "CV_zero_mean_N": float(np.nanmean(cv_pred[~stance])) if np.isfinite(cv_pred).any() else np.nan,
                "train_stance_RMSE_pctBW": float(np.sqrt(np.mean((tr[stance] - y[stance]) ** 2)) / bw_mean * 100),
            })
            if cols is not None:
                for g, gd in D.assign(pred=tr, cv=cv_pred).groupby("group"):
                    seg_rows.append({"foot": s, "group": g, "target_N": gd["y"].iloc[0],
                                     "train_pred_mean_N": gd["pred"].mean(),
                                     "cv_pred_mean_N": gd["cv"].mean(), "n": len(gd)})

        wts, b, a18 = res["18點+偏移"]
        wt_tot, b_tot, _ = res["Total+偏移(對照)"]
        for p, v in zip(P_COLS, wts):
            coef_rows.append({"foot": s, "feature": p, "weight_N_per_unit": v,
                              "share_of_stance_force_pct": np.nan})
        coef_rows.append({"foot": s, "feature": "intercept", "weight_N_per_unit": b})
        # 各點在單腳站立時貢獻的力（平均）
        contrib = D.loc[stance, P_COLS].mean().to_numpy() * wts
        for row, c in zip([r for r in coef_rows if r["foot"] == s and r["feature"] in P_COLS], contrib):
            row["share_of_stance_force_pct"] = c / max(contrib.sum() + b, 1e-9) * 100

        bundles[s] = {"foot": s, "feature_names": P_COLS, "lambda": a18,
                      "total_only": {"weight": float(wt_tot[0]), "intercept": b_tot},
                      "weights": dict(zip(P_COLS, wts.tolist())), "intercept": b,
                      "positive_weights": POSITIVE_WEIGHTS,
                      "preload": {k: v["preload"][s] for k, v in per_run.items()},
                      "trained_runs": list(per_run), "trained_at": stamp,
                      "note": "F = Σ weights[P_i]·P_i + intercept（負值設 0）。推論前先依同一次錄製的懸空時段扣除預壓（見 preload）。"}
        joblib.dump(bundles[s], out / f"{s}_single_leg_linear_model.joblib")

    # ---------------- 驗證（沒參與訓練的雙腳站立、走路） ----------------
    val_rows, cyc_rows = [], []
    for name, R in per_run.items():
        t, bw = R["t"], R["bw"]
        grid = pd.DataFrame({"t": t})
        for s in "LR":
            d = R["feet"][s].copy()
            B = bundles[s]
            d["F"] = pred_lin(d[P_COLS].to_numpy(float), np.array([B["weights"][p] for p in P_COLS]), B["intercept"])
            d["F_tot"] = np.clip(d[P_COLS].sum(axis=1).to_numpy() * B["total_only"]["weight"]
                                 + B["total_only"]["intercept"], 0, None)
            g = to_grid(d, ["F", "F_tot"], t)
            grid[f"{s}_N"], grid[f"{s}_N_totalonly"] = g["F"], g["F_tot"]
            R["feet"][s] = d
        grid["sum_N"] = grid["L_N"] + grid["R_N"]
        grid["sum_N_totalonly"] = grid["L_N_totalonly"] + grid["R_N_totalonly"]
        grid.to_csv(out / f"{name}_linear_forces_grid.csv", index=False)

        def add(kind, mask, extra=""):
            for col, lab in (("sum_N", "18點+偏移"), ("sum_N_totalonly", "Total+偏移(對照)")):
                v = grid.loc[mask, col].dropna() / bw
                if len(v):
                    val_rows.append({"run": name, "check": kind, "model": lab, "n": len(v),
                                     "mean_BW": v.mean(), "RMSE_BW": float(np.sqrt(np.mean((v - 1) ** 2))),
                                     "note": extra})

        m_dbl = np.zeros(len(t), bool)
        for a, b2 in R["dbl"]:
            m_dbl |= (t >= a) & (t <= b2)
        add("雙腳靜止站立 L+R（應為 1 BW）", m_dbl)

        for st in R["strides"]["L"]:
            mk = (grid.t >= st["hs"]) & (grid.t < st["next_hs"])
            cyc_rows.append({"run": name, "hs": st["hs"],
                             **{f"{lab}_{c}": grid.loc[mk, col].mean() / bw
                                for lab, col in (("18pt", "L_N"), ("18pt", "R_N"), ("18pt", "sum_N"),
                                                 ("totalonly", "sum_N_totalonly"))
                                for c in [col]}})
        if R["strides"]["L"]:
            C = pd.DataFrame([c for c in cyc_rows if c["run"] == name])
            for col, lab in (("18pt_sum_N", "18點+偏移"), ("totalonly_sum_N_totalonly", "Total+偏移(對照)")):
                v = C[col].dropna()
                val_rows.append({"run": name, "check": "走路週期平均 L+R（應為 1 BW）", "model": lab,
                                 "n": len(v), "mean_BW": v.mean(), "RMSE_BW": float(v.std()),
                                 "note": "RMSE 欄放的是週期間標準差"})
            val_rows.append({"run": name, "check": "走路週期平均 L / R（只看平衡，對稱時各約 0.5）",
                             "model": "18點+偏移", "n": len(C),
                             "mean_BW": np.nan, "RMSE_BW": np.nan,
                             "note": f"L {C['18pt_L_N'].mean():.2f} / R {C['18pt_R_N'].mean():.2f} BW"})

        # 圖：整段 L、R、L+R 與區段標示
        fig, ax = plt.subplots(figsize=(13, 4.5), dpi=140)
        ax.plot(grid.t, grid.L_N, color="#3b6fb6", lw=1, label="L")
        ax.plot(grid.t, grid.R_N, color="#c0392b", lw=1, label="R")
        ax.plot(grid.t, grid.sum_N, color="k", lw=0.7, label="L+R")
        ax.axhline(bw, color="gray", ls="--", lw=1)
        for sg in R["segs"]:
            ax.axvspan(sg["t_start"], sg["t_end"], color="#3b6fb6" if sg["side"] == "L" else "#c0392b", alpha=0.12)
        for a, b2 in R["dbl"]:
            ax.axvspan(a, b2, color="green", alpha=0.10)
        ax.set(xlabel="t (s)", ylabel="force (N)",
               title=f"{name}: 18-point linear model (blue/red shade = single-leg training, green = double-stance check)")
        ax.legend(loc="upper right", ncol=3, fontsize=8); ax.grid(alpha=0.3)
        fig.tight_layout(); fig.savefig(out / f"{name}_whole_recording.png"); plt.close(fig)

    # 權重圖
    cf = pd.DataFrame(coef_rows)
    fig, ax = plt.subplots(1, 2, figsize=(12, 3.8), dpi=140, sharey=True)
    for k, s in enumerate("LR"):
        c = cf[(cf.foot == s) & (cf.feature != "intercept")]
        ax[k].bar(c.feature.str[1:], c.weight_N_per_unit, color="#3b6fb6" if s == "L" else "#c0392b")
        b = cf[(cf.foot == s) & (cf.feature == "intercept")].weight_N_per_unit.iloc[0]
        ax[k].set(title=f"{s} foot weights (intercept = {b:.0f} N)", xlabel="sensor P#")
        ax[k].grid(alpha=0.3, axis="y")
    ax[0].set_ylabel("N per reading unit")
    fig.tight_layout(); fig.savefig(out / "weights.png"); plt.close(fig)

    with pd.ExcelWriter(out / "single_leg_linear_results.xlsx") as xw:
        pd.DataFrame(summary).to_excel(xw, "訓練與交叉驗證", index=False)
        pd.DataFrame(val_rows).to_excel(xw, "驗證(未參與訓練)", index=False)
        pd.DataFrame(seg_rows).to_excel(xw, "各區段", index=False)
        cf.to_excel(xw, "權重", index=False)
        if cyc_rows:
            pd.DataFrame(cyc_rows).to_excel(xw, "走路各週期", index=False)
        pd.DataFrame([{**sg} for R in per_run.values() for sg in R["segs"]]).to_excel(xw, "單腳站立區段", index=False)

    with open(out / "config.json", "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in globals().items() if k.isupper() and isinstance(v, (int, float, str, list, bool, type(None)))},
                  f, ensure_ascii=False, indent=2, default=str)

    print("\n=== 訓練（單腳站立 + 懸空 0 N） ===")
    print(pd.DataFrame(summary).round(1).to_string(index=False))
    print("\n=== 驗證（沒參與訓練） ===")
    print(pd.DataFrame(val_rows).round(3).to_string(index=False))
    print(f"\n輸出資料夾：{out.resolve()}")


if __name__ == "__main__":
    main()
