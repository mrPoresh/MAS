from __future__ import annotations

import json
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, field_validator, model_validator

from intent_platform.domain.base import ContractModel, OpaqueId

_LANGUAGE = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$"),
]
_MESSAGE_TEXT = Annotated[str, StringConstraints(min_length=1, max_length=12_000)]
_MAX_CANONICAL_CHARACTERS = 32_000


class ConversationModelInputError(ValueError):
    """Fail-closed application error while sourcing or building model input."""


class ConversationMessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class ConversationHistoryMessage(ContractModel):
    role: ConversationMessageRole
    text: _MESSAGE_TEXT

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _validate_message_text(value)


class ConversationTurnMessage(ContractModel):
    message_id: OpaqueId
    text: _MESSAGE_TEXT

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        return _validate_message_text(value)


class ConversationModelInput(ContractModel):
    """Canonical, bounded conversation context passed to an understanding model."""

    expected_response_language: _LANGUAGE
    history: Annotated[tuple[ConversationHistoryMessage, ...], Field(max_length=10)] = ()
    current_user_turn: Annotated[
        tuple[ConversationTurnMessage, ...],
        Field(min_length=1, max_length=10),
    ]

    @model_validator(mode="after")
    def validate_bounded_messages(self) -> ConversationModelInput:
        message_ids = tuple(message.message_id for message in self.current_user_turn)
        if len(message_ids) != len(set(message_ids)):
            raise ValueError("current user turn cannot repeat a message id")
        if sum(len(message.text) for message in self.current_user_turn) > 12_000:
            raise ValueError("current user turn exceeds the character ceiling")
        if sum(len(message.text) for message in self.history) > 12_000:
            raise ValueError("conversation history exceeds the character ceiling")
        return self

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )


def build_conversation_model_input(
    *,
    expected_response_language: str,
    history: tuple[ConversationHistoryMessage, ...],
    current_user_turn: tuple[ConversationTurnMessage, ...],
) -> ConversationModelInput:
    """Build one envelope and trim only its oldest whole history messages."""

    bounded_history = history
    while True:
        model_input = ConversationModelInput(
            expected_response_language=expected_response_language,
            history=bounded_history,
            current_user_turn=current_user_turn,
        )
        if len(model_input.canonical_json()) <= _MAX_CANONICAL_CHARACTERS:
            return model_input
        if not bounded_history:
            raise ConversationModelInputError(
                "current turn cannot fit the canonical model-input envelope"
            )
        bounded_history = bounded_history[1:]


def _validate_message_text(value: str) -> str:
    if not value.strip():
        raise ValueError("message text cannot be blank")
    if any(ord(character) < 32 and character not in "\t\n\r" for character in value):
        raise ValueError("message text contains unsupported control characters")
    return value
