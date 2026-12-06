"""Evidence for the current subscriber from one already read stand profile."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
import re
from typing import Any

if __package__:
    from .chat_scenarios import WHITELIST_URL, card, message, operator_button, reply, service_button
    from .dialog_contracts import SIM_SMS_CHECK_LABEL, SIM_SMS_REPORTED, Check, EvidenceBundle, Fact, NextStep, TopicRequest, TurnContext
    from .domain.billing import (
        BILLING_MONTHS, BILLING_TZ, BillingFacts, ServiceOffer, billing_month, extract_billing,
        format_money, kopecks, remaining_volume,
    )
    from .domain.internet import Diagnosis, InternetCause, ServiceProposal, calculate_topup, diagnose_internet
    from .intent_classifier import SECRETS, Intent
    from .redaction import sanitize_replika
else:
    from chat_scenarios import WHITELIST_URL, card, message, operator_button, reply, service_button
    from dialog_contracts import SIM_SMS_CHECK_LABEL, SIM_SMS_REPORTED, Check, EvidenceBundle, Fact, NextStep, TopicRequest, TurnContext
    from domain.billing import (
        BILLING_MONTHS, BILLING_TZ, BillingFacts, ServiceOffer, billing_month, extract_billing,
        format_money, kopecks, remaining_volume,
    )
    from domain.internet import Diagnosis, InternetCause, ServiceProposal, calculate_topup, diagnose_internet
    from intent_classifier import SECRETS, Intent
    from redaction import sanitize_replika


_ACTIONS = {Intent.ACTIVATE_SERVICE: "activate", Intent.DEACTIVATE_SERVICE: "deactivate"}
_CONNECTION_SYMPTOMS = {"no_network", "outgoing", "incoming"}
_INTERNET_SYMPTOMS = {"internet_down", "slow"}
_APN_GUIDANCE = "Проверьте настройки точки доступа APN. Сообщите, восстановился ли интернет."
_SIGNAL_NOTE = "По профилю нельзя проверить сигнал телефона, скорость соединения или покрытие."
_OPERATOR = "Передать результаты проверки оператору?"
_SIM_SMS = "Откройте ссылку для проверки SIM из SMS от МОТИВ."
_UNSAFE_DISPLAY = re.compile(r"[<>`{}]|(?:\bwww\.|\bhttps?\s*:|\b[\w-]+\.(?:ru|рф|com|net|org)\b)", re.I)

_DIAGNOSES = {
    InternetCause.REGIONAL_RESTRICTION: (
        "В регионе действует ограничение мобильного интернета. Доступны ресурсы из белого списка МОТИВ. "
        "Срок снятия ограничения неизвестен."
    ),
    InternetCause.SIM_COOLDOWN: "На SIM действует период охлаждения.",
    InternetCause.SUBSCRIPTION_UNPAID: "Абонплата ещё не списана, пакет интернета не обновился.",
    InternetCause.PACK_EXHAUSTED: "Пакет интернета исчерпан.",
    InternetCause.NEGATIVE_BALANCE: "Баланс отрицательный.",
    InternetCause.MOBILE_INTERNET_MISSING: "Услуга «Мобильный интернет» не активна.",
    InternetCause.ACCESSIBLE_INTERNET: "Активен «Доступный интернет». В этом режиме доступны только Госуслуги и ВКонтакте.",
    InternetCause.CHECK_APN: "Профиль не показал причину проблемы с мобильным интернетом.",
}


def _object(value: Any) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _display(value: Any, limit: int) -> str:
    if not isinstance(value, str) or len(value) > 4 * limit:
        return ""
    if sanitize_replika(value) != value.strip() or SECRETS.search(value) or _UNSAFE_DISPLAY.search(value):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else ""


def _plan(profile: Mapping) -> Mapping:
    return _object(_object(_object(profile.get("billing")).get("tariff")).get("tariffPlan"))


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value):
            return datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError:
        pass
    return None


def _next_charge_date(profile: Mapping) -> date | None:
    roaming_date = _parse_date(_object(profile.get("roaming")).get("charge_date"))
    plan_date = _parse_date(_plan(profile).get("nextChargeDate"))
    if roaming_date and plan_date and roaming_date != plan_date:
        return None
    return roaming_date or plan_date


def _record(result: EvidenceBundle, now: datetime, fact_id: str, kind: str, label: str,
            value: str, subject: str, *, source: str = "profile") -> None:
    result.facts.append(Fact(id=fact_id, kind=kind, label=label, display_value=value,
                             as_of=now, subject_ref=subject, source=source))


def _check(result: EvidenceBundle, label: str, value: str, *, source: str = "profile") -> None:
    result.checks.append(Check(label=label, result=value, source=source))


def _balance(result: EvidenceBundle, now: datetime, facts: BillingFacts) -> None:
    if facts.balance_kopecks is None:
        result.missing.append("balance_kopecks")
        return
    value = format_money(facts.balance_kopecks)
    _record(result, now, "balance", "balance", "Баланс", value, "account")
    _check(result, "Баланс", value)


def _fee(result: EvidenceBundle, now: datetime, facts: BillingFacts) -> None:
    if facts.subscription_kopecks is None:
        result.missing.append("subscription_kopecks")
        return
    value = format_money(facts.subscription_kopecks)
    _record(result, now, "subscription_fee", "subscription_fee", "Абонплата", value, "tariff")
    _check(result, "Абонплата", value)


def _subscription_status(result: EvidenceBundle, now: datetime, facts: BillingFacts) -> None:
    if facts.subscription_unpaid is None:
        result.missing.append("subscription_unpaid")
        return
    value = "Абонплата не списана" if facts.subscription_unpaid else "Нет статуса неснятой абонплаты"
    _record(result, now, "subscription_status", "status", "Статус списания абонплаты", value, "tariff")
    _check(result, "Статус списания абонплаты", value)


def _charge_date(result: EvidenceBundle, now: datetime, profile: Mapping, request: TopicRequest | None = None) -> None:
    scheduled = _next_charge_date(profile)
    if scheduled is None or scheduled < now.astimezone(BILLING_TZ).date():
        result.missing.append("next_charge_date")
        result.events.append(message("Актуальную дату следующего списания по профилю подтвердить не удалось."))
        return
    value = scheduled.strftime("%d.%m.%Y")
    _record(result, now, "next_charge_date", "date", "Следующее списание абонплаты", value, "tariff")
    _check(result, "Дата следующего списания абонплаты", value)
    if request and request.slots.charge_month:
        year, month = billing_month(request.slots.charge_month, request.slots.charge_year, now, upcoming=True)
        if (scheduled.year, scheduled.month) != (year, month):
            _record(result, now, "next_charge_month_status", "status", "Период запроса",
                    f"Следующее списание по профилю за пределами запрошенного периода ({BILLING_MONTHS[month - 1]} {year} года).",
                    "tariff")


def _allowance(result: EvidenceBundle, now: datetime, fact_id: str, label: str,
               amount: Decimal | None, unit: str) -> None:
    if amount is None:
        result.missing.append(fact_id)
        return
    formatted = format(amount, "f")
    if len(formatted) > 280:
        result.missing.append(fact_id)
        return
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    value = f"{formatted.replace('.', ',')} {unit}"
    _record(result, now, fact_id, "allowance", label, value, "tariff")
    _check(result, label, value)


def _rows(facts: list[Fact]) -> list[dict[str, str]]:
    return [{"label": fact.label, "value": fact.display_value} for fact in facts]


def _route(request: TopicRequest) -> str | None:
    topic, intent, slots = request.topic, request.intent, request.slots
    if slots.device_topic in {"apn", "tethering", "white_list"} and not slots.cooldown_check:
        return None
    if topic == "internet" and (slots.cooldown_check or slots.package_exhausted is True):
        return "internet"
    if topic in {"services", "roaming", "internet"} and intent in _ACTIONS:
        return "service"
    if topic == "roaming" or topic == "calls" and slots.destination:
        return None
    if topic in {"other_motiv", "connection"} and intent == Intent.NUMBER_BLOCK:
        return "number_block"
    if topic == "tariff" and intent == Intent.CHANGE_TARIFF:
        return "change_tariff"
    if topic in {"charges", "tariff"} and intent == Intent.CHARGE_DATE and not (slots.day or slots.charge_ordinal):
        return "charge_date"
    if topic in {"internet", "tariff"} and intent == Intent.PACKAGE_LIMIT:
        return "packages"
    if topic in {"calls", "connection", "internet"} and slots.symptom in _CONNECTION_SYMPTOMS:
        return "connection"
    if topic in {"connection", "internet"} and (
            slots.symptom in _INTERNET_SYMPTOMS or intent in {Intent.INTERNET_DOWN, Intent.SLOW_INTERNET}):
        return "internet"
    if topic in {"calls", "connection"} and (intent == Intent.NO_CONNECTION or not request.needs_articles):
        return "connection"
    if topic == "balance" or topic == "tariff" and (intent == Intent.BALANCE or slots.aspect == "balance"):
        return "balance"
    if topic == "tariff" and (intent == Intent.TARIFF_INFO or not request.needs_articles):
        return "tariff"
    if topic == "services" and (slots.service_name or not request.needs_articles):
        return "service"
    if topic == "payment":
        return "payment"
    if topic == "internet" and not request.needs_articles and intent is None:
        return "internet_question"
    return None


def _pending_report(request: TopicRequest, context: TurnContext) -> str | None:
    compatible_topics = {"airplane_mode_result": {"connection", "calls"}, "apn_result": {"internet"}}
    if (context.pending and request.topic in compatible_topics.get(context.pending.kind, ())
            and request.refers_to in {None, context.pending.id, context.focus.id if context.focus else None}
            and request.slots.step_result in {"helped", "not_helped"}):
        return request.slots.step_result
    return None


def request_needs_profile(request: TopicRequest, context: TurnContext) -> bool:
    """Whether the request needs personal evidence, independent of KB reads."""
    route = _route(request)
    return route not in {None, "number_block", "change_tariff", "internet_question"} and not _pending_report(request, context)


def needs_apn_article(request: TopicRequest, result: EvidenceBundle) -> bool:
    return _route(request) == "internet" and result.next_step == NextStep(kind="advise", guidance=_APN_GUIDANCE)


def _operator(result: EvidenceBundle, text: str) -> None:
    result.next_step = NextStep(kind="offer_operator", guidance=text if text.endswith("?") else _OPERATOR)
    result.events.append(message(text, [operator_button()], outcome="needs_input"))


def _connection(result: EvidenceBundle, request: TopicRequest, profile: Mapping,
                facts: BillingFacts, now: datetime) -> None:
    _balance(result, now, facts)
    service_groups = _object(_object(profile.get("billing")).get("services"))
    service_rows = [_object(row) for key in ("service", "ownTariffService")
                    for row in (service_groups[key] if isinstance(service_groups.get(key), list) else [])]
    for service_id, fact_id, label in ((1, "outgoing_calls", "Исходящие звонки"),
                                       (1256, "incoming_calls", "Входящие звонки")):
        matches = [row.get("is_blocked") for row in service_rows
                   if type(row.get("id")) is int and row["id"] == service_id]
        if not matches or any(type(status) is not bool for status in matches) or len(set(matches)) != 1:
            result.missing.append(fact_id)
            continue
        value = "Ограничены по профилю" if matches[0] else "Подключены по профилю"
        _record(result, now, fact_id, "status", label, value, "phone_service")
        _check(result, label, value)
    if result.facts:
        result.events.append(card("Проверка услуг связи", _rows(result.facts)))
    _record(result, now, "network_measurement_scope", "status", "Проверки сети",
            _SIGNAL_NOTE, "connection", source="regulation")
    result.missing.append("network_measurement_unavailable")
    if facts.balance_kopecks is not None and facts.balance_kopecks < 0:
        _calculated_payment(result, facts, now)
        return
    if request.slots.symptom == "no_network":
        advice = "Включите авиарежим на несколько секунд, затем выключите и проверьте, появилась ли сеть."
        result.next_step = NextStep(kind="advise", guidance=advice)
        result.events.append(message(advice, [reply("Сеть не появилась", "После авиарежима сеть не появилась"),
                                               operator_button()], outcome="needs_input"))
    elif request.slots.day and request.slots.call_location:
        return
    elif request.slots.day or request.slots.call_location or request.slots.symptom in {"outgoing", "incoming"}:
        guidance = "Когда началась проблема со звонками и где она возникает?"
        if request.slots.day:
            guidance = "Где возникает проблема со звонками?"
        elif request.slots.call_location:
            guidance = "Когда началась проблема со звонками?"
        result.next_step = NextStep(kind="ask", guidance=guidance, pending_kind="call_details")
    else:
        result.next_step = NextStep(kind="ask", guidance="Не проходят входящие, исходящие или телефон не видит сеть?")


def _internet_checks(result: EvidenceBundle, now: datetime, facts: BillingFacts, diagnosis: Diagnosis) -> None:
    if facts.regional_restriction is not None:
        _check(result, "Региональное ограничение", "Действует" if facts.regional_restriction else "Нет")
    if facts.regional_restriction is not False:
        return
    active = facts.active_service_ids
    if diagnosis.cause == InternetCause.SIM_COOLDOWN:
        _check(result, "Период охлаждения SIM", "Действует")
        return
    if active is None:
        return
    _check(result, "Период охлаждения SIM", "Нет")
    _allowance(result, now, "internet_gb", "Остаток интернета", facts.internet_gb, "ГБ")
    if facts.internet_gb is None:
        return
    if facts.internet_gb == 0:
        _subscription_status(result, now, facts)
        if facts.subscription_unpaid:
            _fee(result, now, facts)
        _balance(result, now, facts)
        return
    _balance(result, now, facts)
    if facts.balance_kopecks is None or facts.balance_kopecks < 0:
        return
    _check(result, "Услуга «Мобильный интернет»", "Активна" if 1244 in active else "Не активна")
    if 1244 in active:
        _check(result, "Услуга «Доступный интернет»", "Активна" if 2027 in active else "Не активна")


def _internet_output(result: EvidenceBundle, now: datetime, diagnosis: Diagnosis, *, slow: bool) -> None:
    cause = diagnosis.cause
    if cause is not None:
        _record(result, now, "internet_diagnosis", "diagnosis", "Результат диагностики мобильного интернета",
                _DIAGNOSES[cause], "internet")
    if slow:
        _record(result, now, "internet_measurement_scope", "status", "Проверка скорости",
                _SIGNAL_NOTE, "internet", source="regulation")
        result.missing.append("internet_speed_unmeasured")
    if diagnosis.missing:
        result.missing.extend(code for code in diagnosis.missing if code not in result.missing)
        _operator(result, "Данных профиля для завершения диагностики не хватает.")
    elif cause == InternetCause.REGIONAL_RESTRICTION:
        result.missing.append("regional_restriction_end")
        result.events.append(card("Доступные ресурсы МОТИВ", [], [
            {"kind": "link", "label": "Список доступных ресурсов", "url": WHITELIST_URL},
        ]))
        if slow:
            result.next_step = NextStep(kind="ask", guidance="Какие сайты открываются медленно?")
        else:
            result.next_step = NextStep(kind="advise", guidance="Проверьте нужный сайт в списке доступных ресурсов МОТИВ.")
    elif cause == InternetCause.SIM_COOLDOWN:
        result.missing.append("sim_verification_url_unavailable")
        result.next_step = NextStep(kind="advise", guidance=_SIM_SMS, pending_kind="sim_cooldown")
    elif cause == InternetCause.CHECK_APN:
        if slow:
            result.next_step = NextStep(kind="ask", guidance="Где и когда замедляется интернет? Это происходит на всех сайтах?")
        else:
            result.next_step = NextStep(kind="advise", guidance=_APN_GUIDANCE)
            result.events.append(message("Сообщите результат настройки APN.", [
                reply("Помогло", "Спасибо, интернет заработал"),
                reply("Не помогло", "После проверки APN интернет не работает"),
            ], outcome="needs_input"))


def _internet_payment(result: EvidenceBundle, now: datetime, facts: BillingFacts, diagnosis: Diagnosis,
                      rows: list[dict[str, str]], buttons: list[dict]) -> None:
    calculated = diagnosis.calculated_topup_kopecks
    if calculated is not None and calculated > 0:
        amount = format_money(calculated)
        _record(result, now, "minimum_topup", "minimum_topup", "Необходимо по расчёту", amount,
                "payment", source="regulation")
        rows.append({"label": "Необходимо по расчёту", "value": amount})
        balance = facts.balance_kopecks
        if diagnosis.cause == InternetCause.SUBSCRIPTION_UNPAID:
            expression = f"{format_money(facts.subscription_kopecks)} − ({format_money(balance)}) + 0,01 ₽"
        else:
            expression = f"{format_money(-balance)} + 10,00 ₽"
        rows.append({"label": "Расчёт", "value": f"{expression} = {amount}"})
        if facts.payment_left_kopecks is not None:
            _check(result, "Доступный лимит пополнения", format_money(facts.payment_left_kopecks))
    payable = diagnosis.payable_topup_kopecks
    if payable is not None:
        if payable != calculated:
            payment_text = format_money(payable)
            _record(result, now, "minimum_payment", "minimum_topup", "Минимальный платёж", payment_text,
                    "payment", source="regulation")
            rows.append({"label": "Минимальный платёж", "value": payment_text})
        buttons.append({"kind": "topup", "label": "Пополнить на " + format_money(payable), "amount": payable / 100})
        guidance = "Пополнение нужно подтвердить вручную."
        if diagnosis.cause == InternetCause.SUBSCRIPTION_UNPAID:
            guidance += " После оплаты проверьте, списалась ли абонплата и обновился ли пакет."
            buttons.append(reply("Проверить снова", "Не работает интернет"))
        result.next_step = NextStep(kind="offer_topup", guidance=guidance)
    if diagnosis.payment_blocker:
        result.missing.append(diagnosis.payment_blocker)
        explanation = {
            "payment_limit_exceeded": "Необходимая сумма превышает оставшийся лимит пополнения.",
            "payment_limit_unknown": "Не удалось подтвердить оставшийся лимит пополнения.",
            "inconsistent_billing": "Статус списания и баланс противоречат друг другу.",
        }[diagnosis.payment_blocker]
        _operator(result, explanation)


def _calculated_payment(result: EvidenceBundle, facts: BillingFacts, now: datetime) -> None:
    diagnosis = calculate_topup(facts)
    if diagnosis.missing:
        result.missing.extend(diagnosis.missing)
        _operator(result, "Данных о балансе или статусе и размере абонплаты не хватило для расчёта.")
        return
    if diagnosis.cause is None:
        _record(result, now, "payment_not_required", "status", "Расчёт пополнения",
                "По данным профиля нет отрицательного баланса или статуса неснятой абонплаты.", "payment")
        return
    rows = []
    buttons = []
    _internet_payment(result, now, facts, diagnosis, rows, buttons)
    if rows:
        result.events.append(card("Расчёт пополнения", rows, buttons))


def _safe_offer(offer: ServiceOffer) -> bool:
    return (offer.service_id <= 2**53 - 1 and bool(_display(offer.name, 100))
            and bool(_display(offer.period, 80)) and bool(_display(offer.conditions, 300)))


def _service_facts(result: EvidenceBundle, now: datetime, offer: ServiceOffer) -> None:
    subject = f"service_{offer.service_id}"
    name = _display(offer.name, 100)
    _record(result, now, f"{subject}_name", "status", "Услуга", name, subject)
    _record(result, now, f"{subject}_price", "service_price", "Стоимость услуги", format_money(offer.price_kopecks), subject)
    _record(result, now, f"{subject}_terms", "service_terms", "Условия услуги", _display(offer.conditions, 300), subject)
    _record(result, now, f"{subject}_period", "service_terms", "Период оплаты", _display(offer.period, 80), subject)
    status = "Подключена" if offer.is_active else "Не подключена"
    if offer.is_active and offer.can_deactivate:
        status += ". Доступно отключение с подтверждением."
    if not offer.is_active and offer.can_activate:
        status += ". Доступно подключение с подтверждением."
    _record(result, now, f"{subject}_status", "status", "Статус услуги", status, subject)
    _check(result, name, status)


def _compact_money(amount: int) -> str:
    """Render whole rubles without kopecks so card rows stay distinct from prose facts."""
    return f"{amount // 100} ₽" if amount % 100 == 0 else format_money(amount)


def _service_action_rows(offer: ServiceOffer, action: str) -> list[dict[str, str]]:
    verb = "Подключение" if action == "activate" else "Отключение"
    return [
        {"label": "Стоимость", "value": f"{_compact_money(offer.price_kopecks)}, {_display(offer.period, 80)}"},
        {"label": "Условия", "value": f"{_display(offer.conditions, 300)} Подтверждение вручную."},
        {"label": "Действие", "value": f"{verb} с подтверждением"},
    ]


def _package_proposals(facts: BillingFacts) -> tuple[ServiceProposal, ...]:
    """Catalog-backed traffic offers; payment and activation stay manual."""
    if facts.active_service_ids is None:
        return ()
    proposals = []
    for service_id in (1740, 1249):
        for offer in facts.offers:
            if offer.service_id != service_id or offer.is_active or not offer.can_activate:
                continue
            if service_id in facts.active_service_ids:
                continue
            proposals.append(ServiceProposal(offer, "activate"))
            break
    return tuple(proposals)


def _append_service_offers(result: EvidenceBundle, now: datetime, proposals: tuple[ServiceProposal, ...],
                           buttons: list[dict], rows: list[dict[str, str]]) -> bool:
    added = False
    for proposal in proposals:
        offer = proposal.offer
        if not _safe_offer(offer):
            continue
        _service_facts(result, now, offer)
        button = service_button(proposal)
        verb = "Отключить" if proposal.action == "deactivate" else "Подключить"
        button["label"] = f"{verb} «{_display(offer.name, 100)}»"
        buttons.append(button)
        rows.append({"label": _display(offer.name, 100), "value": format_money(offer.price_kopecks)})
        rows.append({"label": "Условия", "value": _display(offer.conditions, 300)})
        added = True
    return added


def _internet(result: EvidenceBundle, request: TopicRequest, profile: Mapping, facts: BillingFacts,
              context: TurnContext, now: datetime) -> None:
    slow = request.slots.symptom == "slow" or request.intent == Intent.SLOW_INTERNET
    diagnosis = diagnose_internet(facts)
    _internet_checks(result, now, facts, diagnosis)
    rows = _rows(result.facts)
    _internet_output(result, now, diagnosis, slow=slow)
    exhaustion = request.slots.package_exhausted is True
    purchase_question = request.slots.cooldown_check == "package_purchase"
    if diagnosis.cause == InternetCause.SIM_COOLDOWN and (exhaustion or purchase_question):
        proposals = _package_proposals(facts)
        if exhaustion or proposals:
            # The regulation reports cooling first, but an exhausted package or an
            # explicit purchase question still needs the confirmed catalog offer.
            if facts.internet_gb is not None:
                _allowance(result, now, "internet_gb", "Остаток интернета", facts.internet_gb, "ГБ")
            _balance(result, now, facts)
            rows = _rows(result.facts)
            buttons: list[dict] = []
            offered = _append_service_offers(result, now, proposals, buttons, rows)
            if purchase_question and offered:
                offers_text = ", ".join(
                    f"«{_display(proposal.offer.name, 100)}» — {_compact_money(proposal.offer.price_kopecks)}"
                    for proposal in proposals if _safe_offer(proposal.offer)
                )
                result.events.append(message(
                    f"Можно подключить {offers_text}. Подключение подтвердите вручную.",
                ))
            if purchase_question and not exhaustion:
                guidance = "Покупка пакета не снимает охлаждение SIM."
                if offered:
                    guidance += " Пакет добавит трафик; подключение подтвердите вручную."
                guidance += f" {_SIM_SMS}"
            elif offered:
                guidance = ("Покупка пакета или досрочная перезагрузка тарифа добавят трафик, но не снимут охлаждение. "
                            "Подключение подтвердите вручную. Для снятия охлаждения пройдите проверку по ссылке из SMS от МОТИВ.")
            else:
                guidance = ("Доступные пакеты для добавления трафика по профилю не подтверждены. "
                            "Для снятия охлаждения пройдите проверку по ссылке из SMS от МОТИВ.")
            result.next_step = NextStep(kind="advise", pending_kind="sim_cooldown", guidance=guidance)
            if rows or buttons:
                result.events.append(card("Проверка интернета", rows, buttons))
            return
    if request.slots.cooldown_check == "sms_completed":
        _check(result, SIM_SMS_CHECK_LABEL, SIM_SMS_REPORTED, source="user_report")
    if diagnosis.cause == InternetCause.SIM_COOLDOWN:
        if request.slots.cooldown_check == "sms_link_unavailable":
            _operator(result, "Если ссылка из SMS МОТИВ не открывается, передать результаты проверки оператору?")
        elif request.slots.cooldown_check == "package_purchase":
            result.next_step = NextStep(kind="advise", guidance=f"Покупка пакета не снимает охлаждение SIM. {_SIM_SMS}",
                                        pending_kind="sim_cooldown")
        elif request.slots.cooldown_check == "sms_completed":
            _operator(result, "По свежему профилю охлаждение всё ещё действует. Передать результаты оператору?")
    if diagnosis.cause == InternetCause.CHECK_APN and facts.subscription_unpaid is False and any(
        fact.id == "internet_diagnosis" and fact.display_value == _DIAGNOSES[InternetCause.SUBSCRIPTION_UNPAID]
        for fact in context.fact_refs
    ):
        result.events.clear()  # Replace the APN retry buttons with the verified post-payment step.
        _subscription_status(result, now, facts)
        result.next_step = NextStep(kind="advise", pending_kind="airplane_mode_result", guidance=(
            "По свежим данным статус неснятой абонплаты исчез и пакет интернета обновился. "
            "Включите и выключите авиарежим, затем проверьте интернет."
        ))
    if diagnosis.missing or diagnosis.cause in {InternetCause.REGIONAL_RESTRICTION, InternetCause.SIM_COOLDOWN}:
        return
    buttons: list[dict] = []
    _internet_payment(result, now, facts, diagnosis, rows, buttons)
    if diagnosis.cause == InternetCause.PACK_EXHAUSTED:
        _record(result, now, "internet_pack_speed_rule", "status", "Условие исчерпания пакета",
                "При исчерпанном пакете скорость ограничена до его обновления.", "internet", source="regulation")
        previous_count = len(result.facts)
        _charge_date(result, now, profile)
        rows.extend(_rows(result.facts[previous_count:]))
        result.next_step = NextStep(kind="advise", guidance="Дождитесь следующего списания абонплаты для обновления пакета.")
    _append_service_offers(result, now, diagnosis.services, buttons, rows)
    if any(button["kind"] == "service" for button in buttons):
        result.next_step = NextStep(kind="offer_service", guidance="Выберите услугу, если готовы подтвердить изменение вручную.")
    elif diagnosis.cause in {InternetCause.MOBILE_INTERNET_MISSING, InternetCause.ACCESSIBLE_INTERNET}:
        _operator(result, "Если нужен другой режим работы интернета, можно обратиться к оператору.")
    if rows or buttons:
        result.events.append(card("Проверка интернета", rows, buttons))


def _tariff_included(result: EvidenceBundle, profile: Mapping, now: datetime) -> None:
    entries = _object(_object(profile.get("billing")).get("services")).get("ownTariffService")
    rows = {}
    incomplete = not isinstance(entries, list)
    conflicts = set()
    for entry in entries if isinstance(entries, list) else ():
        row = _object(entry)
        sid, blocked = row.get("id"), row.get("is_blocked")
        name = _display(row.get("fullName") or row.get("name"), 100)
        if type(sid) is not int or sid <= 0 or sid > 2**53 - 1 or not name or type(blocked) is not bool:
            incomplete = True
            continue
        data = (name, "Заблокирована" if blocked else "Подключена по профилю")
        if sid in rows and rows[sid] != data:
            incomplete = True
            conflicts.add(sid)
        rows[sid] = data
    rows = {sid: value for sid, value in rows.items() if sid not in conflicts}
    for sid, (name, status) in rows.items():
        _record(result, now, f"tariff_included_{sid}", "status", name, status, "tariff")
    if incomplete:
        result.missing.append("tariff_included_incomplete")
        result.events.append(message("Полный состав тарифа по данным профиля не подтверждён."))
    elif not rows:
        result.events.append(message("В профиле нет отдельных услуг, входящих в тариф."))
    if rows:
        result.events.append(card("Услуги, входящие в тариф", _rows(result.facts)))


def _service(result: EvidenceBundle, request: TopicRequest, profile: Mapping, facts: BillingFacts, now: datetime) -> None:
    view = request.slots.service_view
    if view == "tariff_included":
        _tariff_included(result, profile, now)
        return
    offers = [offer for offer in facts.offers if _safe_offer(offer)]
    raw_offers = profile.get("available_services")
    incomplete = not isinstance(raw_offers, list) or len(offers) != len(raw_offers)
    if incomplete:
        result.missing.append("service_catalog_incomplete")
    if view in {"paid_subscriptions", "available_subscriptions"}:
        offers = [offer for offer in offers if offer.is_paid_subscription]
    action = _ACTIONS.get(request.intent)
    name = _display(request.slots.service_name, 80).strip("\"«»“”").casefold()
    if name == "пакет интернета" or re.fullmatch(r"(?:пакет(?: интернета)?\s+)?3\s*(?:гб|гигабайта?)", name):
        matches = [offer for offer in offers if offer.service_id == 1740]
    else:
        matches = [offer for offer in offers if _display(offer.name, 100).casefold() == name]

    def eligible(offer: ServiceOffer) -> bool:
        if action == "activate":
            return not offer.is_active and offer.can_activate
        if action == "deactivate":
            return offer.is_active and offer.can_deactivate
        return False

    if len(matches) == 1:
        offer = matches[0]
        _service_facts(result, now, offer)
        buttons = []
        actionable = eligible(offer)
        if actionable:
            proposal = ServiceProposal(offer, action)
            button = service_button(proposal)
            button["label"] = "Подключить" if action == "activate" else "Отключить"
            buttons.append(button)
            result.next_step = NextStep(kind="offer_service", guidance="Изменение услуги нужно подтвердить вручную.")
        elif action:
            result.missing.append("service_action_unavailable")
        if action and actionable:
            verb = "Подключение" if action == "activate" else "Отключение"
            title = f"{verb} услуги «{_display(offer.name, 100)}»"
            rows = _service_action_rows(offer, action)
        else:
            title = _display(offer.name, 100)
            rows = _rows(result.facts)
        result.events.append(card(title, rows, buttons))
    elif action:
        if name or (view == "paid_subscriptions" and not any(eligible(offer) for offer in offers)):
            result.missing.append("service_action_unavailable")
            result.events.append(message("В доступном каталоге нет подходящей услуги с разрешённым действием."))
            return
        verb = "Подключить" if action == "activate" else "Отключить"
        buttons = [reply(_display(offer.name, 100), f"{verb} услугу «{_display(offer.name, 100)}»")
                   for offer in offers if eligible(offer)][:8]
        result.missing.append("service_choice")
        result.next_step = NextStep(kind="ask", guidance="Уточните, какую услугу нужно изменить.")
        result.events.append(message("Выберите конкретную услугу.", buttons, outcome="needs_input"))
    elif name:
        result.missing.append("service_details")
        result.next_step = NextStep(kind="ask", guidance="Уточните название услуги, чтобы проверить цену и условия.")
    else:
        available = view == "available_subscriptions"
        selected = [offer for offer in offers if (not offer.is_active and offer.can_activate if available else offer.is_active)]
        title = {"available_subscriptions": "Доступные платные подписки",
                 "paid_subscriptions": "Подключённые платные подписки"}.get(view, "Подключённые управляемые услуги")
        if incomplete:
            result.events.append(message("Часть сведений о цене, периоде или статусе услуг не подтверждена каталогом."))
        elif not selected:
            result.events.append(message(f"В доступном каталоге нет позиций в разделе «{title}»."))
        rows = []
        for offer in selected[:8]:
            label = _display(offer.name, 100)
            value = f"{format_money(offer.price_kopecks)}, {_display(offer.period, 80)}"
            prefix = "paid_subscription" if view == "paid_subscriptions" else "catalog_service"
            _record(result, now, f"{prefix}_{offer.service_id}", "status", label, value, f"service_{offer.service_id}")
            rows.append({"label": label, "value": value})
        if rows:
            choices = [reply(row["label"], f'Подключить услугу «{row["label"]}»') for row in rows] if available else None
            result.events.append(card(title, rows, choices))
        if len(selected) > 8:
            result.events.append(message("Показаны первые восемь позиций из каталога."))


def _payment(result: EvidenceBundle, request: TopicRequest, profile: Mapping, facts: BillingFacts, now: datetime) -> None:
    if request.slots.payment_goal == "calculate_amount":
        _calculated_payment(result, facts, now)
        return
    if request.slots.payment_goal == "refund":
        _operator(result, "Возможность возврата платежа проверяет оператор.")
        return
    if request.intent == Intent.PAYMENT_MISSING:
        entries = _object(profile.get("billing")).get("payment")
        payments = []
        if isinstance(entries, list):
            for entry in entries:
                row = _object(entry)
                amount = kopecks(row.get("sum"))
                raw_date = row.get("date")
                if amount is None or amount <= 0 or not isinstance(raw_date, str):
                    continue
                try:
                    stamp = datetime.strptime(raw_date, "(%d.%m.%y)")
                except ValueError:
                    continue
                payments.append((stamp, amount))
        if payments:
            stamp, amount = max(payments, key=lambda payment: payment[0])
            _record(result, now, "last_payment_amount", "status", "Последнее пополнение", format_money(amount), "payment")
            _record(result, now, "last_payment_date", "date", "Дата пополнения", stamp.strftime("%d.%m.%Y"), "payment")
            _check(result, "История платежей", "Последнее подтверждённое пополнение найдено")
            result.events.append(card("Пополнения по вашему номеру", _rows(result.facts), [operator_button()]))
        else:
            result.missing.append("payment_history_unavailable" if entries != [] else "no_payments")
            _operator(result, "Подтверждённое пополнение в доступной истории не найдено.")
        return
    limit = facts.payment_left_kopecks
    if limit is None:
        result.missing.append("payment_limit_unknown")
        _operator(result, "Не удалось подтвердить оставшийся лимит пополнения.")
    elif limit < 100:
        result.missing.append("payment_limit_exceeded")
        _operator(result, "Оставшегося лимита недостаточно для минимального платежа.")
    else:
        _record(result, now, "payment_limit", "status", "Остаток лимита пополнения", format_money(limit), "payment")
        _check(result, "Доступный лимит пополнения", format_money(limit))
        result.next_step = NextStep(kind="offer_topup", guidance="Выберите сумму и подтвердите оплату самостоятельно.")
        result.events.append(card("Пополнение баланса", _rows(result.facts), [{"kind": "topup", "label": "Выбрать сумму"}]))


def collect_profile_evidence(request: TopicRequest, context: TurnContext, *,
                             profile: Mapping[str, Any] | None, now: datetime) -> EvidenceBundle:
    """Turn one profile-backed topic into fresh evidence and safe server events."""
    result = EvidenceBundle()
    report = _pending_report(request, context)
    if report:
        label = "Проверка настроек APN" if context.pending.kind == "apn_result" else "Проверка сети после авиарежима"
        _check(result, label, "По сообщению абонента помогло" if report == "helped" else "По сообщению абонента не помогло",
               source="user_report")
        if report == "not_helped":
            _operator(result, "Проблема сохранилась после проверки. Хотите связаться с оператором?")
        return result
    route = _route(request)
    if route is None:
        return result
    if route == "number_block":
        _operator(result, "Для блокировки или разблокировки номера можно обратиться к оператору.")
        return result
    if route == "change_tariff":
        result.next_step = NextStep(kind="ask", guidance="Какой тариф вы хотите подключить?")
        return result
    if route == "internet_question":
        result.next_step = NextStep(kind="ask", guidance="Интернет пропал, замедлился или вы хотите узнать остаток пакета?")
        return result
    if profile is None:
        result.missing.append("profile_unavailable")
        if route == "connection":
            _connection(result, request, {}, extract_billing({}), now)
        else:
            _operator(result, "Данные текущего номера сейчас недоступны.")
        return result
    facts = extract_billing(profile)
    if route == "internet":
        _internet(result, request, profile, facts, context, now)
    elif route == "connection":
        _connection(result, request, profile, facts, now)
    elif route == "service":
        _service(result, request, profile, facts, now)
    elif route == "payment":
        _payment(result, request, profile, facts, now)
    else:
        if route == "balance":
            _balance(result, now, facts)
        elif route == "charge_date":
            _charge_date(result, now, profile, request)
        elif route == "tariff":
            name = _display(_plan(profile).get("name") or _plan(profile).get("fullName"), 100)
            if name:
                _record(result, now, "tariff_name", "tariff_name", "Тариф", name, "tariff")
                _check(result, "Текущий тариф", name)
            else:
                result.missing.append("tariff_name")
            _fee(result, now, facts)
            _subscription_status(result, now, facts)
        elif route == "packages":
            packs = _object(profile.get("billing")).get("resourcePack")
            _allowance(result, now, "internet_gb", "Остаток интернета", facts.internet_gb, "ГБ")
            _allowance(result, now, "minutes", "Остаток минут", remaining_volume(packs, "мин"), "мин")
            _allowance(result, now, "sms", "Остаток SMS", remaining_volume(packs, "sms"), "SMS")
        if result.facts:
            result.events.append(card("Данные по вашему номеру", _rows(result.facts)))
    return result
