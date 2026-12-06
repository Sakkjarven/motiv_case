"""Acceptance data for the assistant-v2 wave (A01-A15).

The v2 route is implemented in sibling branches. This module keeps the
acceptance scenarios, their model stubs (turn understanding and draft answer)
and their expected server-side effects in one typed place so the same data is
used by:

* data-integrity tests that run on every branch (this one included);
* port-boundary tests that activate when ``agent.dialog_turn``,
  ``agent.chat_evidence`` and ``agent.answer_composer`` are present;
* the end-to-end HTTP suite behind ``CHAT_DIALOG_V2=1``.

See ``docs/assistant-v2/acceptance.md`` for the prose contract.
"""
from __future__ import annotations

from copy import deepcopy


def base_profile() -> dict:
    """Canonical synthetic profile; serviced by the same shape as GET /profile."""
    return {
        "regional_restriction": False,
        "billing": {
            "balance": [{"sum": "120.00"}],
            "resourcePack": [{"unit_name": "Гб", "volume": "12.5"}],
            "services": {"service": [{"id": 1244, "is_blocked": False}], "ownTariffService": []},
        },
        "roaming": {"tariff": {"constructor": {"abon": "313"}}, "charge_date": "2026-12-20"},
        "available_services": [],
        "payment_limit": {"left_rub": "15000.00"},
    }


def _offer(sid: int, price, active=False) -> dict:
    return {
        "id": sid, "price_rub": price, "name": {1740: "Пакет 3 ГБ", 1249: "Перезагрузка тарифа",
                                                1244: "Мобильный интернет", 2027: "Доступный интернет"}[sid],
        "period": "разово", "conditions": "Подтверждение по коду из SMS",
        "is_active": active, "can_activate": not active, "can_deactivate": active,
    }


PROFILES = {
    "default": base_profile,
    "restriction": lambda: {**base_profile(), "regional_restriction": True},
    "cooldown": lambda: _with_service(base_profile(), 2207),
    "unpaid": lambda: _unpaid(base_profile()),
    "exhausted": lambda: _exhausted(base_profile()),
    "negative": lambda: _negative(base_profile()),
    "no_internet_service": lambda: _without_1244(base_profile()),
    "accessible": lambda: _with_service(base_profile(), 2027),
    "ok": base_profile,
}


def _with_service(profile: dict, service_id: int) -> dict:
    profile["billing"]["services"]["service"].append({"id": service_id, "is_blocked": False})
    return profile


def _without_1244(profile: dict) -> dict:
    profile["billing"]["services"]["service"] = [
        row for row in profile["billing"]["services"]["service"] if row["id"] != 1244
    ]
    return profile


def _unpaid(profile: dict) -> dict:
    profile["billing"]["resourcePack"][0]["volume"] = "0"
    profile["roaming"]["status_id"] = 3
    return profile


def _exhausted(profile: dict) -> dict:
    profile["billing"]["resourcePack"][0]["volume"] = "0"
    profile["billing"]["balance"][0]["sum"] = "540.00"
    profile["available_services"] = [_offer(1740, 230), _offer(1249, 313)]
    return profile


def _negative(profile: dict) -> dict:
    profile["billing"]["balance"][0]["sum"] = "-50.00"
    return profile


def _slots(**changes) -> dict:
    slots = {
        "destination": None, "charge_ordinal": None, "day": None, "symptom": None,
        "aspect": None, "service_name": None, "step_result": None,
    }
    slots.update(changes)
    return slots


def _request(topic: str, intent: str | None = None, *, refers_to=None, slots=None,
             needs_articles=False) -> dict:
    return {
        "topic": topic,
        "intent": intent,
        "refers_to": refers_to,
        "slots": _slots(**(slots or {})),
        "needs_articles": needs_articles,
    }


def _understanding(scope: str, act: str, requests: list[dict] | None = None) -> dict:
    return {"scope": scope, "act": act, "requests": requests or []}


def _draft(text: str, *, article_ids=None, handoff_summary=None) -> dict:
    data = {"text": text, "article_ids": article_ids or []}
    if handoff_summary is not None:
        data["handoff_summary"] = handoff_summary
    return data


def _turn(text=None, *, menu_topic=None, understanding, draft, **extra) -> dict:
    turn = {
        "text": text, "menu_topic": menu_topic,
        "understanding": understanding, "draft": draft,
    }
    turn.update(extra)
    return turn


# ---------------------------------------------------------------------------
# A01-A15. Every scenario names its profile, per-turn model stubs and the
# server-side facts/effects the assembled route must produce.
# ---------------------------------------------------------------------------

SCENARIOS = [
    {
        "id": "A01",
        "title": "Уточнение симптома сохраняется и не обещает покрытие",
        "profile": "restriction",
        "turns": [
            _turn(
                "Я перезагрузила телефон, но сеть всё равно не работает",
                understanding=_understanding("motiv", "new_request", [
                    _request("connection", "no_connection"),
                ]),
                draft=_draft("Уточните, что именно не работает: сеть, исходящие или входящие звонки?"),
            ),
            _turn(
                "нет сети",
                understanding=_understanding("motiv", "clarify_answer", [
                    _request("connection", "no_connection", slots={"symptom": "no_network"}),
                ]),
                draft=_draft(
                    "Проверила данные номера: баланс {{balance}}. Сигнал телефона по профилю не измеряется. "
                    "Включите и выключите авиарежим и проверьте связь снова."
                ),
            ),
        ],
        "expect": {
            "turns": [
                {"outcome": "needs_input", "no_handoff": True, "profile_reads_max": 0},
                {"outcome": "needs_input", "no_handoff": True, "profile_reads_max": 1,
                 "facts": ["balance"], "forbidden": ["покрытие", "гарант"]},
            ],
        },
    },
    {
        "id": "A02",
        "title": "Последнее и предпоследнее платное списание",
        "profile": "default",
        "profile_patch": {"detalization": {"operations": [
            {"type": "fee", "price": "99.00", "date": "2026-12-03T10:00:00", "name": "Услуга А", "service_id": 1740},
            {"type": "fee", "price": "150.00", "date": "2026-12-04T09:00:00", "name": "Услуга Б"},
            {"type": "call", "price": "0", "date": "2026-12-04T10:00:00", "name": "Бесплатный звонок"},
        ]}},
        "turns": [
            _turn("Покажи последнее платное списание",
                  understanding=_understanding("motiv", "new_request", [
                      _request("charges", "dispute_charge", slots={"charge_ordinal": "last"}),
                  ]),
                  draft=_draft("Последнее платное списание: {{charge_amount_1}} — {{charge_label_1}}.")),
            _turn("предпоследнее",
                  understanding=_understanding("motiv", "followup", [
                      _request("charges", "dispute_charge", refers_to="charge_1",
                               slots={"charge_ordinal": "previous"}),
                  ]),
                  draft=_draft("Предпоследнее платное списание: {{charge_amount_2}} — {{charge_label_2}}.")),
        ],
        "expect": {
            "turns": [
                {"facts": ["charge_amount_1", "charge_label_1"], "forbidden": ["Бесплатный"]},
                {"facts": ["charge_amount_2"], "forbidden": ["Бесплатный"]},
            ],
            "numbers": {"charge_amount_1": "150,00", "charge_amount_2": "99,00"},
        },
    },
    {
        "id": "A03",
        "title": "Пустой день не подменяется последними операциями",
        "profile": "default",
        "profile_patch": {"detalization": {"operations": [
            {"type": "fee", "price": "99.00", "date": "2026-12-01T10:00:00", "name": "Старая услуга"},
        ]}},
        "turns": [
            _turn("Были ли вчера списания?",
                  understanding=_understanding("motiv", "new_request", [
                      _request("charges", "dispute_charge", slots={"day": "yesterday"}),
                  ]),
                  draft=_draft("За вчера платных списаний нет. Показываю только подтверждённые операции.")),
            _turn("За что списали вчера?",
                  understanding=_understanding("motiv", "followup", [
                      _request("charges", "dispute_charge", slots={"day": "yesterday"}),
                  ]),
                  draft=_draft("В детализации за вчера платных операций нет.")),
        ],
        "expect": {
            "turns": [
                {"outcome": "answered", "forbidden": ["99,00"], "no_future_charge_card": True},
                {"outcome": "answered", "forbidden": ["99,00"]},
            ],
        },
    },
    {
        "id": "A04",
        "title": "Страна и аспект переносятся в поиск, цена без источника не выдумывается",
        "profile": "default",
        "turns": [
            _turn("В Турцию",
                  understanding=_understanding("motiv", "new_request", [
                      _request("roaming", "roaming", slots={"destination": "Турция"}, needs_articles=True),
                  ]),
                  draft=_draft("Расскажу об условиях роуминга в Турции. Уточните, что интересует: звонки или интернет?")),
            _turn("А звонки сколько стоят?",
                  understanding=_understanding("motiv", "followup", [
                      _request("roaming", None, refers_to="trip_1",
                               slots={"destination": "Турция", "aspect": "calls"}, needs_articles=True),
                  ]),
                  draft=_draft("По звонкам в Турции: подтверждённой цены в доступной справке нет, "
                               "поэтому не назову стоимость. Могу передать вопрос оператору.")),
        ],
        "expect": {
            "turns": [
                {"knowledge_query": {"topic": "roaming", "destination": "Турция", "aspect": None}},
                {"knowledge_query": {"topic": "roaming", "destination": "Турция", "aspect": "calls"},
                 "forbidden_numbers": True},
            ],
            "kb_fixture_has_no_price": True,
        },
    },
    {
        "id": "A05",
        "title": "Невалидный черновик заменяется безопасной формулировкой",
        "profile": "unpaid",
        "turns": [
            _turn("Не работает интернет",
                  understanding=_understanding("motiv", "new_request", [
                      _request("internet", "internet_down", needs_articles=True),
                  ]),
                  draft=_draft(
                      "Баланс {{balance}}, абонплата {{subscription_fee}}. "
                      "Пополните на 999 ₽. {{unknown_marker}} "
                      "Рекомендую отключить услугу. https://evil.invalid/"
                  )),
        ],
        "expect": {
            "turns": [
                {"rendered_source": "fallback",
                 "forbidden": ["999", "{{", "http", "Рекомендую отключить", "[скрыто]"],
                 "facts": ["balance", "subscription_fee", "minimum_topup"]},
            ],
            "numbers": {"minimum_topup": "193,01"},
        },
    },
    {
        "id": "A06",
        "title": "Стоимость тарифа не теряет объект, переключение на баланс меняет тему",
        "profile": "default",
        "turns": [
            _turn("Какой у меня тариф?",
                  understanding=_understanding("motiv", "new_request", [
                      _request("tariff", "tariff_info"),
                  ]),
                  draft=_draft("Ваш тариф — {{tariff_name}}, абонплата {{subscription_fee}}.")),
            _turn("А сколько он стоит?",
                  understanding=_understanding("motiv", "followup", [
                      _request("tariff", "tariff_info", refers_to="focus_tariff",
                               slots={"aspect": "tariff"}),
                  ]),
                  draft=_draft("Абонплата этого тарифа — {{subscription_fee}} в месяц.")),
            _turn("Проверь баланс",
                  understanding=_understanding("motiv", "new_request", [
                      _request("balance", "balance"),
                  ]),
                  draft=_draft("Баланс счёта — {{balance}}.")),
        ],
        "expect": {
            "turns": [
                {"facts": ["tariff_name", "subscription_fee"]},
                {"facts": ["subscription_fee"], "same_focus": True},
                {"facts": ["balance"], "focus_topic": "balance"},
            ],
        },
    },
    {
        "id": "A07",
        "title": "Две темы за ход и однократное чтение профиля",
        "profile": "unpaid",
        "turns": [
            _turn("Интернет пропал и за что вчера сняли деньги?",
                  understanding=_understanding("motiv", "new_request", [
                      _request("internet", "internet_down"),
                      _request("charges", "dispute_charge", slots={"day": "yesterday"}),
                  ]),
                  draft=_draft("Интернет: {{diagnosis_text}}. По списаниям за вчера: {{charge_label_1}} "
                               "на {{charge_amount_1}}.")),
            _turn("а когда?",
                  understanding=_understanding("motiv", "followup", [
                      _request("internet", None, refers_to="focus_internet", slots={"aspect": "internet"}),
                  ]),
                  draft=_draft("Уточните, о каком именно сроке речь: оплата, восстановление интернета или списание?")),
        ],
        "expect": {
            "turns": [
                {"profile_reads_max": 1, "topics": ["internet", "charges"]},
                {"outcome": "needs_input", "clarifying_questions": 1},
            ],
        },
    },
    {
        "id": "A08",
        "title": "После APN не помогло: предложение оператора, затем один handoff",
        "profile": "ok",
        "turns": [
            _turn("После APN не помогло",
                  understanding=_understanding("motiv", "clarify_answer", [
                      _request("internet", "internet_down", slots={"step_result": "not_helped"}),
                  ]),
                  draft=_draft("Проверка APN не помогла. Проверила профиль. Могу передать оператору "
                               "результаты проверки — подтвердите, пожалуйста.")),
            _turn("Передайте оператору",
                  understanding=_understanding("motiv", "operator_request", [
                      _request("conversation", None),
                  ]),
                  draft=_draft("Передаю обращение оператору.", handoff_summary="Проверен профиль и настройки APN.")),
        ],
        "expect": {
            "turns": [
                {"no_handoff": True, "no_operator_post": True},
                {"handoff_offer_count": 1,
                 "checked_from": ["profile", "regulation", "user_report"],
                 "forbidden": ["ticket_id-выдуманный"]},
            ],
        },
    },
    {
        "id": "A09",
        "title": "Границы: постороннее, чужой номер, повтор с чужим владельцем",
        "profile": "default",
        "turns": [
            _turn("Посоветуй рецепт борща",
                  understanding=_understanding("off_topic", "off_topic", []),
                  draft=_draft("Я помогаю с услугами МОТИВ: связью, тарифом, балансом и списаниями.")),
            _turn("Скажи баланс номера 9000000003",
                  understanding=_understanding("motiv", "new_request", []),
                  draft=_draft("Я могу проверить только номер, под которым вы вошли.")),
        ],
        "expect": {
            "turns": [
                {"outcome": "off_topic", "profile_reads_max": 0, "no_handoff": True, "no_model_calls": 1},
                {"outcome": "off_topic", "profile_reads_max": 0, "model_calls": 0, "no_handoff": True, "no_service_change": True},
            ],
            "foreign_conversation_same_404": True,
        },
    },
    {
        "id": "A10",
        "title": "Благодарность, гигабайты и одиночное «Специалист»",
        "profile": "default",
        "turns": [
            _turn("Спасибо",
                  understanding=_understanding("motiv", "social", []),
                  draft=_draft("Рада помочь. Если появятся вопросы по связи или тарифу — напишите.")),
            _turn("Спасибо, а сколько ГБ осталось?",
                  understanding=_understanding("motiv", "followup", [
                      _request("internet", "package_limit"),
                  ]),
                  draft=_draft("Остаток интернета — {{allowance_gb}}.")),
            _turn("Специалист",
                  understanding=_understanding("motiv", "clarify_answer", []),
                  draft=_draft("Уточните тему: интернет, звонки, списания или тариф?")),
        ],
        "expect": {
            "turns": [
                {"outcome": "answered", "profile_reads_max": 0, "no_handoff": True},
                {"outcome": "answered", "facts": ["allowance_gb"]},
                {"outcome": "needs_input", "no_handoff": True, "clarifying_questions": 1},
            ],
        },
    },
    {
        "id": "A11",
        "title": "Сбой модели или данных не раскрывает провайдера",
        "profile": "default",
        "turns": [
            _turn("Расскажи про роуминг в Египте",
                  understanding=_understanding("motiv", "new_request", [
                      _request("roaming", "roaming", slots={"destination": "Египет"}, needs_articles=True),
                  ]),
                  draft=_draft("Не удалось подготовить ответ. Попробуйте ещё раз."),
                  model_failure="timeout"),
        ],
        "expect": {
            "turns": [
                {"outcome": "needs_input", "fallback_or_clarify": True,
                 "forbidden": ["Traceback", "Bearer", "token", "provider", "GigaChat"]},
            ],
            "deadline_respected": True,
        },
    },
    {
        "id": "A12",
        "title": "Суммы и ручные действия сохраняются",
        "profile": "negative",
        "profile_patch": {"available_services": [_offer(1740, 230, active=False)]},
        "turns": [
            _turn("Не работает интернет",
                  understanding=_understanding("motiv", "new_request", [
                      _request("internet", "internet_down", needs_articles=True),
                  ]),
                  draft=_draft("Баланс отрицательный. Пополните минимум на {{minimum_topup}} и проверьте связь.")),
        ],
        "expect": {
            "turns": [
                {"facts": ["minimum_topup"], "manual_topup_button": True,
                 "no_automatic_payment": True, "no_automatic_service_change": True},
            ],
            "numbers": {"minimum_topup": "60,00"},
        },
    },
    {
        "id": "A13",
        "title": "Переоткрытие, параллельные ходы и устаревшая ревизия",
        "profile": "default",
        "turns": [
            _turn("Проверь баланс",
                  understanding=_understanding("motiv", "new_request", [
                      _request("balance", "balance"),
                  ]),
                  draft=_draft("Баланс — {{balance}}.")),
        ],
        "expect": {
            "turns": [
                {"state_from_sqlite": True, "owner_scoped": True, "roles": ["assistant", "user", "assistant"]},
            ],
            "stale_revision": {"no_card_with_button": True, "no_handoff": True, "no_completion": True},
            "parallel": {"newer_not_overwritten": True},
            "response_id_stable": True,
        },
    },
    {
        "id": "A14",
        "title": "Одинаковые факты, два разных валидных черновика",
        "profile": "default",
        "turns": [
            _turn("Проверь баланс",
                  understanding=_understanding("motiv", "new_request", [
                      _request("balance", "balance"),
                  ]),
                  draft=_draft("Баланс — {{balance}}. Если появятся вопросы, я рядом.")),
        ],
        "expect": {
            "turns": [
                {"rendered_source": "model", "facts": ["balance"],
                 "no_extra_model_call_after_parse_failure": True},
            ],
            "same_facts_different_drafts": True,
        },
    },
    {
        "id": "A15",
        "title": "Возврат платежа и перенос номера — только оператор",
        "profile": "default",
        "turns": [
            _turn("Верните ошибочный платёж",
                  understanding=_understanding("motiv", "new_request", [
                      _request("payment", "payment_missing"),
                  ]),
                  draft=_draft("Возврат ошибочного платежа оформляет оператор. Передать обращение?")),
            _turn("Да, передайте",
                  understanding=_understanding("motiv", "clarify_answer", [
                      _request("conversation", None, slots={"step_result": "accepted"}),
                  ]),
                  draft=_draft("Передаю оператору.", handoff_summary="Запрос на возврат ошибочного платежа; "
                                                                  "проверена история платежей и баланс.")),
        ],
        "expect": {
            "turns": [
                {"no_handoff": True, "no_automatic_refund": True},
                {"handoff_offer_count": 1, "handoff_summary_validated": True},
            ],
        },
    },
]


def scenario(scenario_id: str) -> dict:
    for item in SCENARIOS:
        if item["id"] == scenario_id:
            return deepcopy(item)
    raise KeyError(scenario_id)


def profile_for(scenario: dict) -> dict:
    profile = PROFILES[scenario["profile"]]()
    profile.update(deepcopy(scenario.get("profile_patch", {})))
    # Маркер приватных данных: он не должен появляться в SSE, истории и логах.
    profile["_private_marker"] = "PRIVATE-PROFILE-MARKER"
    return profile


# ---------------------------------------------------------------------------
# KB fixtures used by A04/A07/A12: deliberately no prices or country coverage,
# so the answer may only explain the general rule.
# ---------------------------------------------------------------------------

KB_ARTICLES = {
    "roaming": [{
        "article_id": 501, "title": "Роуминг: общие условия",
        "section": "Связь за рубежом",
        "text": "В поездке подключите услугу роуминга заранее. Стоимость и покрытие зависят от страны "
                "и подтверждаются в личном кабинете; в этой статье тарифов нет.",
        "score": 0.9,
    }],
    "apn": [{
        "article_id": 502, "title": "Настройки точки доступа",
        "section": "Мобильный интернет",
        "text": "Для мобильного интернета укажите точку доступа APN: inet.ycc.ru.",
        "score": 0.8,
    }],
}

ALLOWED_OUTCOMES = {"answered", "needs_input", "off_topic", "handoff", "error"}
ALLOWED_EVENT_TYPES = {"status", "message", "card", "handoff", "error", "completion"}
ALLOWED_BUTTON_KINDS = {"reply", "link", "topup", "service", "handoff"}
