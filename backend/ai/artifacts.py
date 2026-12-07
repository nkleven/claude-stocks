"""Signed model artifacts.

Models are serialized with pickle, which can run code when loaded. A stored
artifact is therefore only deserialized after its HMAC-SHA256 signature (keyed
by ``MODEL_SIGNING_KEY``) verifies, so a row written to the database by anyone
without the key is never unpickled. The SHA-256 is checked too, and an artifact
written by a different scikit-learn major.minor version is refused (retrain it)
rather than loaded with silently different behaviour.
"""

from __future__ import annotations

import hashlib
import hmac
import pickle

import sklearn

from backend.ai.training import TrainedModel
from backend.core.errors import ModelArtifactError


def signature(blob: bytes, key: bytes) -> str:
    return hmac.new(key, blob, hashlib.sha256).hexdigest()


def dump(model: TrainedModel, key: bytes) -> tuple[bytes, str, str]:
    """(artifact bytes, sha256 hex, signature hex)."""
    blob = pickle.dumps(model, protocol=pickle.HIGHEST_PROTOCOL)
    return blob, hashlib.sha256(blob).hexdigest(), signature(blob, key)


def _minor(version: str) -> str:
    return ".".join(version.split(".")[:2])


def load(blob: bytes, sha256_hex: str, signature_hex: str, key: bytes) -> TrainedModel:
    if not hmac.compare_digest(signature(blob, key), signature_hex):
        raise ModelArtifactError(
            "model artifact signature does not verify (tampered, or signed with another "
            "MODEL_SIGNING_KEY, e.g. the ephemeral development key of an earlier process); "
            "it was not loaded. Retrain the model with the current key."
        )
    if not hmac.compare_digest(hashlib.sha256(blob).hexdigest(), sha256_hex):
        raise ModelArtifactError("model artifact checksum does not match; it was not loaded")
    model = pickle.loads(blob)  # noqa: S301 - signature verified above
    if not isinstance(model, TrainedModel):
        raise ModelArtifactError("artifact does not contain a trained model")
    stored = model.library_versions.get("scikit-learn", "")
    if _minor(stored) != _minor(sklearn.__version__):
        raise ModelArtifactError(
            f"model was trained with scikit-learn {stored}; this process runs "
            f"{sklearn.__version__}. Retrain it with the installed version."
        )
    if model.spec.get("algorithm") == "xgboost":
        import xgboost

        stored_xgb = model.library_versions.get("xgboost", "")
        if _minor(stored_xgb) != _minor(xgboost.__version__):
            raise ModelArtifactError(
                f"model was trained with xgboost {stored_xgb or 'unknown'}; this process runs "
                f"{xgboost.__version__}. Retrain it with the installed version."
            )
    return model
