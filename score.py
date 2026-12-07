"""スコアリング層 — 柱別スコア → 6通貨スコア → 7ペアの方向性.

設計の要点:
  * すべて「水準」ではなく「変化」で評価する（スイング時間軸のため）
  * 各柱は通貨横断で平均0に揃える。為替は相対ゲームなので、
    全通貨の金利が同時に上がっても誰も強くならない
  * スコアの大きさとは別に「柱の符号一致度」を確信度として出す
  * 時系列全体でスコアを計算するので、前日比・前週比の矢印と
    バックテストが同じコードで賄える

    python score.py             # data.json にスコアを書き込む
    python score.py --backtest  # スコア符号 vs 翌5/10営業日リターンの的中率
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import os
import sys
import warnings

import numpy as np

import config

# 系列の立ち上がり期間は全通貨が NaN になることがある。想定内なので黙らせる。
warnings.filterwarnings("ignore", category=RuntimeWarning, message="Mean of empty slice")
warnings.filterwarnings("ignore", category=RuntimeWarning, message="Degrees of freedom <= 0")
warnings.filterwarnings("ignore", category=RuntimeWarning, message="All-NaN slice encountered")

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(HERE, "data.json")

# z-score を ±100 に潰すときの緩さ。1.5 で z=1.5 → 76、z=3 → 99。
SQUASH = 1.5
# ローリング統計に必要な最低サンプル数
MIN_SAMPLES = 30


# ---------------------------------------------------------------------------
# 系列ユーティリティ
# ---------------------------------------------------------------------------

def load_data(path: str = DATA_PATH) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def as_map(entry) -> dict:
    if not entry:
        return {}
    return dict(zip(entry.get("dates", []), entry.get("values", [])))


def align(series_map: dict, calendar: list) -> np.ndarray:
    """カレンダーに前方補完で貼り付ける。日本・英国・豪州で祝日が
    違うため、素朴に結合すると欠損だらけになる。"""
    out = np.full(len(calendar), np.nan)
    if not series_map:
        return out
    keys = sorted(series_map)
    idx = 0
    last = np.nan
    for i, date in enumerate(calendar):
        while idx < len(keys) and keys[idx] <= date:
            value = series_map[keys[idx]]
            if value is not None:
                last = float(value)
            idx += 1
        out[i] = last
    return out


def diff_n(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full_like(x, np.nan)
    if len(x) > n:
        out[n:] = x[n:] - x[:-n]
    return out


def pct_change_n(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full_like(x, np.nan)
    if len(x) > n:
        with np.errstate(divide="ignore", invalid="ignore"):
            out[n:] = np.where(x[:-n] != 0, x[n:] / x[:-n] - 1.0, np.nan)
    return out


def rolling_z(x: np.ndarray, window: int) -> np.ndarray:
    out = np.full_like(x, np.nan)
    for i in range(len(x)):
        if np.isnan(x[i]):
            continue
        w = x[max(0, i - window + 1): i + 1]
        w = w[~np.isnan(w)]
        if len(w) < MIN_SAMPLES:
            continue
        sd = w.std(ddof=1)
        if sd > 1e-12:
            out[i] = (x[i] - w.mean()) / sd
    return out


def rolling_pct_rank(x: np.ndarray, window: int) -> np.ndarray:
    """直近 window 期間内での順位（0=最安値、1=最高値）。"""
    out = np.full_like(x, np.nan)
    for i in range(len(x)):
        if np.isnan(x[i]):
            continue
        w = x[max(0, i - window + 1): i + 1]
        w = w[~np.isnan(w)]
        if len(w) < MIN_SAMPLES:
            continue
        out[i] = float((w <= x[i]).sum() - 1) / max(1, len(w) - 1)
    return out


def squash(z: np.ndarray, scale: float = SQUASH) -> np.ndarray:
    """z-score を ±100 に圧縮。外れ値がスコアを支配しないようにする。"""
    return 100.0 * np.tanh(np.asarray(z, dtype=float) / scale)


def demean_across(matrix: dict) -> dict:
    """通貨横断で平均0に揃える。為替は相対ゲームなので、
    全通貨が同時に強くなることはありえない。"""
    keys = list(matrix)
    stacked = np.vstack([matrix[k] for k in keys])
    mean = np.nanmean(stacked, axis=0)
    return {k: matrix[k] - mean for k in keys}


def business_days_after(calendar: list, start, end: str):
    """calendar 上で start より後かつ end 以前にある営業日の数。start が無ければ None。"""
    if not start:
        return None
    return max(0, bisect.bisect_right(calendar, end) - bisect.bisect_right(calendar, start))


def nan_safe(value, default=0.0):
    if value is None:
        return default
    v = float(value)
    return default if (math.isnan(v) or math.isinf(v)) else v


# ---------------------------------------------------------------------------
# 通貨インデックス
# ---------------------------------------------------------------------------

def build_currency_indices(fx: dict, calendar: list) -> dict:
    """USD を軸にした5本のレートから、6通貨それぞれの実効インデックスを作る。

    u_X = log(USD 1単位 = ? 通貨X) と置くと、通貨Y のインデックスは
        idx_Y = mean_{X != Y} ( u_X - u_Y )      （u_USD = 0）
    となり、定義から6通貨の合計はゼロになる。
    """
    u = {"USD": np.zeros(len(calendar))}
    for ccy, (pair, invert) in config.USD_LEGS.items():
        arr = fx.get(pair)
        if arr is None:
            u[ccy] = np.full(len(calendar), np.nan)
            continue
        with np.errstate(divide="ignore", invalid="ignore"):
            rate = np.where(arr > 0, (1.0 / arr) if invert else arr, np.nan)
            u[ccy] = np.log(np.where(rate > 0, rate, np.nan))

    indices = {}
    others = config.CURRENCIES
    for y in others:
        stacked = np.vstack([u[x] - u[y] for x in others if x != y])
        indices[y] = np.nanmean(stacked, axis=0)
    return indices


# ---------------------------------------------------------------------------
# 柱① 金利・政策期待
# ---------------------------------------------------------------------------

def pillar_rates(rates: dict) -> tuple[dict, dict]:
    scores, detail = {}, {}
    for ccy in config.CURRENCIES:
        arr = rates[ccy]
        z5 = rolling_z(diff_n(arr, 5), config.Z_LOOKBACK)
        z20 = rolling_z(diff_n(arr, 20), config.Z_LOOKBACK)
        z60 = rolling_z(diff_n(arr, 60), config.Z_LOOKBACK)
        w = config.RATE_SUB_WEIGHTS
        combined = (
            w["d5"] * np.nan_to_num(z5)
            + w["d20"] * np.nan_to_num(z20)
            + w["d60"] * np.nan_to_num(z60)
        )
        # 3成分すべて欠損なら NaN のまま残す
        valid = ~(np.isnan(z5) & np.isnan(z20) & np.isnan(z60))
        combined = np.where(valid, combined, np.nan)
        scores[ccy] = squash(combined)
        detail[ccy] = {"d5": diff_n(arr, 5), "d20": diff_n(arr, 20), "d60": diff_n(arr, 60)}
    return demean_across(scores), detail


# ---------------------------------------------------------------------------
# 柱④ リスクレジーム
# ---------------------------------------------------------------------------

def risk_regime(series: dict, calendar: list) -> tuple[np.ndarray, dict]:
    """+1 に近いほどリスクオン、-1 に近いほどリスクオフ。"""
    comps = {}

    vix = align(as_map(series.get("vix")), calendar)
    comps["VIX"] = -rolling_z(vix, config.Z_LOOKBACK)

    hy = align(as_map(series.get("hy_oas")), calendar)
    comps["HYスプレッド"] = -rolling_z(hy, config.Z_LOOKBACK)

    spx = align(as_map(series.get("eq_USD")), calendar)
    comps["株モメンタム"] = rolling_z(pct_change_n(spx, 20), config.Z_LOOKBACK)

    gold = align(as_map(series.get("gold")), calendar)
    copper = align(as_map(series.get("copper")), calendar)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(copper > 0, gold / copper, np.nan)
    comps["金/銅比"] = -rolling_z(diff_n(ratio, 20), config.Z_LOOKBACK)

    stacked = np.vstack([comps[k] for k in comps])
    mean = np.nanmean(stacked, axis=0)
    regime = np.tanh(np.nan_to_num(mean) / SQUASH)
    return regime, comps


def rolling_beta(y: np.ndarray, x: np.ndarray, window: int) -> np.ndarray:
    """y の x に対する感応度をローリング回帰で推定する。
    リスクβを固定値にすると、レジーム転換に追随できないため。"""
    out = np.full_like(y, np.nan)
    for i in range(len(y)):
        lo = max(0, i - window + 1)
        yy, xx = y[lo:i + 1], x[lo:i + 1]
        mask = ~(np.isnan(yy) | np.isnan(xx))
        if mask.sum() < MIN_SAMPLES:
            continue
        yv, xv = yy[mask], xx[mask]
        var = xv.var(ddof=1)
        if var > 1e-18:
            out[i] = float(np.cov(yv, xv, ddof=1)[0, 1] / var)
    return out


def pillar_risk(indices: dict, series: dict, calendar: list,
                regime: np.ndarray) -> tuple[dict, dict]:
    spx = align(as_map(series.get("eq_USD")), calendar)
    with np.errstate(divide="ignore", invalid="ignore"):
        eq_ret = np.diff(np.log(np.where(spx > 0, spx, np.nan)), prepend=np.nan)

    betas = {}
    for ccy in config.CURRENCIES:
        idx = indices[ccy]
        ccy_ret = np.diff(idx, prepend=np.nan)
        beta = rolling_beta(ccy_ret, eq_ret, config.BETA_LOOKBACK)
        # 推定不能な期間は事前値で埋める（絶対値ではなく相対順位だけ使うので、
        # あとで通貨横断の標準化を通せばスケールの差は吸収される）
        prior = config.RISK_BETA_PRIOR[ccy]
        beta = np.where(np.isnan(beta), np.nan, beta)
        betas[ccy] = (beta, prior)

    # 通貨横断で標準化（共通成分は方向性を生まないので取り除く）
    stacked = np.vstack([betas[c][0] for c in config.CURRENCIES])
    mean = np.nanmean(stacked, axis=0)
    sd = np.nanstd(stacked, axis=0, ddof=1)
    prior_vals = np.array([config.RISK_BETA_PRIOR[c] for c in config.CURRENCIES])
    prior_z = (prior_vals - prior_vals.mean()) / prior_vals.std(ddof=1)

    scores, beta_out = {}, {}
    for i, ccy in enumerate(config.CURRENCIES):
        beta = betas[ccy][0]
        with np.errstate(invalid="ignore"):
            bz = np.where(sd > 1e-9, (beta - mean) / sd, np.nan)
        bz = np.where(np.isnan(bz), prior_z[i], bz)
        scores[ccy] = squash(regime * bz)
        beta_out[ccy] = beta
    return demean_across(scores), beta_out


# ---------------------------------------------------------------------------
# 柱⑤ 固有要因
# ---------------------------------------------------------------------------

def pillar_idio(series: dict, fx: dict, calendar: list) -> tuple[dict, dict]:
    n = len(calendar)
    scores = {c: np.zeros(n) for c in config.CURRENCIES}
    notes = {c: "" for c in config.CURRENCIES}

    # AUD: 銅と中国株。資源国通貨の代表的なドライバ。
    copper = align(as_map(series.get("copper")), calendar)
    china = align(as_map(series.get("china")), calendar)
    z_copper = rolling_z(pct_change_n(copper, 20), config.Z_LOOKBACK)
    z_china = rolling_z(pct_change_n(china, 20), config.Z_LOOKBACK)
    scores["AUD"] = squash(0.6 * np.nan_to_num(z_copper) + 0.4 * np.nan_to_num(z_china))
    notes["AUD"] = "銅・中国株"

    # JPY: 原油。日本は輸入国なので原油高は円にとってマイナス。
    oil = align(as_map(series.get("oil")), calendar)
    z_oil = rolling_z(pct_change_n(oil, 20), config.Z_LOOKBACK)
    scores["JPY"] = squash(-np.nan_to_num(z_oil))
    notes["JPY"] = "原油(輸入国)"

    # CHF: EURCHF が過去1年のレンジ下限に近いほど SNB の介入警戒が高まり、
    #      フラン高が抑えられやすい。
    eurusd, usdchf = fx.get("EURUSD"), fx.get("USDCHF")
    if eurusd is not None and usdchf is not None:
        eurchf = eurusd * usdchf
        pct = rolling_pct_rank(eurchf, config.Z_LOOKBACK)
        scores["CHF"] = np.where(np.isnan(pct), 0.0, 100.0 * (2.0 * pct - 1.0))
        notes["CHF"] = "SNB介入警戒(EURCHF水準)"

    return demean_across(scores), notes


# ---------------------------------------------------------------------------
# 統合
# ---------------------------------------------------------------------------

# 金利の効き具合を測る4通りの設定（変化の日数, 相関の窓）。1つの設定だけで判定すると
# 窓の取り方で符号が変わるので、4通りすべてがそろったときだけ「効いている」等と言う。
RATE_LINK_SPECS = ((5, 120), (5, 250), (10, 120), (20, 250))


def rate_link(rate_diff: np.ndarray, price: np.ndarray) -> dict:
    """ペアの「金利差の変化」と「為替の変化」の相関。表示専用でスコアには入れない。

    金利柱は「金利差が開けば通貨高」を全ペアに同じ符号で当てはめているが、2026-12 時点で
    円絡みの3ペアはこの関係がほぼゼロ（USDJPY +0.03〜+0.12）、EURUSD・AUDUSD・USDCHF は
    +0.3〜+0.7 と、ペアによって効き方が大きく違う。関係が今も効いているかを画面に出す。
    """
    corrs = []
    for n, w in RATE_LINK_SPECS:
        x = diff_n(rate_diff, n)[-w:]
        y = pct_change_n(price, n)[-w:]
        mask = ~(np.isnan(x) | np.isnan(y))
        if mask.sum() < MIN_SAMPLES or np.std(x[mask]) < 1e-12 or np.std(y[mask]) < 1e-12:
            corrs.append(None)
            continue
        corrs.append(round(float(np.corrcoef(x[mask], y[mask])[0, 1]), 2))
    valid = [c for c in corrs if c is not None]
    if len(valid) < len(corrs):
        state = "unknown"
    elif all(c >= 0.2 for c in valid):
        state = "working"     # 金利差どおりに動いている
    elif all(c <= -0.2 for c in valid):
        state = "inverse"     # 金利差と逆に動いている
    elif all(abs(c) < 0.15 for c in valid):
        state = "off"         # 金利差と関係なく動いている
    else:
        state = "mixed"       # 設定によって結果が割れる
    return {"corrs": corrs, "specs": [list(s) for s in RATE_LINK_SPECS], "state": state}


def combine(pillars: dict) -> np.ndarray:
    weights = {p: config.PILLAR_WEIGHTS_FULL[p] for p in config.PHASE1_PILLARS}
    total = sum(weights.values())
    acc = None
    for name, w in weights.items():
        term = np.nan_to_num(pillars[name]) * (w / total)
        acc = term if acc is None else acc + term
    return acc


def bias_from_score(diff: float) -> int:
    if diff >= config.BIAS_STRONG:
        return 2
    if diff >= config.BIAS_MILD:
        return 1
    if diff <= -config.BIAS_STRONG:
        return -2
    if diff <= -config.BIAS_MILD:
        return -1
    return 0


def conviction_label(value: float) -> str:
    if value >= 0.65:
        return "高"
    if value >= 0.35:
        return "中"
    return "低"


def compute(data: dict) -> dict:
    series = data.get("series", {})

    # カレンダーは為替系列（最も欠損が少ない）から作る
    cal_set: set = set()
    for pair in config.PAIR_NAMES:
        cal_set |= set(as_map(series.get(f"fx_{pair}")))
    calendar = sorted(cal_set)
    if len(calendar) < 80:
        raise SystemExit(f"為替系列が不足しています（{len(calendar)}日分）。先に fetch_market.py を実行してください。")

    fx = {p: align(as_map(series.get(f"fx_{p}")), calendar) for p in config.PAIR_NAMES}
    rates = {c: align(as_map(series.get(config.RATE_SOURCES[c]["key"])), calendar)
             for c in config.CURRENCIES}

    indices = build_currency_indices(fx, calendar)
    regime, regime_comps = risk_regime(series, calendar)

    p_rates, rate_detail = pillar_rates(rates)
    p_risk, betas = pillar_risk(indices, series, calendar, regime)
    p_idio, idio_notes = pillar_idio(series, fx, calendar)

    pillars = {"rates": p_rates, "risk": p_risk, "idio": p_idio}
    totals = {c: combine({k: v[c] for k, v in pillars.items()}) for c in config.CURRENCIES}
    totals = demean_across(totals)

    last = len(calendar) - 1

    def at(arr, offset=0):
        i = last - offset
        return nan_safe(arr[i]) if 0 <= i < len(arr) else 0.0

    # --- 通貨ごとの結果 ---
    currencies = {}
    for ccy in config.CURRENCIES:
        meta = config.RATE_SOURCES[ccy]
        currencies[ccy] = {
            "score": round(at(totals[ccy]), 1),
            "d1": round(at(totals[ccy]) - at(totals[ccy], 1), 1),
            "d5": round(at(totals[ccy]) - at(totals[ccy], 5), 1),
            "pillars": {k: round(at(v[ccy]), 1) for k, v in pillars.items()},
            "beta": round(at(betas[ccy]), 3),
            "rate": {
                "label": meta["label"],
                "tenor": meta["tenor"],
                "proxy": meta["proxy"],
                "value": round(at(rates[ccy]), 3),
                "d5": round(at(rate_detail[ccy]["d5"]) * 100, 1),    # bp
                "d20": round(at(rate_detail[ccy]["d20"]) * 100, 1),  # bp
            },
            "idio_note": idio_notes[ccy],
        }

    # --- ペアごとの結果 ---
    pillar_w = {p: config.PILLAR_WEIGHTS_FULL[p] for p in config.PHASE1_PILLARS}
    hist_len = min(120, len(calendar))
    hist_from = len(calendar) - hist_len
    pairs = {}
    for name, base, quote in config.PAIRS:
        diff_now = at(totals[base]) - at(totals[quote])
        bias = bias_from_score(diff_now)

        contribs = {}
        for p in config.PHASE1_PILLARS:
            contribs[p] = at(pillars[p][base]) - at(pillars[p][quote])

        # 確信度 = 柱の符号一致度 × スコアの大きさ
        if abs(diff_now) < 1e-9:
            agreement = 0.0
        else:
            matched = sum(pillar_w[p] for p in contribs
                          if contribs[p] * diff_now > 0)
            agreement = matched / sum(pillar_w.values())
        conviction = agreement * min(1.0, abs(diff_now) / config.BIAS_STRONG)

        # 金利差 vs 為替の乖離
        rate_diff = rates[base] - rates[quote]
        z_rate = rolling_z(diff_n(rate_diff, 20), config.Z_LOOKBACK)
        z_fx = rolling_z(pct_change_n(fx[name], 20), config.Z_LOOKBACK)
        div_series = z_fx - z_rate
        divergence = at(z_fx) - at(z_rate)

        drivers = sorted(contribs.items(), key=lambda kv: -abs(kv[1]))
        pairs[name] = {
            "base": base,
            "quote": quote,
            "score": round(diff_now, 1),
            "bias": bias,
            "bias_label": config.BIAS_LABELS[bias],
            "conviction": round(conviction, 2),
            "conviction_label": conviction_label(conviction),
            "price": round(at(fx[name]), 5),
            "chg5": round(at(pct_change_n(fx[name], 5)) * 100, 2),
            "chg20": round(at(pct_change_n(fx[name], 20)) * 100, 2),
            "rate_diff": round(at(rate_diff), 3),
            "rate_diff_d20": round(at(diff_n(rate_diff, 20)) * 100, 1),  # bp
            "divergence": round(divergence, 2),
            "divergence_series": [round(nan_safe(div_series[i]), 2)
                                  for i in range(hist_from, len(calendar))],
            "drivers": [{"pillar": p, "label": config.PILLAR_LABELS[p], "contrib": round(v, 1)}
                        for p, v in drivers],
            "proxy_rate": config.RATE_SOURCES[base]["proxy"] or config.RATE_SOURCES[quote]["proxy"],
            "rate_link": rate_link(rate_diff, fx[name]),
        }

    # --- 履歴（矢印・チャート用） ---
    tail = calendar[-120:]
    offset = len(calendar) - len(tail)
    history = {"dates": tail}
    for ccy in config.CURRENCIES:
        history[ccy] = [round(nan_safe(totals[ccy][offset + i]), 1) for i in range(len(tail))]

    # --- 改定の可視化 ---
    # 金利系列は数日遅れて届くため、carry-forward した値の上を d5/d20/d60 の窓が
    # 滑る。その結果、既に発表した日付のスコアが後から書き換わる。黙って起きると
    # 「あの日の見立て」が何に対する見立てだったのか追えなくなるので、差分を出す。
    # 比べるのは現行の版（同じ計算式）で発表した日だけ。別の版と比べると計算式の違いまで
    # 「改定」に数えてしまう（2026-12 まで画面に出ていた「最大53.7点」はこれが混ざっていた）。
    # 基準日から REVISION_SETTLE_DAYS 営業日より前の日だけを「確定済み」として集計する。
    published = data.get("published") or {}
    settled_until = calendar[max(0, last - REVISION_SETTLE_DAYS)]
    idx_of = {d: i for i, d in enumerate(calendar)}
    revisions, flips, abs_by_ccy = {}, {p: [0, 0] for p in config.PAIR_NAMES}, \
        {c: [] for c in config.CURRENCIES}
    for date in sorted(published):
        e = published[date]
        if e.get("v") != config.MODEL_VERSION or date > settled_until or date not in idx_of:
            continue
        i = idx_of[date]
        deltas = {c: round(nan_safe(totals[c][i]) - e["s"][c], 1)
                  for c in config.CURRENCIES if c in e.get("s", {})}
        for c, v in deltas.items():
            abs_by_ccy[c].append(abs(v))
        for p, b, q in config.PAIRS:
            if p in e.get("b", {}):
                flips[p][1] += 1
                flips[p][0] += int(bias_from_score(nan_safe(totals[b][i]) - nan_safe(totals[q][i]))
                                   != e["b"][p])
        if date >= tail[0] and deltas and any(abs(v) >= 0.1 for v in deltas.values()):
            revisions[date] = deltas
    revised_max = max((abs(v) for d in revisions.values() for v in d.values()), default=0.0)
    settled_days = max((f[1] for f in flips.values()), default=0)

    regime_now = nan_safe(regime[last])
    if regime_now >= 0.35:
        regime_label = "リスクオン"
    elif regime_now >= 0.1:
        regime_label = "ややリスクオン"
    elif regime_now > -0.1:
        regime_label = "中立"
    elif regime_now > -0.35:
        regime_label = "ややリスクオフ"
    else:
        regime_label = "リスクオフ"

    implemented = sum(config.PILLAR_WEIGHTS_FULL[p] for p in config.PHASE1_PILLARS)
    return {
        "as_of": calendar[last],
        "computed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "implemented_weight": round(implemented, 2),
        "pillar_weights": {p: config.PILLAR_WEIGHTS_FULL[p] for p in config.PHASE1_PILLARS},
        "pillar_labels": config.PILLAR_LABELS,
        "regime": {
            "value": round(regime_now, 2),
            "label": regime_label,
            "components": {k: round(nan_safe(v[last]), 2) for k, v in regime_comps.items()},
        },
        "currencies": currencies,
        "pairs": pairs,
        "history": history,
        # 通貨ごとの金利系列の鮮度。金利柱は重み最大なので、ここが古い通貨の
        # スコアは「観測ゼロで窓だけ動いた」結果である可能性がある。
        "rate_freshness": {
            ccy: {
                # 基準日までに金利の観測が来ていない営業日数。3以上なら、その通貨の金利柱は
                # 後から届く観測で書き換わる「暫定」の値（豪10年は週1回更新で木曜に6〜7日遅れる）
                "lag_bd": business_days_after(
                    calendar,
                    (data.get("sources", {}).get(config.RATE_SOURCES[ccy]["key"], {})
                     .get("last_date")),
                    calendar[last]),
                "last_date": (data.get("sources", {})
                              .get(config.RATE_SOURCES[ccy]["key"], {}).get("last_date")),
                "stale_days": (data.get("sources", {})
                               .get(config.RATE_SOURCES[ccy]["key"], {}).get("stale_days")),
                "stale": bool((data.get("sources", {})
                               .get(config.RATE_SOURCES[ccy]["key"], {}) or {}).get("stale")),
            }
            for ccy in config.CURRENCIES
        },
        "revisions": {
            "version": config.MODEL_VERSION,
            "settled_days": settled_days,
            "by_date": revisions, "dates": len(revisions),
            "max_abs": round(revised_max, 1),
            # ペアごとに「発表後に判定が変わった割合」[変わった日数, 確定済みの発表日数]
            "by_pair_flip": flips,
            "by_ccy_median": {c: (round(float(np.median(v)), 1) if v else None)
                              for c, v in abs_by_ccy.items()},
            # 現行の版の確定済みデータが溜まるまでの参考値（前の版の実測。config 参照）
            "reference": config.REVISION_REFERENCE,
        },
        "_internal": {"calendar": calendar, "totals": {c: totals[c].tolist() for c in config.CURRENCIES},
                      "fx": {p: fx[p].tolist() for p in config.PAIR_NAMES},
                      # --backtest 用。柱を個別に評価できないと、重みが直感のままになる。
                      "pillars": {name: {c: arr[c].tolist() for c in config.CURRENCIES}
                                  for name, arr in pillars.items()},
                      "indices": {c: indices[c].tolist() for c in config.CURRENCIES}},
    }


# ---------------------------------------------------------------------------
# バックテスト
# ---------------------------------------------------------------------------

def forward_return(price: np.ndarray, horizon: int) -> np.ndarray:
    """horizon 営業日先までの単純リターン。末尾 horizon 本は NaN。"""
    fwd = np.full(len(price), np.nan)
    if len(price) > horizon:
        with np.errstate(divide="ignore", invalid="ignore"):
            fwd[:-horizon] = np.where(price[:-horizon] != 0,
                                      price[horizon:] / price[:-horizon] - 1.0, np.nan)
    return fwd


def pair_hit_rate(totals: dict, fx: dict, horizon: int, threshold: float,
                  lo: int = 0, hi: int | None = None, pairs=None) -> tuple[int, int]:
    """ペア合算の的中数と件数。lo/hi でカレンダーの窓を切り、pairs でペアを絞る。"""
    hits = total = 0
    for pair, base, quote in config.PAIRS:
        if pairs is not None and pair not in pairs:
            continue
        score = totals[base] - totals[quote]
        fwd = forward_return(fx[pair], horizon)
        mask = ~np.isnan(fwd) & ~np.isnan(score) & (np.abs(score) >= threshold)
        mask[:lo] = False
        if hi is not None:
            mask[hi:] = False
        if mask.sum():
            hits += int((np.sign(score[mask]) == np.sign(fwd[mask])).sum())
            total += int(mask.sum())
    return hits, total


def combine_weighted(pillars: dict, weights: dict) -> dict:
    """combine() と同じ式を、任意の重みで通貨ごとに適用する。"""
    total_w = sum(weights.values())
    out = {}
    for ccy in config.CURRENCIES:
        acc = None
        for name, w in weights.items():
            term = np.nan_to_num(np.asarray(pillars[name][ccy], dtype=float)) * (w / total_w)
            acc = term if acc is None else acc + term
        out[ccy] = acc
    return demean_across(out)


# 発表から何営業日たてば「確定済み」とみなして改定を数えるか。金利の遅れは最大で
# 豪10年の6〜7営業日なので、それを超える8営業日とする。
REVISION_SETTLE_DAYS = 8

# 成績の集計で使う閾値のはしごと保有期間
THRESHOLD_LADDER = (0, 15, 30, 45, 60)
TR_HORIZONS = (5, 10)
# 発表時の記録の保持日数と、損益で引く往復コスト（pip）
PUBLISHED_KEEP = 800
PIP_COST_ROUND_TRIP = 1.5


def hit_pct(hits_total) -> float | None:
    hits, total = hits_total
    return round(hits / total * 100, 1) if total else None


def track_record_recomputed(result: dict, recent: int = 120, block: int = 60) -> dict:
    """確定データでの再計算による成績。print せず dict で返す（data.json に保存して画面に出す）。

    後から届いた金利も使って過去のスコアを計算し直しているので、実際に画面に出た判定
    （published）の成績より有利な参考値になる。値はすべて [的中数, 件数]。
    全期間の平均は直近の劣化を覆い隠すので、窓と60日ブロックに割った値も持つ。
    """
    internal = result["_internal"]
    calendar = internal["calendar"]
    totals = {c: np.array(v) for c, v in internal["totals"].items()}
    fx = {p: np.array(v) for p, v in internal["fx"].items()}
    n = len(calendar)
    mild = config.BIAS_MILD

    def hits(threshold, lo=0, hi=None, pairs=None):
        return {f"h{h}": list(pair_hit_rate(totals, fx, h, threshold, lo, hi, pairs))
                for h in TR_HORIZONS}

    ladder = [{"threshold": t, **hits(t)} for t in THRESHOLD_LADDER]
    # 閾値を上げるほど的中率が上がっているか。中立ゾーンを広く取った当初の根拠だった性質で、
    # 成り立たなくなったら画面とバックテストの説明を自動で切り替える。
    monotonic = all(
        hit_pct(a[k]) is not None and hit_pct(b[k]) is not None and hit_pct(b[k]) >= hit_pct(a[k])
        for k in (f"h{h}" for h in TR_HORIZONS)
        for a, b in zip(ladder, ladder[1:]))

    split = max(0, n - recent)
    h0 = TR_HORIZONS[0]
    blocks = []
    # 末尾に揃える。直近ブロックが切り落とされると劣化の検知という目的を果たさない。
    for start in range(n % block, n - block + 1, block):
        hh, tt = pair_hit_rate(totals, fx, h0, mild, start, start + block)
        if tt:
            blocks.append({"from": calendar[start], "to": calendar[start + block - 1],
                           f"h{h0}": [hh, tt]})
    return {
        "basis": "recomputed",
        "period": [calendar[0], calendar[-1]],
        "days": n,
        "threshold": mild,
        "overall": hits(mild),
        "by_pair": {p: hits(mild, pairs=[p]) for p in config.PAIR_NAMES},
        "ladder": ladder,
        "monotonic": monotonic,
        "windows": {
            "recent": {"days": n - split, **hits(mild, split)},
            "before": {"days": split, **hits(mild, 0, split)},
        },
        "blocks": blocks,
    }


def _cells(row: dict) -> str:
    out = ""
    for h in TR_HORIZONS:
        ht = row[f"h{h}"]
        pct = hit_pct(ht)
        out += (f"{pct:>13.1f}%" if pct is not None else f"{'-':>14}") + f"{ht[1]:>8}"
    return out


def _head(label: str, width: int) -> str:
    return f"{label:<{width}}" + "".join(f"{'翌' + str(h) + '営業日':>14}{'件数':>8}" for h in TR_HORIZONS)


def print_recomputed(tr: dict) -> None:
    """track_record_recomputed() の表示。"""
    mild = tr["threshold"]
    print(f"確定データでの再計算（本番より有利な参考値）  期間: {tr['period'][0]} 〜 "
          f"{tr['period'][1]}  ({tr['days']}営業日)")
    print("※ 後から届いた金利も使って過去のスコアを計算し直した成績です。"
          "実際に画面に出た判定の成績ではありません\n")
    print(_head("ペア", 14))
    for pair, row in tr["by_pair"].items():
        print(f"{pair:<14}" + _cells(row))
    print(f"{'全体':<14}" + _cells(tr["overall"]))

    print("\n閾値ごとの的中率（全ペア合算）")
    print(_head("閾値", 20))
    for row in tr["ladder"]:
        t = row["threshold"]
        name = ("閾値なし" if t == 0 else f"|スコア差|>={t}") + ("  ←現行" if t == mild else "")
        print(f"{name:<20}" + _cells(row))
    print(f"\n※ 上の表とペア別の表は |スコア差| < {mild} の中立ゾーンを判定から除外しています")
    if tr["monotonic"]:
        print("※ 閾値を上げるほど的中率が上がっています（中立ゾーンを広く取る根拠と整合）")
    else:
        print("※ 閾値を上げても的中率は上がっていません。強さと的中率の関係は確認できません"
              "（中立ゾーン ±30 は2026年8月の較正値のまま据え置き）")

    w = tr["windows"]
    print(f"\n窓別の的中率（|スコア差|>={mild}、全ペア合算）— 劣化の検知用")
    print(_head("窓", 24))
    print(f"{'全期間':<24}" + _cells(tr["overall"]))
    print(f"{'直近' + str(w['recent']['days']) + '営業日':<24}" + _cells(w["recent"]))
    print(f"{'それ以前(' + str(w['before']['days']) + '営業日)':<24}" + _cells(w["before"]))

    h0 = TR_HORIZONS[0]
    print(f"\n60営業日ブロックごとの推移（翌{h0}営業日、|スコア差|>={mild}）")
    for b in tr["blocks"]:
        hh, tt = b[f"h{h0}"]
        pct = hh / tt * 100
        print(f"  {b['from']} 〜 {b['to']}  {pct:>5.1f}%  (n={tt:>3})  {'#' * int(round(pct / 5))}")


def backtest_pillars(pillars: dict, indices: dict, totals: dict, horizons=(5, 10, 20)) -> None:
    """柱ごとの予測力。重みを直感で決めないための材料。"""
    print("\n柱別の予測力 — スコアと『対バスケット超過リターン』の先行相関")
    print("（6通貨をプールして計測。上位/下位20%は超過リターンの平均）")
    print(f"{'柱':<14}{'重み':>6}", end="")
    for h in horizons:
        print(f"{'先' + str(h) + '日 相関':>12}{'上位20%':>10}{'下位20%':>10}", end="")
    print()

    series = {"総合スコア": (totals, None)}
    for name in config.PHASE1_PILLARS:
        series[config.PILLAR_LABELS[name]] = (pillars[name], config.PILLAR_WEIGHTS_FULL[name])

    for label, (sig_map, weight) in series.items():
        print(f"{label:<14}{('—' if weight is None else f'{weight:.2f}'):>6}", end="")
        for h in horizons:
            xs, ys = [], []
            for ccy in config.CURRENCIES:
                sig = np.asarray(sig_map[ccy], dtype=float)
                idx = np.asarray(indices[ccy], dtype=float)
                fwd = np.full(len(idx), np.nan)
                if len(idx) > h:
                    fwd[:-h] = 100.0 * (idx[h:] - idx[:-h])
                mask = ~(np.isnan(sig) | np.isnan(fwd))
                xs.append(sig[mask])
                ys.append(fwd[mask])
            x, y = np.concatenate(xs), np.concatenate(ys)
            if len(x) < 50:
                print(f"{'-':>12}{'-':>10}{'-':>10}", end="")
                continue
            corr = float(np.corrcoef(x, y)[0, 1])
            hi = y[x >= np.percentile(x, 80)].mean()
            lo = y[x <= np.percentile(x, 20)].mean()
            print(f"{corr:>+12.3f}{hi:>+9.3f}%{lo:>+9.3f}%", end="")
        print()
    print("※ 相関の符号と重みが噛み合っていないなら、重みは測定で見直す余地があります")


def backtest_weights(pillars: dict, fx: dict, horizons) -> None:
    """重み感応度。ここでは重みを変更しない — 変更判断のための材料だけ出す。"""
    current = tuple(config.PILLAR_WEIGHTS_FULL[p] for p in ("rates", "risk", "idio"))
    candidates = [current, (0.40, 0.00, 0.08), (0.40, 0.10, 0.25),
                  (0.33, 0.33, 0.33), (1.00, 0.00, 0.00), (0.00, 0.00, 1.00)]
    seen, uniq = set(), []
    for cand in candidates:
        if cand not in seen and sum(cand) > 0:
            seen.add(cand)
            uniq.append(cand)

    print(f"\n重み感応度（|スコア差|>={config.BIAS_MILD}、全ペア合算）— 変更はしていません")
    print(f"{'rates/risk/idio':<20}", end="")
    for h in horizons:
        print(f"{'翌' + str(h) + '営業日':>14}{'件数':>8}", end="")
    print()
    for wr, wk, wi in uniq:
        weights = {"rates": wr, "risk": wk, "idio": wi}
        totals_w = combine_weighted(pillars, weights)
        mark = "  ←現行" if (wr, wk, wi) == current else ""
        print(f"{f'{wr:.2f}/{wk:.2f}/{wi:.2f}' + mark:<20}", end="")
        for h in horizons:
            hits, total = pair_hit_rate(totals_w, fx, h, config.BIAS_MILD)
            pct = hits / total * 100 if total else float("nan")
            print(f"{pct:>13.1f}%{total:>8}", end="")
        print()
    print("※ 件数が重みごとに変わるのは、閾値を超えるシグナル数が変わるためです")
    print("※ 差が数pt程度なら、この標本では優劣は判定できません。重みは据え置きが既定です")


def _sign(x) -> int:
    x = float(x)
    return int(x > 0) - int(x < 0)


def _pnl_stats(rets: list, years: float) -> dict | None:
    """発表ごとの区間リターンから年率・シャープ・t値・最大DDを出す。"""
    if len(rets) < 2 or years <= 0:
        return None
    r = np.array(rets)
    sd = float(r.std(ddof=1))
    equity = np.cumprod(1.0 + r)
    peak = np.maximum.accumulate(np.concatenate([[1.0], equity]))[1:]
    per_year = len(r) / years
    return {
        "periods": len(r),
        "total": round(float(equity[-1] - 1.0) * 100, 2),
        "annual": round(float(equity[-1] ** (1.0 / years) - 1.0) * 100, 2),
        "sharpe": round(float(r.mean() / sd * math.sqrt(per_year)), 2) if sd > 0 else None,
        "t": round(float(r.mean() / sd * math.sqrt(len(r))), 2) if sd > 0 else None,
        "max_dd": round(float((equity / peak - 1.0).min()) * 100, 2),
    }


def published_stats(rows: list, calendar: list, close: dict) -> dict:
    """1つの版の発表記録の成績。rows は [(日付, 記録)] の日付順。

    - 日次: 中立でない判定ごとに、発表時の為替から h 営業日後の確定終値までの騰落の向きを照合
    - 局面: 同じペアで同じ向きの判定が発表日ベースで続く一続き。入口の日から計測
      （日次は前後で重なるので、独立に近い数え方として局面も持つ）
    - 損益: 発表時の判定どおり各ペア1/7、次の発表時の為替まで保有。往復1.5pip
    """
    dates = [d for d, _ in rows]
    idx = [bisect.bisect_left(calendar, d) for d in dates]  # 休場日なら次の営業日
    hz = [f"h{h}" for h in TR_HORIZONS]

    def fwd(p, k, h, px):
        i = idx[k]
        if not px or i + h >= len(calendar):
            return None
        c = close[p][i + h]
        return None if np.isnan(c) else c / px - 1.0

    daily = {k: [0, 0] for k in hz}
    by_pair = {p: {"episodes": 0, **{k: [0, 0] for k in hz}} for p in config.PAIR_NAMES}
    for p in config.PAIR_NAMES:
        prev = 0
        for k, (_, e) in enumerate(rows):
            b = e["b"].get(p, 0)
            sgn = _sign(b)
            if sgn:
                entry = sgn != _sign(prev)
                if entry:
                    by_pair[p]["episodes"] += 1
                for h, key in zip(TR_HORIZONS, hz):
                    r = fwd(p, k, h, e["px"].get(p))
                    if r is None:
                        continue
                    daily[key][1] += 1
                    daily[key][0] += int(_sign(r) == sgn)
                    if entry:
                        by_pair[p][key][1] += 1
                        by_pair[p][key][0] += int(_sign(r) == sgn)
            prev = b
    episodes = {k: [sum(by_pair[p][k][0] for p in by_pair), sum(by_pair[p][k][1] for p in by_pair)]
                for k in hz}

    rets, base = [], []
    pos_prev = {p: 0 for p in config.PAIR_NAMES}
    for k in range(len(rows) - 1):
        e0, e1 = rows[k][1], rows[k + 1][1]
        r = rb = cost = 0.0
        for p in config.PAIR_NAMES:
            px0, px1 = e0["px"].get(p), e1["px"].get(p)
            if not px0 or not px1:
                continue
            move = px1 / px0 - 1.0
            pos = _sign(e0["b"].get(p, 0))
            pip = 0.01 if p.endswith("JPY") else 0.0001
            cost += abs(pos - pos_prev[p]) * (PIP_COST_ROUND_TRIP / 2) * pip / px0 / len(config.PAIR_NAMES)
            r += pos * move / len(config.PAIR_NAMES)
            rb += move / len(config.PAIR_NAMES)
            pos_prev[p] = pos
        rets.append(r - cost)
        base.append(rb)

    span = bisect.bisect_right(calendar, dates[-1]) - bisect.bisect_left(calendar, dates[0])
    on_calendar = len(set(dates) & set(calendar))
    years = max(span - 1, 1) / 252
    out = {
        "from": dates[0], "to": dates[-1], "days": len(rows),
        "missing": max(0, span - on_calendar),
        "daily": daily, "episodes": episodes, "by_pair": by_pair,
        "pnl": _pnl_stats(rets, years), "baseline": _pnl_stats(base, years),
    }
    out["verdict"] = published_verdict(out)
    return out


def published_verdict(stats: dict) -> str:
    """事前に固定した判定規則。数字を見てから基準を動かさないために config に置いている。"""
    if stats["days"] < config.VERDICT_MIN_DAYS:
        return "insufficient"
    pnl, base = stats.get("pnl") or {}, stats.get("baseline") or {}
    t, sh, bsh = pnl.get("t"), pnl.get("sharpe"), base.get("sharpe")
    if t is not None and t >= config.VERDICT_T and sh is not None and bsh is not None and sh > bsh:
        return "edge"
    if t is not None and t <= -config.VERDICT_T:
        return "adverse"
    return "none"


def track_record_published(published: dict, result: dict) -> dict:
    """発表時の記録を版ごとに集計する。計算式が違う版の成績は混ぜない。"""
    internal = result["_internal"]
    calendar = internal["calendar"]
    close = {p: np.array(v, dtype=float) for p, v in internal["fx"].items()}
    by_version: dict = {}
    for d in sorted(published):
        by_version.setdefault(published[d].get("v", 1), []).append((d, published[d]))
    versions = {str(v): published_stats(rows, calendar, close) for v, rows in by_version.items()}
    return {"current_version": config.MODEL_VERSION, "versions": versions}


VERDICT_TEXT = {
    "insufficient": "まだ判定できない（発表日数が足りない）",
    "edge": "優位性あり（事前に決めた基準を満たした）",
    "adverse": "逆に外れている（t値が −2 以下）",
    "none": "優位性は確認できない",
}


def print_published(pub: dict) -> None:
    print("発表時ベースの成績（実際に画面に出た判定）")
    print(f"判定規則: 発表 {config.VERDICT_MIN_DAYS} 日以上で、t値 ≧ {config.VERDICT_T:g} かつ"
          "全ペア買い持ちよりシャープが高ければ「優位性あり」\n")
    cur = str(pub["current_version"])
    if cur not in pub["versions"]:
        print(f"版{cur}（現行）: まだ発表の記録がありません")
    for v in sorted(pub["versions"], key=int, reverse=True):
        s = pub["versions"][v]
        tag = "現行" if v == cur else "参考・計算式が違う"
        print(f"版{v}（{tag}）: {s['from']} 〜 {s['to']}  発表 {s['days']}日（欠測 {s['missing']}日）")
        for name, key in (("日次", "daily"), ("局面", "episodes")):
            cells = "  ".join(f"翌{h}日 {s[key][f'h{h}'][0]}/{s[key][f'h{h}'][1]}"
                              + (f" ({hit_pct(s[key][f'h{h}']):.1f}%)" if s[key][f'h{h}'][1] else "")
                              for h in TR_HORIZONS)
            print(f"  {name}  {cells}")
        pnl, base = s.get("pnl"), s.get("baseline")
        if pnl and base:
            print(f"  損益  年率 {pnl['annual']:+.2f}%  シャープ {pnl['sharpe']}  t値 {pnl['t']}  "
                  f"最大DD {pnl['max_dd']:.2f}%  ／ 全ペア買い持ち 年率 {base['annual']:+.2f}%  "
                  f"シャープ {base['sharpe']}")
        print(f"  判定  {VERDICT_TEXT[s['verdict']]}\n")


def backtest(result: dict, published: dict | None = None) -> None:
    if published:
        print_published(track_record_published(published, result))
    tr = track_record_recomputed(result)
    print_recomputed(tr)

    internal = result["_internal"]
    pillars = {name: {c: np.array(v) for c, v in arrs.items()}
               for name, arrs in internal.get("pillars", {}).items()}
    indices = {c: np.array(v) for c, v in internal.get("indices", {}).items()}
    totals = {c: np.array(v) for c, v in internal["totals"].items()}
    fx = {p: np.array(v) for p, v in internal["fx"].items()}
    if pillars and indices:
        backtest_pillars(pillars, indices, totals)
        backtest_weights(pillars, fx, TR_HORIZONS)

    print("\n※ 日次サンプルは重複が大きく（10日保有なら実質独立は約1/10）、")
    print("   件数の少ない行は統計的に有意とまでは言えません。参考値として扱ってください")


def published_entry(result: dict) -> dict:
    """その日に画面に出した値の記録。成績はこれだけで計算できる形にしておく。"""
    return {
        "v": config.MODEL_VERSION,
        "t": result["computed_at"],
        "s": {c: result["currencies"][c]["score"] for c in config.CURRENCIES},
        "b": {p: result["pairs"][p]["bias"] for p in config.PAIR_NAMES},
        "px": {p: result["pairs"][p]["price"] for p in config.PAIR_NAMES},
        "lag": {c: result["rate_freshness"][c]["lag_bd"] for c in config.CURRENCIES},
    }


def merge_published(published: dict, date: str, entry: dict) -> bool:
    """同じ日付が複数あれば、先に発表したほう（t が小さいほう）を残す。後から上書きしない。"""
    cur = published.get(date)
    if cur is None or entry.get("t", "") < cur.get("t", ""):
        published[date] = entry
        return True
    return False


def backfill_published(existing: dict) -> dict:
    """git 履歴の data.json から発表時の記録を復元する。

    過去の data.json は発表当時のままコミットされているので、画面に出た値をそのまま取れる
    （2026-12 に確認: 8/31〜12/4 の発表データを現行コードで再計算すると発表値と最大0.05点差で一致）。
    版は data.json の model_version、無ければ config.MODEL_VERSION_STARTS の日付で決める。
    """
    import subprocess

    try:
        out = subprocess.run(["git", "log", "--format=%H", "--", "data.json"],
                             cwd=HERE, capture_output=True, text=True, check=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        print(f"git 履歴を読めませんでした: {exc}", file=sys.stderr)
        return existing

    published = dict(existing)
    added = 0
    for sha in reversed(out.stdout.split()):  # 古い順
        try:
            blob = subprocess.run(["git", "show", f"{sha}:data.json"],
                                  cwd=HERE, capture_output=True, text=True, check=True)
            old = json.loads(blob.stdout)
        except (subprocess.CalledProcessError, json.JSONDecodeError, MemoryError):
            continue
        sc = old.get("scores") or {}
        as_of, pairs, ccys = sc.get("as_of"), sc.get("pairs") or {}, sc.get("currencies") or {}
        if not as_of or not sc.get("computed_at"):
            continue
        if any(p not in pairs for p in config.PAIR_NAMES) or any(c not in ccys for c in config.CURRENCIES):
            continue
        version = old.get("model_version")
        if version is None:
            version = max(v for v, d in config.MODEL_VERSION_STARTS.items() if d <= as_of) \
                if as_of >= min(config.MODEL_VERSION_STARTS.values()) else 1
        series = old.get("series") or {}
        cal = sorted(set().union(*[set((series.get(f"fx_{p}") or {}).get("dates", []))
                                   for p in config.PAIR_NAMES]))
        srcs = old.get("sources") or {}
        entry = {
            "v": version,
            "t": sc["computed_at"],
            "s": {c: ccys[c]["score"] for c in config.CURRENCIES},
            "b": {p: pairs[p]["bias"] for p in config.PAIR_NAMES},
            "px": {p: pairs[p].get("price") for p in config.PAIR_NAMES},
            "lag": {c: business_days_after(
                        cal, (srcs.get(config.RATE_SOURCES[c]["key"]) or {}).get("last_date"), as_of)
                    for c in config.CURRENCIES},
        }
        added += merge_published(published, as_of, entry)
    print(f"発表時の記録を {added} 日分 git 履歴から復元しました（計 {len(published)} 日）")
    return published


def main() -> int:
    parser = argparse.ArgumentParser(description="通貨スコアとペア方向性を計算する")
    parser.add_argument("--backtest", action="store_true",
                        help="スコア符号 vs 翌5/10営業日リターンの的中率を表示")
    parser.add_argument("--backfill-snapshots", action="store_true",
                        help="git 履歴から発表時の記録（published）を復元して data.json に保存する")
    parser.add_argument("--quiet", action="store_true", help="サマリを表示しない")
    args = parser.parse_args()

    if not os.path.exists(DATA_PATH):
        print("data.json がありません。先に fetch_market.py を実行してください。", file=sys.stderr)
        return 1

    data = load_data()
    published = dict(data.get("published") or {})
    if args.backfill_snapshots:
        published = backfill_published(published)

    result = compute(data)

    if args.backtest:
        backtest(result, published)
        return 0

    if not args.quiet:
        print(f"基準日: {result['as_of']}   リスクレジーム: "
              f"{result['regime']['label']} ({result['regime']['value']:+.2f})\n")
        print("通貨強弱:")
        ranked = sorted(result["currencies"].items(), key=lambda kv: -kv[1]["score"])
        for ccy, info in ranked:
            bar = "#" * int(abs(info["score"]) / 3)
            print(f"  {ccy}  {info['score']:>6.1f}  (前日比 {info['d1']:+.1f} / 前週比 {info['d5']:+.1f})  {bar}")
        print("\nペア方向性:")
        for name, _, _ in config.PAIRS:
            p = result["pairs"][name]
            print(f"  {name:<8} {p['bias_label']:<6} スコア差 {p['score']:>6.1f}  "
                  f"確信度 {p['conviction_label']}({p['conviction']:.2f})  "
                  f"乖離 {p['divergence']:+.2f}")

    payload = dict(data)
    scores = dict(result)
    # 成績は通常実行でも毎回計算して保存する。画面と README の説明に固定の数字を
    # 書くと、成績が変わっても説明だけが古いまま残る（2026-08〜12 に実際に起きた）。
    # 画面に出す値をそのまま記録する。同じ日付は最初に発表した値だけを残し、後から上書きしない。
    # これが無いと「実際に画面に出た判定がどれだけ当たったか」を誰も検証できない。
    # （旧 score_snapshots は通貨スコアしか持たず判定と為替を復元できないので、更新を止めて残置）
    merge_published(published, result["as_of"], published_entry(result))
    for old_date in sorted(published)[:-PUBLISHED_KEEP]:
        published.pop(old_date)
    payload["published"] = published

    scores["track_record"] = {
        "recomputed": track_record_recomputed(result),
        "published": track_record_published(published, result),
    }
    scores.pop("_internal", None)
    payload["scores"] = scores

    with open(DATA_PATH, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"\ndata.json にスコアを書き込みました")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
