from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from intent_platform.application.ingress import IngressDisposition, IngressResult

IngressKey = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$"),
]
MessageText = Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
ResponseId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=160),
]


class StrictApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class IngressMessageRequest(StrictApiModel):
    source_event_id: IngressKey
    conversation_key: IngressKey
    idempotency_key: IngressKey
    message_text: MessageText

    @field_validator("message_text")
    @classmethod
    def validate_message_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message_text cannot be blank")
        if any(ord(character) < 32 and character not in "\t\n\r" for character in value):
            raise ValueError("message_text contains unsupported control characters")
        return value


class IngressMessageResponse(StrictApiModel):
    disposition: IngressDisposition
    receipt_id: ResponseId
    message_id: ResponseId
    conversation_id: ResponseId

    @classmethod
    def from_result(cls, result: IngressResult) -> IngressMessageResponse:
        return cls.model_validate(result.model_dump(mode="python"))


class HealthResponse(StrictApiModel):
    status: str


class PublicConfigResponse(StrictApiModel):
    environment: str
    ingress_source: str
    ingress_max_request_bytes: int
    mongo_database: str
    openai_configured: bool


class ApiErrorResponse(StrictApiModel):
    code: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{1,79}$")]
    detail: Annotated[str, StringConstraints(min_length=1, max_length=240)]
