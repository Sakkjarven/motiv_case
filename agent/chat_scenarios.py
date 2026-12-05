"""Server-owned response rendering. LLM output never supplies billing facts or actions."""
from datetime import datetime, timedelta, timezone
import re

if __package__:
    from .domain.billing import extract_billing, format_money, kopecks
    from .domain.internet import InternetCause as C, diagnose_internet
else:
    from domain.billing import extract_billing, format_money, kopecks
    from domain.internet import InternetCause as C, diagnose_internet


def message(text, buttons=None, *, outcome=None):
    return {"type": "message", "text": text, **({"buttons": buttons} if buttons else {}),
            **({"outcome": outcome} if outcome else {})}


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


def internet_events(profile, *, slow=False):
    facts = extract_billing(profile)
    diagnosis = diagnose_internet(facts)
    if diagnosis.missing:
        return [message("В данных стенда не хватает сведений для завершения проверки. "
                        "Не буду рассчитывать сумму без подтверждённых данных.", [operator_button()], outcome="needs_input")], diagnosis
    if diagnosis.cause == C.REGIONAL_RESTRICTION:
        explanation = ("В вашем регионе действует ограничение мобильного интернета. "
                       "Доступны ресурсы из белого списка МОТИВ. Срок снятия ограничения неизвестен.")
        if slow:
            explanation += " Скорость соединения стенд не измеряет. Какие сайты открываются медленно?"
        return [message(explanation, [{"kind": "link", "label": "Список доступных ресурсов",
                                       "url": "https://whitelist.motivtelecom.ru/"}],
                        outcome="needs_input" if slow else None)], diagnosis
    if diagnosis.cause == C.SIM_COOLDOWN:
        return [message("На SIM действует период охлаждения. Пройдите проверку по ссылке из SMS от МОТИВ.")], diagnosis
    rows = []
    if facts.internet_gb is not None:
        rows.append({"label": "Остаток интернета", "value": f"{facts.internet_gb} ГБ"})
    if facts.balance_kopecks is not None:
        rows.append({"label": "Баланс", "value": format_money(facts.balance_kopecks)})
    buttons = [service_button(p) for p in diagnosis.services]
    texts = {
        C.SUBSCRIPTION_UNPAID: "Абонплата ещё не списана, пакет интернета не обновился.",
        C.PACK_EXHAUSTED: "Пакет интернета исчерпан. Дождитесь следующего списания"
            + (" или выберите доступную услугу ниже." if diagnosis.services else "."),
        C.NEGATIVE_BALANCE: "Баланс отрицательный. Для восстановления доступа нужно пополнить счёт.",
        C.MOBILE_INTERNET_MISSING: "Услуга «Мобильный интернет» не активна."
            + (" Её можно подключить ниже." if diagnosis.services else ""),
        C.ACCESSIBLE_INTERNET: "Активен «Доступный интернет»: работают только Госуслуги и ВКонтакте."
            + (" Услугу можно отключить после подтверждения." if diagnosis.services else ""),
        C.CHECK_APN: "Причины из регламента в биллинге не обнаружены. Следующий шаг — проверить "
            "настройки точки доступа APN. Если это не поможет, передам вопрос оператору.",
    }
    if slow and diagnosis.cause == C.CHECK_APN:
        texts[C.CHECK_APN] = "Биллинг не показывает причины замедления. Уточните место и время, а также медленно ли открываются все сайты."
    events = [message(texts[diagnosis.cause], outcome="needs_input" if slow and diagnosis.cause == C.CHECK_APN else None)]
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
    if diagnosis.cause == C.CHECK_APN and not slow:
        events.append(message("Проверить результат настройки:", [
            reply("Помогло", "Спасибо, интернет заработал"),
            reply("Не помогло", "После проверки APN интернет не работает, нужен оператор"),
        ], outcome="needs_input"))
    return events, diagnosis


def charge_events(profile, text=""):
    details = profile.get("detalization")
    details = details if isinstance(details, dict) else {}
    day = None
    relative_day = re.search(r"\b(сегодня|вчера|вчерашн\w*)\b", text, re.I)
    if relative_day:
        # Stand operation timestamps are local wall times for the MOTIV region.
        day = datetime.now(timezone(timedelta(hours=5))).date()
        if relative_day[0].lower().startswith("вчера"):
            day -= timedelta(days=1)
    period = f" за {day:%d.%m.%Y}" if day else ""
    operations = details.get("operations")
    if not isinstance(operations, list):
        return [message(f"Детализация недоступна. Проверить списания{period} не удалось.", [operator_button()], outcome="needs_input")]
    valid = []
    for row in operations:
        if not isinstance(row, dict):
            continue
        price = kopecks(row.get("price"))
        date = row.get("date")
        if price is not None and price > 0 and isinstance(date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", date):
            try:
                stamp = datetime.fromisoformat(date)
            except ValueError:
                continue
            if day is None or stamp.date() == day:
                valid.append((stamp, price, row))
    valid.sort(key=lambda item: item[0], reverse=True)
    if not valid:
        return [message(f"В доступной детализации нет списаний{period}.")]
    facts = extract_billing(profile)
    categories = details.get("categories")
    categories = {entry["id"]: entry["name"] for entry in categories
                  if isinstance(entry, dict) and type(entry.get("id")) is int
                  and isinstance(entry.get("name"), str) and 0 < len(entry["name"]) <= 80
                  } if isinstance(categories, list) else {}
    events = []
    limit = 3 if day or re.search(r"списания|операции|истори", text, re.I) else 1
    if day and len(valid) > limit:
        events.append(message(f"Списаний{period}: {len(valid)}. Показываю последние {limit} за этот день."))
    for date, price, row in valid[:limit]:
        offer = next((o for o in facts.offers if o.service_id == row.get("service_id")), None)
        kind = {"call": "Звонок", "sms": "SMS", "fee": "Начисление"}.get(row.get("type"), "Списание")
        if row.get("type") == "fee" and type(row.get("category_id")) is int:
            kind = categories.get(row["category_id"], kind).capitalize()
        name = row.get("name") or (offer.name if offer else "")
        if not isinstance(name, str) or len(name) > 100 or not name.strip():
            name = ""
        label = f"{kind}: {name}" if name else kind
        if not name and kind in {"Списание", "Начисление"}:
            label += " (назначение не указано)"
        buttons = []
        if offer and offer.is_active and offer.can_deactivate:
            buttons.append({"kind": "service", "label": "Отключить услугу", "service_id": offer.service_id,
                            "action": "deactivate"})
        stamp = date.strftime("%d.%m.%Y %H:%M")
        events.append(message(f"{stamp} · {label} · {format_money(price)}.", buttons))
    return events


def payment_event(profile):
    billing = profile.get("billing")
    rows = billing.get("payment") if isinstance(billing, dict) else None
    records = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        amount = kopecks(row.get("sum"))
        try:
            date = datetime.strptime(str(row.get("date")), "(%d.%m.%y)")
        except ValueError:
            continue
        if amount is not None and amount > 0:
            records.append((date, amount, row.get("type")))
    if not records:
        return message("В доступной истории нет подтверждённых пополнений.", [operator_button()])
    date, amount, method = max(records, key=lambda record: record[0])
    method = method if isinstance(method, str) and 0 < len(method) <= 80 else "Способ не указан"
    return message(f"Последнее пополнение в истории: {date:%d.%m.%Y}, {format_money(amount)}. "
                   f"Способ: {method}.", [operator_button()])
