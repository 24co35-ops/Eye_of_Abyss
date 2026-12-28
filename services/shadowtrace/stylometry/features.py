"""ShadowTrace — stylometric feature extraction.

Vector spec v2:
  Lexical (4):   TTR, avg word len, hapax legomena ratio, Yule's K
  Syntactic (4): avg sentence len, sentence len variance, subordinate ratio, sentence count
  Punct (5):     ! ? . , ; per 100 chars
  Char n-gram (256): n=3..5 TF-IDF weighted (or char histogram fallback)
  BERT (384):    SentenceTransformer [CLS] embedding when loaded; deterministic zero slice offline
  Total: 653-dim L2-normalised vector (no PYTHONHASHSEED-dependent pseudo-BERT).
"""

from __future__ import annotations

import logging
import os
import re
from collections import Counter
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

_nlp: Any = None
try:
    import spacy
    _nlp = spacy.load("en_core_web_sm")
except Exception:
    _nlp = None
    logger.warning("spaCy model not available; syntactic features will be estimated.")

try:
    from sentence_transformers import SentenceTransformer
    _BERT_MODEL_NAME = os.environ.get("BERT_MODEL", "paraphrase-multilingual-MiniLM-L12-v2")
    _sbert: SentenceTransformer | None = None
except Exception:
    SentenceTransformer = None  # type: ignore[assignment,misc]
    _BERT_MODEL_NAME = ""
    _sbert = None

try:
    from sklearn.feature_extraction.text import TfidfVectorizer
    _tfidf: TfidfVectorizer | None = None
except Exception:
    TfidfVectorizer = None  # type: ignore[assignment,misc]
    _tfidf = None

# Single reconciled dimensional specification (653 dims total)
DIM_LEXICAL = 4
DIM_SYNTACTIC = 4
DIM_PUNCT = 5
DIM_NGRAM = 256
DIM_BERT = 384
TOTAL_DIM = DIM_LEXICAL + DIM_SYNTACTIC + DIM_PUNCT + DIM_NGRAM + DIM_BERT
FINGERPRINT_DIM = TOTAL_DIM

VECTOR_SPEC_BERT = "stylometry-v2-lex4-syn4-punct5-ngram256-bert384"
VECTOR_SPEC_NOBERT = "stylometry-v2-lex4-syn4-punct5-ngram256-zero384"


def active_vector_spec() -> str:
    return VECTOR_SPEC_BERT if _sbert is not None else VECTOR_SPEC_NOBERT


def _yules_k(tokens: list[str]) -> float:
    """Yule's K characteristic vocabulary richness measure."""
    freq = Counter(tokens)
    n = len(tokens)
    if n == 0:
        return 0.0
    m2 = sum(v * v for v in freq.values())
    return 10_000 * (m2 - n) / (n * n)


def lexical_features(text: str) -> np.ndarray:
    words = re.findall(r"\b\w+\b", text.lower())
    if not words:
        return np.zeros(DIM_LEXICAL, dtype=np.float32)
    types = set(words)
    hapax = sum(1 for _, c in Counter(words).items() if c == 1)
    return np.array([
        len(types) / len(words),
        sum(len(w) for w in words) / len(words),
        hapax / len(words),
        _yules_k(words),
    ], dtype=np.float32)


def _sentences_simple(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[.!?]+", text) if s.strip()]


def syntactic_features(text: str) -> np.ndarray:
    """Return 9-dim vector: 4 syntactic stats + 5 punctuation frequencies."""
    if _nlp is not None:
        doc = _nlp(text[:50_000])
        sentences = list(doc.sents)
        sent_lens = [len(s) for s in sentences]
        sub_count = sum(
            1 for sent in sentences
            if any(t.dep_ in ("advcl", "relcl", "csubj") for t in sent)
        )
    else:
        sentences_raw = _sentences_simple(text)
        sent_lens = [len(s.split()) for s in sentences_raw]
        sub_count = 0

    n = len(sent_lens)
    avg_len = float(np.mean(sent_lens)) if sent_lens else 0.0
    variance = float(np.var(sent_lens)) if sent_lens else 0.0
    sub_ratio = sub_count / n if n > 0 else 0.0
    scale = max(len(text), 1) / 100.0
    punct_vec = np.array([text.count(c) / scale for c in "!?.,;"], dtype=np.float32)

    return np.concatenate([
        np.array([avg_len, variance, sub_ratio, n], dtype=np.float32),
        punct_vec,
    ])


def fit_tfidf(corpus: list[str], max_features: int = DIM_NGRAM) -> None:
    """Fit TF-IDF character n-gram vectorizer on corpus."""
    global _tfidf
    if TfidfVectorizer is None:
        return
    _tfidf = TfidfVectorizer(
        analyzer="char_wb",
        ngram_range=(3, 5),
        max_features=max_features,
        sublinear_tf=True,
    )
    _tfidf.fit(corpus)
    logger.info("TF-IDF fitted on %d documents, %d features.", len(corpus), max_features)


def ngram_features(text: str) -> np.ndarray:
    if _tfidf is None:
        h = np.zeros(DIM_NGRAM, dtype=np.float32)
        for c in text[:4000]:
            h[ord(c) % DIM_NGRAM] += 1
        norm = np.linalg.norm(h)
        return h / (norm + 1e-9)
    vec = _tfidf.transform([text]).toarray()[0].astype(np.float32)
    out = np.zeros(DIM_NGRAM, dtype=np.float32)
    n = min(len(vec), DIM_NGRAM)
    out[:n] = vec[:n]
    norm = np.linalg.norm(out)
    return out / (norm + 1e-9)


def _load_sbert() -> None:
    global _sbert
    if _sbert is not None or SentenceTransformer is None:
        return
    if os.environ.get("SHADOWTRACE_OFFLINE", "").lower() in ("1", "true", "yes"):
        return
    if os.environ.get("SHADOWTRACE_LOAD_BERT", "0").lower() not in ("1", "true", "yes"):
        return
    try:
        _sbert = SentenceTransformer(_BERT_MODEL_NAME)
        logger.info("SentenceTransformer loaded: %s", _BERT_MODEL_NAME)
    except Exception as exc:
        logger.warning("SentenceTransformer unavailable (%s); omitting semantic BERT slot.", exc)


def bert_embedding(text: str) -> np.ndarray:
    """Return real SentenceTransformer embedding when enabled, or deterministic zeros (no PYTHONHASHSEED pseudo-BERT)."""
    _load_sbert()
    if _sbert is not None:
        emb = _sbert.encode(text[:512], convert_to_numpy=True, normalize_embeddings=True)
        out = np.zeros(DIM_BERT, dtype=np.float32)
        n = min(len(emb), DIM_BERT)
        out[:n] = emb[:n]
        return out
    return np.zeros(DIM_BERT, dtype=np.float32)


def extract_fingerprint(text: str) -> np.ndarray:
    """Full stylometric pipeline returning a normalized TOTAL_DIM (653) float32 vector."""
    lex = lexical_features(text)
    syn = syntactic_features(text)
    ngram = ngram_features(text)
    bert = bert_embedding(text)
    vec = np.concatenate([lex, syn, ngram, bert])
    assert len(vec) == TOTAL_DIM
    norm = np.linalg.norm(vec)
    return (vec / (norm + 1e-9)).astype(np.float32)


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))
