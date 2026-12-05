"""Server-owned response rendering. LLM output never supplies billing facts or actions."""
import re

if __package__:
    from .domain.billing import extract_billing, format_money, kopecks
    from .domain.internet import InternetCause as C, diagnose_internet
else:
    from domain.billing import extract_billing, format_money, kopecks
    from domain.internet import InternetCause as C, diagnose_internet


def message(text, buttons=None):
    return {"type": "message", "text": text, **({"buttons": buttons} if buttons else {})}


def card(title, rows, buttons=None):
    return {"type": "card", "title": title, "rows": rows,
            **({"buttons": buttons} if buttons else {})}


def reply(label, text):
    return {"kind": "reply", "label": label, "text": text}


def operator_button():
    return reply("Позвать оператора", "Соедините с оператором")


def service_button(proposal):
    return {"kind": "service", "label": ("Отключить" if proposal.action == "deactivate" else "Подключить")
            + f" «{proposal.offer.name}»", "service_id": proposal.offer.service_id, "action": proposal.action}


def internet_events(profile):
    facts = extract_billing(profile)
    diagnosis = diagnose_internet(facts)
    if diagnosis.missing:
        return [message("В данных стенда не хватает сведений для завершения проверки. "
                        "Не буду рассчитывать сумму без подтверждённых данных.", [operator_button()])], diagnosis
    rows = []
    if facts.internet_gb is not None:
        rows.append({"label": "Остаток интернета", "value": f"{facts.internet_gb} ГБ"})
    if facts.balance_kopecks is not None:
        rows.append({"label": "Баланс", "value": format_money(facts.balance_kopecks)})
    buttons = [service_button(p) for p in diagnosis.services]
    texts = {
        C.REGIONAL_RESTRICTION: "Действуют региональные ограничения интернета. "
            "Доступны ресурсы из белого списка; подтверждённого срока снятия ограничений нет.",
        C.SIM_COOLDOWN: "На SIM действует период охлаждения. Для восстановления доступа "
            "пройдите проверку по ссылке из SMS от МОТИВ. Агент не читает ваши SMS.",
        C.SUBSCRIPTION_UNPAID: "Абонплата ещё не списана, пакет интернета не обновился.",
        C.PACK_EXHAUSTED: "Пакет интернета исчерпан. Можно дождаться следующего списания, "
            "подключить дополнительный пакет или досрочно перезагрузить текущий тариф.",
        C.NEGATIVE_BALANCE: "Баланс отрицательный. Для восстановления доступа нужно пополнить счёт.",
        C.MOBILE_INTERNET_MISSING: "Услуга «Мобильный интернет» не активна.",
        C.ACCESSIBLE_INTERNET: "Активен «Доступный интернет»: работают только Госуслуги и ВКонтакте. "
            "Для обычного доступа можно отключить эту услугу после подтверждения.",
        C.CHECK_APN: "Причины из регламента в биллинге не обнаружены. Следующий шаг — проверить "
            "настройки точки доступа APN. Если это не поможет, передам вопрос оператору.",
    }
    events = [message(texts[diagnosis.cause])]
    if diagnosis.cause == C.SUBSCRIPTION_UNPAID and facts.subscription_kopecks is not None:
        rows.append({"label": "Абонплата", "value": format_money(facts.subscription_kopecks)})
    if diagnosis.calculated_topup_kopecks is not None and diagnosis.calculated_topup_kopecks > 0:
        amount = diagnosis.calculated_topup_kopecks
        rows.append({"label": "Необходимо по расчёту", "value": format_money(amount)})
        if diagnosis.cause == C.SUBSCRIPTION_UNPAID:
            rows.append({"label": "Расчёт", "value": f"{format_money(facts.subscription_kopecks)} − "
                         f"({format_money(facts.balance_kopecks)}) + 0,01 ₽ = {format_money(amount)}"})
        elif diagnosis.cause == C.NEGATIVE_BALANCE:
            rows.append({"label": "Расчёт", "value": f"{format_money(-facts.balance_kopecks)} + 10,00 ₽ = {format_money(amount)}"})
    if diagnosis.payable_topup_kopecks is not None:
        amount = diagnosis.payable_topup_kopecks
        buttons.append({"kind": "topup", "label": "Пополнить на " + format_money(amount), "amount": amount / 100})
        if amount != diagnosis.calculated_topup_kopecks:
            events.append(message("Минимальный платёж на стенде — 1 ₽; кнопка учитывает этот минимум."))
    if diagnosis.payment_blocker:
        explanation = {
            "payment_limit_exceeded": "Необходимая сумма превышает оставшийся лимит пополнения.",
            "payment_limit_unknown": "Не удалось подтвердить оставшийся лимит пополнения.",
            "inconsistent_billing": "Статус списания и баланс противоречат друг другу; повторите проверку или обратитесь к оператору.",
        }[diagnosis.payment_blocker]
        events.append(message(explanation, [operator_button()]))
    if diagnosis.cause == C.PACK_EXHAUSTED:
        plan = profile.get("billing", {}).get("tariff", {}).get("tariffPlan", {})
        date = plan.get("nextChargeDate")
        if isinstance(date, str) and re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", date):
            rows.append({"label": "Следующее списание", "value": date})
        for proposal in diagnosis.services:
            rows.append({"label": proposal.offer.name, "value": format_money(proposal.offer.price_kopecks)})
    if rows or buttons:
        events.append(card("Проверка интернета", rows, buttons))
    if diagnosis.cause == C.SUBSCRIPTION_UNPAID and diagnosis.payable_topup_kopecks:
        events.append(message("После подтверждённой оплаты включите и выключите авиарежим.",
                              [reply("Проверить снова", "Не работает интернет")]))
    if diagnosis.cause == C.CHECK_APN:
        events.append(message("Проверить результат настройки:", [
            reply("Помогло", "Спасибо, интернет заработал"),
            reply("Не помогло", "После проверки APN интернет не работает, нужен оператор"),
        ]))
    return events, diagnosis


def charge_events(profile):
    operations = profile.get("detalization", {}).get("operations", [])
    if not isinstance(operations, list):
        operations = []
    valid = []
    for row in operations:
        if not isinstance(row, dict):
            continue
        price = kopecks(row.get("price"))
        date = row.get("date")
        if price is not None and price > 0 and isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", date):
            valid.append((date, price, row))
    valid.sort(key=lambda item: item[0], reverse=True)
    if not valid:
        return [message("Не нашёл подтверждённых платных операций в доступной детализации.", [operator_button()])]
    events = [message("Последние платные операции из детализации. Для проверки другого периода укажите даты.")]
    facts = extract_billing(profile)
    for date, price, row in valid[:3]:
        name = row.get("name") or {"call": "Звонок", "sms": "SMS", "fee": "Абонентская плата"}.get(row.get("type"), "Операция")
        buttons = []
        for offer in facts.offers:
            if offer.service_id == row.get("service_id") and offer.is_active and offer.can_deactivate:
                buttons.append({"kind": "service", "label": "Отключить услугу", "service_id": offer.service_id, "action": "deactivate"})
        events.append(card("Списание", [{"label": "Услуга / операция", "value": str(name)[:160]},
                                      {"label": "Дата", "value": date.replace("T", " ")},
                                      {"label": "Сумма", "value": format_money(price)}], buttons))
    events.append(message("Если вы оспариваете операцию или хотите вернуть деньги, передам вопрос оператору.", [operator_button()]))
    return events
