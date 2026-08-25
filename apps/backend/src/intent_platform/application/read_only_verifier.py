from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from intent_platform.domain.base import (
    ArtifactMeta,
    VersionedRef,
    fingerprint_artifact_refs,
    fingerprint_text,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import (
    IntentVerification,
    VerificationResult,
    aggregate_verification_decision,
)
from intent_platform.domain.enums import (
    EvidenceAuthority,
    EvidenceRevisionScope,
    IntentId,
    SemanticStatus,
    VerificationDecision,
)
from intent_platform.domain.evidence import EvidenceItem
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.invariants import (
    InvariantViolation,
    assert_artifact_scope,
    assert_understanding_budget,
)
from intent_platform.domain.read_outcomes import (
    AuthoritativeVersionMap,
    CombinedReadOnlyResponse,
    EvidenceFactName,
    EvidenceReadCode,
    EvidenceReadOutcome,
    EvidenceReadStatus,
    ReadOnlyRunOutcome,
    ResponseIntentPart,
    evidence_fact_values,
)
from intent_platform.storage.business_models import (
    DocumentStatusCategory,
    PayoutStatusCategory,
    SafeStatusReason,
)
from intent_platform.storage.status_mapping import (
    is_allowlisted_document_reason,
    is_allowlisted_payout_reason,
)

_ROLE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_COUNTRY = re.compile(r"^[A-Z]{2}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_DOCUMENT_TYPE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")

_MAXIMUM_TTL = {
    EvidenceRevisionScope.SUBJECT: timedelta(seconds=30),
    EvidenceRevisionScope.CONVERSATION: timedelta(seconds=30),
    EvidenceRevisionScope.PAYOUT: timedelta(seconds=30),
    EvidenceRevisionScope.DOCUMENT: timedelta(seconds=60),
    EvidenceRevisionScope.CATALOG: timedelta(minutes=5),
}

_CLASSIFICATION_SCOPE = {
    "account.profile": EvidenceRevisionScope.SUBJECT,
    "promotions.available": EvidenceRevisionScope.CATALOG,
    "payout.status": EvidenceRevisionScope.PAYOUT,
    "document.status": EvidenceRevisionScope.DOCUMENT,
    "conversation.current_history": EvidenceRevisionScope.CONVERSATION,
    "conversation.contextual_history": EvidenceRevisionScope.CONVERSATION,
}

_CLASSIFICATION_FACTS = {
    "account.profile": frozenset(
        {
            EvidenceFactName.ACCOUNT_COUNTRY.value,
            EvidenceFactName.ACCOUNT_ROLE_COUNT.value,
            EvidenceFactName.ACCOUNT_ROLE.value,
            EvidenceFactName.ACCOUNT_REVISION.value,
            EvidenceFactName.ACCOUNT_TURNOVER.value,
            EvidenceFactName.ACCOUNT_TOTAL_DEPOSIT.value,
            EvidenceFactName.ACCOUNT_ACTIVE.value,
        }
    ),
    "promotions.available": frozenset(
        {
            EvidenceFactName.PROMOTION_ID.value,
            EvidenceFactName.PROMOTION_COUNTRY.value,
            EvidenceFactName.PROMOTION_LANGUAGE.value,
            EvidenceFactName.PROMOTION_NAME.value,
            EvidenceFactName.PROMOTION_DESCRIPTION.value,
        }
    ),
    "payout.status": frozenset(
        {
            EvidenceFactName.PAYOUT_CATEGORY.value,
            EvidenceFactName.PAYOUT_SAFE_REASON_CODE.value,
            EvidenceFactName.PAYOUT_SAFE_REASON_MESSAGE.value,
            EvidenceFactName.PAYOUT_AMOUNT_MINOR.value,
            EvidenceFactName.PAYOUT_CURRENCY.value,
            EvidenceFactName.PAYOUT_REQUESTED_AT.value,
            EvidenceFactName.PAYOUT_UPDATED_AT.value,
        }
    ),
    "document.status": frozenset(
        {
            EvidenceFactName.DOCUMENT_TYPE.value,
            EvidenceFactName.DOCUMENT_CATEGORY.value,
            EvidenceFactName.DOCUMENT_SAFE_REASON_CODE.value,
            EvidenceFactName.DOCUMENT_SAFE_REASON_MESSAGE.value,
            EvidenceFactName.DOCUMENT_SUBMITTED_AT.value,
            EvidenceFactName.DOCUMENT_UPDATED_AT.value,
        }
    ),
    "conversation.current_history": frozenset(
        {
            EvidenceFactName.CONVERSATION_ID.value,
            EvidenceFactName.CONVERSATION_REVISION.value,
            EvidenceFactName.CONVERSATION_PREFERRED_LANGUAGE.value,
            EvidenceFactName.CONVERSATION_REQUIRES_OPERATOR.value,
            EvidenceFactName.CONVERSATION_LAST_MESSAGE_SEQUENCE.value,
            EvidenceFactName.CONVERSATION_MESSAGE_COUNT.value,
            EvidenceFactName.MESSAGE_SEQUENCE.value,
            EvidenceFactName.MESSAGE_DIRECTION.value,
            EvidenceFactName.MESSAGE_LANGUAGE.value,
            EvidenceFactName.MESSAGE_TEXT.value,
            EvidenceFactName.MESSAGE_CREATED_AT.value,
        }
    ),
    "conversation.contextual_history": frozenset(
        {
            EvidenceFactName.CONVERSATION_ID.value,
            EvidenceFactName.CONVERSATION_REVISION.value,
            EvidenceFactName.CONVERSATION_PREFERRED_LANGUAGE.value,
            EvidenceFactName.CONVERSATION_REQUIRES_OPERATOR.value,
            EvidenceFactName.CONVERSATION_LAST_MESSAGE_SEQUENCE.value,
            EvidenceFactName.CONVERSATION_MESSAGE_COUNT.value,
            EvidenceFactName.MESSAGE_SEQUENCE.value,
            EvidenceFactName.MESSAGE_DIRECTION.value,
            EvidenceFactName.MESSAGE_LANGUAGE.value,
            EvidenceFactName.MESSAGE_TEXT.value,
            EvidenceFactName.MESSAGE_CREATED_AT.value,
        }
    ),
}

_EXPECTED_PURPOSE = {
    "promotions.available": "read promotions eligible for the exact account country and language",
    "payout.status": "read the latest payout status for the exact account",
    "document.status": "read current document statuses for the exact account",
}

_CODE_INTENT = {
    EvidenceReadCode.NO_ELIGIBLE_PROMOTIONS: IntentId.PROMOTIONS,
    EvidenceReadCode.NO_PAYOUT: IntentId.PAYOUT_STATUS,
    EvidenceReadCode.NO_DOCUMENTS: IntentId.DOCUMENT_STATUS,
    EvidenceReadCode.PAYOUT_STATUS_UNKNOWN: IntentId.PAYOUT_STATUS,
    EvidenceReadCode.DOCUMENT_STATUS_UNKNOWN: IntentId.DOCUMENT_STATUS,
}

_TEXT = {
    "en": {
        "clarify": "Please clarify what you would like to know.",
        "greeting": (
            "Hello. I can check your payout status, your document statuses, "
            "available promotions, and loyalty bonus eligibility. "
            "What would you like to know?"
        ),
        "technical": (
            "Thank you for reporting the technical issue. "
            "This case requires a support operator."
        ),
        "operator": "Your request requires a support operator.",
        "operator_unavailable": (
            "I cannot safely route this request to a support operator right now."
        ),
        "bonus_blocked": "The loyalty bonus is not available for your account.",
        "bonus_pending": "Your previous loyalty bonus request is already being reviewed.",
        "bonus_status_not_submitted": (
            "No loyalty bonus request is currently recorded for your account."
        ),
        "bonus_eligible": (
            "You are eligible for the loyalty bonus. A request can be prepared, "
            "but no request has been submitted yet."
        ),
        "bonus_request_accepted": (
            "Your loyalty bonus request has been accepted for processing. "
            "I will confirm here only after it has actually been submitted."
        ),
        "bonus_unavailable": "I cannot verify the loyalty bonus state from current data.",
        "promotions_none": "I could not verify any currently available promotions.",
        "promotions": "Available promotions: {entries}",
        "payout_none": (
            "I cannot verify a payout status because no current payout record is available."
        ),
        "payout_unknown": "The current payout status is unavailable.",
        "payout": "Latest payout status: {status} (updated {updated}).{reason}",
        "documents_none": (
            "I cannot verify document statuses because no current document records are available."
        ),
        "documents_unknown": "At least one current document status is unavailable: {entries}",
        "documents": "Document statuses: {entries}",
    },
    "pl": {
        "clarify": "Proszę doprecyzować, czego chcesz się dowiedzieć.",
        "greeting": (
            "Cześć. Mogę sprawdzić status wypłaty, statusy dokumentów, "
            "dostępne promocje i uprawnienie do bonusu lojalnościowego. "
            "Czego chcesz się dowiedzieć?"
        ),
        "technical": (
            "Dziękujemy za zgłoszenie problemu technicznego. "
            "Ta sprawa wymaga operatora pomocy."
        ),
        "operator": "Twoja prośba wymaga operatora pomocy.",
        "operator_unavailable": (
            "Nie mogę teraz bezpiecznie przekazać tej sprawy operatorowi pomocy."
        ),
        "bonus_blocked": "Bonus lojalnościowy nie jest dostępny dla Twojego konta.",
        "bonus_pending": "Twój wcześniejszy wniosek o bonus lojalnościowy jest już rozpatrywany.",
        "bonus_status_not_submitted": (
            "Na Twoim koncie nie ma obecnie zarejestrowanego wniosku "
            "o bonus lojalnościowy."
        ),
        "bonus_eligible": (
            "Możesz otrzymać bonus lojalnościowy. Wniosek może zostać przygotowany, "
            "ale nie został jeszcze wysłany."
        ),
        "bonus_request_accepted": (
            "Twój wniosek o bonus lojalnościowy został przyjęty do realizacji. "
            "Potwierdzę tutaj dopiero po jego faktycznym wysłaniu."
        ),
        "bonus_unavailable": (
            "Nie mogę potwierdzić stanu bonusu lojalnościowego "
            "na podstawie aktualnych danych."
        ),
        "promotions_none": "Nie mogę potwierdzić żadnych aktualnie dostępnych promocji.",
        "promotions": "Dostępne promocje: {entries}",
        "payout_none": (
            "Nie mogę potwierdzić statusu wypłaty, ponieważ brak aktualnego rekordu wypłaty."
        ),
        "payout_unknown": "Aktualny status wypłaty jest niedostępny.",
        "payout": "Najnowszy status wypłaty: {status} (aktualizacja {updated}).{reason}",
        "documents_none": (
            "Nie mogę potwierdzić statusów dokumentów, ponieważ brak aktualnych rekordów."
        ),
        "documents_unknown": (
            "Co najmniej jeden aktualny status dokumentu jest niedostępny: {entries}"
        ),
        "documents": "Statusy dokumentów: {entries}",
    },
    "de": {
        "clarify": "Bitte erläutere genauer, was du wissen möchtest.",
        "greeting": (
            "Hallo. Ich kann deinen Auszahlungsstatus, deine Dokumentstatus, "
            "verfügbare Aktionen und die Berechtigung für den Treuebonus prüfen. "
            "Was möchtest du wissen?"
        ),
        "technical": (
            "Danke für den Hinweis auf das technische Problem. "
            "Dieser Fall benötigt einen Support-Mitarbeiter."
        ),
        "operator": "Deine Anfrage benötigt einen Support-Mitarbeiter.",
        "operator_unavailable": (
            "Ich kann diese Anfrage derzeit nicht sicher an den Support weiterleiten."
        ),
        "bonus_blocked": "Der Treuebonus ist für dein Konto nicht verfügbar.",
        "bonus_pending": "Deine frühere Anfrage zum Treuebonus wird bereits geprüft.",
        "bonus_status_not_submitted": (
            "Für dein Konto ist derzeit keine Anfrage zum Treuebonus erfasst."
        ),
        "bonus_eligible": (
            "Du bist für den Treuebonus berechtigt. Eine Anfrage kann vorbereitet werden, "
            "wurde aber noch nicht eingereicht."
        ),
        "bonus_request_accepted": (
            "Deine Anfrage zum Treuebonus wurde zur Bearbeitung angenommen. "
            "Ich bestätige hier erst, wenn sie tatsächlich eingereicht wurde."
        ),
        "bonus_unavailable": (
            "Ich kann den Status des Treuebonus mit den aktuellen Daten nicht prüfen."
        ),
        "promotions_none": "Ich kann derzeit keine verfügbaren Aktionen bestätigen.",
        "promotions": "Verfügbare Aktionen: {entries}",
        "payout_none": (
            "Ich kann keinen Auszahlungsstatus prüfen, "
            "da kein aktueller Auszahlungsdatensatz vorliegt."
        ),
        "payout_unknown": "Der aktuelle Auszahlungsstatus ist nicht verfügbar.",
        "payout": "Letzter Auszahlungsstatus: {status} (aktualisiert {updated}).{reason}",
        "documents_none": (
            "Ich kann die Dokumentstatus nicht prüfen, da keine aktuellen Datensätze vorliegen."
        ),
        "documents_unknown": (
            "Mindestens ein aktueller Dokumentstatus ist nicht verfügbar: {entries}"
        ),
        "documents": "Dokumentstatus: {entries}",
    },
    "ru": {
        "clarify": "Пожалуйста, уточните, что именно вы хотите узнать.",
        "greeting": (
            "Здравствуйте. Я могу проверить статус выплаты, статусы документов, "
            "доступные акции и право на бонус за лояльность. "
            "Что вас интересует?"
        ),
        "technical": (
            "Спасибо, что сообщили о технической проблеме. "
            "Для этого обращения нужен оператор поддержки."
        ),
        "operator": "Для вашего запроса нужен оператор поддержки.",
        "operator_unavailable": (
            "Сейчас я не могу безопасно передать это обращение оператору поддержки."
        ),
        "bonus_blocked": "Бонус за лояльность недоступен для вашего аккаунта.",
        "bonus_pending": "Ваша предыдущая заявка на бонус за лояльность уже рассматривается.",
        "bonus_status_not_submitted": (
            "Для вашего аккаунта сейчас не зарегистрирована заявка "
            "на бонус за лояльность."
        ),
        "bonus_eligible": (
            "Вы можете получить бонус за лояльность. Заявку можно подготовить, "
            "но она ещё не была отправлена."
        ),
        "bonus_request_accepted": (
            "Ваша заявка на бонус за лояльность принята в обработку. "
            "Я подтвержу её отправку здесь только после фактического выполнения."
        ),
        "bonus_unavailable": "Я не могу проверить статус бонуса за лояльность по текущим данным.",
        "promotions_none": "Я не могу подтвердить наличие доступных сейчас акций.",
        "promotions": "Доступные акции: {entries}",
        "payout_none": (
            "Я не могу проверить статус выплаты: актуальная запись о выплате отсутствует."
        ),
        "payout_unknown": "Текущий статус выплаты недоступен.",
        "payout": "Статус последней выплаты: {status} (обновлён {updated}).{reason}",
        "documents_none": "Я не могу проверить статусы документов: актуальные записи отсутствуют.",
        "documents_unknown": "Статус как минимум одного документа недоступен: {entries}",
        "documents": "Статусы документов: {entries}",
    },
}

_PAYOUT_LABELS = {
    "en": {
        "pending": "pending",
        "processing": "processing",
        "completed": "completed",
        "cancelled": "cancelled",
        "failed": "failed",
        "unknown": "unavailable",
    },
    "pl": {
        "pending": "oczekująca",
        "processing": "przetwarzana",
        "completed": "zakończona",
        "cancelled": "anulowana",
        "failed": "nieudana",
        "unknown": "niedostępna",
    },
    "de": {
        "pending": "ausstehend",
        "processing": "in Bearbeitung",
        "completed": "abgeschlossen",
        "cancelled": "storniert",
        "failed": "fehlgeschlagen",
        "unknown": "nicht verfügbar",
    },
    "ru": {
        "pending": "ожидает обработки",
        "processing": "обрабатывается",
        "completed": "завершена",
        "cancelled": "отменена",
        "failed": "не выполнена",
        "unknown": "недоступна",
    },
}

_DOCUMENT_LABELS = {
    "en": {
        "pending": "pending",
        "reviewing": "under review",
        "accepted": "accepted",
        "rejected": "rejected",
        "expired": "expired",
        "unknown": "unavailable",
    },
    "pl": {
        "pending": "oczekuje",
        "reviewing": "w trakcie weryfikacji",
        "accepted": "zaakceptowany",
        "rejected": "odrzucony",
        "expired": "wygasł",
        "unknown": "niedostępny",
    },
    "de": {
        "pending": "ausstehend",
        "reviewing": "in Prüfung",
        "accepted": "akzeptiert",
        "rejected": "abgelehnt",
        "expired": "abgelaufen",
        "unknown": "nicht verfügbar",
    },
    "ru": {
        "pending": "ожидает",
        "reviewing": "проверяется",
        "accepted": "принят",
        "rejected": "отклонён",
        "expired": "истёк",
        "unknown": "недоступен",
    },
}

_SAFE_REASON_TEXT = {
    "en": {
        "payout.cancelled_by_customer": "The payout was cancelled at your request.",
        "payout.payment_method_unavailable": "The selected payout method is currently unavailable.",
        "payout.verification_required": (
            "Additional account verification is required before payout."
        ),
        "payout.cancelled": (
            "The payout was cancelled. Contact support if you need more information."
        ),
        "payout.failed": "The payout could not be completed. Contact support for assistance.",
        "payout.status_unavailable": "The current payout status is unavailable.",
        "document.image_unreadable": "The document image is not clear enough to verify.",
        "document.expired": "The submitted document has expired.",
        "document.name_mismatch": "The name on the document does not match the account.",
        "document.unsupported_type": "This document type cannot be used for verification.",
        "document.rejected": (
            "The document could not be accepted. Contact support for more information."
        ),
        "document.status_unavailable": "The current document status is unavailable.",
    },
    "pl": {
        "payout.cancelled_by_customer": "Wypłata została anulowana na Twoją prośbę.",
        "payout.payment_method_unavailable": "Wybrana metoda wypłaty jest obecnie niedostępna.",
        "payout.verification_required": "Przed wypłatą wymagana jest dodatkowa weryfikacja konta.",
        "payout.cancelled": (
            "Wypłata została anulowana. Skontaktuj się z pomocą, "
            "jeśli potrzebujesz więcej informacji."
        ),
        "payout.failed": "Nie udało się zrealizować wypłaty. Skontaktuj się z pomocą.",
        "payout.status_unavailable": "Aktualny status wypłaty jest niedostępny.",
        "document.image_unreadable": (
            "Obraz dokumentu nie jest wystarczająco wyraźny do weryfikacji."
        ),
        "document.expired": "Przesłany dokument wygasł.",
        "document.name_mismatch": "Imię i nazwisko na dokumencie nie zgadza się z kontem.",
        "document.unsupported_type": "Tego typu dokumentu nie można użyć do weryfikacji.",
        "document.rejected": "Dokument nie został zaakceptowany. Skontaktuj się z pomocą.",
        "document.status_unavailable": "Aktualny status dokumentu jest niedostępny.",
    },
    "de": {
        "payout.cancelled_by_customer": "Die Auszahlung wurde auf deinen Wunsch storniert.",
        "payout.payment_method_unavailable": (
            "Die gewählte Auszahlungsmethode ist derzeit nicht verfügbar."
        ),
        "payout.verification_required": (
            "Vor der Auszahlung ist eine zusätzliche Kontoprüfung erforderlich."
        ),
        "payout.cancelled": (
            "Die Auszahlung wurde storniert. "
            "Wende dich für weitere Informationen an den Support."
        ),
        "payout.failed": (
            "Die Auszahlung konnte nicht abgeschlossen werden. Wende dich an den Support."
        ),
        "payout.status_unavailable": "Der aktuelle Auszahlungsstatus ist nicht verfügbar.",
        "document.image_unreadable": "Das Dokumentbild ist für die Prüfung nicht deutlich genug.",
        "document.expired": "Das eingereichte Dokument ist abgelaufen.",
        "document.name_mismatch": "Der Name im Dokument stimmt nicht mit dem Konto überein.",
        "document.unsupported_type": "Dieser Dokumenttyp kann nicht zur Prüfung verwendet werden.",
        "document.rejected": "Das Dokument wurde nicht akzeptiert. Wende dich an den Support.",
        "document.status_unavailable": "Der aktuelle Dokumentstatus ist nicht verfügbar.",
    },
    "ru": {
        "payout.cancelled_by_customer": "Выплата отменена по вашему запросу.",
        "payout.payment_method_unavailable": "Выбранный способ выплаты сейчас недоступен.",
        "payout.verification_required": (
            "Перед выплатой требуется дополнительная проверка аккаунта."
        ),
        "payout.cancelled": (
            "Выплата отменена. Обратитесь в поддержку, если нужна дополнительная информация."
        ),
        "payout.failed": "Выплату не удалось завершить. Обратитесь в поддержку.",
        "payout.status_unavailable": "Текущий статус выплаты недоступен.",
        "document.image_unreadable": "Изображение документа недостаточно чёткое для проверки.",
        "document.expired": "Срок действия отправленного документа истёк.",
        "document.name_mismatch": "Имя в документе не совпадает с именем в аккаунте.",
        "document.unsupported_type": "Этот тип документа нельзя использовать для проверки.",
        "document.rejected": "Документ не принят. Обратитесь в поддержку за подробностями.",
        "document.status_unavailable": "Текущий статус документа недоступен.",
    },
}


@dataclass(frozen=True)
class _VerifiedIntent:
    decision: VerificationDecision
    reason_codes: tuple[str, ...]
    evidence_items: tuple[EvidenceItem, ...]
    text: str
    missing_facts: tuple[str, ...] = ()


class DeterministicReadOnlyVerifier:
    """Verify scoped reads and compose user text without proposing or executing actions."""

    def __init__(
        self,
        *,
        verifier_ref: VersionedRef,
        policy_refs: tuple[VersionedRef, ...],
    ) -> None:
        if verifier_ref.kind != "verifier":
            raise ValueError("read-only verifier_ref must have kind verifier")
        if not policy_refs or any(policy_ref.kind != "policy" for policy_ref in policy_refs):
            raise ValueError("read-only verifier requires policy references")
        if len(policy_refs) != len(set(policy_refs)):
            raise ValueError("read-only verifier cannot repeat policy references")
        self._verifier_ref = verifier_ref
        self._policy_refs = policy_refs

    def verify(
        self,
        context: RunContext,
        understanding: UnderstandingResult,
        read_outcomes: tuple[EvidenceReadOutcome, ...],
        authoritative_versions: AuthoritativeVersionMap,
        *,
        now: datetime,
    ) -> ReadOnlyRunOutcome:
        _require_aware(now)
        _require(now <= context.deadline_at, "read-only verification exceeded run deadline")
        assert_understanding_budget(context, understanding)
        _require(
            self._verifier_ref in context.dependency_lock.verifiers,
            "read-only verification uses an unpinned verifier",
        )
        _require(
            all(policy_ref in context.dependency_lock.policies for policy_ref in self._policy_refs),
            "read-only verification uses an unpinned policy",
        )
        _require(
            authoritative_versions.tenant_id == context.tenant_id,
            "authoritative version map belongs to another tenant",
        )
        _require(
            authoritative_versions.run_id == context.run_id,
            "authoritative version map belongs to another run",
        )
        self._validate_current_versions(context, authoritative_versions)

        understood_intents = tuple(intent.intent_id for intent in understanding.intents)
        allowed_intents = frozenset(understood_intents or (IntentId.UNKNOWN,))
        evidence_keys: set[tuple[str, str, str, str, str]] = set()
        for outcome in read_outcomes:
            _require(
                outcome.intent_id in allowed_intents,
                "read outcome belongs to an intent outside understanding",
            )
            self._validate_outcome_contract(outcome)
            _require(
                outcome.tenant_id == context.tenant_id,
                "read outcome belongs to another tenant",
            )
            _require(
                outcome.run_id == context.run_id,
                "read outcome belongs to another run",
            )
            for item in outcome.items:
                self._validate_evidence_item(
                    context,
                    outcome,
                    item,
                    authoritative_versions,
                    now,
                )
                key = (
                    item.meta.tenant_id,
                    item.meta.run_id,
                    item.to_ref().artifact_kind,
                    item.meta.artifact_id,
                    item.to_ref().fingerprint,
                )
                _require(key not in evidence_keys, "Evidence is supplied more than once")
                evidence_keys.add(key)

        hypotheses = understanding.intents or (self._synthetic_unknown(context, now),)
        verified = tuple(
            self._verify_intent(
                hypothesis,
                understanding,
                read_outcomes,
            )
            for hypothesis in hypotheses
        )
        intent_results = tuple(
            IntentVerification(
                meta=_meta(
                    context,
                    "intent-verification",
                    now,
                    understanding.to_ref().fingerprint,
                    hypothesis.intent_id.value,
                    str(index),
                    result.decision.value,
                    *result.reason_codes,
                    *(item.to_ref().fingerprint for item in result.evidence_items),
                ),
                intent_id=hypothesis.intent_id,
                decision=result.decision,
                reason_codes=result.reason_codes,
                evidence_refs=tuple(item.to_ref() for item in result.evidence_items),
                missing_facts=result.missing_facts,
                action_allowed=False,
            )
            for index, (hypothesis, result) in enumerate(
                zip(hypotheses, verified, strict=True),
                start=1,
            )
        )
        aggregate = aggregate_verification_decision(
            tuple(result.decision for result in intent_results)
        )
        evidence_refs = tuple(
            evidence_ref for result in intent_results for evidence_ref in result.evidence_refs
        )
        verification = VerificationResult(
            meta=_meta(
                context,
                "verification",
                now,
                understanding.to_ref().fingerprint,
                self._verifier_ref.canonical_fingerprint(),
                *(result.canonical_fingerprint() for result in intent_results),
            ),
            verifier_ref=self._verifier_ref,
            policy_refs=self._policy_refs,
            intent_results=intent_results,
            aggregate_decision=aggregate,
            evidence_bundle_fingerprint=fingerprint_artifact_refs(evidence_refs),
        )
        response_parts = tuple(
            ResponseIntentPart(
                meta=_meta(
                    context,
                    "response-part",
                    now,
                    verification.to_ref().fingerprint,
                    result.intent_id.value,
                    str(index),
                    verified_intent.text,
                ),
                intent_id=result.intent_id,
                decision=result.decision,
                reason_codes=result.reason_codes,
                evidence_refs=result.evidence_refs,
                text=verified_intent.text,
            )
            for index, (result, verified_intent) in enumerate(
                zip(intent_results, verified, strict=True),
                start=1,
            )
        )
        decisions = tuple(part.decision for part in response_parts)
        response = CombinedReadOnlyResponse(
            meta=_meta(
                context,
                "combined-read-response",
                now,
                verification.to_ref().fingerprint,
                understanding.language,
                *(part.canonical_fingerprint() for part in response_parts),
            ),
            verification_ref=verification.to_ref(),
            language=understanding.language,
            intent_parts=response_parts,
            aggregate_decision=aggregate,
            partial=any(
                decision
                in {
                    VerificationDecision.NEEDS_CONTEXT,
                    VerificationDecision.NEEDS_CLARIFICATION,
                    VerificationDecision.REJECTED,
                }
                for decision in decisions
            ),
            clarification_required=(VerificationDecision.NEEDS_CLARIFICATION in decisions),
            handoff_required=(
                VerificationDecision.HANDOFF in decisions
                or any(
                    part.intent_id
                    in {IntentId.TECHNICAL_ISSUE, IntentId.HUMAN_OPERATOR}
                    and part.decision == VerificationDecision.APPROVED
                    for part in response_parts
                )
            ),
            text="\n\n".join(part.text for part in response_parts),
        )
        return ReadOnlyRunOutcome(verification=verification, response=response)

    @staticmethod
    def _validate_current_versions(
        context: RunContext,
        versions: AuthoritativeVersionMap,
    ) -> None:
        subject_revision = versions.revision_for(
            EvidenceRevisionScope.SUBJECT,
            context.subject_id,
        )
        _require(
            subject_revision is None or subject_revision == context.subject_revision,
            "authoritative subject revision contradicts the run context",
        )
        conversation_revision = versions.revision_for(
            EvidenceRevisionScope.CONVERSATION,
            context.conversation_id,
        )
        _require(
            conversation_revision is None or conversation_revision == context.conversation_revision,
            "authoritative conversation revision contradicts the run context",
        )

    @staticmethod
    def _validate_outcome_contract(outcome: EvidenceReadOutcome) -> None:
        if outcome.code is not None:
            expected_intent = _CODE_INTENT.get(outcome.code)
            if outcome.code == EvidenceReadCode.NO_CONVERSATIONS:
                _require(
                    outcome.intent_id != IntentId.UNKNOWN,
                    "unknown intent cannot request recent conversation Evidence",
                )
            else:
                _require(
                    expected_intent == outcome.intent_id,
                    "read outcome code contradicts its intent",
                )

        classifications = frozenset(item.classification for item in outcome.items)
        if classifications:
            is_history = classifications <= {
                "conversation.current_history",
                "conversation.contextual_history",
            }
            _require(
                is_history or len(classifications) == 1,
                "one read outcome cannot mix read contracts",
            )
            classification = "conversation.history" if is_history else next(iter(classifications))
            expected_purpose = (
                f"read bounded recent conversation context for {outcome.intent_id.value}"
                if classification == "conversation.history"
                else (
                    f"read authoritative account profile for {outcome.intent_id.value}"
                    if classification == "account.profile"
                    else _EXPECTED_PURPOSE.get(classification)
                )
            )
            _require(expected_purpose is not None, "read outcome has unknown classification")
            _require(outcome.purpose == expected_purpose, "read outcome purpose is not exact")
        elif outcome.code is not None:
            expected_purpose = {
                EvidenceReadCode.NO_ELIGIBLE_PROMOTIONS: _EXPECTED_PURPOSE["promotions.available"],
                EvidenceReadCode.NO_PAYOUT: _EXPECTED_PURPOSE["payout.status"],
                EvidenceReadCode.NO_DOCUMENTS: _EXPECTED_PURPOSE["document.status"],
                EvidenceReadCode.NO_CONVERSATIONS: (
                    f"read bounded recent conversation context for {outcome.intent_id.value}"
                ),
            }.get(outcome.code)
            _require(
                expected_purpose is not None and outcome.purpose == expected_purpose,
                "no-data read outcome purpose is not exact",
            )

    def _validate_evidence_item(
        self,
        context: RunContext,
        outcome: EvidenceReadOutcome,
        item: EvidenceItem,
        versions: AuthoritativeVersionMap,
        now: datetime,
    ) -> None:
        assert_artifact_scope(context, item, *item.facts)
        _require(item.evidence_id == item.meta.artifact_id, "Evidence identity is inconsistent")
        _require(item.intent_id == outcome.intent_id, "Evidence belongs to another intent")
        _require(item.subject_id == context.subject_id, "Evidence belongs to another subject")
        _require(
            item.source_ref in context.dependency_lock.tools,
            "Evidence comes from an unpinned source",
        )
        _require(
            item.authority == EvidenceAuthority.AUTHORITATIVE,
            "read-only verification requires authoritative Evidence",
        )
        _require(item.observed_at <= now, "Evidence observation is in the future")
        _require(item.fresh_until >= now, "Evidence is expired")
        _require(
            item.fresh_until <= item.observed_at + _MAXIMUM_TTL[item.revision_scope],
            "Evidence freshness exceeds its revision-scope ceiling",
        )
        _require(
            item.meta.created_at == item.observed_at
            and all(fact.meta.created_at == item.observed_at for fact in item.facts),
            "Evidence timestamps do not match its observation",
        )
        expected_scope = _CLASSIFICATION_SCOPE.get(item.classification)
        _require(
            expected_scope == item.revision_scope,
            "Evidence classification contradicts its revision scope",
        )
        expected_fact_names = _CLASSIFICATION_FACTS.get(item.classification)
        if expected_fact_names is None:
            raise InvariantViolation("Evidence classification is not allowlisted")
        _require(
            all(fact.name in expected_fact_names for fact in item.facts),
            "Evidence contains facts from another read contract",
        )
        _require(
            all(fact.raw_value == fact.normalized_value for fact in item.facts),
            "Evidence reader did not preserve its canonical fact contract",
        )

        if item.revision_scope == EvidenceRevisionScope.SUBJECT:
            _require(item.resource_id == context.subject_id, "subject Evidence resource mismatch")
            current_revision = context.subject_revision
        elif (
            item.revision_scope == EvidenceRevisionScope.CONVERSATION
            and item.resource_id == context.conversation_id
        ):
            _require(
                item.classification == "conversation.current_history",
                "current conversation Evidence has contextual classification",
            )
            current_revision = context.conversation_revision
        else:
            if item.revision_scope == EvidenceRevisionScope.CONVERSATION:
                _require(
                    item.classification == "conversation.contextual_history",
                    "old conversation Evidence has current-state classification",
                )
            version_revision = versions.revision_for(
                item.revision_scope,
                item.resource_id,
            )
            if version_revision is None:
                raise InvariantViolation(
                    "Evidence has no authoritative current revision"
                )
            current_revision = version_revision
        _require(
            item.source_revision == current_revision,
            "Evidence source revision is stale",
        )
        self._validate_facts(item, outcome)

    def _validate_facts(
        self,
        item: EvidenceItem,
        outcome: EvidenceReadOutcome,
    ) -> None:
        if item.classification == "account.profile":
            self._validate_account_facts(item)
        elif item.classification == "promotions.available":
            self._validate_promotion_facts(item)
        elif item.classification == "payout.status":
            payout_category = self._validate_payout_facts(item)
            _require(
                (payout_category == PayoutStatusCategory.UNKNOWN)
                == (outcome.status == EvidenceReadStatus.UNKNOWN),
                "payout Evidence category contradicts read status",
            )
        elif item.classification == "document.status":
            document_category = self._validate_document_facts(item)
            if outcome.status == EvidenceReadStatus.COMPLETE:
                _require(
                    document_category != DocumentStatusCategory.UNKNOWN,
                    "complete document read contains an unknown status",
                )
        else:
            self._validate_history_facts(item)

    @staticmethod
    def _validate_account_facts(item: EvidenceItem) -> None:
        country = _one_text(item, EvidenceFactName.ACCOUNT_COUNTRY)
        _require(_COUNTRY.fullmatch(country) is not None, "account country is invalid")
        roles = _text_values(item, EvidenceFactName.ACCOUNT_ROLE)
        _require(
            roles == tuple(sorted(set(roles)))
            and all(_ROLE.fullmatch(role) is not None for role in roles),
            "account roles are not canonical",
        )
        role_count = _one_int(item, EvidenceFactName.ACCOUNT_ROLE_COUNT)
        _require(role_count == len(roles), "account role count is inconsistent")
        revision = _one_int(item, EvidenceFactName.ACCOUNT_REVISION)
        _require(revision == item.source_revision, "account fact revision is inconsistent")
        for name in (
            EvidenceFactName.ACCOUNT_TURNOVER,
            EvidenceFactName.ACCOUNT_TOTAL_DEPOSIT,
        ):
            value = _one_text(item, name)
            try:
                amount = Decimal(value)
            except InvalidOperation as exc:
                raise InvariantViolation("account amount is invalid") from exc
            _require(amount.is_finite() and amount >= 0, "account amount is invalid")
        _one_bool(item, EvidenceFactName.ACCOUNT_ACTIVE)

    @staticmethod
    def _validate_promotion_facts(item: EvidenceItem) -> None:
        promotion_id = _one_text(item, EvidenceFactName.PROMOTION_ID)
        _require(promotion_id == item.resource_id, "promotion fact resource is inconsistent")
        country = _one_text(item, EvidenceFactName.PROMOTION_COUNTRY)
        _require(_COUNTRY.fullmatch(country) is not None, "promotion country is invalid")
        language = _one_text(item, EvidenceFactName.PROMOTION_LANGUAGE)
        _require(
            re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", language) is not None,
            "promotion language is invalid",
        )
        name = _one_text(item, EvidenceFactName.PROMOTION_NAME)
        description = _one_text(item, EvidenceFactName.PROMOTION_DESCRIPTION)
        _require(len(name) <= 160 and len(description) <= 2_000, "promotion text is too long")
        _require(
            not _has_control(name) and not _has_control(description),
            "promotion text contains control characters",
        )

    @staticmethod
    def _validate_payout_facts(item: EvidenceItem) -> PayoutStatusCategory:
        category_text = _one_text(item, EvidenceFactName.PAYOUT_CATEGORY)
        try:
            category = PayoutStatusCategory(category_text)
        except ValueError as exc:
            raise InvariantViolation("payout category is not normalized") from exc
        amount = _one_int(item, EvidenceFactName.PAYOUT_AMOUNT_MINOR)
        _require(amount >= 1, "payout amount is invalid")
        currency = _one_text(item, EvidenceFactName.PAYOUT_CURRENCY)
        _require(_CURRENCY.fullmatch(currency) is not None, "payout currency is invalid")
        requested_at = _one_timestamp(item, EvidenceFactName.PAYOUT_REQUESTED_AT)
        updated_at = _one_timestamp(item, EvidenceFactName.PAYOUT_UPDATED_AT)
        _require(updated_at >= requested_at, "payout timestamps are inconsistent")
        safe_reason = _optional_safe_reason(
            item,
            EvidenceFactName.PAYOUT_SAFE_REASON_CODE,
            EvidenceFactName.PAYOUT_SAFE_REASON_MESSAGE,
        )
        _require(
            is_allowlisted_payout_reason(category, safe_reason),
            "payout reason is not allowlisted",
        )
        return category

    @staticmethod
    def _validate_document_facts(item: EvidenceItem) -> DocumentStatusCategory:
        document_type = _one_text(item, EvidenceFactName.DOCUMENT_TYPE)
        _require(
            _DOCUMENT_TYPE.fullmatch(document_type) is not None,
            "document type is invalid",
        )
        category_text = _one_text(item, EvidenceFactName.DOCUMENT_CATEGORY)
        try:
            category = DocumentStatusCategory(category_text)
        except ValueError as exc:
            raise InvariantViolation("document category is not normalized") from exc
        submitted_at = _one_timestamp(item, EvidenceFactName.DOCUMENT_SUBMITTED_AT)
        updated_at = _one_timestamp(item, EvidenceFactName.DOCUMENT_UPDATED_AT)
        _require(updated_at >= submitted_at, "document timestamps are inconsistent")
        safe_reason = _optional_safe_reason(
            item,
            EvidenceFactName.DOCUMENT_SAFE_REASON_CODE,
            EvidenceFactName.DOCUMENT_SAFE_REASON_MESSAGE,
        )
        _require(
            is_allowlisted_document_reason(category, safe_reason),
            "document reason is not allowlisted",
        )
        return category

    @staticmethod
    def _validate_history_facts(item: EvidenceItem) -> None:
        conversation_id = _one_text(item, EvidenceFactName.CONVERSATION_ID)
        revision = _one_int(item, EvidenceFactName.CONVERSATION_REVISION)
        _require(conversation_id == item.resource_id, "history resource is inconsistent")
        _require(revision == item.source_revision, "history revision is inconsistent")
        _one_text(item, EvidenceFactName.CONVERSATION_PREFERRED_LANGUAGE)
        _one_bool(item, EvidenceFactName.CONVERSATION_REQUIRES_OPERATOR)
        last_sequence = _one_int(item, EvidenceFactName.CONVERSATION_LAST_MESSAGE_SEQUENCE)
        count = _one_int(item, EvidenceFactName.CONVERSATION_MESSAGE_COUNT)
        sequences = _int_values(item, EvidenceFactName.MESSAGE_SEQUENCE)
        _require(count == len(sequences), "history message count is inconsistent")
        _require(
            sequences == tuple(sorted(set(sequences)))
            and all(1 <= sequence <= last_sequence for sequence in sequences),
            "history message sequence is invalid",
        )
        repeated_fields = (
            EvidenceFactName.MESSAGE_DIRECTION,
            EvidenceFactName.MESSAGE_LANGUAGE,
            EvidenceFactName.MESSAGE_TEXT,
            EvidenceFactName.MESSAGE_CREATED_AT,
        )
        _require(
            all(len(evidence_fact_values(item, name)) == count for name in repeated_fields),
            "history message fields are incomplete",
        )

    def _verify_intent(
        self,
        hypothesis: IntentHypothesis,
        understanding: UnderstandingResult,
        outcomes: tuple[EvidenceReadOutcome, ...],
    ) -> _VerifiedIntent:
        language = understanding.language
        if (
            understanding.semantic_status != SemanticStatus.COMPLETE
            or hypothesis.intent_id == IntentId.UNKNOWN
            or hypothesis.missing_fields
        ):
            reason = (
                "intent.unknown"
                if hypothesis.intent_id == IntentId.UNKNOWN
                else f"understanding.{understanding.semantic_status.value}"
            )
            missing = hypothesis.missing_fields or ("user.intent",)
            return _VerifiedIntent(
                decision=VerificationDecision.NEEDS_CLARIFICATION,
                reason_codes=(reason,),
                evidence_items=(),
                text=_message(language, "clarify"),
                missing_facts=missing,
            )
        if hypothesis.intent_id == IntentId.GREETING:
            # A greeting is answered from the turn alone. It is APPROVED rather
            # than NEEDS_CLARIFICATION because the aggregate lattice is
            # conservative: a clarification here would drag a turn like
            # "hello, can I get a bonus?" away from the answer it already earns.
            return _VerifiedIntent(
                VerificationDecision.APPROVED,
                ("greeting.acknowledged",),
                (),
                _message(language, "greeting"),
            )
        if hypothesis.intent_id == IntentId.TECHNICAL_ISSUE:
            return self._verify_operator_handoff(
                hypothesis.intent_id,
                language,
                outcomes,
                reason_code="operator.technical_issue",
                message_key="technical",
            )
        if hypothesis.intent_id == IntentId.HUMAN_OPERATOR:
            return self._verify_operator_handoff(
                hypothesis.intent_id,
                language,
                outcomes,
                reason_code="operator.requested",
                message_key="operator",
            )
        if hypothesis.intent_id in {
            IntentId.BONUS_ELIGIBILITY,
            IntentId.BONUS_REQUEST,
            IntentId.BONUS_REQUEST_STATUS,
        }:
            return self._verify_bonus(hypothesis.intent_id, language, outcomes)
        if hypothesis.intent_id == IntentId.PROMOTIONS:
            return self._verify_promotions(language, outcomes)
        if hypothesis.intent_id == IntentId.PAYOUT_STATUS:
            return self._verify_payout(language, outcomes)
        if hypothesis.intent_id == IntentId.DOCUMENT_STATUS:
            return self._verify_documents(language, outcomes)
        raise InvariantViolation("unsupported intent reached read-only verifier")

    @staticmethod
    def _verify_operator_handoff(
        intent_id: IntentId,
        language: str,
        outcomes: tuple[EvidenceReadOutcome, ...],
        *,
        reason_code: str,
        message_key: str,
    ) -> _VerifiedIntent:
        relevant = _classification_outcomes(
            outcomes,
            intent_id,
            "conversation.current_history",
        )
        if not relevant:
            return _needs_context(
                language,
                "operator.current_conversation_evidence_missing",
                "operator_unavailable",
                "conversation.current_history",
            )
        _require(len(relevant) == 1, "current conversation history read is duplicated")
        outcome = relevant[0]
        _require(
            outcome.status == EvidenceReadStatus.COMPLETE,
            "current conversation history read is not complete",
        )
        current_items = tuple(
            item
            for item in outcome.items
            if item.classification == "conversation.current_history"
        )
        _require(
            len(current_items) == 1,
            "operator handoff requires exactly one current conversation Evidence item",
        )
        return _VerifiedIntent(
            VerificationDecision.APPROVED,
            (reason_code,),
            current_items,
            _message(language, message_key),
        )

    @staticmethod
    def _verify_bonus(
        intent_id: IntentId,
        language: str,
        outcomes: tuple[EvidenceReadOutcome, ...],
    ) -> _VerifiedIntent:
        relevant = _classification_outcomes(outcomes, intent_id, "account.profile")
        if not relevant:
            return _needs_context(
                language,
                "bonus.evidence_missing",
                "bonus_unavailable",
                "account.roles",
            )
        _require(len(relevant) == 1, "bonus profile read is duplicated")
        outcome = relevant[0]
        _require(
            outcome.status == EvidenceReadStatus.COMPLETE and len(outcome.items) == 1,
            "bonus profile read is not complete",
        )
        item = outcome.items[0]
        active = _one_bool(item, EvidenceFactName.ACCOUNT_ACTIVE)
        if not active:
            return _needs_context(
                language,
                "account.inactive",
                "bonus_unavailable",
                "account.active",
            )
        roles = frozenset(_text_values(item, EvidenceFactName.ACCOUNT_ROLE))
        if "bonus_blocked" in roles:
            return _VerifiedIntent(
                VerificationDecision.INELIGIBLE,
                ("bonus.blocked",),
                (item,),
                _message(language, "bonus_blocked"),
            )
        if "bonus_req" in roles:
            return _VerifiedIntent(
                VerificationDecision.APPROVED,
                ("bonus.request_in_review",),
                (item,),
                _message(language, "bonus_pending"),
            )
        if intent_id == IntentId.BONUS_REQUEST_STATUS:
            return _VerifiedIntent(
                VerificationDecision.APPROVED,
                ("bonus.request_not_submitted",),
                (item,),
                _message(language, "bonus_status_not_submitted"),
            )
        return _VerifiedIntent(
            VerificationDecision.APPROVED,
            ("bonus.eligible_request_not_submitted",),
            (item,),
            _message(
                language,
                (
                    "bonus_request_accepted"
                    if intent_id == IntentId.BONUS_REQUEST
                    else "bonus_eligible"
                ),
            ),
        )

    @staticmethod
    def _verify_promotions(
        language: str,
        outcomes: tuple[EvidenceReadOutcome, ...],
    ) -> _VerifiedIntent:
        relevant = _classification_or_code_outcomes(
            outcomes,
            IntentId.PROMOTIONS,
            "promotions.available",
            EvidenceReadCode.NO_ELIGIBLE_PROMOTIONS,
        )
        if not relevant:
            return _needs_context(
                language,
                "promotions.evidence_missing",
                "promotions_none",
                "promotion.catalog",
            )
        _require(len(relevant) == 1, "promotion read is duplicated")
        outcome = relevant[0]
        if outcome.status == EvidenceReadStatus.NO_DATA:
            return _needs_context(
                language,
                "promotions.no_data",
                "promotions_none",
                "promotion.catalog",
            )
        _require(outcome.status == EvidenceReadStatus.COMPLETE, "promotion read is invalid")
        language_values = {
            _one_text(item, EvidenceFactName.PROMOTION_LANGUAGE) for item in outcome.items
        }
        _require(
            {_language_base(value) for value in language_values}
            == {_language_base(language)},
            "promotion Evidence language differs from the source language",
        )
        items = tuple(
            sorted(
                outcome.items,
                key=lambda item: _one_text(item, EvidenceFactName.PROMOTION_ID),
            )
        )
        entries = "; ".join(
            f"{_one_text(item, EvidenceFactName.PROMOTION_NAME)} — "
            f"{_truncate(_one_text(item, EvidenceFactName.PROMOTION_DESCRIPTION), 240)}"
            for item in items[:10]
        )
        return _VerifiedIntent(
            VerificationDecision.APPROVED,
            ("promotions.available",),
            items,
            _message(language, "promotions", entries=entries),
        )

    @staticmethod
    def _verify_payout(
        language: str,
        outcomes: tuple[EvidenceReadOutcome, ...],
    ) -> _VerifiedIntent:
        relevant = _classification_or_code_outcomes(
            outcomes,
            IntentId.PAYOUT_STATUS,
            "payout.status",
            EvidenceReadCode.NO_PAYOUT,
        )
        if not relevant:
            return _needs_context(
                language,
                "payout.evidence_missing",
                "payout_none",
                "payout.status",
            )
        _require(len(relevant) == 1, "payout read is duplicated")
        outcome = relevant[0]
        if outcome.status == EvidenceReadStatus.NO_DATA:
            return _needs_context(
                language,
                "payout.no_data",
                "payout_none",
                "payout.status",
            )
        _require(len(outcome.items) == 1, "latest payout read must return one item")
        item = outcome.items[0]
        category = PayoutStatusCategory(_one_text(item, EvidenceFactName.PAYOUT_CATEGORY))
        if outcome.status == EvidenceReadStatus.UNKNOWN:
            return _VerifiedIntent(
                VerificationDecision.NEEDS_CONTEXT,
                ("payout.status_unknown",),
                (item,),
                _message(language, "payout_unknown"),
                ("payout.status",),
            )
        updated = _one_text(item, EvidenceFactName.PAYOUT_UPDATED_AT)
        reason_code = _optional_text(item, EvidenceFactName.PAYOUT_SAFE_REASON_CODE)
        reason = ""
        if reason_code is not None:
            reason = f" {_safe_reason(language, reason_code)}"
        return _VerifiedIntent(
            VerificationDecision.APPROVED,
            (f"payout.{category.value}",),
            (item,),
            _message(
                language,
                "payout",
                status=_status_label(_PAYOUT_LABELS, language, category.value),
                updated=updated,
                reason=reason,
            ),
        )

    @staticmethod
    def _verify_documents(
        language: str,
        outcomes: tuple[EvidenceReadOutcome, ...],
    ) -> _VerifiedIntent:
        relevant = _classification_or_code_outcomes(
            outcomes,
            IntentId.DOCUMENT_STATUS,
            "document.status",
            EvidenceReadCode.NO_DOCUMENTS,
        )
        if not relevant:
            return _needs_context(
                language,
                "document.evidence_missing",
                "documents_none",
                "document.status",
            )
        _require(len(relevant) == 1, "document read is duplicated")
        outcome = relevant[0]
        if outcome.status == EvidenceReadStatus.NO_DATA:
            return _needs_context(
                language,
                "document.no_data",
                "documents_none",
                "document.status",
            )
        items = tuple(
            sorted(
                outcome.items,
                key=lambda item: (
                    _one_text(item, EvidenceFactName.DOCUMENT_UPDATED_AT),
                    _one_text(item, EvidenceFactName.DOCUMENT_TYPE),
                    item.resource_id,
                ),
                reverse=True,
            )
        )
        entries = "; ".join(_document_entry(language, item) for item in items[:10])
        if outcome.status == EvidenceReadStatus.UNKNOWN:
            return _VerifiedIntent(
                VerificationDecision.NEEDS_CONTEXT,
                ("document.status_unknown",),
                items,
                _message(language, "documents_unknown", entries=entries),
                ("document.status",),
            )
        return _VerifiedIntent(
            VerificationDecision.APPROVED,
            ("document.statuses_verified",),
            items,
            _message(language, "documents", entries=entries),
        )

    @staticmethod
    def _synthetic_unknown(
        context: RunContext,
        now: datetime,
    ) -> IntentHypothesis:
        return IntentHypothesis(
            meta=_meta(context, "synthetic-unknown-intent", now, context.turn_fingerprint),
            intent_id=IntentId.UNKNOWN,
            confidence=0.0,
            missing_fields=("user.intent",),
        )


def _classification_outcomes(
    outcomes: tuple[EvidenceReadOutcome, ...],
    intent_id: IntentId,
    classification: str,
) -> tuple[EvidenceReadOutcome, ...]:
    return tuple(
        outcome
        for outcome in outcomes
        if outcome.intent_id == intent_id
        and any(item.classification == classification for item in outcome.items)
    )


def _classification_or_code_outcomes(
    outcomes: tuple[EvidenceReadOutcome, ...],
    intent_id: IntentId,
    classification: str,
    no_data_code: EvidenceReadCode,
) -> tuple[EvidenceReadOutcome, ...]:
    return tuple(
        outcome
        for outcome in outcomes
        if outcome.intent_id == intent_id
        and (
            outcome.code == no_data_code
            or any(item.classification == classification for item in outcome.items)
        )
    )


def _needs_context(
    language: str,
    reason_code: str,
    message_key: str,
    missing_fact: str,
) -> _VerifiedIntent:
    return _VerifiedIntent(
        VerificationDecision.NEEDS_CONTEXT,
        (reason_code,),
        (),
        _message(language, message_key),
        (missing_fact,),
    )


def _document_entry(language: str, item: EvidenceItem) -> str:
    category = DocumentStatusCategory(_one_text(item, EvidenceFactName.DOCUMENT_CATEGORY))
    document_type = _one_text(item, EvidenceFactName.DOCUMENT_TYPE)
    reason_code = _optional_text(item, EvidenceFactName.DOCUMENT_SAFE_REASON_CODE)
    reason = f" — {_safe_reason(language, reason_code)}" if reason_code else ""
    return f"{document_type}: {_status_label(_DOCUMENT_LABELS, language, category.value)}{reason}"


def _message(language: str, key: str, **values: str) -> str:
    language_key = _language_key(language)
    return _TEXT[language_key][key].format(**values)


def _status_label(
    labels: dict[str, dict[str, str]],
    language: str,
    category: str,
) -> str:
    return labels[_language_key(language)][category]


def _safe_reason(language: str, code: str) -> str:
    language_key = _language_key(language)
    reason = _SAFE_REASON_TEXT[language_key].get(code)
    if reason is None:
        raise InvariantViolation("safe reason has no deterministic translation")
    return reason


def _language_key(language: str) -> str:
    base = _language_base(language)
    return base if base in _TEXT else "en"


def _language_base(language: str) -> str:
    return language.split("-", 1)[0]


def _one_text(item: EvidenceItem, name: EvidenceFactName) -> str:
    values = evidence_fact_values(item, name)
    _require(len(values) == 1 and type(values[0]) is str, f"{name.value} must be one string")
    return str(values[0])


def _optional_text(item: EvidenceItem, name: EvidenceFactName) -> str | None:
    values = evidence_fact_values(item, name)
    _require(len(values) <= 1, f"{name.value} cannot be repeated")
    if not values:
        return None
    _require(type(values[0]) is str, f"{name.value} must be a string")
    return str(values[0])


def _text_values(item: EvidenceItem, name: EvidenceFactName) -> tuple[str, ...]:
    values = evidence_fact_values(item, name)
    _require(all(type(value) is str for value in values), f"{name.value} must be strings")
    return tuple(str(value) for value in values)


def _one_int(item: EvidenceItem, name: EvidenceFactName) -> int:
    values = evidence_fact_values(item, name)
    if len(values) != 1 or type(values[0]) is not int:
        raise InvariantViolation(f"{name.value} must be one integer")
    return values[0]


def _int_values(item: EvidenceItem, name: EvidenceFactName) -> tuple[int, ...]:
    values = evidence_fact_values(item, name)
    if not all(type(value) is int for value in values):
        raise InvariantViolation(f"{name.value} must be integers")
    return tuple(value for value in values if type(value) is int)


def _one_bool(item: EvidenceItem, name: EvidenceFactName) -> bool:
    values = evidence_fact_values(item, name)
    _require(len(values) == 1 and type(values[0]) is bool, f"{name.value} must be one boolean")
    return bool(values[0])


def _one_timestamp(item: EvidenceItem, name: EvidenceFactName) -> datetime:
    value = _one_text(item, name)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvariantViolation(f"{name.value} is not an ISO timestamp") from exc
    _require_aware(parsed)
    return parsed.astimezone(UTC)


def _optional_safe_reason(
    item: EvidenceItem,
    code_name: EvidenceFactName,
    message_name: EvidenceFactName,
) -> SafeStatusReason | None:
    code = _optional_text(item, code_name)
    message = _optional_text(item, message_name)
    _require((code is None) == (message is None), "safe reason code/message pair is incomplete")
    if code is None or message is None:
        return None
    return SafeStatusReason(code=code, message=message)


def _meta(
    context: RunContext,
    prefix: str,
    now: datetime,
    *values: str,
) -> ArtifactMeta:
    fingerprint = fingerprint_text(
        chr(31).join((context.tenant_id, context.run_id, *values))
    )
    artifact_id = f"{prefix}-{fingerprint[:32]}"
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        created_at=now,
    )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise InvariantViolation(message)


def _require_aware(value: datetime) -> None:
    _require(
        value.tzinfo is not None and value.utcoffset() is not None,
        "verification time must be timezone-aware",
    )


def _has_control(value: str) -> bool:
    return any(ord(character) < 32 for character in value)


def _truncate(value: str, maximum: int) -> str:
    return value if len(value) <= maximum else f"{value[: maximum - 1]}…"
