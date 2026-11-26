"""供 local_data 共用的 Chroma 和 BGE 初始化。"""
import os
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "chroma"
MODEL = "BAAI/bge-small-zh-v1.5"


@lru_cache(maxsize=1)
def embedding_model():
    from fastembed import TextEmbedding

    # 默认使用随课模型文件，环境变量可以指定另一个本地目录。
    local = Path(os.getenv("REGIONAL_BGE_MODEL_DIR") or ROOT / "models" / "bge-small-zh-v1.5")
    if not (local / "model_optimized.onnx").is_file():
        raise FileNotFoundError("本地 BGE 模型不存在，请检查模型目录。")
    os.environ["HF_HUB_OFFLINE"] = "1"
    return TextEmbedding(MODEL, specific_model_path=str(local), cache_dir=str(DB / "model-cache"), threads=2)


def collection(*, name, create=False):
    import chromadb
    from chromadb.config import Settings

    # 向量由调用方显式传入，集合只负责持久化、过滤和向量检索。
    client = chromadb.PersistentClient(path=str(DB), settings=Settings(anonymized_telemetry=False))
    if create:
        return client.get_or_create_collection(name, embedding_function=None,
                                               metadata={"embedding_model": MODEL})
    return client.get_collection(name, embedding_function=None)

