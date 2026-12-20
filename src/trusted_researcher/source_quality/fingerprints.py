"""Deterministic exact and near-duplicate fingerprints."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field


_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_CJK_CHARACTER = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _tokens(text: str) -> list[str]:
    """Tokenize every Unicode writing system without assuming Latin or Chinese.

    CJK characters are kept individually so small edits remain visible to
    shingles. Other scripts use Unicode word runs. This is lexical near-
    duplicate detection; translated duplicates remain a separate semantic task.
    """

    normalized = unicodedata.normalize("NFKC", text).casefold()
    values: list[str] = []
    for word in _WORD.findall(normalized):
        if _CJK_CHARACTER.search(word):
            values.extend(character for character in word if _CJK_CHARACTER.fullmatch(character))
        else:
            values.append(word)
    return values


class ContentFingerprint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    normalized_text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    simhash64: str = Field(pattern=r"^[0-9a-f]{16}$")
    minhash_signature: list[int] = Field(min_length=16)
    shingle_count: int = Field(ge=1)


class DuplicateDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    text: str


class DuplicateCluster(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    member_ids: list[str]
    representative_id: str
    exact_pair_count: int = Field(ge=0)
    near_pair_count: int = Field(ge=0)


@dataclass(frozen=True)
class PairSimilarity:
    exact: bool
    simhash_similarity: float
    minhash_similarity: float


def normalize_content_text(text: str) -> str:
    return " ".join(_tokens(text))


def _shingles(text: str, width: int = 3) -> set[str]:
    tokens = _tokens(text)
    if not tokens:
        return {"<empty>"}
    if len(tokens) < width:
        return {"\x1f".join(tokens)}
    return {"\x1f".join(tokens[index : index + width]) for index in range(len(tokens) - width + 1)}


def _hash64(value: str, *, person: bytes = b"tr-f2-sim") -> int:
    return int.from_bytes(hashlib.blake2b(value.encode("utf-8"), digest_size=8, person=person).digest(), "big")


def _simhash(shingles: Iterable[str]) -> int:
    vector = [0] * 64
    for shingle in shingles:
        value = _hash64(shingle)
        for bit in range(64):
            vector[bit] += 1 if value & (1 << bit) else -1
    result = 0
    for bit, weight in enumerate(vector):
        if weight >= 0:
            result |= 1 << bit
    return result


def _minhash(shingles: set[str], permutations: int = 64) -> list[int]:
    signature: list[int] = []
    for seed in range(permutations):
        person = f"tr{seed:06d}".encode("ascii")[:8]
        signature.append(min(_hash64(shingle, person=person) for shingle in shingles))
    return signature


def build_content_fingerprint(text: str) -> ContentFingerprint:
    canonical = normalize_content_text(text)
    shingles = _shingles(text)
    return ContentFingerprint(
        normalized_text_sha256=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        simhash64=f"{_simhash(shingles):016x}",
        minhash_signature=_minhash(shingles),
        shingle_count=len(shingles),
    )


def compare_fingerprints(left: ContentFingerprint, right: ContentFingerprint) -> PairSimilarity:
    exact = left.normalized_text_sha256 == right.normalized_text_sha256
    distance = (int(left.simhash64, 16) ^ int(right.simhash64, 16)).bit_count()
    simhash_similarity = 1 - distance / 64
    matches = sum(a == b for a, b in zip(left.minhash_signature, right.minhash_signature, strict=True))
    minhash_similarity = matches / len(left.minhash_signature)
    return PairSimilarity(exact, simhash_similarity, minhash_similarity)


def is_near_duplicate(similarity: PairSimilarity) -> bool:
    if similarity.exact:
        return True
    return similarity.minhash_similarity >= 0.72 or (
        similarity.minhash_similarity >= 0.55 and similarity.simhash_similarity >= 0.75
    )


class _UnionFind:
    def __init__(self, values: Iterable[str]) -> None:
        self.parent = {value: value for value in values}

    def find(self, value: str) -> str:
        parent = self.parent[value]
        if parent != value:
            self.parent[value] = self.find(parent)
        return self.parent[value]

    def union(self, left: str, right: str) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            self.parent[max(left_root, right_root)] = min(left_root, right_root)


def cluster_documents(documents: list[DuplicateDocument]) -> list[DuplicateCluster]:
    fingerprints = {document.id: build_content_fingerprint(document.text) for document in documents}
    union = _UnionFind(fingerprints)
    pair_kinds: dict[tuple[str, str], str] = {}
    ids = sorted(fingerprints)
    for index, left_id in enumerate(ids):
        for right_id in ids[index + 1 :]:
            similarity = compare_fingerprints(fingerprints[left_id], fingerprints[right_id])
            if is_near_duplicate(similarity):
                union.union(left_id, right_id)
                pair_kinds[(left_id, right_id)] = "exact" if similarity.exact else "near"

    grouped: dict[str, list[str]] = defaultdict(list)
    for document_id in ids:
        grouped[union.find(document_id)].append(document_id)

    clusters: list[DuplicateCluster] = []
    for number, members in enumerate(sorted(grouped.values(), key=lambda item: item[0]), start=1):
        member_set = set(members)
        exact_pairs = sum(
            kind == "exact" and left in member_set and right in member_set
            for (left, right), kind in pair_kinds.items()
        )
        near_pairs = sum(
            kind == "near" and left in member_set and right in member_set
            for (left, right), kind in pair_kinds.items()
        )
        clusters.append(
            DuplicateCluster(
                id=f"cluster-{number:03d}",
                member_ids=members,
                representative_id=members[0],
                exact_pair_count=exact_pairs,
                near_pair_count=near_pairs,
            )
        )
    return clusters
