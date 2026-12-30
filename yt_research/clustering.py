"""Stage 1 improvement — story clustering for research results.

Groups videos that cover the same underlying story (e.g. several channels
covering one Mars rover news event) while retaining every individual
record. Pure heuristics, no external calls, no scoring changes:

  * Titles are tokenised to Latin-script words (length >= 3), stopwords
    removed, simple trailing-'s' normalisation applied. Hashtags are
    stripped first — they are platform metadata, not story words, and
    would otherwise merge unrelated videos that share tags like #space.
  * Each video's OWN keyword tokens are removed before comparison, so
    videos are not merged merely for sharing their search topic
    ("black hole" videos stay separate unless their story words match).
  * Two videos merge when they share >= 2 tokens AND their Jaccard
    similarity is >= 0.20. Merging is transitive (union-find).
  * Cluster IDs ("S1", "S2", ...) are ordered by the best Viral
    Potential Score inside each cluster.

Known limitation: titles in non-Latin scripts (Cyrillic, Hangul, Indic)
produce no tokens and always form singleton clusters — cross-language
story matching is out of scope for this heuristic.
"""
import re

import pandas as pd

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HASHTAG_RE = re.compile(r"#\S+")

_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "has", "have", "had", "was", "were", "are", "is", "it", "its", "this",
    "that", "what", "when", "how", "why", "can", "could", "will", "would",
    "just", "your", "you", "our", "their", "they", "them", "from", "into",
    "about", "every", "another", "one", "two", "all", "not", "no", "yes",
}

MIN_SHARED_TOKENS = 2
MIN_JACCARD = 0.20


def _normalise(token):
    if len(token) > 4 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def title_tokens(title, keyword=None):
    """Significant tokens of a title, minus stopwords and keyword tokens."""
    tokens = set()
    cleaned = _HASHTAG_RE.sub(" ", str(title).lower())
    for raw in _TOKEN_RE.findall(cleaned):
        if len(raw) < 3 or raw in _STOPWORDS:
            continue
        tokens.add(_normalise(raw))
    if keyword:
        keyword_tokens = set()
        for raw in _TOKEN_RE.findall(str(keyword).lower()):
            if len(raw) >= 3 and raw not in _STOPWORDS:
                keyword_tokens.add(_normalise(raw))
        tokens -= keyword_tokens
    return tokens


def _similar(a, b):
    if not a or not b:
        return False
    shared = len(a & b)
    if shared < MIN_SHARED_TOKENS:
        return False
    return shared / len(a | b) >= MIN_JACCARD


def add_cluster_columns(df):
    """Return a copy of df with 'Story cluster' and 'Cluster size' added.

    Row order and all existing columns are preserved; scoring columns are
    never modified. Empty input is returned unchanged (as a copy).
    """
    out = df.copy()
    if out.empty or "Title" not in out.columns:
        out["Story cluster"] = pd.Series(dtype="object")
        out["Cluster size"] = pd.Series(dtype="int")
        return out

    token_sets = [
        title_tokens(title, keyword)
        for title, keyword in zip(
            out["Title"],
            out["Keyword"] if "Keyword" in out.columns else [None] * len(out),
        )
    ]

    parent = list(range(len(out)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(out)):
        for j in range(i + 1, len(out)):
            if _similar(token_sets[i], token_sets[j]):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri

    groups = {}
    for i in range(len(out)):
        groups.setdefault(find(i), []).append(i)

    def _best_vp(indices):
        if "Viral Potential Score" in out.columns:
            vals = [out["Viral Potential Score"].iloc[i] for i in indices]
            vals = [v for v in vals if pd.notna(v)]
            if vals:
                return max(vals)
        return 0

    ordered = sorted(groups.values(), key=lambda idxs: (-_best_vp(idxs), -len(idxs), min(idxs)))
    labels = {}
    sizes = {}
    for n, indices in enumerate(ordered, start=1):
        for i in indices:
            labels[i] = f"S{n}"
            sizes[i] = len(indices)

    out["Story cluster"] = [labels[i] for i in range(len(out))]
    out["Cluster size"] = [sizes[i] for i in range(len(out))]
    return out
