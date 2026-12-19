"""Обучение и оценка модели: python -m flightml.train --target {cancel,disrupt} --variant {full,live}.

Метки:
  cancel  — рейс отменён;
  disrupt — отменён ИЛИ вылетел с задержкой >= 15 мин (определение BTS); это и есть score для бота.
Варианты:
  full — все признаки, включая обстановку в аэропорту по рейсам BTS (для анализа на истории);
  live — без операционных признаков: их нет в реальном времени, именно эта модель считает скоры.

Разбиение строго по времени (по моменту вылета T):
  train  < 2025-09-01 <= valid < 2026-03-01 <= test
Модели по возрастанию сложности: базовая частота -> логистическая регрессия -> LightGBM.
Калибровка (изотоническая) учится на valid, все итоговые метрики — на test.
Неотменённые рейсы в выборке прорежены, поэтому везде используются веса строк (weight):
метрики и вероятности соответствуют реальной доле отмен.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .common import DATA, ROOT
from .features import OPS_PREFIXES

log = logging.getLogger(__name__)

DATASET = DATA / "features" / "dataset.parquet"
MODELS = ROOT / "models"
VALID_FROM = pd.Timestamp("2025-09-01", tz="UTC")
TEST_FROM = pd.Timestamp("2026-03-01", tz="UTC")

META = ["_rid", "T", "t0", "weight", "cancelled", "cancel_code", "dep_delay_min", "flight_date", "origin_icao",
        "dest_icao", "label"]
CATEGORICAL = ["carrier", "origin", "dest"]
# для логистической регрессии — компактный набор понятных признаков
LOGREG = ["horizon_h", "dep_local_hour", "doy_sin", "doy_cos", "dest_is_hub",
          "o_wgst_kt", "o_visib_sm", "o_ceiling_ft", "o_cat_ord", "o_temp_c", "o_wx_ts", "o_wx_fz", "o_wx_sn",
          "o_wx_pl", "o_gust_max_6h", "o_vis_min_6h", "o_wx_sn_frac_6h", "o_wx_fz_frac_6h", "o_d_altim_hpa_3h",
          "d_wgst_kt", "d_visib_sm", "d_wx_sn", "d_wx_fz", "d_wx_ts",
          "of_snow_sum_w", "of_gust_max_w", "of_cape_max_w", "of_precip_sum_w", "of_temperature_2m",
          "df_snow_sum_w", "df_gust_max_w", "df_cape_max_w",
          "oops_dep_cancel_rate", "oops_dep_cancel_n", "oops_arr_cancel_n", "oops_dep_delay_mean",
          "dops_dep_cancel_n", "dops_arr_cancel_n"]


def make_label(df: pd.DataFrame, target: str) -> pd.Series:
    canc = df["cancelled"].astype(bool)
    if target == "cancel":
        return canc.astype(int)
    if target == "disrupt":
        return (canc | (df["dep_delay_min"] >= 15)).astype(int)
    raise ValueError(target)


def split(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    return df[df["T"] < VALID_FROM], df[(df["T"] >= VALID_FROM) & (df["T"] < TEST_FROM)], df[df["T"] >= TEST_FROM]


def metrics(y: np.ndarray, p: np.ndarray, w: np.ndarray) -> dict:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    order = np.argsort(-p)
    cw = np.cumsum(w[order])
    top1 = order[: np.searchsorted(cw, 0.01 * cw[-1]) + 1]  # самые рискованные 1% рейсов
    return {
        "pr_auc": float(average_precision_score(y, p, sample_weight=w)),
        "roc_auc": float(roc_auc_score(y, p, sample_weight=w)),
        "brier": float(brier_score_loss(y, p, sample_weight=w)),
        "logloss": float(log_loss(y, p, sample_weight=w)),
        "base_rate": float(np.average(y, weights=w)),
        "precision_top1pct": float(np.average(y[top1], weights=w[top1])),
        "recall_top1pct": float(w[top1][y[top1] == 1].sum() / w[y == 1].sum()),
    }


def base_rate_model(train: pd.DataFrame):
    """Доля отмен по (аэропорт, месяц) из train со сглаживанием к общей доле."""
    prior = np.average(train["label"], weights=train["weight"])
    g = train.assign(wy=train["weight"] * train["label"]).groupby(["origin", "month"])[["wy", "weight"]].sum()
    k = 2000.0  # сила сглаживания в «рейсах»
    rate = (g["wy"] + k * prior) / (g["weight"] + k)

    def predict(df: pd.DataFrame) -> np.ndarray:
        idx = pd.MultiIndex.from_arrays([df["origin"], df["month"]])
        return rate.reindex(idx).fillna(prior).to_numpy()
    return predict


def prepare_lgb(df: pd.DataFrame, features: list[str], categories: dict[str, list]) -> pd.DataFrame:
    X = df[features].copy()
    for c in CATEGORICAL:
        X[c] = pd.Categorical(X[c].astype("object"), categories=categories[c])
    return X


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="flightml.train")
    ap.add_argument("--rounds", type=int, default=3000)
    ap.add_argument("--target", choices=["cancel", "disrupt"], default="disrupt")
    ap.add_argument("--variant", choices=["full", "live"], default="live")
    ap.add_argument("--dataset", default=str(DATASET))
    ap.add_argument("--out", default=str(MODELS), help="куда сохранить модель и отчёт")
    args = ap.parse_args(argv)
    name = f"{args.target}_{args.variant}"
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-7s %(message)s")

    df = pd.read_parquet(args.dataset)
    models_dir = Path(args.out)
    for c in df.columns:
        if df[c].dtype == "object" and c not in META + CATEGORICAL:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df["label"] = make_label(df, args.target)
    train, valid, test = split(df)
    log.info("train %d (%s..), valid %d, test %d", len(train), train["T"].min().date(), len(valid), len(test))
    features = [c for c in df.columns if c not in META]
    if args.variant == "live":
        features = [c for c in features if not c.startswith(OPS_PREFIXES)]
    ys = {n: d["label"].to_numpy() for n, d in (("train", train), ("valid", valid), ("test", test))}
    ws = {n: d["weight"].to_numpy() for n, d in (("train", train), ("valid", valid), ("test", test))}
    report: dict = {"target": args.target, "variant": args.variant, "rows": {"train": len(train), "valid": len(valid), "test": len(test)}, "models": {}}

    # 1. базовая частота
    base = base_rate_model(train)
    report["models"]["base_rate"] = {"test": metrics(ys["test"], base(test), ws["test"])}

    # 2. логистическая регрессия
    num = [c for c in LOGREG if c in features]
    logreg = make_pipeline(
        ColumnTransformer([("num", make_pipeline(SimpleImputer(strategy="median", add_indicator=True), StandardScaler()), num)]),
        LogisticRegression(max_iter=2000, C=1.0),
    )
    logreg.fit(train[num], ys["train"], logisticregression__sample_weight=ws["train"])
    report["models"]["logreg"] = {
        "valid": metrics(ys["valid"], logreg.predict_proba(valid[num])[:, 1], ws["valid"]),
        "test": metrics(ys["test"], logreg.predict_proba(test[num])[:, 1], ws["test"]),
    }

    # 3. LightGBM
    categories = {c: sorted(train[c].dropna().astype(str).unique()) for c in CATEGORICAL}
    Xtr, Xva, Xte = (prepare_lgb(d, features, categories) for d in (train, valid, test))
    params = {
        "objective": "binary", "learning_rate": 0.03, "num_leaves": 63, "min_data_in_leaf": 200,
        "feature_fraction": 0.8, "bagging_fraction": 0.8, "bagging_freq": 1, "lambda_l2": 5.0,
        "max_cat_to_onehot": 8, "cat_smooth": 50, "verbose": -1, "seed": 0,
    }
    dtr = lgb.Dataset(Xtr, ys["train"], weight=ws["train"], categorical_feature=CATEGORICAL)
    dva = lgb.Dataset(Xva, ys["valid"], weight=ws["valid"], reference=dtr)
    model = lgb.train(params, dtr, num_boost_round=args.rounds, valid_sets=[dva],
                      callbacks=[lgb.early_stopping(150, verbose=False), lgb.log_evaluation(250)])
    p_va, p_te = model.predict(Xva), model.predict(Xte)

    # калибровка на valid
    iso = IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1)
    iso.fit(p_va, ys["valid"], sample_weight=ws["valid"])
    p_te_cal = iso.predict(p_te)
    report["models"]["lightgbm"] = {
        "best_iteration": model.best_iteration,
        "valid": metrics(ys["valid"], p_va, ws["valid"]),
        "test_raw": metrics(ys["test"], p_te, ws["test"]),
        "test": metrics(ys["test"], p_te_cal, ws["test"]),
    }
    # по горизонтам и по причине отмены
    report["lightgbm_by_horizon"] = {
        int(h): metrics(ys["test"][m], p_te_cal[m], ws["test"][m])["pr_auc"]
        for h in sorted(test["horizon_h"].unique()) if (m := (test["horizon_h"] == h).to_numpy()).any()
    }
    report["test_cancel_codes"] = test.loc[test["cancelled"].astype(bool), "cancel_code"].value_counts().to_dict()
    gain = pd.Series(model.feature_importance("gain"), index=features).sort_values(ascending=False)
    report["top_features_gain"] = (gain / gain.sum()).head(30).round(4).to_dict()

    models_dir.mkdir(parents=True, exist_ok=True)
    model.save_model(str(models_dir / f"{name}.txt"), num_iteration=model.best_iteration)
    joblib.dump({"calibrator": iso, "features": features, "categories": categories, "target": args.target,
                 "variant": args.variant,
                 "airports": sorted(train["origin_icao"].dropna().astype(str).unique())}, models_dir / f"{name}_meta.joblib")
    (models_dir / f"{name}_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    log.info("[%s] тест (калиброванные вероятности), доля положительных %.3f:", name,
             report["models"]["lightgbm"]["test"]["base_rate"])
    for model_name, r in report["models"].items():
        t = r["test"]
        log.info("  %-10s PR-AUC %.3f  ROC-AUC %.3f  Brier %.4f  точность в топ-1%% %.2f  полнота %.2f",
                 model_name, t["pr_auc"], t["roc_auc"], t["brier"], t["precision_top1pct"], t["recall_top1pct"])
    log.info("PR-AUC по горизонтам: %s", report["lightgbm_by_horizon"])
    log.info("Отчёт: %s", models_dir / f"{name}_report.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
