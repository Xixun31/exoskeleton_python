"""
體重參考的 18 點多元線性回歸（左右腳一起解）
==============================================
每隻腳：F = Σ w_i·P_i + b（18 個權重 + 1 個偏移量），左右腳共 38 個參數，用最小平方一次解出。

同一個最小平方裡放入三種「已知等於體重」的條件（都對參數是線性的）：
  1. 單腳站立：承重腳 = 體重 × g，懸空腳 = 0 N             （逐時間點）
  2. 雙腳靜止：L + R = 體重 × g                              （逐時間點）
  3. 走路：每個步態週期的 L + R 平均 = 體重 × g             （每週期一列）
     線性模型的平均 = 權重 × 讀值的平均 + 偏移，所以仍是線性最小平方。

另外加：權重非負、向共同權重收縮（避免 18 個高度相關的點互相抵消、亂跳）。

驗證（對應多元回歸的步驟 E）：
  V1. 只用靜態（單腳 + 雙腳）擬合 → 預測完全沒參與的走路週期平均
  V2. 全部條件擬合，但走路週期分成 K 組輪流保留 → 預測保留的走路週期
  V3. 單腳 / 雙腳區段留一段交叉驗證

輸出的結果都用直觀的單位：
  - 各條件的平均值（BW）、平均偏差（%）、RMSE（N）
  - 感測點覆蓋：每個點在單腳站立時有沒有受力（沒受力的點權重學不到）
  - 各點權重長條圖

需要和 single_leg_linear_calibration.py 放在同一個資料夾（共用讀檔、區段偵測、預壓函式）。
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
import warnings

import joblib
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from scipy.optimize import lsq_linear

import single_leg_linear_calibration as S

# =====================================================================
# 設定
# =====================================================================
RUNS = [
    {"name": "run021", "foot_csv": str(DATA_DIR / "run021_foot.csv"), "main_csv": str(DATA_DIR / "run021.csv"), "mass_kg": 72.2},
]
SEGMENTS_FILE = None          # 同 single_leg_linear_calibration.py 的格式（可選）
OUTPUT_BASE_DIR = str(RESULTS_DIR / "bw_linear_18pt_output")

POSITIVE_WEIGHTS = True
LAMBDA_GRID = [0.0, 0.01, 0.03, 0.1, 0.3, 1.0, 3.0]
# 三種條件的總權重（各組內樣本平均分配），避免逐點的靜態樣本數量蓋過走路週期
GROUP_WEIGHT = {"single": 1.0, "double": 1.0, "walk": 1.0}
WALK_FOLDS = 4                 # V2：走路週期分成幾組輪流保留

P = S.P_COLS
NP = len(P)                    # 18
NB = NP + 1                    # 每隻腳的參數數（含偏移）


# =====================================================================
# 建立設計矩陣
# =====================================================================
def foot_block(PL=None, PR=None, n=None):
    """回傳 n×38 的設計矩陣：[L 的 18 點, 1, R 的 18 點, 1]，沒給的腳填 0。"""
    n = n if n is not None else len(PL if PL is not None else PR)
    A = np.zeros((n, 2 * NB))
    if PL is not None:
        A[:, :NP], A[:, NP] = PL, 1.0
    if PR is not None:
        A[:, NB:NB + NP], A[:, NB + NP] = PR, 1.0
    return A


def build_rows(name, R):
    """把一次錄製轉成三種條件的列；回傳 DataFrame（每列一個條件樣本）與設計矩陣。"""
    t, bw = R["t"], R["bw"]
    gL = S.to_grid(R["feet"]["L"], P, t)
    gR = S.to_grid(R["feet"]["R"], P, t)
    meta, mats, ys = [], [], []

    for k, sg in enumerate(R["segs"]):
        m = (t >= sg["t_start"]) & (t <= sg["t_end"])
        m &= gL[P].notna().all(axis=1).to_numpy() & gR[P].notna().all(axis=1).to_numpy()
        target = (R["mass_kg"] + float(sg.get("extra_kg", 0) or 0)) * S.G
        st, air = sg["side"], "R" if sg["side"] == "L" else "L"
        Pst = (gL if st == "L" else gR).loc[m, P].to_numpy()
        Pair = (gL if air == "L" else gR).loc[m, P].to_numpy()
        mats.append(foot_block(**{f"P{st}": Pst}))
        ys.append(np.full(m.sum(), target))
        meta += [{"group": "single", "seg": f"{name}#S{k}", "foot": st, "kind": "stance", "t": tt, "bw": bw}
                 for tt in t[m]]
        mats.append(foot_block(**{f"P{air}": Pair}))
        ys.append(np.zeros(m.sum()))
        meta += [{"group": "single", "seg": f"{name}#S{k}", "foot": air, "kind": "lifted", "t": tt, "bw": bw}
                 for tt in t[m]]

    for k, (a, b) in enumerate(R["dbl"]):
        m = (t >= a) & (t <= b)
        m &= gL[P].notna().all(axis=1).to_numpy() & gR[P].notna().all(axis=1).to_numpy()
        mats.append(foot_block(gL.loc[m, P].to_numpy(), gR.loc[m, P].to_numpy()))
        ys.append(np.full(m.sum(), bw))
        meta += [{"group": "double", "seg": f"{name}#D{k}", "foot": "LR", "kind": "sum", "t": tt, "bw": bw}
                 for tt in t[m]]

    cyc = []
    for k, st in enumerate(R["strides"]["L"]):
        m = (t >= st["hs"]) & (t < st["next_hs"])
        if gL.loc[m, P].isna().any(axis=None) or gR.loc[m, P].isna().any(axis=None) or m.sum() < 10:
            continue
        cyc.append(k)
        mats.append(foot_block(gL.loc[m, P].mean().to_numpy()[None], gR.loc[m, P].mean().to_numpy()[None]))
        ys.append(np.array([bw]))
        meta.append({"group": "walk", "seg": f"{name}#W{k}", "foot": "LR", "kind": "cycle_mean",
                     "t": st["hs"], "bw": bw, "t_end": st["next_hs"]})
    M = pd.DataFrame(meta)
    A = np.vstack(mats)
    y = np.concatenate(ys)
    # 走路週期分 K 組（連續區塊），供 V2
    w_idx = np.where(M["group"] == "walk")[0]
    M["walk_fold"] = -1
    if len(w_idx):
        M.loc[w_idx, "walk_fold"] = np.arange(len(w_idx)) * WALK_FOLDS // len(w_idx)
    return M, A, y, gL, gR


def sample_weights(M):
    w = np.zeros(len(M))
    for g, gw in GROUP_WEIGHT.items():
        m = (M["group"] == g).to_numpy()
        if m.any():
            w[m] = gw / m.sum()
    return w * len(M)


# =====================================================================
# 擬合
# =====================================================================
def fit_joint(A, y, sw, lam):
    r = np.sqrt(sw)
    Aw, bw_ = A * r[:, None], y * r
    pen = []
    if lam > 0:
        for k in range(2):
            cols = slice(k * NB, k * NB + NP)
            energy = np.mean(np.sum(Aw[:, cols] ** 2, axis=0))
            if energy <= 0:
                continue
            D = np.zeros((NP, 2 * NB))
            D[:, cols] = np.eye(NP) - np.ones((NP, NP)) / NP
            pen.append(np.sqrt(lam * energy) * D)
    if pen:
        Aw = np.vstack([Aw] + pen)
        bw_ = np.r_[bw_, np.zeros(sum(p.shape[0] for p in pen))]
    lb = np.full(2 * NB, 0.0 if POSITIVE_WEIGHTS else -np.inf)
    lb[NP], lb[NB + NP] = -np.inf, -np.inf          # 偏移量不限制
    sol = lsq_linear(Aw, bw_, bounds=(lb, np.full(2 * NB, np.inf)), lsmr_tol="auto")
    return sol.x


def split(theta):
    return {"L": (theta[:NP], theta[NP]), "R": (theta[NB:NB + NP], theta[NB + NP])}


def foot_force(Pmat, wb):
    return np.clip(Pmat @ wb[0] + wb[1], 0, None)


# =====================================================================
# 評估（用實際會用的方式：逐時間點預測、負值設 0，再取平均）
# =====================================================================
def evaluate(theta, runs_data, mask_fn=None):
    """回傳各條件的結果；mask_fn(M) 決定評估哪些列（預設全部）。"""
    par = split(theta)
    out = []
    for name, (M, A, y, gL, gR, R) in runs_data.items():
        bw = R["bw"]
        sel = np.ones(len(M), bool) if mask_fn is None else mask_fn(M)
        FL = foot_force(gL[P].fillna(0).to_numpy(), par["L"])
        FR = foot_force(gR[P].fillna(0).to_numpy(), par["R"])
        t = R["t"]
        for g in ("single", "double", "walk"):
            mm = sel & (M["group"] == g).to_numpy()
            if not mm.any():
                continue
            sub = M[mm]
            if g == "single":
                for (foot, kind), q in sub.groupby(["foot", "kind"]):
                    idx = np.searchsorted(t, q["t"].to_numpy())
                    F = (FL if foot == "L" else FR)[idx]
                    out.append({"run": name, "check": f"單腳站立 {foot} {'承重' if kind=='stance' else '懸空'}",
                                "n": len(q), "mean": F.mean() / bw if kind == "stance" else F.mean(),
                                "unit": "BW" if kind == "stance" else "N",
                                "RMSE_BW": float(np.sqrt(np.mean((F / bw - (1 if kind == "stance" else 0)) ** 2)))})
            elif g == "double":
                idx = np.searchsorted(t, sub["t"].to_numpy())
                s = (FL[idx] + FR[idx]) / bw
                out.append({"run": name, "check": "雙腳靜止 L+R", "n": len(s), "mean": s.mean(), "unit": "BW",
                            "RMSE_BW": float(np.sqrt(np.mean((s - 1) ** 2)))})
            else:
                cm, cl, cr = [], [], []
                for _, q in sub.iterrows():
                    w = (t >= q["t"]) & (t < q["t_end"])
                    cl.append(FL[w].mean() / bw); cr.append(FR[w].mean() / bw)
                    cm.append(cl[-1] + cr[-1])
                cm = np.array(cm)
                out.append({"run": name, "check": "走路週期平均 L+R", "n": len(cm), "mean": cm.mean(), "unit": "BW",
                            "RMSE_BW": float(np.sqrt(np.mean((cm - 1) ** 2))),
                            "note": f"L {np.mean(cl):.2f} / R {np.mean(cr):.2f} BW"})
    return pd.DataFrame(out)


def choose_lambda(A, y, sw, M):
    """留一組交叉驗證挑 lambda：每段單腳/雙腳區段、每組走路週期輪流保留。"""
    groups = np.where(M["group"] == "walk", "walk#" + M["walk_fold"].astype(str), M["seg"]).astype(str)
    ug = np.unique(groups)
    scores = {}
    for lam in LAMBDA_GRID:
        errs = []
        for g in ug:
            tr = groups != g
            if not tr.any() or tr.all():
                continue
            th = fit_joint(A[tr], y[tr], sw[tr], lam)
            pred = A[~tr] @ th
            errs.append(np.mean(pred - y[~tr]) / np.mean(M.loc[~tr, "bw"]))   # 每組的平均偏差（BW）
        scores[lam] = float(np.sqrt(np.mean(np.square(errs)))) if errs else np.inf
    best = min(scores, key=scores.get)
    return best, scores


# =====================================================================
# 感測點覆蓋（直觀檢查：哪些點在單腳站立時有受力）
# =====================================================================
def coverage(A, M):
    rows = []
    for foot, off in (("L", 0), ("R", NB)):
        m = ((M["group"] == "single") & (M["foot"] == foot) & (M["kind"] == "stance")).to_numpy()
        X = A[m][:, off:off + NP]
        for i, p in enumerate(P):
            on = (X[:, i] > 50).mean() * 100 if len(X) else np.nan
            rows.append({"foot": foot, "point": p, "單腳站立時有受力的比例(%)": on,
                         "最大讀值": X[:, i].max() if len(X) else np.nan,
                         "判斷": "OK" if on >= 20 else ("偏少" if on >= 5 else "幾乎沒受力，權重學不到")})
    return pd.DataFrame(rows)


# =====================================================================
# 主程式
# =====================================================================
def main():
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = Path(OUTPUT_BASE_DIR) / f"run_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    manual = pd.read_csv(SEGMENTS_FILE) if SEGMENTS_FILE else None

    runs_data = {}
    for r in RUNS:
        name = r["name"]
        feet = S.load_foot(r["foot_csv"])
        for s in "LR":
            feet[s]["total"] = feet[s][P].sum(axis=1)
        t0 = max(feet["L"].t_rx_s.min(), feet["R"].t_rx_s.min())
        t1 = min(feet["L"].t_rx_s.max(), feet["R"].t_rx_s.max())
        t = np.arange(np.ceil(t0 * S.GRID_HZ) / S.GRID_HZ, t1, 1 / S.GRID_HZ)
        raw = pd.DataFrame({"t": t})
        for s in "LR":
            raw[f"{s}_total"] = S.to_grid(feet[s], ["total"], t)["total"]
        static = S.shank_static(r.get("main_csv"), t)
        segs, dbl = S.detect(name, raw, static)
        if manual is not None:
            segs = manual[manual["run"] == name].fillna({"extra_kg": 0.0, "posture": "manual"}).to_dict("records")
        cont = {s: S.gait_events(raw[f"{s}_total"].to_numpy(), t) for s in "LR"}
        strd = {s: S.strides(cont[s]) for s in "LR"}
        tabs = S.preload_tables(feet, segs, strd)
        pre = {}
        for s in "LR":
            feet[s], pre[s] = S.subtract_preload(feet[s], tabs[s])
        R = {"t": t, "bw": r["mass_kg"] * S.G, "mass_kg": r["mass_kg"], "feet": feet,
             "segs": segs, "dbl": dbl, "strides": strd, "preload": pre}
        M, A, y, gL, gR = build_rows(name, R)
        runs_data[name] = (M, A, y, gL, gR, R)
        print(f"[{name}] 單腳站立 {len(segs)} 段、雙腳靜止 {len(dbl)} 段、走路週期 {(M.group=='walk').sum()} 個；"
              f"預壓扣除 L {list(pre['L'])} R {list(pre['R'])}")

    M = pd.concat([v[0] for v in runs_data.values()], ignore_index=True)
    A = np.vstack([v[1] for v in runs_data.values()])
    y = np.concatenate([v[2] for v in runs_data.values()])
    sw = sample_weights(M)

    cov = coverage(A, M)

    # ---------- 擬合：全部條件 ----------
    lam, lam_scores = choose_lambda(A, y, sw, M)
    theta = fit_joint(A, y, sw, lam)
    res_full = evaluate(theta, runs_data).assign(版本="全部條件擬合（樣本內）")

    # ---------- V1：只用靜態擬合，預測走路 ----------
    st = (M["group"] != "walk").to_numpy()
    lam_s, _ = choose_lambda(A[st], y[st], sample_weights(M[st]), M[st].reset_index(drop=True))
    theta_s = fit_joint(A[st], y[st], sample_weights(M[st]), lam_s)
    res_v1 = evaluate(theta_s, runs_data).assign(版本="V1 只用靜態擬合（走路為驗證）")

    # ---------- V2：走路週期 K 組輪流保留 ----------
    v2 = []
    for f in range(WALK_FOLDS):
        tr = ~((M["group"] == "walk") & (M["walk_fold"] == f)).to_numpy()
        th = fit_joint(A[tr], y[tr], sw[tr], lam)
        e = evaluate(th, runs_data, mask_fn=lambda MM, f=f: ((MM["group"] == "walk") & (MM["walk_fold"] == f)).to_numpy())
        v2.append(e)
    v2 = pd.concat(v2)
    if len(v2):
        res_v2 = pd.DataFrame([{"run": "all", "check": "走路週期平均 L+R（保留的週期）", "n": int(v2.n.sum()),
                                "mean": float(np.average(v2["mean"], weights=v2.n)), "unit": "BW",
                                "RMSE_BW": float(np.sqrt(np.average(v2.RMSE_BW ** 2, weights=v2.n))),
                                "版本": f"V2 走路分 {WALK_FOLDS} 組輪流保留"}])
    else:
        res_v2 = pd.DataFrame()

    # ---------- V3：單腳 / 雙腳區段留一段 ----------
    v3 = []
    for seg in M.loc[M.group != "walk", "seg"].unique():
        tr = (M["seg"] != seg).to_numpy()
        th = fit_joint(A[tr], y[tr], sw[tr], lam)
        e = evaluate(th, runs_data, mask_fn=lambda MM, seg=seg: (MM["seg"] == seg).to_numpy())
        v3.append(e.assign(保留區段=seg))
    res_v3 = pd.concat(v3).assign(版本="V3 區段留一段") if v3 else pd.DataFrame()

    results = pd.concat([res_full, res_v1, res_v2, res_v3], ignore_index=True)
    bwm = np.mean([v[5]["bw"] for v in runs_data.values()])
    isbw = results["unit"] == "BW"
    results["平均偏差(%)"] = np.where(isbw, (results["mean"] - 1) * 100, np.nan)
    results["RMSE(N)"] = results["RMSE_BW"] * bwm

    # ---------- 存檔 ----------
    par = split(theta)
    wtab = pd.DataFrame([{"foot": s, "feature": p, "weight_N_per_unit": par[s][0][i]} for s in "LR" for i, p in enumerate(P)]
                        + [{"foot": s, "feature": "intercept", "weight_N_per_unit": par[s][1]} for s in "LR"])
    for s in "LR":
        joblib.dump({"foot": s, "weights": dict(zip(P, par[s][0].tolist())), "intercept": float(par[s][1]),
                     "lambda": lam, "positive_weights": POSITIVE_WEIGHTS,
                     "preload": {k: v[5]["preload"][s] for k, v in runs_data.items()},
                     "trained_runs": list(runs_data), "trained_at": stamp,
                     "formula": "F = Σ weights[P_i]·P_i + intercept（負值設 0）；先扣同次錄製的預壓"},
                    out / f"{s}_bw_linear_18pt.joblib")
    with pd.ExcelWriter(out / "bw_linear_18pt_results.xlsx") as xw:
        results.to_excel(xw, sheet_name="結果與驗證", index=False)
        wtab.to_excel(xw, sheet_name="權重(最終模型)", index=False)
        cov.to_excel(xw, sheet_name="感測點覆蓋", index=False)
        pd.DataFrame([{"lambda": k, "CV_bias_RMS_BW": v} for k, v in lam_scores.items()]).to_excel(xw, sheet_name="lambda選擇", index=False)

    fig, ax = plt.subplots(1, 2, figsize=(12, 3.8), dpi=140, sharey=True)
    for k, s in enumerate("LR"):
        ax[k].bar([p[1:] for p in P], par[s][0], color="#3b6fb6" if s == "L" else "#c0392b")
        ax[k].set(title=f"{s} foot weights (intercept = {par[s][1]:.0f} N)", xlabel="sensor P#")
        ax[k].grid(alpha=0.3, axis="y")
    ax[0].set_ylabel("N per reading unit")
    fig.tight_layout(); fig.savefig(out / "weights.png"); plt.close(fig)

    pd.set_option("display.width", 200)
    weak = cov[cov["判斷"] != "OK"]
    if len(weak):
        print("\n單腳站立時受力偏少的點（權重會退回共同值）：")
        print(weak[["foot", "point", "單腳站立時有受力的比例(%)", "判斷"]].round(1).to_string(index=False))
    print(f"\n選到的 lambda = {lam}")
    print("\n=== 結果 ===")
    show = results[results["版本"] != "V3 區段留一段"]
    print(show[["版本", "check", "n", "mean", "unit", "平均偏差(%)", "RMSE(N)", "note"]].round(2).to_string(index=False))
    if len(res_v3):
        print("\n=== V3 區段留一段：每次拿掉一段站立資料不訓練，用其他資料擬合後預測這一段 ===")
        print(res_v3[["保留區段", "check", "n", "mean", "unit"]].round(3).to_string(index=False))
    print(f"\n輸出資料夾：{out.resolve()}")


if __name__ == "__main__":
    main()