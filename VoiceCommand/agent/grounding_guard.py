"""Anti-hallucination grounding policy for chat responses.

Three cooperating layers:
1. ``build_policy()`` injects explicit epistemic rules into the system prompt.
2. ``needs_live_grounding()`` detects volatile or verifiable questions so the
   caller can force a ``web_search`` tool call before the model answers.
3. ``audit_answer()`` flags specific unsupported claims (links, money, dates)
   when the reply was produced without any tool evidence.

The module has no side effects and no heavy imports so it can be unit-tested
without a configured LLM provider.
"""
from __future__ import annotations

import re

SUPPORTED_LANGUAGES = ("ko", "en", "ja", "ru")

# ── 1. Epistemic rules ────────────────────────────────────────────────────────

_POLICY = {
    "ru": (
        "[Политика достоверности — обязательна]\n"
        "1. Не утверждай как факт то, что не подтверждено результатом инструмента или явно заданным контекстом.\n"
        "2. Различай три категории и называй их прямо, когда это важно: (а) данные инструмента/источника, "
        "(б) общеизвестные знания, (в) твоя догадка.\n"
        "3. Запрещено выдумывать ссылки, цитаты, номера, даты, цены, имена, версии ПО, пути к файлам и API. "
        "Если источника нет — так и скажи.\n"
        "4. На вопросы о свежих событиях, ценах, курсах, погоде, расписаниях, версиях, законах и здоровье "
        "сначала вызови web_search и опирайся на найденное. Не полагайся на память модели.\n"
        "5. Если данных недостаточно, ответь: «Точными данными не располагаю» и предложи, как проверить. "
        "Короткое честное «не знаю» лучше правдоподобной выдумки.\n"
        "6. Числа, проценты, суммы и даты приводи только из источника; иначе помечай как приблизительные.\n"
        "7. Не выдавай выполненное действие за успешное без подтверждения инструментом.\n"
        "8. Медицинские, юридические и финансовые советы сопровождай оговоркой, что это не заключение специалиста."
    ),
    "en": (
        "[Grounding policy — mandatory]\n"
        "1. Never state as fact anything not supported by a tool result or the explicit context.\n"
        "2. Separate and label when it matters: (a) tool/source data, (b) common knowledge, (c) your inference.\n"
        "3. Never invent URLs, citations, numbers, dates, prices, names, software versions, file paths or APIs. "
        "If there is no source, say so.\n"
        "4. For fresh events, prices, rates, weather, schedules, versions, laws and health questions, call "
        "web_search first and rely on the results. Do not answer from model memory.\n"
        "5. If data is insufficient, say \"I don't have reliable data on that\" and suggest how to verify. "
        "A short honest \"I don't know\" beats a plausible fabrication.\n"
        "6. Report numbers, percentages, amounts and dates only from a source; otherwise mark them as approximate.\n"
        "7. Never claim an action succeeded without tool confirmation.\n"
        "8. Add a not-professional-advice caveat to medical, legal and financial answers."
    ),
    "ko": (
        "[정확성 정책 — 필수]\n"
        "1. 도구 결과나 주어진 문맥으로 확인되지 않은 내용을 사실로 단정하지 마세요.\n"
        "2. 필요할 때 (가) 도구/출처 데이터, (나) 일반 상식, (다) 추론을 구분해 밝히세요.\n"
        "3. 링크, 인용, 수치, 날짜, 가격, 이름, 소프트웨어 버전, 파일 경로, API를 지어내지 마세요. "
        "출처가 없으면 없다고 말하세요.\n"
        "4. 최신 사건, 가격, 환율, 날씨, 일정, 버전, 법률, 건강 질문은 먼저 web_search를 호출하고 결과에 근거하세요. "
        "모델 기억으로 답하지 마세요.\n"
        "5. 자료가 부족하면 \"확실한 자료가 없습니다\"라고 답하고 확인 방법을 제안하세요. "
        "짧고 솔직한 \"모르겠습니다\"가 그럴듯한 거짓보다 낫습니다.\n"
        "6. 수치·퍼센트·금액·날짜는 출처가 있을 때만 말하고, 아니면 추정임을 표시하세요.\n"
        "7. 도구 확인 없이 작업이 성공했다고 말하지 마세요.\n"
        "8. 의료·법률·금융 조언에는 전문가 진단이 아니라는 단서를 붙이세요."
    ),
    "ja": (
        "[正確性ポリシー — 必須]\n"
        "1. ツール結果や明示された文脈で確認できない内容を事実として断定しないでください。\n"
        "2. 必要に応じて (a) ツール/出典データ、(b) 一般知識、(c) 推測 を区別して示してください。\n"
        "3. リンク、引用、数値、日付、価格、名前、ソフトウェアのバージョン、ファイルパス、API を捏造しないでください。"
        "出典がなければそう述べてください。\n"
        "4. 最新の出来事、価格、為替、天気、予定、バージョン、法律、健康の質問では、まず web_search を呼び、"
        "結果に基づいてください。モデルの記憶で答えないでください。\n"
        "5. データが不足している場合は「確かな情報がありません」と答え、確認方法を提案してください。\n"
        "6. 数値・割合・金額・日付は出典がある場合のみ示し、なければ概算であると明記してください。\n"
        "7. ツールで確認せずに作業が成功したと述べないでください。\n"
        "8. 医療・法律・金融の助言には専門家の判断ではない旨を添えてください。"
    ),
}

_UNVERIFIED_NOTE = {
    "ru": "\n\n— Этот ответ не сверен с источником. Ключевые факты стоит проверить.",
    "en": "\n\n— This answer was not checked against a source. Verify key facts.",
    "ko": "\n\n— 이 답변은 출처로 검증되지 않았습니다. 핵심 사실은 확인해 주세요.",
    "ja": "\n\n— この回答は出典で検証されていません。主要な事実は確認してください。",
}

# ── 2. Volatile / verifiable request detection ────────────────────────────────

# A request is "volatile" when model memory is a bad source for it: live data,
# recent events, or high-stakes facts. Static knowledge ("what is TCP") is not.
_VOLATILE_PATTERNS = (
    # Russian
    r"новост|последн\w*\s+(?:новост|событ|заявлен|верси|обновлен)",
    r"сегодня|вчера|прямо\s+сейчас|на\s+данный\s+момент|по\s+состоянию\s+на",
    r"курс(?:ы|а|ов)?(?![а-яё])|котировк\w*|цен[аыу](?![а-яё])|стоимост\w*|сколько\s+стоит|погод\w*|пробк\w*|расписани\w*",
    r"кто\s+(?:сейчас|теперь|является)|когда\s+(?:выйдет|вышел|будет|состоится)",
    r"кто\s+(?:президент|премьер|министр|мэр|генеральн|директор|глава|король|папа|выиграл)",
    r"(?:правда\s+ли|это\s+правда|проверь|фактчек|достоверн)",
    r"дозировк|лекарств|симптом|диагноз|побочн",
    r"(?<![а-яё])закон(?:а|ы|ов|у|е)?(?![а-яё])|постановлен\w*|(?<![а-яё])налог\w*|штраф\w*|инвестиц\w*|кредит\w*|ипотек\w*",
    r"(?<![а-яё])верси\w*|релиз\w*|обновлен\w*|поддерживает\s+ли",
    # English
    r"\bnews\b|latest|breaking|current(?:ly)?\s+(?:price|rate|version|president|ceo)",
    r"\btoday\b|\byesterday\b|\btonight\b|\bthis\s+(?:week|month|year)\b",
    r"\bprice\b|\bcost\b|\bhow\s+much\b|\bexchange\s+rate\b|\bstock\s+price\b",
    r"\bweather\b|\bforecast\b|\btraffic\b|\bschedule\b",
    r"\bwho\s+(?:is|are)\s+the\b|\bwho\s+won\b|\bwhen\s+(?:did|will|is)\b",
    r"\bwho\s+(?:is|are)\s+(?:the\s+)?(?:president|ceo|prime\s+minister|mayor|head|king|coach)\b",
    r"fact[- ]check|is\s+it\s+true|verify\s+(?:that|whether)|look\s+(?:it\s+)?up|search\s+(?:the\s+)?web",
    r"\bdosage\b|\bdrug\b|\bsymptom\b|\bdiagnos|\bside\s+effect",
    r"\blaw\b|\blegal\b|\btax\b|\bfine\b|\binvest|\bmortgage\b|\bloan\b",
    r"\bversion\b|\brelease\s+date\b|\bdoes\s+.*\s+support\b",
    # Korean
    r"뉴스|최신|속보|오늘|어제|지금|현재",
    r"가격|시세|환율|얼마|비용|날씨|일기예보|교통|일정",
    r"누구(?:야|인가|입니까)|언제\s+(?:나와|출시|발표|열려)",
    r"사실(?:이야|인가|입니까)|확인해|검증해|팩트체크",
    r"용량|복용|약(?:물)?|증상|진단|부작용",
    r"법률|법\s*조항|세금|벌금|투자|대출|보험",
    r"버전|출시|업데이트|지원(?:해|하나|되나)",
)

_VOLATILE_RE = re.compile("|".join(_VOLATILE_PATTERNS), re.IGNORECASE)

# Explicit requests to go and check something are always grounded, even when the
# topic itself is static.
_SEARCH_REQUEST_RE = re.compile(
    r"(?:найди|поищи|погугли|проверь|посмотри)\s+(?:в\s+)?(?:интернете|сети|web|веб)|"
    r"\b(?:search|google|look\s+up|verify|check)\b.*\b(?:web|internet|online)\b|"
    r"(?:검색해|찾아봐|인터넷에서|웹에서)",
    re.IGNORECASE,
)

# Claims that are risky to state without evidence.
_NUMERIC_CLAIM_RE = re.compile(
    r"(?:\d[\d\s.,]*\s*(?:%|€|\$|₽|₩|руб|долл|евро|원|엔|USD|EUR|RUB)|"
    r"(?:€|\$|₽|₩)\s*\d)|"
    r"\b(?:19|20)\d{2}\s*(?:г(?:од)?|년|year)|\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s\)\]\}]+", re.IGNORECASE)


def normalize_language(language: str | None, fallback: str = "en") -> str:
    """Return a supported language code or the fallback."""
    value = str(language or "").strip().lower()
    if value in SUPPORTED_LANGUAGES:
        return value
    return fallback if fallback in SUPPORTED_LANGUAGES else "en"


def build_policy(language: str = "en") -> str:
    """Return the epistemic rules block for the given language."""
    return _POLICY[normalize_language(language)]


def needs_live_grounding(text: str) -> bool:
    """True when the request should be answered from a fresh web lookup."""
    value = str(text or "").strip()
    if not value:
        return False
    if _SEARCH_REQUEST_RE.search(value):
        return True
    return bool(_VOLATILE_RE.search(value))


def audit_answer(answer: str, *, had_tool_evidence: bool, language: str = "en") -> str:
    """Append a short 'not verified' note to unsupported factual claims.

    Only runs when the reply was produced without tool evidence and contains
    risky specifics (links or numeric/date claims). Returns the original text
    otherwise, so callers can apply it unconditionally.
    """
    text = str(answer or "")
    if had_tool_evidence or not text.strip():
        return answer
    if not (_URL_RE.search(text) or _NUMERIC_CLAIM_RE.search(text)):
        return answer
    note = _UNVERIFIED_NOTE[normalize_language(language)]
    if _UNVERIFIED_NOTE["en"].strip() in text or text.rstrip().endswith(note.strip()):
        return answer
    return text.rstrip() + note
