from __future__ import annotations

from dataclasses import asdict, dataclass
import re


def normalize(value: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).split())


@dataclass
class Track:
    artist: str = ""
    title: str = ""
    album: str = ""
    deezer_id: int | None = None
    album_id: int | None = None
    duration: int | None = None
    track_number: int | None = None
    year: int | None = None

    @property
    def key(self) -> str:
        if self.deezer_id:
            return f"deezer:{int(self.deezer_id)}"
        return f"meta:{normalize(self.artist)}|{normalize(self.title)}|{normalize(self.album)}"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "Track":
        fields = {k: value[k] for k in cls.__dataclass_fields__ if k in value}
        return cls(**fields)
