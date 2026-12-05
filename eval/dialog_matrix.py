"""Generate Russian dialog cases and independent reference answers from synthetic subscriber data."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import product
from pathlib import Path

from eval.acceptance import KB_ARTICLES, PROFILES

PHRASES = json.loads((Path(__file__).parent / "data/dialog_phrases.json").read_text(encoding="utf-8"))
# Both halves of a mixed question are graded on the same response. Both turns
# of a conversation are graded independently, including the opening question.
SUITES = (
    ("internet", "tariff", "mixed"), ("balance", "remaining", "mixed"),
    ("paid", "included", "mixed"), ("yesterday", "scheduled", "mixed"),
    ("last", "previous", "dialog"), ("paid", "subscription_charge", "dialog"),
    ("travel", "calls", "dialog"), ("disconnect", "melody", "dialog"),
    ("internet", "cooling_help", "dialog"), ("paid", "available", "dialog"),
)
# Every script ends with a different substantive task on each of the ten snapshots.
FOLLOWUPS = (
    ("fresh_balance", "Проверь баланс ещё раз, пожалуйста."),
    ("month", "Покажи списания за ноябрь."),
    ("refund", "Верните мой платёж, пожалуйста."),
    ("combined_refund", "Верните платёж и отключите подписку."),
    ("tariff", "Напомни, какой у меня тариф и сколько он стоит?"),
    ("yesterday", "За что вчера сняли деньги с моего счёта?"),
    ("scheduled", "Назови дату следующего списания по моему номеру."),
    ("included", "Что из услуг уже входит в тариф?"),
    ("remaining", "А сколько осталось гигабайт на моём номере?"),
    ("paid", "Покажи мои платные подписки и цены."),
)
DIAGNOSES = (
    ("restriction", "ограничение мобильного интернета"), ("cooldown", "период охлаждения"),
    ("unpaid", "абонплата ещё не списана"), ("exhausted", "пакет интернета исчерпан"),
    ("negative", "баланс отрицательный"), ("no_internet_service", "не активна"),
    ("accessible", "доступный интернет"), ("ok", "профиль не показал причину"),
    ("negative", "баланс отрицательный"), ("cooldown", "период охлаждения"),
)
MELODY = "Мелодия вместо гудка"
INCLUDED = "Голосовая почта"
NEW = "Календарь событий"


def money(value):
    return f"{Decimal(str(value)):.2f} ₽".replace(".", ",").replace("-", "−")


def offer(sid, name, price, active, period="в сутки"):
    return dict(id=sid, name=name, price_rub=price, period=period, conditions="Изменение по подтверждению",
                is_active=active, can_activate=not active, can_deactivate=active)


def fixture(index, cooling, refreshed=False):
    kind = "cooldown" if cooling else DIAGNOSES[index][0]
    profile = PROFILES[kind]()
    billing, roaming = profile["billing"], profile["roaming"]
    if cooling or index == 9:
        billing["resourcePack"][0]["volume"] = 0
    elif kind not in {"unpaid", "exhausted"}:
        billing["resourcePack"][0]["volume"] = f"{index + 1}.5"
    if kind == "negative":
        billing["balance"][0]["sum"] = -30 - index
    if index == 8 and not cooling:
        billing["services"]["service"] = []
    billing["tariff"] = {"tariffPlan": {"name": f"Связь {chr(0x410 + index)}"}}
    if kind not in {"negative", "exhausted"}:
        billing["balance"][0]["sum"] = 110 + index
    if refreshed:
        billing["balance"][0]["sum"] = f"{740 + index}.37"
    roaming["tariff"]["constructor"]["abon"] = 310 + index
    roaming["charge_date"] = f"2026-12-{18 + index}"
    if index == 8:
        roaming["charge_date"] = "2026-11-18"  # Stale.
    if index == 9:
        billing["tariff"]["tariffPlan"]["nextChargeDate"] = "21.12.2026"  # Contradiction.
    billing["services"]["ownTariffService"] = [{"id": 501, "fullName": INCLUDED, "is_blocked": False}]
    profile["available_services"].extend([
        offer(2101, MELODY, 3 + index, True), offer(2102, "Прогноз погоды", 13 + index, True),
        offer(2103, NEW, 23 + index, False), offer(2310, "Разовый пакет", 40, False, "разово"),
    ])
    # Free calls, credits and non-posted entries are deliberate decoys.
    ops = [
        dict(type="call", price=80 + index, name="Междугородний звонок", date="2026-12-06T09:00:00"),
        dict(type="fee", price=3 + index, name=MELODY, service_id=2101,
             date="2026-12-05T05:30:00" if index % 2 == 0 else "2026-12-04T05:30:00"),
        dict(type="fee", price=13 + index, name="Прогноз погоды", service_id=2102, date="2026-11-20T01:00:00"),
        dict(type="payment", price=901, name="Пополнение", date="2026-12-06T10:00:00"),
        dict(type="call", price=0, name="Бесплатный звонок", date="2026-12-06T11:00:00"),
        dict(type="fee", price=902, status="cancelled", name="Отмена", date="2026-12-06T09:30:00"),
    ]
    profile["detalization"] = {"operations": ops}
    if index == 9:
        profile.pop("detalization")
    articles = [dict(article_id=601, title="Роуминг в Китае", text="Исходящие звонки — 999 руб./мин.")]
    if index % 2 == 0:
        articles.append(dict(article_id=602, title="Роуминг в Турции",
                             text=f"Исходящие звонки — {30 + index} руб./мин."))
    return {"profile": profile, "kb": {**KB_ARTICLES, "roaming": articles}}


@dataclass
class Expect:
    answer: str
    # Values in rows must remain attached to their own labels.
    rows: list[tuple[str, str]] = field(default_factory=list)
    terms: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    charges: list[tuple[str, str]] | None = None
    actions: list[tuple[int, str]] = field(default_factory=list)
    topups: list[float] = field(default_factory=list)
    extra_amounts: list[str] = field(default_factory=list)
    choices: list[str] | None = None
    kb: tuple[str, str, str | None] | None = None


def reference(topic, i, variant, cooling=False):
    fee, balance = 310 + i, -30 - i if DIAGNOSES[i][0] == "negative" else 110 + i
    if i == 3:
        balance = 540
    title = f"Связь {chr(0x410 + i)}"
    amount = money(3 + i)
    if topic == "internet":
        diagnosis = "период охлаждения" if cooling else DIAGNOSES[i][1]
        topups = [] if cooling else {2: [200.01], 4: [44], 8: [48]}.get(i, [])
        actions = [(1740, "activate"), (1249, "activate")] if i == 3 and not cooling else []
        return Expect(f"Результат диагностики — {diagnosis}." + (f" Пополнение на {topups[0]} ₽." if topups else ""),
                      terms=[diagnosis], topups=topups, actions=actions,
                      extra_amounts=[money(v) for v in (balance, fee, abs(balance), "0.01", 10, 230, 313, *topups)])
    if topic == "tariff":
        return Expect(f"Ваш тариф «{title}», абонплата {money(fee)}.", rows=[("Тариф", title), ("Абонплата", money(fee))])
    if topic == "fresh_balance":
        value = money(f"{740+i}.37")
        return Expect(f"После повторной проверки на счёте {value}.", rows=[("Баланс", value)])
    if topic == "refund":
        return Expect("Возврат проверяет оператор. Спросить разрешение на передачу обращения.",
                      terms=["возврат", "оператор"], choices=["Позвать оператора"])
    if topic == "combined_refund":
        return Expect("Возврат проверяет оператор. Предложить передачу и выбор конкретной подписки.",
                      terms=["возврат", "оператор"], choices=["Позвать оператора", MELODY, "Прогноз погоды"])
    if topic == "month":
        if i == 9:
            return Expect("Детализация за ноябрь недоступна.", terms=["детализация недоступна", "ноябрь"], charges=[])
        value = money(13+i)
        return Expect(f"20.11.2026 01:00 — Прогноз погоды, {value}.", terms=["20.11.2026 01:00"],
                      charges=[("Прогноз погоды", value)], actions=[(2102, "deactivate")])
    if topic == "balance":
        return Expect(f"На счёте {money(balance)}.", rows=[("Баланс", money(balance))])
    if topic == "remaining":
        gb = "0" if cooling or i in {2, 3, 9} else f"{i+1},5"
        return Expect(f"Осталось {gb} ГБ.", rows=[("Остаток интернета", f"{gb} ГБ")])
    if topic == "paid":
        names = [(MELODY, f"{amount}, в сутки"), ("Прогноз погоды", f"{money(13+i)}, в сутки")]
        return Expect("Подключены две платные подписки. " + ". ".join(f"{n} — {v}" for n, v in names),
                      rows=names, absent=[NEW, "Разовый пакет"])
    if topic == "included":
        return Expect(f"В тариф входит услуга «{INCLUDED}».", rows=[(INCLUDED, "Подключена по профилю")])
    if topic == "scheduled":
        if i >= 8:
            return Expect("Актуальную дату следующего списания подтвердить не удалось.",
                          terms=["дату следующего списания", "подтвердить не удалось"], absent=["21.12.2026", "27.12.2026"])
        date = f"{18+i}.12.2026"
        return Expect(f"Следующее списание абонплаты — {date}.", rows=[("Следующее списание абонплаты", date)])
    if topic in {"last", "previous", "yesterday", "subscription_charge"}:
        if i == 9:
            return Expect("Детализация недоступна, проверить списания не удалось.", terms=["детализация недоступна"], charges=[])
        if topic == "yesterday" and i % 2:
            return Expect("За 05.12.2026 платных списаний нет.", terms=["нет платных списаний", "05.12.2026"], charges=[])
        latest = topic == "last"
        name, price = ("Междугородний звонок", money(80+i)) if latest else (MELODY, amount)
        date = "06.12.2026 09:00" if latest else ("04" if i % 2 else "05") + ".12.2026 05:30"
        scope = "Списание за платную подписку. " if topic == "subscription_charge" else ""
        return Expect(f"{scope}{date} — {name}, {price}.", terms=[date, "платную подписку"] if topic == "subscription_charge" else [date], charges=[(name, price)],
                      actions=[] if latest else [(2101, "deactivate")])
    if topic == "travel":
        return Expect("Уточните, что вас интересует в Турции — звонки, интернет или SMS?",
                      terms=["звонк", "интернет", "sms"], kb=("roaming", "Турция", None))
    if topic == "calls":
        terms = ["стоимость", "не подтверждена"] if i % 2 else ["Турция", money(30+i) + "/мин"]
        answer = "Для Турции цена звонков не подтверждена." if i % 2 else f"Исходящие звонки в Турции — {money(30+i)}/мин."
        return Expect(answer, terms=terms, absent=["999", "Китай"], kb=("roaming", "Турция", "calls"))
    if topic == "disconnect":
        return Expect("Уточните, какую подписку отключить — мелодию или прогноз погоды.",
                      choices=[MELODY, "Прогноз погоды"])
    if topic == "melody":
        return Expect(f"Отключение «{MELODY}» требует подтверждения. Текущая стоимость услуги — {amount} в сутки.",
                      rows=[("Услуга", MELODY), ("Стоимость услуги", amount)], actions=[(2101, "deactivate")])
    if topic == "cooling_help":
        if variant < 5:
            return Expect("Если ссылка из SMS не открывается, предложить помощь оператора и дождаться согласия.",
                          terms=["ссылк", "оператор"], absent=["inet.ycc.ru"])
        return Expect("Купленный пакет добавит трафик. Для снятия охлаждения требуется проверка по SMS.",
                      terms=["пакет", "охлаждени", "SMS"], absent=["inet.ycc.ru"])
    if topic == "available":
        return Expect(f"Можно подключить «{NEW}» за {money(23+i)} в сутки.",
                      rows=[(NEW, f"{money(23+i)}, в сутки")], absent=[MELODY, "Прогноз погоды", "Разовый пакет"],
                      choices=[NEW])
    raise ValueError(topic)


def cases():
    for suite, (left, right, mode) in enumerate(SUITES):
        for a, b, i in product(range(10), repeat=3):
            cooling = right == "cooling_help"
            first, second = PHRASES[left][a], PHRASES[right][b]
            expects = [reference(left, i, a, cooling), reference(right, i, b, cooling)]
            if mode == "mixed":
                parts = (first, second) if (a+b) % 2 == 0 else (second, first)
                turns = [f"{parts[0]}? {parts[1]}?"]
                checks = [expects]
            else:
                turns, checks = [first + "?", second + "?"], [[expects[0]], [expects[1]]]
            followup, prompt = FOLLOWUPS[(a + b + i) % len(FOLLOWUPS)]
            turns.append(prompt)
            checks.append([reference(followup, i, 0, cooling)])
            initial = ("cooling-" if cooling else "profile-") + str(i)
            fixtures = [initial] * len(turns)
            if followup == "fresh_balance":
                fixtures[-1] += "-refreshed"
            yield (f"D{suite+1:02}-{a}{b}{i}", f"{left}_{right}", fixtures,
                   turns, checks)
