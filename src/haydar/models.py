"""Offline model resolution shared by setup and all store consumers."""

import hashlib
import re
from pathlib import Path

DEFAULT_REPO = "sentence-transformers/all-MiniLM-L6-v2"
REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
# Runtime payload of the frozen retrieval benchmark, including pooling and tokenizer.
SHA256 = {
    "1_Pooling/config.json": "4be450dde3b0273bb9787637cfbd28fe04a7ba6ab9d36ac48e92b11e350ffc23",
    "config.json": "953f9c0d463486b10a6871cc2fd59f223b2c70184f49815e7efbcab5d8908b41",
    "config_sentence_transformers.json": "061ca9d39661d6c6d6de5ba27f79a1cd5770ea247f8d46412a68a498dc5ac9f3",
    "model.safetensors": "53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db",
    "modules.json": "84e40c8e006c9b1d6c122e02cba9b02458120b5fb0c87b746c41e0207cf642cf",
    "sentence_bert_config.json": "fc1993fde0a95c24ec6c022539d41cf6e2f7c9721e5415d6fb6897472a9cd4b7",
    "special_tokens_map.json": "303df45a03609e4ead04bc3dc1536d0ab19b5358db685b6f3da123d05ec200e3",
    "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    "tokenizer_config.json": "acb92769e8195aabd29b7b2137a9e6d6e25c476a4f15aa4355c233426c61576b",
    "vocab.txt": "07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3",
}


def repo_id(name: str) -> str:
    name = name.strip()
    return name if "/" in name else f"sentence-transformers/{name}"


def _model_cache_name(name: str) -> str:
    return "models--" + repo_id(name).replace("/", "--")


def revision_for(name: str) -> str | None:
    return REVISION if repo_id(name).casefold() == DEFAULT_REPO.casefold() else None


def local_snapshot(name: str, models: Path, revision: str | None = None) -> Path | None:
    cache = models / _model_cache_name(name)
    pin = revision_for(name)
    try:
        if pin and revision and revision != pin:
            return None
        commit = pin or revision or (cache / "refs/main").read_text().strip()
        if not re.fullmatch("[0-9a-f]{40}", commit):
            return None
        path = cache / "snapshots" / commit
        if pin:
            for filename, digest in SHA256.items():
                with (path / filename).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        return None
        else:
            for filename in ("config.json", "modules.json", "tokenizer_config.json"):
                if not (path / filename).stat().st_size:
                    return None
            for group in (("vocab.txt", "tokenizer.json", "sentencepiece.bpe.model", "spiece.model"),
                          ("model.safetensors", "pytorch_model.bin")):
                if not any((path / f).is_file() and (path / f).stat().st_size for f in group):
                    return None
        return path
    except (OSError, UnicodeError):
        return None
