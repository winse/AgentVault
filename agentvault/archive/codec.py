"""高压缩消息内容编解码器（优先 Zstd + 字典压缩，未装 zstandard 时自动降级 zlib）."""

from __future__ import annotations

import zlib
from typing import Iterable, Optional, Tuple

try:
    import zstandard as zstd  # type: ignore
except ImportError:
    zstd = None


class CompressionCodec:
    """支持 Zstd（含自定义训练字典）与 zlib 降级的透明压缩编解码器."""

    def __init__(self, level: int = 9, dict_bytes: Optional[bytes] = None) -> None:
        self.level = level
        self.dict_bytes = dict_bytes
        self._zstd_dict = None
        if zstd is not None and dict_bytes:
            self._zstd_dict = zstd.ZstdCompressionDict(dict_bytes)

    @property
    def backend_name(self) -> str:
        if zstd is not None:
            return "zstd+dict" if self._zstd_dict is not None else "zstd"
        return "zlib"

    @staticmethod
    def zstd_available() -> bool:
        return zstd is not None

    @staticmethod
    def train_dictionary(samples: Iterable[bytes], dict_size: int = 32768) -> Optional[bytes]:
        """利用历史消息样本训练 Zstd 字典（提升短文本/代码块压缩率）."""
        if zstd is None:
            return None
        sample_list = [s for s in samples if len(s) >= 64]
        if len(sample_list) < 20:
            return None
        try:
            trained = zstd.train_dictionary(dict_size, sample_list)
            return trained.as_bytes()
        except Exception:
            return None

    def compress(self, text: str) -> Tuple[bytes, str]:
        raw = text.encode("utf-8")
        if zstd is not None:
            if self._zstd_dict is not None:
                cctx = zstd.ZstdCompressor(level=self.level, dict_data=self._zstd_dict)
                return cctx.compress(raw), "zstd+dict"
            cctx = zstd.ZstdCompressor(level=self.level)
            return cctx.compress(raw), "zstd"
        return zlib.compress(raw, level=min(self.level, 9)), "zlib"

    def decompress(self, blob: bytes, codec: str, dict_bytes: Optional[bytes] = None) -> str:
        if codec == "zlib":
            return zlib.decompress(blob).decode("utf-8", errors="replace")
        if codec in ("zstd", "zstd+dict"):
            if zstd is None:
                raise RuntimeError("该记录使用 Zstd 压缩，请先安装 zstandard: pip install zstandard")
            use_dict = dict_bytes or self.dict_bytes
            if codec == "zstd+dict" and use_dict:
                dctx = zstd.ZstdDecompressor(dict_data=zstd.ZstdCompressionDict(use_dict))
            else:
                dctx = zstd.ZstdDecompressor()
            return dctx.decompress(blob).decode("utf-8", errors="replace")
        if codec == "plain":
            return blob.decode("utf-8", errors="replace")
        raise ValueError(f"未知压缩编解码器: {codec}")
