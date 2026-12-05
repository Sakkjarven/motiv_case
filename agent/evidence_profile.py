"""Evidence for the current subscriber from one already read stand profile."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import Any

if __package__:
    from .chat_scenarios import card, message, operator_button, reply, service_button
    from .dialog_contracts import Check, EvidenceBundle, Fact, NextStep, TopicRequest, TurnContext
    from .domain.billing import BillingFacts, ServiceOffer, extract_billing, format_money, kopecks, remaining_volume
    from .domain.internet import Diagnosis, InternetCause, ServiceProposal, diagnose_internet
    from .intent_classifier import SECRETS, Intent
    from .redaction import sanitize_replika
else:
    from chat_scenarios import card, message, operator_button, reply, service_button
    from dialog_contracts import Check, EvidenceBundle, Fact, NextStep, TopicRequest, TurnContext
    from domain.billing import BillingFacts, ServiceOffer, extract_billing, format_money, kopecks, remaining_volume
    from domain.internet import Diagnosis, InternetCause, ServiceProposal, diagnose_internet
    from intent_classifier import SECRETS, Intent
    from redaction import sanitize_replika


_ACTIONS = {Intent.ACTIVATE_SERVICE: "activate", Intent.DEACTIVATE_SERVICE: "deactivate"}
_CONNECTION_SYMPTOMS = {"no_network", "outgoing", "incoming"}
_INTERNET_SYMPTOMS = {"internet_down", "slow"}
_APN_GUIDANCE = "Проверьте настройки точки доступа APN. Сообщите, восстановился ли интернет."
_SIGNAL_NOTE = "По профилю нельзя проверить сигнал телефона, скорость соединения или покрытие."
_OPERATOR = "Если проблема осталась, предложите связаться с оператором."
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


def scheduled_charge_date(profile: Mapping) -> date | None:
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


def _charge_date(result: EvidenceBundle, now: datetime, profile: Mapping, *, this_month: bool = False) -> None:
    scheduled = scheduled_charge_date(profile)
    local = now.astimezone(timezone(timedelta(hours=5)))
    if scheduled is None or scheduled < local.date():
        result.missing.append("next_charge_date")
        return
    value = scheduled.strftime("%d.%m.%Y")
    _record(result, now, "next_charge_date", "date", "Следующее списание абонплаты", value, "tariff")
    _check(result, "Дата следующего списания абонплаты", value)
    if this_month:
        if (scheduled.year, scheduled.month) != (local.year, local.month):
            _record(result, now, "no_charge_this_month", "status", "Списание в текущем месяце",
                    "По профилю следующее списание запланировано на другой месяц.", "tariff")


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
    if topic in {"services", "roaming", "internet"} and intent in _ACTIONS:
        return "service"
    if topic == "roaming" or topic == "calls" and slots.destination:
        return "roaming_services" if slots.destination and slots.aspect else None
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
    result.next_step = NextStep(kind="offer_operator", guidance=_OPERATOR)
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
    if request.slots.symptom == "no_network":
        advice = "Включите авиарежим на несколько секунд, затем выключите и проверьте, появилась ли сеть."
        result.next_step = NextStep(kind="advise", guidance=advice)
        result.events.append(message(advice, [reply("Сеть не появилась", "После авиарежима сеть не появилась"),
                                               operator_button()], outcome="needs_input"))
    elif request.slots.symptom in {"outgoing", "incoming"}:
        result.next_step = NextStep(kind="ask", guidance="Когда началась проблема со звонками и где она возникает?")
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
        if facts.subscription_unpaid is not None:
            _check(result, "Статус списания абонплаты",
                   "Не списана" if facts.subscription_unpaid else "Нет статуса неснятой абонплаты")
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
            {"kind": "link", "label": "Список доступных ресурсов", "url": "https://whitelist.motivtelecom.ru/"},
        ]))
        if slow:
            result.next_step = NextStep(kind="ask", guidance="Какие сайты открываются медленно?")
        else:
            result.next_step = NextStep(kind="advise", guidance="Проверьте нужный сайт в списке доступных ресурсов МОТИВ.")
    elif cause == InternetCause.SIM_COOLDOWN:
        result.next_step = NextStep(kind="advise", guidance="Пройдите проверку по ссылке из SMS от МОТИВ.")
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
            guidance += " После подтверждённой оплаты включите и выключите авиарежим."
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


def _internet(result: EvidenceBundle, request: TopicRequest, profile: Mapping, facts: BillingFacts, now: datetime) -> None:
    slow = request.slots.symptom == "slow" or request.intent == Intent.SLOW_INTERNET
    diagnosis = diagnose_internet(facts)
    _internet_checks(result, now, facts, diagnosis)
    rows = _rows(result.facts)
    _internet_output(result, now, diagnosis, slow=slow)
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
    for proposal in diagnosis.services:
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
    if any(button["kind"] == "service" for button in buttons):
        result.next_step = NextStep(kind="offer_service", guidance="Выберите услугу, если готовы подтвердить изменение вручную.")
    elif diagnosis.cause in {InternetCause.MOBILE_INTERNET_MISSING, InternetCause.ACCESSIBLE_INTERNET}:
        _operator(result, "Если нужен другой режим работы интернета, можно обратиться к оператору.")
    if rows or buttons:
        result.events.append(card("Проверка интернета", rows, buttons))


def _service(result: EvidenceBundle, request: TopicRequest, profile: Mapping,
             facts: BillingFacts, now: datetime) -> None:
    offers = [offer for offer in facts.offers if _safe_offer(offer)]
    action = _ACTIONS.get(request.intent)
    name = _display(request.slots.service_name, 80).strip("\"«»“”").casefold()
    data_package = name == "пакет интернета"
    if re.fullmatch(r"(?:пакет(?: интернета)?\s+)?3\s*(?:гб|гигабайт\w*)", name):
        matches = [offer for offer in offers if offer.service_id == 1740]
    elif data_package:
        matches = [offer for offer in offers if not offer.is_active and offer.can_activate and (
            offer.service_id == 1740 or re.search(r"\bпакет\s+интернета\b", offer.name, re.I)
        )]
        if not matches:
            result.events.append(message("В доступном каталоге нет пакетов интернета, которые можно подключить."))
            return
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
        if eligible(offer):
            proposal = ServiceProposal(offer, action)
            button = service_button(proposal)
            button["label"] = "Подключить" if action == "activate" else "Отключить"
            buttons.append(button)
            result.next_step = NextStep(kind="offer_service", guidance="Изменение услуги нужно подтвердить вручную.")
        elif action:
            result.missing.append("service_action_unavailable")
            if action == "activate" and offer.is_active:
                status = "Услуга уже подключена."
            elif action == "deactivate" and not offer.is_active:
                status = "Услуга уже отключена."
            else:
                status = "Для вашего номера это действие сейчас недоступно."
            result.events.append(message(status))
        rows = _rows(result.facts)
        if action == "deactivate":
            rows = [{"label": "Стоимость отключения", "value": "Бесплатно"}, *rows]
        result.events.append(card(_display(offer.name, 100), rows, buttons))
    elif action:
        verb = "Подключить" if action == "activate" else "Отключить"
        buttons = [reply(_display(offer.name, 100), f"{verb} услугу «{_display(offer.name, 100)}»")
                   for offer in (matches if data_package else offers) if eligible(offer)][:8]
        result.missing.append("service_choice")
        result.next_step = NextStep(kind="ask", guidance="Уточните, какую услугу нужно изменить.")
        result.events.append(message(
            "Выберите конкретную услугу. Цена и условия будут показаны перед подтверждением." if buttons else
            "Для вашего номера нет доступных услуг для этого действия.", buttons, outcome="needs_input",
        ))
    elif name:
        result.missing.append("service_details")
        result.next_step = NextStep(kind="ask", guidance="Уточните название услуги, чтобы проверить цену и условия.")
    else:
        active = [offer for offer in offers if offer.is_active]
        if not active:
            catalog = profile.get("available_services")
            status = ("Нет подтверждённых подключённых услуг в доступном каталоге." if isinstance(catalog, list) else
                      "Каталог управляемых услуг сейчас недоступен.")
            _record(result, now, "managed_services", "status", "Подключённые управляемые услуги", status, "services")
            result.events.append(message(status))
        rows = []
        for offer in active:
            _service_facts(result, now, offer)
            rows.append({"label": _display(offer.name, 100),
                         "value": f"{format_money(offer.price_kopecks)}, {_display(offer.period, 80)}"})
        if rows:
            buttons = [reply(f"Отключить «{_display(offer.name, 100)}»",
                             f"Отключить услугу «{_display(offer.name, 100)}»")
                       for offer in active if offer.can_deactivate]
            result.events.append(card("Подключённые управляемые услуги", rows, buttons))
        observed = facts.active_service_ids if facts.active_service_ids is not None else facts.partial_active_service_ids
        managed_ids = {offer.service_id for offer in active}
        groups = _object(_object(profile.get("billing")).get("services"))
        other_names = {}
        for key in ("service", "ownTariffService"):
            for entry in groups[key] if isinstance(groups.get(key), list) else ():
                row = _object(entry)
                service_id = row.get("id")
                if type(service_id) is int and service_id in observed and service_id not in managed_ids:
                    name = _display(row.get("fullName") or row.get("name"), 100)
                    if name:
                        other_names.setdefault(service_id, name)
        if other_names:
            result.events.append(card("Другие подключённые услуги", [
                {"label": name, "value": "Подключена по профилю"} for name in other_names.values()
            ]))


def _roaming_services(result: EvidenceBundle, facts: BillingFacts, now: datetime) -> None:
    offer = next((offer for offer in facts.offers if offer.service_id == 5 and _safe_offer(offer)), None)
    if offer is None:
        return
    state = "Подключена" if offer.is_active else "Отключена"
    _record(result, now, "roaming_service_state", "status", "Услуга «Роуминг»", state, "service_5")
    _record(result, now, "service_5_price", "service_price", "Плата за саму услугу", format_money(offer.price_kopecks),
            "service_5")
    _record(result, now, "service_5_terms", "service_terms", "Условия услуги", _display(offer.conditions, 300),
            "service_5")
    buttons = []
    if not offer.is_active and offer.can_activate:
        buttons.append({"kind": "service", "label": "Подключить роуминг",
                        "service_id": offer.service_id, "action": "activate"})
    result.events.append(card("Роуминг на вашем номере", _rows(result.facts), buttons))


def _payment(result: EvidenceBundle, request: TopicRequest, profile: Mapping, facts: BillingFacts, now: datetime) -> None:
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
        _internet(result, request, profile, facts, now)
    elif route == "connection":
        _connection(result, request, profile, facts, now)
    elif route == "service":
        _service(result, request, profile, facts, now)
    elif route == "roaming_services":
        _roaming_services(result, facts, now)
    elif route == "payment":
        _payment(result, request, profile, facts, now)
    else:
        if route == "balance":
            _balance(result, now, facts)
        elif route == "charge_date":
            _charge_date(result, now, profile, this_month=request.slots.charge_month == "current")
        elif route == "tariff":
            name = _display(_plan(profile).get("name") or _plan(profile).get("fullName"), 100)
            if name:
                _record(result, now, "tariff_name", "tariff_name", "Тариф", name, "tariff")
                _check(result, "Текущий тариф", name)
            else:
                result.missing.append("tariff_name")
            _fee(result, now, facts)
        elif route == "packages":
            packs = _object(profile.get("billing")).get("resourcePack")
            _allowance(result, now, "internet_gb", "Остаток интернета", facts.internet_gb, "ГБ")
            _allowance(result, now, "minutes", "Остаток минут", remaining_volume(packs, "мин"), "мин")
            _allowance(result, now, "sms", "Остаток SMS", remaining_volume(packs, "sms"), "SMS")
        if result.facts:
            result.events.append(card("Данные по вашему номеру", _rows(result.facts)))
    return result
