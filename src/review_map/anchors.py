from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Anchor(Input):
    path: str = Field(min_length=1, max_length=1024)
    side: Literal["new", "old"] = "new"
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
