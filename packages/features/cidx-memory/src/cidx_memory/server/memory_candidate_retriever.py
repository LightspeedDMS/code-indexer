from dataclasses import dataclass


@dataclass
class MemoryCandidate:
    memory_id: str
    hnsw_score: float
    memory_path: str = ""
    title: str = ""
    summary: str = ""
