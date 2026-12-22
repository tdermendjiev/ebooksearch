"""Configuration: one TOML file plus defaults that need no editing."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

# Formats whose text is extracted and indexed in this milestone.
INDEXABLE = {
    ".pdf": "pdf",
    ".epub": "epub",
    ".txt": "txt",
    ".md": "md",
    ".markdown": "md",
    ".html": "html",
    ".htm": "html",
}
# Formats that are listed in the catalogue but not indexed yet (M4) or ever (comics).
CATALOGUE_ONLY = {
    ".mobi": "mobi",
    ".azw3": "azw3",
    ".azw": "azw",
    ".fb2": "fb2",
    ".djvu": "djvu",
    ".docx": "docx",
    ".rtf": "rtf",
    ".cbz": "cbz",
    ".cbr": "cbr",
}
KNOWN_EXTENSIONS = {**INDEXABLE, **CATALOGUE_ONLY}


def _xdg(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / fallback)


def default_config_path() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "ebooksearch" / "config.toml"


@dataclass
class Config:
    data_dir: Path = field(
        default_factory=lambda: _xdg("XDG_DATA_HOME", ".local/share") / "ebooksearch"
    )
    workers: int = field(default_factory=lambda: max(1, (os.cpu_count() or 2) - 1))
    file_timeout: int = 120  # seconds per book before the worker is killed
    max_text_file_mb: int = 64  # plain-text files larger than this are not books
    chunk_min_tokens: int = 300
    chunk_max_tokens: int = 500
    chunk_overlap: float = 0.15
    deleted_retention_days: int = 30
    # Semantic search
    embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    embed_batch_size: int = 64  # most texts per batch
    embed_token_budget: int = 2048  # most padded tokens per batch
    embed_max_tokens: int = 640  # chunks are cut to this many model tokens
    device: str = "auto"  # auto | cuda | cpu
    # Web app: this machine only.
    host: str = "127.0.0.1"
    port: int = 8377
    # Opt-in private-network access (e.g. Tailscale): extra addresses of this machine
    # to listen on, and the names it may be called by. There is no login, so only list
    # addresses on a network where every device is trusted.
    also_listen: list[str] = field(default_factory=list)
    host_names: list[str] = field(default_factory=list)
    # Books added from the browser. Empty = an `uploads` folder inside the first library folder.
    upload_dir: str = ""
    max_upload_mb: int = 1024
    # Backups. A snapshot of your metadata is written to <data_dir>/backups at most once per
    # interval while the web app runs (0 = only when asked). Nothing is uploaded unless
    # backup_remote names an rclone destination, e.g. "pcloud:ebooksearch".
    backup_interval_hours: int = 24
    backup_keep: int = 30
    backup_remote: str = ""
    backup_books: bool = True  # also copy the book files to the remote
    rclone_path: str = "rclone"
    # OCR for scanned PDFs: Tesseract language codes of the languages your scanned books are in,
    # e.g. ["eng", "bul", "fra"]. The language data is downloaded once to <data_dir>/tessdata.
    ocr_languages: list[str] = field(default_factory=lambda: ["eng"])
    # Extensions (with dot) to treat as books; plain text / markdown / html are
    # noisy in mixed folders, so they can be switched off here.
    skip_extensions: list[str] = field(default_factory=list)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "library.db"

    @property
    def allowed_hosts(self) -> set[str]:
        extra = {h.lower().rstrip(".") for h in [*self.also_listen, *self.host_names]}
        return {"127.0.0.1", "localhost", "::1", self.host} | extra

    @property
    def ocr_dir(self) -> Path:
        return self.data_dir / "ocr"

    @property
    def vectors_dir(self) -> Path:
        return self.data_dir / "vectors"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @classmethod
    def load(cls, data_dir: str | os.PathLike | None = None, path: Path | None = None) -> "Config":
        cfg = cls()
        path = path or default_config_path()
        if path.is_file():
            with open(path, "rb") as fh:
                raw = tomllib.load(fh)
            known = {f.name for f in fields(cls)}
            unknown = set(raw) - known
            if unknown:
                raise SystemExit(f"{path}: unknown setting(s): {', '.join(sorted(unknown))}")
            for key, value in raw.items():
                setattr(cfg, key, Path(value).expanduser() if key == "data_dir" else value)
        override = data_dir or os.environ.get("EBOOKSEARCH_DATA_DIR")
        if override:
            cfg.data_dir = Path(override).expanduser()
        cfg.data_dir = cfg.data_dir.resolve()
        return cfg
