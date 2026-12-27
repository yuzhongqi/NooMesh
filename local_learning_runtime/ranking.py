"""Domain-agnostic retrieval ranking (IDF + multi-term co-occurrence) and companion graphs.

Works on any workspace or entity corpus (Memos, Claims, Documents, Source Files,
Tasks) without language-specific or repository-specific assumptions.
"""

from collections import Counter, defaultdict
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


def term_doc_stats(
    query_terms: Set[str],
    doc_term_sets: Sequence[Set[str]],
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Compute smoothed IDF weights and corpus document-frequency ratios for query terms."""
    total = max(1, len(doc_term_sets))
    if not query_terms:
        return {}, {}
    df: Counter = Counter()
    for doc_terms in doc_term_sets:
        for term in query_terms & doc_terms:
            df[term] += 1
    idf = {term: math.log((total + 1.0) / (df[term] + 1.0)) + 1.0 for term in query_terms}
    ratios = {term: df[term] / total for term in query_terms}
    return idf, ratios


def cooccurrence_score(
    query_terms: Set[str],
    doc_terms: Set[str],
    idf: Dict[str, float],
    *,
    header_terms: Optional[Set[str]] = None,
    specific_terms: Optional[Set[str]] = None,
    df_ratios: Optional[Dict[str, float]] = None,
    header_multiplier: float = 1.5,
    cooccurrence_step: float = 0.45,
    broad_df_threshold: float = 0.20,
    broad_single_dampen: float = 0.30,
) -> float:
    """Score a candidate by IDF-weighted term overlap with multi-term co-occurrence boost.

    Candidates matching >= 2 distinct specific query terms receive a strong
    co-occurrence boost, while candidates matching only a single high-frequency
    umbrella term (df ratio >= broad_df_threshold) in a multi-term query are dampened.
    """
    overlap = query_terms & doc_terms
    if not overlap:
        return 0.0
    spec_query = specific_terms if specific_terms is not None else query_terms
    spec_overlap = overlap & spec_query
    score = 0.0
    for term in overlap:
        weight = idf.get(term, 1.0)
        if header_terms and term in header_terms:
            weight *= header_multiplier
        score += weight
    k = len(spec_overlap)
    if k >= 2:
        score *= 1.0 + cooccurrence_step * min(k - 1, 6)
    elif k == 1 and len(spec_query) >= 3 and df_ratios:
        sole = next(iter(spec_overlap))
        if df_ratios.get(sole, 0.0) >= broad_df_threshold:
            score *= broad_single_dampen
    return round(score, 4)


def compute_cooccurrence(
    groups: Iterable[Iterable[str]],
    *,
    min_count: int = 2,
    min_confidence: float = 0.25,
    max_group_size: int = 35,
    max_neighbors: int = 6,
    max_items: int = 1500,
    target_key: str = "target",
) -> Dict[str, List[Dict[str, Any]]]:
    """Build a directed conditional co-occurrence graph from co-edited/co-accessed groups.

    Each edge A -> B records how frequently B appears whenever A appears:
    confidence = count(A, B) / freq(A). Bulk batches exceeding max_group_size are
    skipped so mass reformats or bulk imports do not pollute companion edges.
    """
    freq: Counter = Counter()
    pairs: Counter = Counter()
    for raw_group in groups:
        items = sorted(set(raw_group))
        if len(items) < 2 or len(items) > max_group_size:
            continue
        for item in items:
            freq[item] += 1
        for i, first in enumerate(items):
            for second in items[i + 1:]:
                pairs[(first, second)] += 1

    if not pairs:
        return {}

    neighbors: Dict[str, List[Tuple[float, int, float, str]]] = defaultdict(list)
    for (first, second), count in pairs.items():
        if count < min_count:
            continue
        union = freq[first] + freq[second] - count
        jaccard = count / union if union > 0 else 0.0
        conf_ab = count / freq[first]
        if conf_ab >= min_confidence:
            neighbors[first].append((conf_ab, count, jaccard, second))
        conf_ba = count / freq[second]
        if conf_ba >= min_confidence:
            neighbors[second].append((conf_ba, count, jaccard, first))

    ranked_items = sorted(neighbors, key=lambda item: (-freq[item], item))[:max_items]
    result: Dict[str, List[Dict[str, Any]]] = {}
    for item in ranked_items:
        top = sorted(neighbors[item], key=lambda row: (-row[0], -row[1], -row[2], row[3]))[:max_neighbors]
        if top:
            result[item] = [
                {target_key: other, "count": count, "confidence": round(conf, 3)}
                for conf, count, _, other in top
            ]
    return result


def select_balanced_by_bucket(
    items: Sequence[Any],
    bucket_of: Any,
    limit: int,
    *,
    soft_cap_ratio: float = 0.18,
    min_bucket_cap: int = 24,
) -> List[Any]:
    """Select up to `limit` items from an already-prioritized sequence without letting one bucket monopolize.

    Pass 1 caps each bucket at `max(min_bucket_cap, int(limit * soft_cap_ratio))` so secondary
    subsystems/folders receive coverage; Pass 2 fills any remaining budget from deferred items
    in their original priority order.
    """
    if limit <= 0 or not items:
        return []
    if len(items) <= limit:
        return list(items)
    cap = max(min_bucket_cap, int(limit * soft_cap_ratio))
    chosen: List[Any] = []
    overflow: List[Any] = []
    counts: Counter = Counter()
    for item in items:
        bucket = bucket_of(item)
        if counts[bucket] < cap:
            chosen.append(item)
            counts[bucket] += 1
            if len(chosen) >= limit:
                return chosen
        else:
            overflow.append(item)
    if len(chosen) < limit and overflow:
        chosen.extend(overflow[: limit - len(chosen)])
    return chosen


def merge_cooccurrence(
    *tagged_sources: Tuple[str, Dict[str, List[Dict[str, Any]]]],
    target_key: str = "path",
    max_neighbors: int = 6,
) -> Dict[str, List[Dict[str, Any]]]:
    """Fuse multiple companion graphs (e.g. Git history + Core cross-session activity)."""
    merged: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for source_name, graph in tagged_sources:
        if not graph:
            continue
        for item, edges in graph.items():
            bucket = merged[item]
            for edge in edges:
                other = edge.get(target_key)
                if not other or other == item:
                    continue
                cnt = int(edge.get("count", 0))
                conf = float(edge.get("confidence", 0.0))
                existing = bucket.get(other)
                if existing is None:
                    bucket[other] = {
                        target_key: other,
                        "count": cnt,
                        "confidence": round(conf, 3),
                        "sources": [source_name],
                    }
                else:
                    existing["count"] += cnt
                    existing["confidence"] = round(max(existing["confidence"], conf), 3)
                    if source_name not in existing["sources"]:
                        existing["sources"].append(source_name)

    result: Dict[str, List[Dict[str, Any]]] = {}
    for item, targets in merged.items():
        ranked = sorted(
            targets.values(),
            key=lambda e: (-len(e["sources"]), -e["confidence"], -e["count"], e[target_key]),
        )[:max_neighbors]
        result[item] = [
            {
                target_key: e[target_key],
                "count": e["count"],
                "confidence": e["confidence"],
                "source": "+".join(e["sources"]),
            }
            for e in ranked
        ]
    return result
