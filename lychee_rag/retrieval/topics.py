"""Optional CPU topic grouping with bounded, reading-oriented rank comparison."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import re
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Any

from lychee_rag.contracts.base import ErrorCode
from lychee_rag.domain.errors import DomainError
from lychee_rag.retrieval.topic_plan import Granularity, candidate_counts, recommended_counts
from lychee_rag.retrieval.topic_text import has_encoding_damage

STOP_WORDS = set(
    [
        "我们",
        "你们",
        "他们",
        "它们",
        "自己",
        "一个",
        "一种",
        "一些",
        "一样",
        "这个",
        "那个",
        "这些",
        "那些",
        "这里",
        "那里",
        "这样",
        "那样",
        "什么",
        "怎么",
        "为什么",
        "如何",
        "可以",
        "可能",
        "需要",
        "不能",
        "不会",
        "不是",
        "没有",
        "如果",
        "因为",
        "所以",
        "但是",
        "然后",
        "而且",
        "或者",
        "以及",
        "其中",
        "对于",
        "通过",
        "进行",
        "使用",
        "就是",
        "其实",
        "已经",
        "还有",
        "时候",
        "现在",
        "最后",
        "首先",
        "接下来",
        "之前",
        "之后",
        "上面",
        "下面",
        "前面",
        "后面",
        "直接",
        "比如",
        "例如",
        "看到",
        "知道",
        "觉得",
        "理解",
        "简单",
        "来说",
        "所有",
        "每个",
        "一次",
        "两个",
        "三个",
        "不同",
        "之间",
        "时候",
        "大家",
        "告诉",
        "多少",
        "还是",
        "甚至",
        "往往",
        "一般",
        "当然",
        "只是",
        "真正",
        "本质",
        "问题",
        "文章",
        "这篇",
        "一篇",
        "本文",
        "小结",
        "总结",
        "面试",
        "面试官",
        "回答",
        "核心",
        "实际",
        "东西",
        "部分",
        "方式",
        "情况",
        "场景",
        "方案",
        "一定",
        "主要",
        "具体",
        "例子",
        "整个",
        "其实",
        "举个",
        "简单说",
        "只要",
        "因此",
        "并且",
        "不仅",
        "同时",
        "the",
        "and",
        "for",
        "with",
        "from",
        "into",
        "this",
        "that",
        "have",
        "will",
        "are",
        "not",
        "you",
        "your",
        "its",
        "our",
        "how",
        "why",
        "what",
        "https",
        "http",
        "com",
        "www",
        "github",
        "png",
        "jpg",
        "jpeg",
        "html",
        "python",
        "print",
        "return",
        "none",
        "true",
        "false",
        "self",
    ]
)
DOMAIN_TERMS = [
    "大模型",
    "多头注意力",
    "自注意力",
    "交叉注意力",
    "向量检索",
    "混合检索",
    "关键词检索",
    "重排序",
    "微调",
    "预训练",
    "提示词",
    "上下文",
    "语料库",
    "知识库",
    "召回率",
    "召回",
    "多智能体",
    "单智能体",
    "智能体",
    "工具调用",
    "位置编码",
    "层归一化",
    "残差连接",
    "分词器",
    "词表",
    "推理",
    "量化",
    "蒸馏",
    "低秩",
    "反向传播",
    "工作流",
]


def clean_markdown(raw: str) -> str:
    text = re.sub(r"<!--.*?-->", " ", raw, flags=re.S)
    text = re.sub(r"```[^\n]*\n.*?```", " ", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"(?m)^>.*语料校核.*$", " ", text)
    text = re.sub(r"[|*_`>#]", " ", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def memberships(scores: list[float], rule: str) -> list[int]:
    ranked = sorted(range(len(scores)), key=lambda t: (-scores[t], t))
    ranked = [t for t in ranked if scores[t] > 1e-12]
    if rule == "top2":
        return ranked[:2]
    result = ranked[:1]
    if (
        rule == "conditional"
        and len(ranked) > 1
        and scores[ranked[1]] >= 0.15
        and scores[ranked[1]] >= 0.65 * scores[ranked[0]]
    ):
        result.append(ranked[1])
    return result


def _language_partitioned(plain_texts: list[str], documents: list[dict[str, Any]]) -> bool:
    """Flag strong script separation in the actual primary memberships."""
    groups: dict[str, list[int]] = {}
    totals = [0, 0]
    for text, doc in zip(plain_texts, documents, strict=True):
        primary = doc["memberships"]["top1"]
        if not primary:
            continue
        han = sum("\u3400" <= char <= "\u9fff" or 0x20000 <= ord(char) <= 0x3134F for char in text)
        latin = sum(char.isascii() and char.isalpha() for char in text)
        if han >= 20 and han >= 4 * latin:
            script = 0
        elif latin >= 30 and latin >= 4 * han:
            script = 1
        else:
            continue
        totals[script] += 1
        groups.setdefault(primary[0], [0, 0])[script] += 1
    if min(totals) < 3 or len(groups) < 2:
        return False
    size = sum(totals)
    separated = sum(max(counts) for counts in groups.values()) / size
    baseline = max(totals) / size
    return separated >= 0.85 and separated - baseline >= 0.2


def _prepare_documents(
    inputs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    documents, analysis, plain_texts = [], [], []
    for item in inputs:
        raw = item["text"]
        headings = re.findall(r"(?m)^#{1,4}\s+(.+)$", re.sub(r"<!--.*?-->", "", raw, flags=re.S))
        headings = [heading for heading in headings if not has_encoding_damage(heading)]
        title = re.sub(r"[*`]", "", headings[0] if headings else Path(item["relative_path"]).stem)
        if has_encoding_damage(title):
            title = "文档 " + item["file_id"][:8]
        headings = [re.sub(r"[*`]", "", h).strip() for h in headings[1:]]
        plain = clean_markdown(raw)
        documents.append(
            {k: v for k, v in item.items() if k != "text"}
            | {
                "title": title.strip(),
                "headings": headings[:10],
                "excerpt": plain[:270],
                "scores": [],
                "memberships": {r: [] for r in ("top1", "top2", "conditional")},
                "evidence": {},
            }
        )
        analysis.append((title + "\n") * 3 + ("\n".join(headings) + "\n") * 2 + plain)
        plain_texts.append(plain)
    return documents, analysis, plain_texts


def _annotate_documents(
    documents: list[dict[str, Any]], plain_texts: list[str], matrix: Any,
    weights: Any, topics: list[dict[str, Any]], components: Any, scales: Any,
    vocabulary: Any, np: Any,
) -> None:
    weights = weights * scales
    totals = weights.sum(axis=1, keepdims=True)
    scores = np.divide(weights, totals, out=np.zeros_like(weights), where=totals > 0)
    for index, doc in enumerate(documents):
        values = [round(float(v), 9) for v in scores[index]]
        doc["scores"] = values
        doc["memberships"] = {
            rule: [topics[t]["id"] for t in memberships(values, rule)]
            for rule in ("top1", "top2", "conditional")
        }
        for topic_index, topic in enumerate(topics):
            indices, row_weights = matrix[index].indices, matrix[index].data
            overlap = row_weights * components[topic_index, indices]
            doc["evidence"][topic["id"]] = [
                str(vocabulary[indices[p]]) for p in overlap.argsort()[::-1][:6] if overlap[p] > 0
            ]
        terms = doc["evidence"].get(next(iter(doc["memberships"]["top1"]), ""), [])
        sentences = [
            s.strip() for s in re.split(r"[\n。\uff01\uff1f]", plain_texts[index])
            if len(s.strip()) >= 25
        ]
        if sentences:
            doc["excerpt"] = max(
                sentences, key=lambda s: sum(w.casefold() in s.casefold() for w in terms)
            )[:270]


def build_topics(
    inputs: list[dict[str, Any]],
    count: int | None,
    cache: Path,
    granularity: Granularity = "balanced",
    *,
    fitted_model: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Keep the default installation and normal browsing free of model dependencies.
    try:
        jieba = importlib.import_module("jieba")
        np = importlib.import_module("numpy")
        nmf = importlib.import_module("sklearn.decomposition").NMF
        tfidf = importlib.import_module("sklearn.feature_extraction.text").TfidfVectorizer
        limits = importlib.import_module("threadpoolctl").threadpool_limits
        clustering = importlib.import_module("sklearn.cluster").AgglomerativeClustering
    except ImportError as exc:
        raise DomainError(
            ErrorCode.BACKEND_UNAVAILABLE,
            "Topic navigation requires optional dependencies: uv sync --extra navigation.",
        ) from exc
    documents, analysis, plain_texts = _prepare_documents(inputs)
    result: dict[str, Any] = {
        "topics": [],
        "hierarchy": [],
        "documents": documents,
        "warnings": [],
        "method": "TF-IDF + NMF",
        "model_api_calls": 0,
        "recommendations": recommended_counts(len(inputs)),
    }
    if not inputs:
        return result
    cache.mkdir(parents=True, exist_ok=True)
    logging.getLogger("jieba").setLevel(logging.ERROR)
    tokenizer = jieba.Tokenizer()
    tokenizer.tmp_dir = str(cache)
    for term in DOMAIN_TERMS:
        tokenizer.add_word(term, freq=10000)

    def tokenize(text: str) -> list[str]:
        tokens = [token.strip().casefold() for token in tokenizer.cut(text, HMM=False)]
        return [
            token
            for token in tokens
            if token not in STOP_WORDS
            and re.fullmatch(r"[\u4e00-\u9fff]{2,12}|[a-z][a-z0-9_+.-]{1,32}", token)
        ]

    vectorizer = tfidf(
        tokenizer=tokenize,
        token_pattern=None,
        lowercase=False,
        min_df=2 if len(inputs) >= 5 else 1,
        max_df=0.85 if len(inputs) >= 5 else 1.0,
        max_features=6000,
        sublinear_tf=True,
    )
    try:
        matrix = vectorizer.fit_transform(analysis)
    except ValueError:
        # Common-token-only and empty files stay visible under All / Unclassified.
        vectorizer.set_params(min_df=1, max_df=1.0)
        try:
            matrix = vectorizer.fit_transform(analysis)
        except ValueError:
            result["warnings"] = ["No usable vocabulary; documents remain unclassified."]
            return result
    vocabulary = vectorizer.get_feature_names_out()
    # Exact duplicate TF-IDF rows cannot justify distinct reading topics.
    matrix.sort_indices()
    distinct_rows = set()
    for start, end in zip(matrix.indptr[:-1], matrix.indptr[1:], strict=True):
        if start != end:
            distinct_rows.add(
                hashlib.sha256(
                    matrix.indices[start:end].tobytes() + matrix.data[start:end].tobytes()
                ).digest()
            )
    distinct_count = max(1, len(distinct_rows))
    target = count or recommended_counts(len(inputs))[granularity]
    candidates = sorted(
        {
            min(k, *matrix.shape, distinct_count)
            for k in candidate_counts(len(inputs), granularity, count)
        }
    )
    fits = []
    # Compare word co-occurrence, overlapping topics and overly small/large branches.
    # Reconstruction error is recorded, but not optimized: it rewards larger k by itself.
    binary = matrix.copy()
    binary.data[:] = 1
    for k in candidates:
        # The SVD initializer can report spurious numerical warnings on one row.
        init = "random" if matrix.shape[0] == 1 else "nndsvda"
        candidate = nmf(n_components=k, init=init, random_state=42, max_iter=600, tol=1e-4)
        with warnings.catch_warnings(record=True) as observed, limits(limits=1):
            fitted = candidate.fit_transform(matrix)
        h = candidate.components_
        norm = np.linalg.norm(h, axis=1)
        unit = np.divide(h, norm[:, None], out=np.zeros_like(h), where=norm[:, None] > 0)
        similarities = unit @ unit.T
        redundancy = float(similarities[np.triu_indices(k, 1)].mean()) if k > 1 else 0.0
        # Use the same component scaling as the published memberships and do not
        # silently assign all-zero document rows to the first topic.
        effective_weights = fitted * h.sum(axis=1)
        classified = effective_weights.sum(axis=1) > 1e-12
        assignments = np.bincount(effective_weights[classified].argmax(axis=1), minlength=k)
        sizes = assignments.tolist()
        top_words = [row.argsort()[::-1][:8] for row in h]
        cooccurrence = []
        for indices in top_words:
            presence = binary[:, indices]
            pair_counts = (presence.T @ presence).toarray()
            for left in range(len(indices)):
                for right in range(left + 1, len(indices)):
                    joint = pair_counts[left, right] / len(inputs)
                    if 0 < joint < 1:
                        independent = pair_counts[left, left] * pair_counts[right, right]
                        pmi = math.log(joint * len(inputs) ** 2 / independent)
                        cooccurrence.append(pmi / -math.log(joint))
                    else:
                        cooccurrence.append(0.0 if joint else -1.0)
        coherence = float(np.mean(cooccurrence)) if cooccurrence else 0.0
        diversity = len({int(i) for indices in top_words for i in indices}) / sum(
            len(indices) for indices in top_words
        )
        tiny = float(np.mean(assignments < min(3, max(1, len(inputs) // k))))
        oversized = max(0.0, float(assignments.max()) / len(inputs) - max(0.35, 2 / k))
        score = (
            0.45 * coherence
            + 0.2 * (1 - redundancy)
            + 0.15 * diversity
            - 0.25 * tiny
            - 0.2 * oversized
            - 0.08 * abs(math.log(k / target))
            - 0.3 * (1 - float(classified.sum()) / len(inputs))
        )
        metric = {
            "count": k,
            "reading_score": round(score, 6),
            "word_coherence": round(coherence, 6),
            "topic_overlap": round(redundancy, 6),
            "keyword_diversity": round(diversity, 6),
            "small_topic_ratio": round(tiny, 6),
            "primary_sizes": sizes,
            "unclassified_count": int(len(inputs) - classified.sum()),
            "reconstruction_error": (
                float(candidate.reconstruction_err_)
                if math.isfinite(candidate.reconstruction_err_)
                else None
            ),
        }
        fits.append((score, -k, candidate, fitted, [str(w.message) for w in observed], metric))
    _, _, model, weights, model_warnings, chosen_metric = max(fits, key=lambda fit: fit[:2])
    result["warnings"] = model_warnings
    result["selection"] = {
        "granularity": granularity,
        "requested_count": count,
        "target_count": target,
        "chosen_count": int(model.n_components),
        "distinct_document_vectors": distinct_count,
        "candidates": [fit[-1] for fit in fits],
        "method": "bounded_reading_heuristic_v1",
        "is_optimality_claim": False,
    }
    components = model.components_
    scales = components.sum(axis=1)
    normalized = np.divide(
        components, scales[:, None], out=np.zeros_like(components), where=scales[:, None] > 0
    )
    topics: list[dict[str, Any]] = []
    for index, row in enumerate(normalized):
        keywords = [str(vocabulary[j]) for j in row.argsort()[::-1][:12] if row[j] > 0]
        identity = "topic_" + hashlib.sha256("|".join(keywords).encode()).hexdigest()[:10]
        if any(topic["id"] == identity for topic in topics):
            identity += f"_{index}"
        topics.append(
            {
                "id": identity,
                "index": index,
                "label": " / ".join(keywords[:3]),
                "label_source": "keywords",
                "description": "",
                "keywords": keywords,
            }
        )
    _annotate_documents(documents, plain_texts, matrix, weights, topics,
                        normalized, scales, vocabulary, np)
    if fitted_model is not None:
        fitted_model.update(vectorizer=vectorizer, model=model, normalized=normalized,
                            scales=scales, vocabulary=vocabulary, topics=topics)
    result.update(topics=topics, matrix_shape=list(matrix.shape), iterations=int(model.n_iter_))
    notices = []
    if _language_partitioned(plain_texts, documents):
        notices.append("language_partition")
    if chosen_metric["word_coherence"] < -0.15:
        notices.append("weak_topic_evidence")
    if notices:
        result["notices"] = notices
    # A lexical fallback still provides hierarchy when model naming is unavailable.
    parent_count = max(1, min(8, round(math.sqrt(len(topics)))))
    if len(topics) > 1:
        parent_indices = clustering(
            n_clusters=parent_count, metric="cosine", linkage="average"
        ).fit_predict(components + 1e-12)
    else:
        parent_indices = [0]
    for parent_index in sorted(set(int(i) for i in parent_indices)):
        children = [
            topic
            for topic, parent in zip(topics, parent_indices, strict=True)
            if parent == parent_index
        ]
        terms = list(dict.fromkeys(word for topic in children for word in topic["keywords"][:2]))
        result["hierarchy"].append(
            {
                "id": f"lexical_{parent_index}",
                "label": " / ".join(terms[:3]),
                "description": "",
                "topic_ids": [t["id"] for t in children],
                "label_source": "keywords",
            }
        )
    return result


def stratified_sample_indices(rows: list[dict[str, Any]], limit: int) -> list[int]:
    """Allocate a deterministic sample across source subdirectories."""
    if limit < 1:
        raise ValueError("The sample limit must be positive.")
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        path = row["relative_path"]
        groups[(row["source_id"], path.rpartition("/")[0])].append(index)
    keys = sorted(groups)
    if len(keys) > limit:
        keys = [keys[(2 * index + 1) * len(keys) // (2 * limit)] for index in range(limit)]
    allocation = {key: 1 for key in keys}
    remaining = min(limit, len(rows)) - len(keys)
    available = sum(len(groups[key]) - 1 for key in keys)
    if remaining and available:
        remainders = []
        for key in keys:
            quota, fraction = divmod(remaining * (len(groups[key]) - 1), available)
            allocation[key] += quota
            remainders.append((fraction, key))
        for _, key in sorted(remainders, key=lambda item: (-item[0], item[1])):
            if sum(allocation.values()) >= min(limit, len(rows)):
                break
            if allocation[key] < len(groups[key]):
                allocation[key] += 1
    selected: list[int] = []
    for key in keys:
        indices = groups[key]
        count = allocation[key]
        selected.extend(indices[(2 * index + 1) * len(indices) // (2 * count)]
                        for index in range(count))
    return sorted(selected)


def build_sampled_topics(
    path: Path, count: int | None, cache: Path, granularity: Granularity,
    sample_limit: int, batch_size: int, sample_bytes: int, batch_byte_limit: int,
) -> dict[str, Any]:
    """Fit one model on a stratified sample, then project every document in batches."""
    if batch_size < 1:
        raise ValueError("The batch size must be positive.")
    if batch_byte_limit < 1:
        raise ValueError("The batch byte limit must be positive.")
    with path.open(encoding="utf-8") as stream:
        metadata = [{**{key: item[key] for key in ("file_id", "source_id", "relative_path")},
                     "size": len(item["text"].encode("utf-8"))}
                    for item in map(json.loads, stream)]
    eligible = [(index, row) for index, row in enumerate(metadata) if row["size"] <= sample_bytes]
    limit = min(sample_limit, len(eligible))
    selected: list[int] = []
    while limit:
        selected = [eligible[index][0] for index in stratified_sample_indices(
            [row for _, row in eligible], limit
        )]
        size = sum(metadata[index]["size"] for index in selected)
        if size <= sample_bytes:
            break
        limit = min(limit - 1, max(1, limit * sample_bytes // size))
    sample_indices = set(selected) if limit else set()
    with path.open(encoding="utf-8") as stream:
        sample = [json.loads(line) for index, line in enumerate(stream) if index in sample_indices]
    fitted: dict[str, Any] = {}
    data = build_topics(sample, count, cache, granularity, fitted_model=fitted)
    data["documents"] = []
    data["recommendations"] = recommended_counts(len(metadata))
    data.setdefault("selection", {}).update(
        method="stratified_sample_projection_v1", sampled_documents=len(sample),
        total_documents=len(metadata), batch_size=batch_size,
    )
    np = importlib.import_module("numpy")
    limits = importlib.import_module("threadpoolctl").threadpool_limits

    def project(batch: list[dict[str, Any]]) -> None:
        documents, analysis, plain_texts = _prepare_documents(batch)
        if fitted:
            matrix = fitted["vectorizer"].transform(analysis)
            with warnings.catch_warnings(record=True), limits(limits=1):
                weights = fitted["model"].transform(matrix)
            _annotate_documents(documents, plain_texts, matrix, weights, fitted["topics"],
                                fitted["normalized"], fitted["scales"], fitted["vocabulary"], np)
        data["documents"].extend(documents)

    batch: list[dict[str, Any]] = []
    batch_bytes = 0
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            size = len(item["text"].encode("utf-8"))
            if batch and (len(batch) >= batch_size or batch_bytes + size > batch_byte_limit):
                project(batch)
                batch = []
                batch_bytes = 0
            batch.append(item)
            batch_bytes += size
        if batch:
            project(batch)
    return data


def _worker() -> None:
    import io
    import sys

    if isinstance(sys.stdin, io.TextIOWrapper):
        sys.stdin.reconfigure(encoding="utf-8", errors="strict")
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="strict")
    payload = json.load(sys.stdin)
    try:
        if "documents_path" in payload:
            data = build_sampled_topics(
                Path(payload["documents_path"]), payload.get("topics"), Path(payload["cache"]),
                payload.get("granularity", "balanced"), payload["sample_limit"],
                payload["batch_size"], payload["sample_bytes"], payload["batch_bytes"],
            )
        else:
            data = build_topics(
                payload["documents"], payload.get("topics"), Path(payload["cache"]),
                payload.get("granularity", "balanced"),
            )
        try:
            resource = importlib.import_module("resource")
            data["worker_peak_rss_bytes"] = (
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
            )
        except ImportError:  # resource is unavailable on Windows.
            pass
        print(json.dumps({"data": data}, ensure_ascii=False))
    except DomainError as exc:
        print(json.dumps({"error": {"code": exc.code.value, "message": exc.message}}))


if __name__ == "__main__":
    _worker()
