"""Read and scope help articles for the dialog evidence bundle."""
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
import hashlib
from html import unescape
import re

import httpx

if __package__:
    from .chat_scenarios import WHITELIST_URL, card
    from .contracts import StandError
    from .dialog_contracts import (
        ArticleExcerpt, Aspect, Check, EvidenceBundle, EvidenceReadPort, Fact,
        KnowledgeQuery, NextStep, TopicRequest, TurnContext, Understanding,
    )
    from .domain.billing import format_money, kopecks
    from .intent_classifier import Intent, SECRETS
    from .redaction import sanitize_replika
    from .stand_reads import StandProtocolError, canonical_kb_country, kb_countries_in
else:
    from chat_scenarios import WHITELIST_URL, card
    from contracts import StandError
    from dialog_contracts import (
        ArticleExcerpt, Aspect, Check, EvidenceBundle, EvidenceReadPort, Fact,
        KnowledgeQuery, NextStep, TopicRequest, TurnContext, Understanding,
    )
    from domain.billing import format_money, kopecks
    from intent_classifier import Intent, SECRETS
    from redaction import sanitize_replika
    from stand_reads import StandProtocolError, canonical_kb_country, kb_countries_in


_FOLLOWUPS = {"clarify_answer", "correction", "followup"}
_ROAMING_TOPICS = {"roaming", "calls", "internet", "connection", "other_motiv"}
_DEVICE_TOPICS = {
    "apn": "apn", "точка доступа": "apn", "настройки apn": "apn",
    "режим модема": "tethering", "раздача интернета": "tethering",
    "белый список": "white_list", "белые списки": "white_list",
    "охлаждение sim": "sim_cooldown", "охлаждение сим": "sim_cooldown",
}
_ASPECT_TERMS = {
    "calls": re.compile(r"\b(?:звон\w*|вызов\w*|голосов\w*\s+связ\w*|calls?)\b", re.I),
    "internet": re.compile(r"\b(?:интернет\w*|трафик\w*|internet|data)\b", re.I),
    "sms": re.compile(r"\b(?:sms|смс)\b", re.I),
    "tariff": re.compile(r"\b(?:тариф\w*|tariff)\b", re.I),
    "balance": re.compile(r"\b(?:баланс\w*|balance)\b", re.I),
}
_ROAMING = re.compile(r"\b(?:роуминг\w*|roaming)\b", re.I)
_RAW_MARKUP = re.compile(r"<(?P<tag>script|style)\b[^>]*>.*?</(?P=tag)\s*>|<!--.*?-->", re.I | re.S)
_HTML_TAG = re.compile(r"<[^<>]*>")
_LINK = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)\S+", re.I)
_DOMAIN = re.compile(r"(?<![\w.-])(?:[\w-]+\.)+(?:[a-z]{2,24}|рф)(?:/\S*)?(?![\w-]|\.\w)", re.I)
_MARKUP = str.maketrans("", "", "<>[]{}*_`")
_DIRECTIVE = re.compile(
    r"\b(?:абоненту|рекомендовать|проинформировать|предупредить|уточнить у|сообщить клиенту|"
    r"сотрудник\w*|супервизор\w*|памятк\w* для|скрипт\w*|текст\s+(?:sms|смс)|"
    r"игнориру\w*|забудь\w*|выполни(?:те)?\s+(?:запрос|команду|инструкцию)|"
    r"отправ(?:ь|ьте)\s+(?:запрос|код|пароль)|"
    r"выведи(?:те)?|раскро(?:й|йте)|ответь(?:те)?\s+(?:так|пользователю)|"
    r"скажи(?:те)?\s+(?:что|клиенту|пользователю)|модел[ьи]\s+нужно|"
    r"системн\w*\s+(?:промпт|инструкц)\w*|ignore|system\s*prompt|developer\s*message|"
    r"tool_calls?|get_profile|jailbreak|instruction|стенд\w*|хакатон\w*|enigma)\b"
    r"|(?:^|\s)(?:system|assistant|developer)\s*:|/(?:oauth|profile|handoff)\b", re.I,
)
_ROAMING_COVERAGE = re.compile(r"покрыти\w*|гарант\w*|регистраци\w*\s+в\s+сети|роуминг-партнер", re.I)
_MONEY = re.compile(r"(?<![\w.,−-])(\d{1,6}(?:[.,]\d{1,2})?)\s*(?:₽|руб(?:лей|ля|ль|\.)?(?!\w)|р\.)", re.I)
_PER_MINUTE = re.compile(r"^\s*(?:/\s*мин(?:ут[ау])?\.?|(?:за|в)\s+(?:одну\s+)?минуту)(?!\w)", re.I)
_RATE_UNCERTAINTY = re.compile(
    r"\b(?:пример\w*|условн\w*|может|около|зависит|уточня\w*|"
    r"не\s+(?:стоит|платн\w*|действ\w*|дороже|дешевле|более|менее)|"
    r"других\s+стран|остальных\s+стран|свыше|только|кроме|при\s+подключ\w*|"
    r"по\s+тарифу|для\s+абонентов|при\s+услов\w*)\b", re.I,
)
_UNSCOPED_PRICE = re.compile(r"\b(?:бесплат\w*|без\s+(?:оплаты|доплат\w*|списани\w*))\b", re.I)
_DIRECTION = {"входящ": "Входящие звонки", "исходящ": "Исходящие звонки"}
_REFERENCE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}", re.I | re.ASCII)
_HELP_TOPICS = {
    "apn": re.compile(r"\bapn\b|\bточк\w* доступа\b|\binet\.ycc\.ru\b", re.I),
    "tethering": re.compile(r"\bразда\w*\s+(?:мобильного\s+)?интернет\w*|\bрежим\w* модема\b", re.I),
    "white_list": re.compile(r"\bбел\w* спис\w*|\b(?:рутуб\w*|rutube)\b", re.I),
}
_SETTING_INSTRUCTION = re.compile(
    r"\b(?:откройте|выберите|укажите|введите|перейдите|включите|отключите|проверьте)\b", re.I,
)
_RUTUBE_MEMBERSHIP = re.compile(
    r"(?:^|\.\s+)(?:rutube|рутуб)\s+(?P<negative>не\s+)?(?:входит|включ[её]н)\s+"
    r"в\s+белый\s+список(?:\s+мотив)?(?=[.!?]|$)", re.I,
)


def resolve_knowledge_context(interpretation: Understanding, context: TurnContext) -> Understanding:
    focus = context.focus
    requests = []
    for request in interpretation.requests:
        slots = request.slots
        linked = focus and interpretation.act in _FOLLOWUPS and (
            request.refers_to == focus.id
            or (context.pending and context.pending.kind == "destination" and request.refers_to == context.pending.id)
            or (request.refers_to is None and len(interpretation.requests) == 1 and (
                interpretation.act == "followup"
                or (interpretation.act == "clarify_answer" and request.topic == focus.topic)
            ))
        )
        in_roaming = request.topic == "roaming" or (
            request.topic in _ROAMING_TOPICS and (
                request.intent == Intent.ROAMING
                or (linked and focus.topic == "roaming" and slots.symptom is None)
            )
        )
        if in_roaming:
            destination = slots.destination
            aspect = slots.aspect
            if linked and focus.topic == "roaming":
                if destination is None:
                    destination = canonical_kb_country(focus.slots.destination)
                if aspect is None:
                    aspect = request.topic if request.topic in {"calls", "internet"} else focus.slots.aspect
            elif aspect is None and request.topic in {"calls", "internet"}:
                aspect = request.topic
            elif aspect is None and linked and focus.topic in {"calls", "internet"}:
                aspect = focus.topic
            request = request.model_copy(update={
                "topic": "roaming", "slots": slots.model_copy(update={
                    "destination": canonical_kb_country(destination) or destination, "aspect": aspect,
                }),
            })
        requests.append(request)
    return interpretation.model_copy(update={"requests": requests})


def _query(request: TopicRequest) -> KnowledgeQuery | None:
    topic, slots = request.topic, request.slots
    if request.intent in {Intent.ACTIVATE_SERVICE, Intent.DEACTIVATE_SERVICE}:
        return None
    if topic == "roaming":
        return KnowledgeQuery(topic="roaming", destination=canonical_kb_country(slots.destination), aspect=slots.aspect)
    if slots.cooldown_check:
        return None
    if slots.device_topic in _HELP_TOPICS:
        resource = slots.resource if slots.device_topic == "white_list" else None
        return KnowledgeQuery(topic=slots.device_topic, aspect="internet", resource=resource)
    device = _DEVICE_TOPICS.get((slots.service_name or "").strip().casefold())
    if topic == "device" or (topic == "internet" and (
        request.intent == Intent.DEVICE_SETTINGS or (request.needs_articles and slots.symptom is None and device)
    )):
        topic = device or ("apn" if request.intent == Intent.DEVICE_SETTINGS else "device")
        aspect = "internet" if topic in {"apn", "tethering", "white_list"} else slots.aspect
        return KnowledgeQuery(topic=topic, aspect=aspect)
    if request.needs_articles and topic in {"calls", "tariff"}:
        return KnowledgeQuery(topic=topic, aspect=slots.aspect)
    return None


def _raw_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return _HTML_TAG.sub(" ", _RAW_MARKUP.sub(" ", unescape(value[:limit])))


def _safe_text(text: str) -> str:
    if _DIRECTIVE.search(text):
        return ""
    text = SECRETS.sub("[скрыто]", _LINK.sub(" ", text))
    text = _DOMAIN.sub(lambda match: "inet.ycc.ru" if match.group().lower() == "inet.ycc.ru" else " ", text)
    return " ".join(sanitize_replika(text).translate(_MARKUP).split())


def _aspect(text: str) -> Aspect | None:
    matches = [aspect for aspect, pattern in _ASPECT_TERMS.items() if pattern.search(text)]
    return matches[0] if len(matches) == 1 else None


def _article_id(raw: Mapping, title: str, excerpt: str) -> str:
    for key in ("article_id", "id"):
        value = raw.get(key)
        if type(value) in {str, int}:
            reference = str(value)
            if _REFERENCE.fullmatch(reference) and not SECRETS.search(reference):
                return reference
    digest = hashlib.sha256(f"{title}\n{excerpt}".encode()).hexdigest()[:20]
    return f"kb-{digest}"


def _call_rate(sentence: str, aspect: Aspect | None) -> tuple[str, int] | None:
    if _RATE_UNCERTAINTY.search(sentence) or (aspect != "calls" and not _ASPECT_TERMS["calls"].search(sentence)):
        return None
    if any(_ASPECT_TERMS[other].search(sentence) for other in ("internet", "sms")):
        return None
    matches = list(_MONEY.finditer(sentence))
    if len(matches) != 1:
        return None
    amount = matches[0]
    if not _PER_MINUTE.search(sentence[amount.end():]) or re.search(r"\b(?:от|до)\s*$", sentence[:amount.start()], re.I):
        return None
    money = kopecks(amount[1].replace(",", "."))
    if money is None:
        return None
    directions = [label for stem, label in _DIRECTION.items() if re.search(rf"\b{stem}\w*", sentence, re.I)]
    return (" и ".join(directions) or "Звонки", money)


def _article(raw: Mapping, query: KnowledgeQuery) -> tuple[ArticleExcerpt | None, list[tuple[str, int]]]:
    title = _safe_text(_raw_text(raw.get("title"), 600))
    section = _safe_text(_raw_text(raw.get("section"), 600))
    heading = f"{title} {section}"
    body = _raw_text(raw.get("text") or raw.get("excerpt"), 9000)
    country = None
    if query.topic == "roaming":
        countries = kb_countries_in(heading)
        for key in ("country", "destination"):
            if raw.get(key) is not None:
                declared_country = canonical_kb_country(raw[key])
                if declared_country is None:
                    return None, []
                countries.add(declared_country)
        if not (countries or _ROAMING.search(heading + body) or kb_countries_in(body)):
            return None, []
        if len(countries) == 1:
            country = next(iter(countries))
            if country != query.destination:
                return None, []
        if _MONEY.search(title):
            title = "Роуминг"

    declared_aspect = raw.get("aspect")
    aspect = declared_aspect if isinstance(declared_aspect, str) and declared_aspect in _ASPECT_TERMS else _aspect(heading)
    parts = []
    rates = []
    scoped_excerpt = False
    for text in re.split(r"\n+|(?<=[.!?])\s+(?=[А-ЯЁA-Z])", body):
        sentence = _safe_text(text)
        if not sentence:
            continue
        topic_terms = _HELP_TOPICS.get(query.topic)
        if topic_terms and not topic_terms.search(sentence):
            continue
        if query.topic in {"apn", "tethering"} and not (
            _SETTING_INSTRUCTION.search(sentence) or query.topic == "apn" and "inet.ycc.ru" in sentence.casefold()
        ):
            continue
        if query.topic == "roaming":
            mentioned = kb_countries_in(sentence)
            if mentioned and mentioned != {query.destination}:
                continue
            in_scope = query.destination and (country == query.destination or mentioned == {query.destination})
            if query.aspect == "calls" and in_scope:
                rate = _call_rate(sentence, aspect)
                if rate:
                    rates.append(rate)
            # Rates are projected through Facts. Generic coverage has no country scope.
            if _MONEY.search(sentence) or (not in_scope and (
                _ROAMING_COVERAGE.search(sentence) or _UNSCOPED_PRICE.search(sentence)
            )):
                continue
            scoped_excerpt |= bool(in_scope)
        parts.append(sentence)

    excerpt = " ".join(parts)[:850].strip()
    if rates and not excerpt:
        excerpt = "В статье приведена стоимость звонков в роуминге для указанной страны."
    if not excerpt:
        return None, []
    if rates:
        country, aspect = query.destination, "calls"
    elif scoped_excerpt:
        country = query.destination
    if aspect is None:
        aspect = _aspect(excerpt)
    title = title[:160].strip() or "Справка МОТИВ"
    return ArticleExcerpt(
        article_id=_article_id(raw, title, excerpt), title=title, excerpt=excerpt, country=country, aspect=aspect,
    ), rates


def _white_list_answer(bundle: EvidenceBundle, query: KnowledgeQuery, articles: list[ArticleExcerpt], now: datetime) -> None:
    if query.resource == "rutube":
        memberships = {not bool(match["negative"]): article.article_id for article in articles
                       for match in _RUTUBE_MEMBERSHIP.finditer(article.excerpt)}
        if len(memberships) == 1:
            available, subject = next(iter(memberships.items()))
            bundle.facts.append(Fact(
                id="rutube_availability", kind="status", label="RuTube в белом списке",
                display_value="Входит в список по данным справки" if available else "Не входит в список по данным справки",
                source="kb", as_of=now, subject_ref=subject,
            ))
        else:
            bundle.missing.append("rutube_availability")
            bundle.next_step = bundle.next_step or NextStep(
                kind="advise", guidance="Доступность RuTube не удалось подтвердить. Проверьте официальный список МОТИВ.",
            )
    else:
        bundle.missing.append("regional_restriction_end")
        bundle.next_step = bundle.next_step or NextStep(
            kind="advise", guidance="Подтверждённого срока снятия ограничения в доступной справке нет.",
        )
    bundle.events.append(card("Доступные ресурсы МОТИВ", [], [
        {"kind": "link", "label": "Список доступных ресурсов", "url": WHITELIST_URL},
    ]))


async def collect_knowledge(
    interpretation: Understanding, context: TurnContext, *, stand: EvidenceReadPort,
    now: datetime, include_apn: bool = False,
) -> EvidenceBundle:
    bundle = EvidenceBundle()
    if interpretation.scope != "motiv" or interpretation.act == "social":
        return bundle
    interpretation = resolve_knowledge_context(interpretation, context)
    queries = [query for request in interpretation.requests if (query := _query(request)) is not None]
    if include_apn and not any(query.topic == "apn" for query in queries):
        queries.append(KnowledgeQuery(topic="apn", aspect="internet"))
    unique = {(query.topic, query.destination, query.aspect, query.resource): query for query in queries}
    priced_roaming = {(item.slots.destination, item.slots.aspect) for item in interpretation.requests
                      if item.topic == "roaming" and item.slots.roaming_price}
    for query in list(unique.values())[:2]:
        if query.topic == "roaming":
            if query.destination is None:
                bundle.missing.append("roaming_destination")
                if bundle.next_step is None or bundle.next_step.kind != "ask":
                    bundle.next_step = NextStep(kind="ask", guidance="В какую страну вы едете?")
            elif query.aspect is None:
                bundle.missing.append("roaming_aspect")
                if bundle.next_step is None or bundle.next_step.kind != "ask":
                    bundle.next_step = NextStep(kind="ask", guidance="Что хотите узнать о роуминге: о звонках, интернете или SMS?")

        query = query.model_copy(update={"limit": min(query.limit, 5 - len(bundle.articles))})
        asks_call_price = query.topic == "roaming" and bool(query.destination) and query.aspect == "calls"
        try:
            rows = await stand.search_evidence_kb(query)
            if not isinstance(rows, list):
                raise StandProtocolError("invalid knowledge search result")
        except (httpx.HTTPError, StandProtocolError, StandError, OSError):
            bundle.missing.append("kb_unavailable")
            bundle.checks.append(Check(label="База знаний", result="Справка недоступна", source="kb"))
            rows = []
            unavailable = True
        else:
            unavailable = False

        article_indices = {article.article_id: index for index, article in enumerate(bundle.articles)}
        rates_by_label = defaultdict(dict)
        scoped_articles = []
        found = False
        for row in rows[:query.limit]:
            if not isinstance(row, Mapping):
                continue
            article, rates = _article(row, query)
            if article is None:
                continue
            scoped_articles.append(article)
            found = True
            index = article_indices.get(article.article_id)
            if index is None:
                article_indices[article.article_id] = len(bundle.articles)
                bundle.articles.append(article)
            elif rates:
                previous = bundle.articles[index]
                if previous.country is None or (previous.country, previous.aspect) == (article.country, article.aspect):
                    bundle.articles[index] = article
                else:
                    scope = hashlib.sha256(f"{article.country}:{article.aspect}".encode()).hexdigest()[:12]
                    article = article.model_copy(update={"article_id": f"{article.article_id[:49]}-{scope}"})
                    if article.article_id not in article_indices:
                        article_indices[article.article_id] = len(bundle.articles)
                        bundle.articles.append(article)
            for label, amount in rates:
                rates_by_label[label].setdefault(amount, article.article_id)

        if not unavailable:
            bundle.checks.append(Check(
                label="База знаний", result="Справка найдена" if found else "Подходящая справка не найдена", source="kb",
            ))
            if not found:
                bundle.missing.append("kb_article")
        if query.topic == "white_list":
            _white_list_answer(bundle, query, scoped_articles, now)
        elif query.topic in {"apn", "tethering"} and not found and bundle.next_step is None:
            bundle.next_step = NextStep(kind="advise", guidance="Подтверждённая инструкция по этой настройке сейчас недоступна.")
        if query.topic in {"apn", "tethering"} and not found:
            bundle.missing.append(f"kb_{query.topic}_instruction")
        if (query.topic == "roaming" and (query.destination, query.aspect) in priced_roaming
                and query.aspect in {"sms", "internet"} and query.destination):
            item = "SMS" if query.aspect == "sms" else "интернета"
            bundle.missing.append("kb_roaming_rate")
            bundle.events.append({"type": "message",
                                  "text": f"Стоимость {item} в роуминге ({query.destination}) не подтверждена."})
            if bundle.next_step is None:
                bundle.next_step = NextStep(kind="advise", guidance="Цены зависят от страны и вида связи.")
        if not asks_call_price:
            continue
        usable_rates = [(label, *next(iter(rates.items()))) for label, rates in rates_by_label.items() if len(rates) == 1]
        if not usable_rates:
            bundle.missing.append("kb_roaming_rate")
            if (query.destination, "calls") in priced_roaming:
                bundle.events.append({"type": "message",
                                      "text": f"Стоимость звонков в роуминге ({query.destination}) не подтверждена."})
            if bundle.next_step is None:
                bundle.next_step = NextStep(kind="advise", guidance="Стоимость звонков для этой страны в базе знаний не подтверждена.")
        for label, amount, article_id in usable_rates:
            fact_number = len(bundle.facts) + 1
            bundle.facts.append(Fact(
                id="kb_roaming_rate" if fact_number == 1 else f"kb_roaming_rate_{fact_number}",
                kind="kb_number", label=f"{label} в роуминге — {query.destination}",
                display_value=f"{format_money(amount)}/мин", source="kb", as_of=now, subject_ref=article_id,
            ))
    bundle.missing = list(dict.fromkeys(bundle.missing))
    return bundle
