import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from code_indexer.config import Config
from code_indexer.indexing.fixed_size_chunker import FixedSizeChunker

if TYPE_CHECKING:
    from code_indexer.services.multimodal_utils import ImageSource


class CountingFixedSizeChunker(FixedSizeChunker):
    def __init__(
        self, config: Config, calls: List[Path], *, delay_seconds: float = 0.0
    ) -> None:
        super().__init__(config)
        self._calls = calls
        self._delay_seconds = delay_seconds

    def chunk_file(
        self,
        file_path: Path,
        repo_root: Optional[Path] = None,
        content: Optional[bytes] = None,
        image_source: Optional["ImageSource"] = None,
    ) -> List[Dict[str, Any]]:
        self._calls.append(file_path)
        if self._delay_seconds:
            time.sleep(self._delay_seconds)
        return super().chunk_file(
            file_path, repo_root=repo_root, content=content, image_source=image_source
        )
