import base64
from collections import deque
from dataclasses import dataclass
import html
import re
import unicodedata
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import BaseFilter
from aiogram.types import Message

from ..utils import db
from ..utils.config import LOGS_CHAT_ID
from . import logs


router = Router()

# A title of one or two characters matches ordinary words.
_MIN_TITLE_LEN = 3

_INVISIBLE = dict.fromkeys(map(ord, (
    '\u00ad\u180e\u200b\u200c\u200d\u200e\u200f'
    '\u2060\u2066\u2067\u2068\u2069\ufeff\ufe0e\ufe0f'
)))
_LOOKALIKES = str.maketrans({
    # Latin -> Cyrillic (case-sensitive where upper/lower map differently: M/м vs m/т)
    'A': 'а', 'a': 'а',
    'B': 'в', 'b': 'ь',
    'C': 'с', 'c': 'с',
    'E': 'е', 'e': 'е',
    'H': 'н', 'h': 'н',
    'I': 'и', 'i': 'и',
    'K': 'к', 'k': 'к',
    'M': 'м', 'm': 'т',
    'O': 'о', 'o': 'о',
    'P': 'р', 'p': 'р',
    'T': 'т', 't': 'т',
    'X': 'х', 'x': 'х',
    'Y': 'у', 'y': 'у',
    # Non-strict / cursive Latin lookalikes
    'g': 'д',
    'n': 'п',
    'r': 'г',
    'u': 'и',
    'w': 'ш',
    # Greek -> Cyrillic
    'Α': 'а', 'α': 'а',
    'Β': 'в', 'β': 'в',
    'Ε': 'е', 'ε': 'е',
    'Η': 'н', 'η': 'н',
    'Κ': 'к', 'κ': 'к',
    'Μ': 'м', 'μ': 'м',
    'Ο': 'о', 'ο': 'о',
    'Ρ': 'р', 'ρ': 'р',
    'Τ': 'т', 'τ': 'т',
    'Χ': 'х', 'χ': 'х',
    'Υ': 'у', 'υ': 'у',
    # Extended Cyrillic
    'І': 'и', 'і': 'и',
    'Ԁ': 'д', 'ԁ': 'д',
})
_MINI_APP_HOSTS = {'t.me', 'telegram.me', 'telegram.dog'}
_LINK_RE = re.compile(
    r'(?<![\w.-])(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/\S+',
    re.IGNORECASE,
)
_WORD_RE = re.compile(r'[^\W\d_]+')
_CYRILLIC = re.compile(r'[А-Яа-яЁё]')
_FOREIGN_LETTER = re.compile(r'[A-Za-z\u0370-\u03ffіІѕЅјЈԁԀ]')
# Normal Russian tech slang: VPNом, MLщик, PDFка, GitHubе, iPhoneом.
_TECH_SLANG = re.compile(r'^(?=[A-Za-z]*[A-Z])[A-Za-z]{2,}[а-яё]+$')
_LONG_STARTAPP_RE = re.compile(r'^[A-Za-z0-9_-]{20,}={0,2}$')

_SIGN_TITLE = 'название чата в тексте'
_SIGN_DISTORTED_TITLE = 'искажённое название чата в тексте'
_SIGN_STARTAPP_TITLE = 'название чата в startapp'
_SIGN_DISTORTED_STARTAPP_TITLE = 'искажённое название чата в startapp'
_SIGN_LONG_STARTAPP = 'длинный параметр startapp'
_SIGN_HIDDEN_LINK = 'скрытая ссылка на mini app'
_SIGN_HIDDEN_OTHER_PREVIEW = 'скрытое превью внешней ссылки'
_SIGN_BUTTON = 'mini app в кнопке'
_SIGN_MIXED = 'смешение алфавитов'

_warned_undeleted: deque[tuple[int, int]] = deque(maxlen=200)


@dataclass(frozen=True)
class PhishingVerdict:
    is_phishing: bool
    signs: tuple[str, ...]
    urls: tuple[str, ...]


def _clean(text: str) -> str:
    return unicodedata.normalize('NFC', text.translate(_INVISIBLE))


def _fold_lookalikes(text: str) -> str:
    return text.translate(_LOOKALIKES).lower()


def _match_title(title: str, text: str) -> str | None:
    """Return 'exact', 'distorted' (homoglyph/lookalike match), or None."""
    if len(title) < _MIN_TITLE_LEN or not text:
        return None
    if title.lower() in text.lower():
        return 'exact'

    folded_title = _fold_lookalikes(title)
    folded_text = _fold_lookalikes(text)
    if folded_title not in folded_text:
        return None

    # For short titles, require Cyrillic in the matched slice so normal English
    # words like "top" don't match a Russian chat named "Тор".
    if len(folded_title) >= 6:
        return 'distorted'
    if len(folded_text) != len(text):
        return 'distorted' if _CYRILLIC.search(text) else None

    start = 0
    while True:
        idx = folded_text.find(folded_title, start)
        if idx == -1:
            return None
        if _CYRILLIC.search(text[idx:idx + len(folded_title)]):
            return 'distorted'
        start = idx + 1


def _parse_tg_url(url: str):
    raw = url.strip()
    if not raw:
        return None
    if '://' not in raw:
        raw = 'https://' + raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or '').lower().removeprefix('www.')
    if host not in _MINI_APP_HOSTS:
        return None
    return parsed


def _startapp_values(parsed) -> list[str]:
    params = parse_qs(parsed.query, keep_blank_values=True)
    return [v for k, vals in params.items() if k.lower() == 'startapp' for v in vals]


def is_mini_app_url(url: str) -> bool:
    """True for t.me links with ?startapp or named bot mini apps (/foo_bot/app)."""
    parsed = _parse_tg_url(url)
    if parsed is None:
        return False
    if _startapp_values(parsed):
        return True
    parts = [p for p in parsed.path.split('/') if p]
    return (
        len(parts) == 2
        and len(parts[0]) >= 4
        and parts[0].lower().endswith('bot')
        and not parts[1].isdigit()
    )


def _url_key(url: str) -> str:
    parsed = _parse_tg_url(url)
    if parsed is None:
        return url.strip()
    path = parsed.path.rstrip('/').lower()
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    return f'{path}?{query}'


def _decode_startapp(value: str) -> str:
    if not value:
        return ''
    padded = value + '=' * (-len(value) % 4)
    try:
        return _clean(base64.urlsafe_b64decode(padded).decode('utf-8'))
    except Exception:
        return ''


def _match_title_in_startapp(title: str, urls: list[str]) -> str | None:
    if len(title) < _MIN_TITLE_LEN:
        return None
    best = None
    for url in urls:
        parsed = _parse_tg_url(url)
        if parsed is None:
            continue
        for value in _startapp_values(parsed):
            match = _match_title(title, _decode_startapp(value))
            if match == 'distorted':
                return 'distorted'
            if match == 'exact':
                best = 'exact'
    return best


def _has_long_startapp(urls: list[str]) -> bool:
    for url in urls:
        parsed = _parse_tg_url(url)
        if parsed is None:
            continue
        if any(_LONG_STARTAPP_RE.match(v) for v in _startapp_values(parsed)):
            return True
    return False


def _mixed_script_count(body: str) -> int:
    return len({
        word.casefold()
        for word in _WORD_RE.findall(body)
        if _CYRILLIC.search(word) and _FOREIGN_LETTER.search(word) and not _TECH_SLANG.match(word)
    })


def _norm_url(url: str) -> str:
    cleaned = url.strip().lower()
    for prefix in ('https://', 'http://'):
        cleaned = cleaned.removeprefix(prefix)
    return cleaned.removeprefix('www.').rstrip('/')


def _utf16_slice(text: str, offset: int, length: int) -> str:
    encoded = text.encode('utf-16-le')
    return encoded[offset * 2:(offset + length) * 2].decode('utf-16-le')


def _dedupe_urls(urls) -> list[str]:
    seen = set()
    result = []
    for url in urls:
        if not url:
            continue
        key = _url_key(url)
        if key not in seen:
            seen.add(key)
            result.append(url)
    return result


def evaluate_phishing(
    title: str | None,
    body: str,
    preview_url: str | None,
    button_urls: list[str],
    text_urls: list[str],
    hidden_text_urls: list[str] | None = None,
    hidden_other_preview: bool = False,
) -> PhishingVerdict | None:
    """Return a verdict: is_phishing=True to block, False to log as #maybe_phishing."""
    title = _clean(title or '').strip()
    body = _clean(body or '')

    preview = preview_url if preview_url and is_mini_app_url(preview_url) else None
    buttons = [url for url in button_urls if url]
    texts = [url for url in text_urls if url and is_mini_app_url(url)]
    hidden_texts = [url for url in (hidden_text_urls or []) if url and is_mini_app_url(url)]

    all_urls = _dedupe_urls((preview, *buttons, *texts, *hidden_texts))
    title_match = _match_title(title, body)
    mixed_count = _mixed_script_count(body)

    if not all_urls:
        # Without a mini app link, never delete — only log suspicious combinations.
        has_text_sign = title_match is not None or mixed_count >= 1
        suspicious = (
            title_match == 'distorted'
            or (title_match == 'exact' and mixed_count >= 1)
            or mixed_count >= 2
            or (hidden_other_preview and has_text_sign)
        )
        if not suspicious:
            return None

        signs = []
        if title_match == 'distorted':
            signs.append(_SIGN_DISTORTED_TITLE)
        elif title_match == 'exact':
            signs.append(_SIGN_TITLE)
        if hidden_other_preview:
            signs.append(_SIGN_HIDDEN_OTHER_PREVIEW)
        if mixed_count >= 1:
            signs.append(_SIGN_MIXED)
        return PhishingVerdict(is_phishing=False, signs=tuple(signs), urls=())

    visible_keys = {_url_key(url) for url in texts}
    has_hidden_link = bool(hidden_texts) or (
        preview is not None and _url_key(preview) not in visible_keys
    )
    startapp_match = _match_title_in_startapp(title, all_urls)

    # Strong sign = 4 (blocks on its own), normal = 2 (two block), weak = 1 (#maybe_phishing).
    signs = []
    score = 0
    if title_match == 'distorted':
        signs.append(_SIGN_DISTORTED_TITLE)
        score += 4
    elif title_match == 'exact':
        signs.append(_SIGN_TITLE)
        score += 2

    if startapp_match == 'distorted':
        signs.append(_SIGN_DISTORTED_STARTAPP_TITLE)
        score += 4
    elif startapp_match == 'exact':
        signs.append(_SIGN_STARTAPP_TITLE)
        score += 2
    elif _has_long_startapp(all_urls):
        signs.append(_SIGN_LONG_STARTAPP)
        score += 1

    if has_hidden_link:
        signs.append(_SIGN_HIDDEN_LINK)
        score += 2
    if buttons:
        signs.append(_SIGN_BUTTON)
        score += 2
    if mixed_count >= 1:
        signs.append(_SIGN_MIXED)
        score += 2

    if not signs:
        return None

    return PhishingVerdict(
        is_phishing=score >= 4,
        signs=tuple(signs),
        urls=tuple(all_urls),
    )


def _preview_url(message: Message) -> str | None:
    options = message.link_preview_options
    if options is None and message.external_reply is not None:
        options = message.external_reply.link_preview_options
    if options is None or options.is_disabled is True:
        return None
    return options.url


def _button_mini_app_urls(message: Message) -> list[str]:
    rows = getattr(message.reply_markup, 'inline_keyboard', None) or []
    found = []
    for row in rows:
        for button in row:
            if button.web_app is not None and button.web_app.url:
                found.append(button.web_app.url)
            if button.url and is_mini_app_url(button.url):
                found.append(button.url)
    return found


def _text_mini_app_urls(text: str | None, entities) -> tuple[list[str], list[str]]:
    visible: list[str] = []
    hidden: list[str] = []
    if text and entities:
        for entity in entities:
            if entity.type == 'text_link' and entity.url and is_mini_app_url(entity.url):
                try:
                    label = _clean(_utf16_slice(text, entity.offset, entity.length)).strip()
                except (UnicodeDecodeError, ValueError):
                    label = ''
                same_url = is_mini_app_url(label) and _url_key(label) == _url_key(entity.url)
                (visible if same_url else hidden).append(entity.url)
            elif entity.type == 'url':
                try:
                    url = _utf16_slice(text, entity.offset, entity.length)
                except (UnicodeDecodeError, ValueError):
                    continue
                if is_mini_app_url(url):
                    visible.append(url)
    if text:
        for match in _LINK_RE.findall(text):
            cleaned = match.rstrip(').,!?;:\'"»')
            if is_mini_app_url(cleaned):
                visible.append(cleaned)
    return _dedupe_urls(visible), _dedupe_urls(hidden)


def _has_hidden_other_preview(preview_url: str | None, body: str, message: Message) -> bool:
    if not preview_url or is_mini_app_url(preview_url):
        return False
    needle = _norm_url(preview_url)
    if not needle or needle in body.lower():
        return False
    for entities in (message.entities, message.caption_entities):
        for entity in entities or ():
            if entity.type == 'text_link' and entity.url and _norm_url(entity.url) == needle:
                return False
    return True


def detect_phishing(message: Message) -> PhishingVerdict | None:
    parts = [part for part in (message.text, message.caption) if part]
    body = '\n'.join(parts)
    preview = _preview_url(message)
    text_visible, text_hidden = _text_mini_app_urls(message.text, message.entities)
    cap_visible, cap_hidden = _text_mini_app_urls(message.caption, message.caption_entities)
    return evaluate_phishing(
        message.chat.title,
        body,
        preview,
        _button_mini_app_urls(message),
        text_visible + cap_visible,
        text_hidden + cap_hidden,
        hidden_other_preview=_has_hidden_other_preview(preview, body, message),
    )


class _PhishingFilter(BaseFilter):
    async def __call__(self, message: Message, **kwargs):
        verdict = detect_phishing(message)
        if verdict is None:
            return False
        return {'verdict': verdict}


def _chat_link(message: Message) -> str | None:
    monitored = db.get_link_by_chat_id(message.chat.id)
    if monitored is not None and monitored.link:
        return monitored.link
    if message.chat.username:
        return f'https://t.me/{message.chat.username}/{message.message_id}'
    chat_id_str = str(message.chat.id)
    if chat_id_str.startswith('-100'):
        return f'https://t.me/c/{chat_id_str.removeprefix("-100")}/{message.message_id}'
    return None


def _sender_mention(message: Message) -> str:
    sender = message.sender_chat
    if sender is not None:
        if sender.username:
            return f'@{sender.username}'
        return html.escape(sender.title or 'отправителя')

    user = message.from_user
    if user is not None:
        if user.username:
            return f'@{user.username}'
        return user.mention_html()

    return 'отправителя'


def _already_deleted(error: TelegramBadRequest) -> bool:
    text = str(error).lower()
    return 'message to delete not found' in text or 'message_id_invalid' in text


async def _try_delete(message: Message) -> bool:
    try:
        await message.delete()
    except TelegramBadRequest as error:
        return _already_deleted(error)
    except TelegramAPIError:
        return False
    return True


async def _admin_mentions(bot: Bot, chat_id: int, sender_id: int | None) -> str:
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except TelegramAPIError:
        return ''

    mentions = []
    total_len = 0
    for admin in admins:
        user = admin.user
        if user.is_bot or user.id == sender_id or getattr(admin, 'is_anonymous', False):
            continue
        mention = user.mention_html()
        if total_len + len(mention) > 3000:
            break
        mentions.append(mention)
        total_len += len(mention) + 1
        if len(mentions) >= 4:
            break
    return ' '.join(mentions)


async def _warn_chat(bot: Bot, message: Message, deleted: bool) -> bool:
    try:
        if deleted:
            thread_id = message.message_thread_id if message.is_topic_message else None
            await bot.send_message(
                message.chat.id,
                f'Удалено сообщение от {_sender_mention(message)} '
                'с предположительно фишинговой ссылкой',
                parse_mode='HTML',
                disable_web_page_preview=True,
                message_thread_id=thread_id,
            )
        else:
            key = (message.chat.id, message.message_id)
            if key in _warned_undeleted:
                return False
            mentions = await _admin_mentions(
                bot,
                message.chat.id,
                message.from_user.id if message.from_user else None,
            )
            text = 'Не кликайте — вас взломают'
            if mentions:
                text += '\n\n' + mentions
            await message.reply(text, parse_mode='HTML', disable_web_page_preview=True)
            _warned_undeleted.append(key)
    except TelegramAPIError:
        return False
    return True


@router.message(
    F.chat.type.in_({'group', 'supergroup'}),
    F.chat.id != LOGS_CHAT_ID,
    _PhishingFilter(),
)
@router.edited_message(
    F.chat.type.in_({'group', 'supergroup'}),
    F.chat.id != LOGS_CHAT_ID,
    _PhishingFilter(),
)
async def drop_phishing(message: Message, bot: Bot, verdict: PhishingVerdict):
    chat_link = _chat_link(message)
    if not verdict.is_phishing:
        logs.maybe_phishing(message, chat_link, list(verdict.signs))
        return UNHANDLED

    deleted = await _try_delete(message)
    await _warn_chat(bot, message, deleted)
    logs.phishing_blocked(message, chat_link, list(verdict.signs), deleted)
