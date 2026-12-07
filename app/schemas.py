"""Pydantic 请求模型。字段名同时兼容常见别名，降低对接成本。"""

from __future__ import annotations

from typing import Any, Optional, Union

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from .domain import coerce_box_list

_BOXES_ALIAS = AliasChoices(
    "box_numbers", "boxNumbers", "boxes", "box_nos", "box_list", "roster", "box"
)
_K_ALIAS = AliasChoices(
    "k", "sample_size", "sample_count", "num_boxes", "box_count",
    "n_sample", "count", "size",
)


def _normalize_k(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("k 不能是布尔值")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("k 必须是整数")
        return int(value)
    return value


class RosterIn(BaseModel):
    """整架底册换报：按摆放顺序给出全部盒号。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    box_numbers: list[Any] = Field(..., validation_alias=_BOXES_ALIAS)
    note: Optional[str] = Field(default=None, max_length=500)

    @field_validator("box_numbers", mode="before")
    @classmethod
    def _normalize(cls, value: Any) -> list[str]:
        return coerce_box_list(value)


class ShelfOrderIn(BaseModel):
    """对已登记底册的档架发抽查单。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    k: int = Field(..., validation_alias=_K_ALIAS)
    seed: Optional[Union[int, str]] = None
    note: Optional[str] = Field(default=None, max_length=500)

    @field_validator("k", mode="before")
    @classmethod
    def _k_int(cls, value: Any) -> int:
        return _normalize_k(value)


class OrderCreateIn(BaseModel):
    """自带盒号列表的发单请求（也可顺带登记/换报指定 shelf_id 的底册）。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    box_numbers: list[Any] = Field(..., validation_alias=_BOXES_ALIAS)
    k: int = Field(..., validation_alias=_K_ALIAS)
    seed: Optional[Union[int, str]] = None
    shelf_id: Optional[str] = Field(default=None, max_length=64)
    note: Optional[str] = Field(default=None, max_length=500)

    @field_validator("box_numbers", mode="before")
    @classmethod
    def _normalize_boxes(cls, value: Any) -> list[str]:
        return coerce_box_list(value)

    @field_validator("k", mode="before")
    @classmethod
    def _k_int(cls, value: Any) -> int:
        return _normalize_k(value)

    @field_validator("shelf_id")
    @classmethod
    def _strip_shelf(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None


class AuditObservationIn(BaseModel):
    """单个抽中盒的实测值。

    三种等价写法之一：
    * ``value``：盒级测量量（0/1 错录指示，或 0..1 的盒内错录率）；
    * ``misrecorded``：布尔，True 表示该盒存在错录；
    * ``error_records`` + ``records_checked``：盒内抽查记录数，自动算比率。
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    box_no: Any = Field(
        ...,
        validation_alias=AliasChoices("box_no", "boxNo", "box_number", "no"),
    )
    value: Optional[float] = None
    misrecorded: Optional[bool] = None
    error_records: Optional[int] = Field(default=None, ge=0)
    records_checked: Optional[int] = Field(default=None, ge=1)


class EstimateIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    observations: list[AuditObservationIn] = Field(
        ...,
        validation_alias=AliasChoices(
            "observations", "audits", "results", "audit_results", "measurements"
        ),
    )
