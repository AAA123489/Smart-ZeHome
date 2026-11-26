"""把已核对来源的择居记录写入本地 Chroma。"""
import argparse
import json
from pathlib import Path
import re
import unicodedata

from regional_knowledge.store import MODEL, collection, embedding_model

DATA = Path(__file__).resolve().parents[1] / "data" / "relocation_sources.json"
COLLECTION = "relocation_sources_bge_zh"
SALARY_REFERENCE = "relocation_salary_reference_bge_zh"
CATEGORIES = ("salary", "rent", "living")


def city_key(value):
    return value.strip().translate(str.maketrans("臺澳門", "台澳门")).removesuffix("市").removesuffix("特别行政区")


def job_key(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    value = re.sub(r"[\s/·_-]+", "", value)
    value = re.sub(r"^(?:应届生|应届|校招|初级)", "", value)
    value = re.sub(r"(?:开发工程师|工程师|开发|岗位)$", "", value)
    return "ai算法" if value == "人工智能算法" else value


def experience_key(value):
    value = value.strip()
    if value in ("应届", "应届生", "应届毕业生", "校招", "0年", "无经验"):
        return "应届生"
    return value


def build_index():
    # 一条公开档案对应一个文档。城市、标题和原文一起编码。
    rows = json.loads(DATA.read_text(encoding="utf-8"))
    texts = [f"{r['city']} {r['title']} {r['quote']}" for r in rows]
    # 规范键用于过滤，source_path 和 row_index 用于回查源记录。
    metadata = [
        {**r, "city_key": city_key(r["city"]), "job_key": job_key(r.get("job", "")),
         "experience_key": experience_key(r.get("experience", "")),
         "source_path": "data/relocation_sources.json", "row_index": i}
        for i, r in enumerate(rows)
    ]
    index = collection(create=True, name=COLLECTION)
    ids = [str(i) for i in range(len(rows))]
    # 同一行的文本、向量和元数据共用一个 ID，查询时能一起取回。
    index.upsert(ids=ids, documents=texts,
                 embeddings=[vector.tolist() for vector in embedding_model().embed(texts)],
                 metadatas=metadata)
    # 重建后清掉数据文件中已经移除的记录 ID。
    removed = set(index.get(include=[])["ids"]) - set(ids)
    if removed:
        index.delete(ids=sorted(removed))
    return {"documents": index.count(), "model": MODEL}


def find_records(index, vector, filters, limit):
    where = {"$and": filters}
    include = ["documents", "metadatas"]
    candidates = index.get(where=where, limit=limit + 1, include=include)
    # 候选都能放进返回上限时，直接取齐。只有超出上限才需要向量排序。
    if len(candidates["ids"]) <= limit:
        rows, texts = candidates["metadatas"], candidates["documents"]
    else:
        found = index.query(query_embeddings=[vector], n_results=limit, where=where, include=include)
        rows, texts = found["metadatas"][0], found["documents"][0]
    return [{**row, "text": text} for row, text in zip(rows, texts)]


def search_local_knowledge(query: str, city: str, kind: str, job: str = "",
                           experience: str = "", limit: int = 4) -> dict:
    """按城市和资料类别过滤。薪资还要求匹配指定岗位和经验。"""
    from chromadb.errors import NotFoundError

    if not query.strip() or not city_key(city) or kind not in CATEGORIES:
        return {"results": [], "error": "请输入检索词、城市和 salary、rent 或 living。"}
    # 城市和类别先限定候选范围，查薪资时再加岗位、经验条件。
    filters = [{"city_key": city_key(city)}, {"kind": kind}]
    if kind == "salary" and job.strip():
        filters.append({"job_key": job_key(job)})
    if kind == "salary" and experience.strip():
        filters.append({"experience_key": experience_key(experience)})
    limit = max(1, min(limit, 8))
    # 用建库时同一个 BGE 模型编码查询，以便比较查询和档案的向量。
    vector = next(embedding_model().query_embed([query])).tolist()
    results = find_records(collection(name=COLLECTION), vector, filters, limit)
    if kind == "salary" and len(results) < limit:
        # 先查公开岗位，再从原薪资库补充地区参考。
        try:
            reference = collection(name=SALARY_REFERENCE)
        except NotFoundError:
            pass  # 从 JSON 单独建库的练习目录只有公开集合。
        else:
            results.extend(find_records(reference, vector, filters, limit - len(results)))
    return {"city": city, "results": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="重建或查询本地择居 Chroma 资料")
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--query", default="")
    parser.add_argument("--city", default="")
    parser.add_argument("--kind", default="", choices=CATEGORIES)
    parser.add_argument("--job", default="")
    parser.add_argument("--experience", default="")
    parser.add_argument("--limit", type=int, default=4)
    args = parser.parse_args()
    if args.build:
        result = build_index()
    else:
        result = search_local_knowledge(args.query, args.city, args.kind, args.job, args.experience, args.limit)
    print(json.dumps(result, ensure_ascii=False, indent=2))
