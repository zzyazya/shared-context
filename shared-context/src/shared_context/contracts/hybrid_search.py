from __future__ import annotations

from collections import OrderedDict
import json
import math
import os
import re
import threading
import unicodedata
from typing import Any, Callable, Mapping, Sequence, TypeVar
from urllib.error import URLError
from urllib.request import Request, urlopen


T = TypeVar("T")

LOCAL_EMBEDDING_URL_ENV = "SHARED_CONTEXT_LOCAL_EMBEDDING_URL"
LOCAL_EMBEDDING_MODEL_ENV = "SHARED_CONTEXT_LOCAL_EMBEDDING_MODEL"
LOCAL_EMBEDDING_TIMEOUT_SECONDS = 1.5
_EMBEDDING_CACHE_MAX = 512

# Built-in zero-dependency bilingual (ZH/EN) engineering & game-dev concept clusters.
# Used both for bounded recall expansion and concept-level semantic similarity.
CONCEPT_CLUSTERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("auth", ("auth", "authentication", "authorization", "login", "signin", "token", "jwt", "oauth", "session", "acl", "permission", "rbac", "登录", "鉴权", "认证", "授权", "权限", "令牌", "会话")),
    ("cache", ("cache", "caching", "redis", "memcached", "kv", "ttl", "evict", "prefetch", "preload", "warm", "缓存", "预热", "命中", "过期", "淘汰")),
    ("perf", ("perf", "performance", "latency", "fps", "frame", "framerate", "lag", "stutter", "gc", "memory", "alloc", "profile", "profiler", "benchmark", "性能", "卡顿", "掉帧", "帧率", "延迟", "耗时", "内存", "优化")),
    ("combat", ("combat", "battle", "fight", "damage", "skill", "ability", "hitbox", "hurtbox", "buff", "debuff", "cooldown", "cd", "aggro", "战斗", "伤害", "技能", "命中", "受击", "冷却", "连招", "数值")),
    ("camera", ("camera", "cinemachine", "fov", "orbit", "lockon", "shake", "视角", "镜头", "摄像机", "相机", "锁定")),
    ("animation", ("animation", "anim", "animator", "state", "blend", "ik", "rig", "skeleton", "motion", "动画", "动作", "状态机", "骨骼", "融合")),
    ("physics", ("physics", "collision", "collider", "raycast", "rigidbody", "navmesh", "pathfinding", "物理", "碰撞", "射线", "寻路", "导航")),
    ("ui", ("ui", "ux", "hud", "canvas", "widget", "dialog", "modal", "panel", "button", "layout", "toast", "界面", "弹窗", "面板", "交互", "布局", "提示")),
    ("network", ("net", "network", "sync", "replication", "rpc", "http", "websocket", "socket", "grpc", "protocol", "packet", "timeout", "retry", "网络", "同步", "协议", "接口", "请求", "超时", "重试")),
    ("storage", ("db", "database", "sql", "sqlite", "postgres", "mysql", "schema", "migration", "index", "wal", "transaction", "commit", "storage", "数据库", "表结构", "迁移", "索引", "事务", "持久化", "存储")),
    ("build", ("build", "ci", "cd", "pipeline", "deploy", "release", "publish", "package", "bundle", "compile", "docker", "构建", "打包", "发布", "部署", "编译", "流水线", "发版")),
    ("bug", ("bug", "defect", "issue", "crash", "error", "exception", "panic", "regression", "fix", "hotfix", "workaround", "troubleshoot", "debug", "故障", "崩溃", "异常", "报错", "缺陷", "修复", "排查", "调试")),
    ("design", ("design", "architecture", "rfc", "adr", "spec", "specification", "decision", "rationale", "tradeoff", "evolution", "proposal", "设计", "架构", "方案", "演进", "决策", "取舍", "评审")),
    ("test", ("test", "testing", "pytest", "unittest", "qa", "verify", "verification", "acceptance", "assert", "fixture", "mock", "测试", "验收", "校验", "回归", "用例", "单测")),
    ("rules", ("rule", "rules", "policy", "guideline", "guide", "standard", "convention", "lint", "style", "constraint", "规范", "规则", "约定", "约束", "指南", "守则")),
    ("progress", ("progress", "roadmap", "milestone", "schedule", "sprint", "blocker", "blocked", "dependency", "status", "delivery", "workstream", "进度", "排期", "里程碑", "阻塞", "依赖", "状态", "交付")),
    ("method", ("method", "methodology", "workflow", "playbook", "checklist", "habit", "heuristic", "pattern", "template", "方法", "工作流", "流程", "清单", "套路", "经验", "模板")),
    ("handoff", ("handoff", "handover", "inbox", "assign", "delegate", "ticket", "intent", "交接", "转交", "收件箱", "派单", "任务单")),
    ("unity", ("unity", "prefab", "shader", "scene", "asset", "addressables", "urp", "hdrp", "scriptableobject", "monobehaviour", "预制体", "着色器", "场景", "资源", "管线")),
    ("llm", ("llm", "prompt", "agent", "mcp", "codex", "claude", "deepseek", "openai", "embedding", "rag", "rerank", "token", "cost", "大模型", "提示词", "智能体", "向量", "重排", "成本")),
    ("audio", ("audio", "sound", "sfx", "bgm", "wwise", "fmod", "voice", "音频", "音效", "配乐", "语音")),
    ("ai_npc", ("npc", "behavior", "bt", "fsm", "goap", "blackboard", "patrol", "行为树", "怪物", "寻敌", "巡逻")),
    ("config", ("config", "configuration", "settings", "env", "dotenv", "flag", "toggle", "table", "excel", "csv", "json", "配置", "配置表", "环境变量", "开关")),
    ("security", ("security", "secret", "key", "encrypt", "decrypt", "hash", "digest", "signature", "audit", "sanitize", "安全", "密钥", "加密", "签名", "审计", "脱敏")),
    ("search", ("search", "query", "retrieve", "retrieval", "recall", "rank", "ranking", "bm25", "semantic", "hybrid", "搜索", "检索", "召回", "排序", "语义")),
)

_TERM_TO_CLUSTERS: dict[str, tuple[str, ...]] = {}
_CLUSTER_TERMS: dict[str, tuple[str, ...]] = {}
for _cid, _terms in CONCEPT_CLUSTERS:
    _CLUSTER_TERMS[_cid] = _terms
    for _t in _terms:
        _norm = _t.casefold()
        existing = _TERM_TO_CLUSTERS.get(_norm, ())
        if _cid not in existing:
            _TERM_TO_CLUSTERS[_norm] = (*existing, _cid)

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,47}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{1,64}")
_LONG_CJK_TERMS = tuple(
    term for term in _TERM_TO_CLUSTERS if len(term) > 3 and _CJK_RUN_RE.fullmatch(term)
)

_EMBEDDING_CACHE_LOCK = threading.Lock()
_EMBEDDING_CACHE: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def _extract_raw_tokens(text: str) -> list[str]:
    norm = _normalize_text(text)
    tokens: list[str] = []
    for match in _ASCII_TOKEN_RE.findall(norm):
        tokens.append(match)
        if "_" in match or "-" in match or "." in match:
            for part in re.split(r"[_.-]+", match):
                if len(part) >= 2:
                    tokens.append(part)
    for run in _CJK_RUN_RE.findall(norm):
        if len(run) <= 4:
            tokens.append(run)
        if len(run) >= 2:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
        if len(run) >= 3:
            for i in range(len(run) - 2):
                tokens.append(run[i : i + 3])
    return tokens


def _token_concepts(text: str, tokens: list[str]) -> set[str]:
    found = {cid for token in tokens for cid in _TERM_TO_CLUSTERS.get(token, ())}
    if _LONG_CJK_TERMS:
        normalized = _normalize_text(text)
        for term in _LONG_CJK_TERMS:
            if term in normalized:
                found.update(_TERM_TO_CLUSTERS[term])
    return found


def concept_ids_for_text(text: str) -> set[str]:
    return _token_concepts(text, _extract_raw_tokens(text))


def tokenize_hybrid(text: str) -> list[str]:
    """Produce lexical + concept tokens for zero-dependency hybrid BM25-TFIDF."""

    tokens = _extract_raw_tokens(text)
    concepts = _token_concepts(text, tokens)
    for cid in sorted(concepts):
        # Concept token weighted twice so semantic cluster alignment matters
        tokens.append(f"__c:{cid}")
        tokens.append(f"__c:{cid}")
    return tokens


def expand_query_terms(
    query: str,
    *,
    max_extra_terms: int = 12,
) -> tuple[str, ...]:
    """Return bounded bilingual synonym terms for recall expansion."""

    concepts = concept_ids_for_text(query)
    if not concepts:
        return ()
    norm_q = _normalize_text(query)
    extras: list[str] = []
    seen: set[str] = set()
    for cid in sorted(concepts):
        for term in _CLUSTER_TERMS.get(cid, ()):
            low = term.casefold()
            if low in seen or low in norm_q:
                continue
            seen.add(low)
            extras.append(low)
            if len(extras) >= max_extra_terms:
                return tuple(extras)
    return tuple(extras)


def _fetch_local_embeddings(texts: Sequence[str]) -> list[tuple[float, ...]] | None:
    url = os.environ.get(LOCAL_EMBEDDING_URL_ENV, "").strip()
    if not url or not texts:
        return None
    model = os.environ.get(LOCAL_EMBEDDING_MODEL_ENV, "").strip() or "bge-small-zh"
    results: list[tuple[float, ...] | None] = [None] * len(texts)
    missing_indices: list[int] = []
    missing_texts: list[str] = []

    with _EMBEDDING_CACHE_LOCK:
        for idx, text in enumerate(texts):
            key = (model, text[:1200])
            cached = _EMBEDDING_CACHE.get(key)
            if cached is not None:
                _EMBEDDING_CACHE.move_to_end(key)
                results[idx] = cached
            else:
                missing_indices.append(idx)
                missing_texts.append(text[:1200])

    if missing_texts:
        try:
            body = json.dumps(
                {"model": model, "input": missing_texts},
                ensure_ascii=False,
            ).encode("utf-8")
            req = Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=LOCAL_EMBEDDING_TIMEOUT_SECONDS) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            data = parsed.get("data") if isinstance(parsed, dict) else None
            if not isinstance(data, list) or len(data) != len(missing_texts):
                return None
            with _EMBEDDING_CACHE_LOCK:
                for pos, item in enumerate(data):
                    vec_raw = item.get("embedding") if isinstance(item, dict) else None
                    if not isinstance(vec_raw, list) or not vec_raw:
                        return None
                    vec = tuple(float(x) for x in vec_raw)
                    idx = missing_indices[pos]
                    results[idx] = vec
                    key = (model, missing_texts[pos])
                    _EMBEDDING_CACHE[key] = vec
                    _EMBEDDING_CACHE.move_to_end(key)
                    while len(_EMBEDDING_CACHE) > _EMBEDDING_CACHE_MAX:
                        _EMBEDDING_CACHE.popitem(last=False)
        except (OSError, URLError, ValueError, TypeError, KeyError):
            return None

    if any(vec is None for vec in results):
        return None
    return [vec for vec in results if vec is not None]


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(0.0, dot / (na * nb))


def score_hybrid_similarity(
    query: str,
    documents: Sequence[str],
    *,
    use_embedding: bool = True,
) -> list[float]:
    """Score semantic relevance of each document against query in [0.0, 1.0].

    Zero-dependency BM25-TFIDF over lexical + bilingual concept tokens always runs;
    if SHARED_CONTEXT_LOCAL_EMBEDDING_URL is configured and reachable, blends in
    dense cosine similarity automatically.
    """

    if not documents:
        return []
    q_tokens = tokenize_hybrid(query)
    if not q_tokens:
        return [0.0] * len(documents)

    doc_token_lists = [tokenize_hybrid(doc) for doc in documents]
    n_docs = len(doc_token_lists)
    df: dict[str, int] = {}
    for toks in doc_token_lists:
        for tok in set(toks):
            df[tok] = df.get(tok, 0) + 1

    q_tf: dict[str, int] = {}
    for tok in q_tokens:
        q_tf[tok] = q_tf.get(tok, 0) + 1

    # IDF smoothed so single-doc batches still score cleanly
    def idf(tok: str) -> float:
        return math.log((n_docs + 2.0) / (df.get(tok, 0) + 1.0)) + 0.5

    q_weights = {tok: (1.0 + math.log(freq)) * idf(tok) for tok, freq in q_tf.items()}
    q_norm = math.sqrt(sum(w * w for w in q_weights.values())) or 1.0

    q_concepts = {token for token in q_tokens if token.startswith("__c:")}
    lexical_scores: list[float] = []
    for toks in doc_token_lists:
        if not toks:
            lexical_scores.append(0.0)
            continue
        d_tf: dict[str, int] = {}
        for tok in toks:
            d_tf[tok] = d_tf.get(tok, 0) + 1
        d_weights = {tok: (1.0 + math.log(freq)) * idf(tok) for tok, freq in d_tf.items()}
        d_norm = math.sqrt(sum(w * w for w in d_weights.values())) or 1.0
        dot = sum(q_weights[tok] * d_weights[tok] for tok in q_weights if tok in d_weights)
        cos = max(0.0, min(1.0, dot / (q_norm * d_norm)))

        # Direct concept overlap boost for cross-lingual/synonym matches
        if q_concepts:
            overlap = len(q_concepts.intersection(d_tf)) / len(q_concepts)
            cos = min(1.0, max(cos, 0.55 * overlap + 0.45 * cos))
        lexical_scores.append(round(cos, 6))

    if use_embedding and os.environ.get(LOCAL_EMBEDDING_URL_ENV, "").strip():
        vecs = _fetch_local_embeddings([query, *documents])
        if vecs is not None and len(vecs) == len(documents) + 1:
            q_vec = vecs[0]
            blended: list[float] = []
            for base, d_vec in zip(lexical_scores, vecs[1:]):
                dense = _cosine(q_vec, d_vec)
                blended.append(round(0.45 * base + 0.55 * dense, 6))
            return blended

    return lexical_scores


def hybrid_text_score(query: str, document: str) -> float:
    """Single-document convenience wrapper returning semantic similarity in [0.0, 1.0]."""

    scores = score_hybrid_similarity(query, [document], use_embedding=False)
    return scores[0] if scores else 0.0


def hybrid_rerank_candidates(
    query: str,
    items: Sequence[T],
    *,
    text_fn: Callable[[T], str],
    sparse_score_fn: Callable[[T], float],
    feedback_multiplier_fn: Callable[[T], float] | None = None,
    k: int = 60,
    sparse_weight: float = 1.0,
    semantic_weight: float = 0.85,
) -> list[tuple[float, float, T]]:
    """Fuse sparse lexical scores, hybrid semantic similarity, and quality feedback via RRF.

    Returns list of ``(fused_score, semantic_score, item)`` sorted descending.
    """

    if not items:
        return []
    docs = [text_fn(item) for item in items]
    sparse_scores = [float(sparse_score_fn(item) or 0.0) for item in items]
    semantic_scores = (
        score_hybrid_similarity(query, docs)
        if str(query or "").strip()
        else [0.0] * len(items)
    )

    sparse_order = sorted(range(len(items)), key=lambda i: sparse_scores[i], reverse=True)
    semantic_order = sorted(range(len(items)), key=lambda i: semantic_scores[i], reverse=True)
    sparse_rank = {idx: rank + 1 for rank, idx in enumerate(sparse_order)}
    semantic_rank = {idx: rank + 1 for rank, idx in enumerate(semantic_order)}

    has_query = bool(str(query or "").strip())
    ranked: list[tuple[float, float, int, T]] = []
    for idx, item in enumerate(items):
        s_score = sparse_scores[idx]
        sem_score = semantic_scores[idx]
        if has_query:
            rrf = sparse_weight / (k + sparse_rank[idx])
            if sem_score > 0.0:
                rrf += semantic_weight / (k + semantic_rank[idx])
            # Preserve strong sparse score separation while letting semantic recall break ties/lift synonyms
            combined = (rrf * 100.0) + (0.25 * min(s_score, 40.0)) + (3.5 * sem_score)
        else:
            combined = max(0.01, s_score)

        if feedback_multiplier_fn is not None:
            mult = float(feedback_multiplier_fn(item))
            combined *= max(0.1, min(2.5, mult))

        ranked.append((round(combined, 6), round(sem_score, 4), -idx, item))

    ranked.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    return [(row[0], row[1], row[3]) for row in ranked]
