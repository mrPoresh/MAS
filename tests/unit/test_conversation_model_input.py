from __future__ import annotations

import unittest

from intent_platform.application.conversation_model_input import (
    ConversationHistoryMessage,
    ConversationMessageRole,
    ConversationModelInput,
    ConversationTurnMessage,
    build_conversation_model_input,
)
from pydantic import ValidationError


def _history(
    text: str = "предыдущий вопрос",
) -> ConversationHistoryMessage:
    return ConversationHistoryMessage(role=ConversationMessageRole.USER, text=text)


def _turn(
    message_id: str = "message-1",
    text: str = "текущий вопрос",
) -> ConversationTurnMessage:
    return ConversationTurnMessage(message_id=message_id, text=text)


class ConversationModelInputTests(unittest.TestCase):
    def test_canonical_json_is_stable_unicode_json(self) -> None:
        model_input = build_conversation_model_input(
            expected_response_language="ru",
            history=(
                _history(),
                ConversationHistoryMessage(
                    role=ConversationMessageRole.ASSISTANT,
                    text="предыдущий ответ",
                ),
            ),
            current_user_turn=(_turn(),),
        )

        self.assertEqual(
            '{"current_user_turn":[{"message_id":"message-1","text":"текущий вопрос"}],'
            '"expected_response_language":"ru","history":['
            '{"role":"user","text":"предыдущий вопрос"},'
            '{"role":"assistant","text":"предыдущий ответ"}]}',
            model_input.canonical_json(),
        )
        self.assertEqual(model_input.canonical_json(), model_input.canonical_json())

    def test_canonical_json_escapes_json_syntax_and_supported_whitespace(self) -> None:
        model_input = build_conversation_model_input(
            expected_response_language="en",
            history=(_history('quote " slash \\ line\nnext\tcell\rend'),),
            current_user_turn=(_turn(text='{"literal": true}'),),
        )

        self.assertEqual(
            '{"current_user_turn":[{"message_id":"message-1",'
            '"text":"{\\"literal\\": true}"}],"expected_response_language":"en",'
            '"history":[{"role":"user",'
            '"text":"quote \\" slash \\\\ line\\nnext\\tcell\\rend"}]}',
            model_input.canonical_json(),
        )

    def test_empty_history_uses_the_same_envelope(self) -> None:
        model_input = build_conversation_model_input(
            expected_response_language="fil",
            history=(),
            current_user_turn=(_turn(text="pomoc"),),
        )

        self.assertEqual("fil", model_input.expected_response_language)
        self.assertEqual((), model_input.history)
        self.assertIn('"history":[]', model_input.canonical_json())

    def test_contract_is_immutable(self) -> None:
        model_input = build_conversation_model_input(
            expected_response_language="en",
            history=(),
            current_user_turn=(_turn(),),
        )

        with self.assertRaises(ValidationError):
            model_input.expected_response_language = "ru"  # type: ignore[misc]

    def test_message_count_limits_are_enforced(self) -> None:
        with self.assertRaises(ValidationError):
            build_conversation_model_input(
                expected_response_language="en",
                history=tuple(_history(str(index)) for index in range(11)),
                current_user_turn=(_turn(),),
            )
        with self.assertRaises(ValidationError):
            build_conversation_model_input(
                expected_response_language="en",
                history=(),
                current_user_turn=tuple(
                    _turn(f"message-{index}", str(index)) for index in range(11)
                ),
            )

    def test_character_limits_are_aggregate_and_independent(self) -> None:
        accepted = build_conversation_model_input(
            expected_response_language="en",
            history=(_history("h" * 12_000),),
            current_user_turn=(_turn(text="t" * 12_000),),
        )
        self.assertEqual(12_000, len(accepted.history[0].text))
        self.assertEqual(12_000, len(accepted.current_user_turn[0].text))

        with self.assertRaises(ValidationError):
            build_conversation_model_input(
                expected_response_language="en",
                history=(_history("h" * 6_001), _history("h" * 6_000)),
                current_user_turn=(_turn(),),
            )
        with self.assertRaises(ValidationError):
            build_conversation_model_input(
                expected_response_language="en",
                history=(),
                current_user_turn=(
                    _turn("message-1", "t" * 6_001),
                    _turn("message-2", "t" * 6_000),
                ),
            )

    def test_canonical_limit_drops_only_oldest_whole_history_messages(self) -> None:
        model_input = build_conversation_model_input(
            expected_response_language="en",
            history=(
                _history("old"),
                _history("\\" * 6_000),
            ),
            current_user_turn=(_turn(text="\\" * 12_000),),
        )

        self.assertEqual((), model_input.history)
        self.assertEqual("\\" * 12_000, model_input.current_user_turn[0].text)
        self.assertLessEqual(len(model_input.canonical_json()), 32_000)

    def test_duplicate_current_turn_message_ids_are_rejected(self) -> None:
        with self.assertRaisesRegex(
            ValidationError,
            "current user turn cannot repeat a message id",
        ):
            build_conversation_model_input(
                expected_response_language="en",
                history=(),
                current_user_turn=(
                    _turn("duplicate", "first"),
                    _turn("duplicate", "second"),
                ),
            )

    def test_empty_current_turn_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            ConversationModelInput(
                expected_response_language="en",
                history=(),
                current_user_turn=(),
            )


if __name__ == "__main__":
    unittest.main()
