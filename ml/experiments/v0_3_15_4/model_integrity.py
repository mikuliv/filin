"""Проверка локальных моделей network_features_v2 до первого прогноза."""

import hashlib
import io
from importlib.metadata import version
import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from ml.experiments.v0_3_15_4.candidate import CLASSES
from .feature_v2 import FEATURES

ACTIVE_ARTIFACT_SHA = "65a3dd912d845bc1d6e44247bb8b98fe228a7a4e0496d56a73857febbaa4df87"

# Канонический список frozen_recipe.json для предложений v046 и v0472.
ORDER_SHA = "9049b8f5da69617ba415cb3f87184c49be849a22f8287ddc9172c86962a790f9"


def active_frame(rows: list[dict]) -> pd.DataFrame:
    # v03154 обучался на именованных полях из JSON с sort_keys=True.
    # Порядок исходного вектора датчика иной, переставляем только по ключам.
    if not rows or any(row.keys() != set(FEATURES) for row in rows):
        raise ValueError("active_feature_set")
    frame = pd.DataFrame(rows, columns=sorted(FEATURES))
    validate_frame(frame)
    return frame


def validate_frame(frame: pd.DataFrame):
    if frame.empty or any(d.kind not in "iuf" for d in frame.dtypes) or not np.isfinite(frame.to_numpy()).all():
        raise ValueError("non_finite_or_invalid_feature")


def load_verified(path: Path, expected: str, frame: pd.DataFrame):
    raw = path.read_bytes()
    if not expected or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("artifact_integrity")
    order = list(frame.columns)
    if hashlib.sha256(json.dumps(order, separators=(",", ":")).encode()).hexdigest() != ORDER_SHA:
        raise ValueError("feature_order")
    validate_frame(frame)
    # Десериализуем именно проверенные байты. Доверие к источнику задаёт вызывающий код.
    if expected == ACTIVE_ARTIFACT_SHA and version("scikit-learn") != "1.8.0":
        raise ValueError("incompatible_sklearn_version_for_v03154")
    model = joblib.load(io.BytesIO(raw))
    if expected == ACTIVE_ARTIFACT_SHA:
        if (model.get("schema_version") != "v03154_candidate_v1" or model.get("features") != order
                or model.get("classes") != CLASSES or set(model.get("conformal_thresholds", {})) != set(CLASSES)):
            raise ValueError("active_contract")
        estimators = [model["gate"], model["subtype"]]
    else:
        if set(model.classes_) != set(CLASSES):
            raise ValueError("proposal_classes")
        estimators = [model]
    for estimator in estimators:
        if estimator.n_features_in_ != len(order) or list(estimator.feature_names_in_) != order:
            raise ValueError("estimator_features")
    return model
